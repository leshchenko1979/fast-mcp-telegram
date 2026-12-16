"""Core business logic for the telemetry collector.

Handles validation, rate limiting, deduplication, and storage of
incoming telemetry events and agent-authored feedback.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Protocol

from app.auth_models import AuthPayload
from app.models import (  # noqa: F401 — re-exported for main.py and tests
    FeedbackPayload,
    TelemetryPayload,
    ValidationError,
)

# --- Configurable limits (can be overridden per-call or via env) ---
INSTANCE_RATE_LIMIT: int = 100  # Max events per instance_id per 24h
DEDUP_WINDOW_SECONDS: int = 300  # Exact-payload dedup window (5 min)
MAX_ROWS: int = 10_000_000  # Hard ceiling on total stored rows
RETENTION_DAYS: int = 90  # TTL — purge rows older than this

# Feedback is a human/agent-authored message, not a heartbeat: a real
# instance sends a handful ever, so 20/24h is generous while still
# capping an abusive sender.  Kept longer than heartbeats because a bug
# report is worth reading after the fact.
FEEDBACK_INSTANCE_RATE_LIMIT: int = 20  # Max feedback rows per instance_id per 24h
MAX_FEEDBACK_ROWS: int = 100_000  # Hard ceiling on feedback rows
FEEDBACK_RETENTION_DAYS: int = 365  # TTL — purge feedback older than this

# Union type for storage backends
PayloadLike = TelemetryPayload | AuthPayload

logger = logging.getLogger("collector.services")


def _log_field(payload: PayloadLike, key: str, limit: int) -> str:
    """Read a string field for logging without ever raising."""
    value = getattr(payload, key, None)
    return value[:limit] if isinstance(value, str) else "-"


class StorageBackend(Protocol):
    """Abstract storage backend that the service layer depends on."""

    # -- telemetry table --
    def store(
        self,
        payload: PayloadLike,
        source_ip_hash: str,
        payload_hash: str,
    ) -> None: ...

    def count_recent_events(self, instance_id: str, window_hours: int = 24) -> int: ...

    def has_exact_payload(
        self, payload_hash: str, window_seconds: int = DEDUP_WINDOW_SECONDS
    ) -> bool: ...

    def enforce_row_cap(self, max_rows: int = MAX_ROWS) -> int: ...

    def cleanup_ttl(self, retention_days: int = RETENTION_DAYS) -> int: ...

    def last_event_at(self) -> object: ...

    # -- feedback table --
    def store_feedback(
        self,
        payload: FeedbackPayload,
        source_ip_hash: str,
        payload_hash: str,
    ) -> None: ...

    def count_recent_feedback(
        self, instance_id: str, window_hours: int = 24
    ) -> int: ...

    def has_exact_feedback(
        self, payload_hash: str, window_seconds: int = DEDUP_WINDOW_SECONDS
    ) -> bool: ...

    def enforce_feedback_row_cap(self, max_rows: int = MAX_FEEDBACK_ROWS) -> int: ...

    def cleanup_feedback_ttl(
        self, retention_days: int = FEEDBACK_RETENTION_DAYS
    ) -> int: ...


class RateLimitError(Exception):
    """The sender has exceeded their rate limit."""


# --- Helpers ---


def hash_source_ip(source_ip: str) -> str:
    """One-way hash of the source IP for privacy."""
    return hashlib.sha256(source_ip.encode()).hexdigest()


def compute_payload_hash(payload: PayloadLike) -> str:
    """Canonical SHA-256 hash of the payload (for dedup).

    Computed once per request and passed to the storage layer so the
    storage backend does not need to recompute it.
    """
    canonical = json.dumps(
        payload.to_dict(),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


# --- Per-table storage adapters ---


class _EventTable:
    """Routes the shared ingest core to the telemetry table."""

    def __init__(self, storage: StorageBackend) -> None:
        self._storage = storage

    def count_recent(self, instance_id: str, *, window_hours: int) -> int:
        return self._storage.count_recent_events(instance_id, window_hours=window_hours)

    def has_exact(self, payload_hash: str, *, window_seconds: int) -> bool:
        return self._storage.has_exact_payload(
            payload_hash, window_seconds=window_seconds
        )

    def store(
        self, payload: PayloadLike, source_ip_hash: str, payload_hash: str
    ) -> None:
        self._storage.store(payload, source_ip_hash, payload_hash)

    def enforce_row_cap(self, max_rows: int) -> int:
        return self._storage.enforce_row_cap(max_rows)

    def cleanup_ttl(self, retention_days: int) -> int:
        return self._storage.cleanup_ttl(retention_days)


class _FeedbackTable:
    """Routes the shared ingest core to the feedback table."""

    def __init__(self, storage: StorageBackend) -> None:
        self._storage = storage

    def count_recent(self, instance_id: str, *, window_hours: int) -> int:
        return self._storage.count_recent_feedback(
            instance_id, window_hours=window_hours
        )

    def has_exact(self, payload_hash: str, *, window_seconds: int) -> bool:
        return self._storage.has_exact_feedback(
            payload_hash, window_seconds=window_seconds
        )

    def store(
        self, payload: PayloadLike, source_ip_hash: str, payload_hash: str
    ) -> None:
        self._storage.store_feedback(payload, source_ip_hash, payload_hash)

    def enforce_row_cap(self, max_rows: int) -> int:
        return self._storage.enforce_feedback_row_cap(max_rows)

    def cleanup_ttl(self, retention_days: int) -> int:
        return self._storage.cleanup_feedback_ttl(retention_days)


# --- Shared ingest core ---


def _ingest(
    payload: PayloadLike,
    source_ip: str,
    table: _EventTable | _FeedbackTable,
    *,
    instance_rate_limit: int,
    max_rows: int,
    retention_days: int,
    dedup_window: int,
) -> None:
    """Rate-limit, deduplicate, and store one validated payload.

    Raises:
        RateLimitError: Sender exceeded the per-instance-id limit.
    """
    # 1. Check per-instance_id rate limit
    recent = table.count_recent(payload.iid, window_hours=24)
    if recent >= instance_rate_limit:
        raise RateLimitError(
            f"Instance {payload.iid[:16]}… has sent {recent} events "
            f"in the last 24h (limit: {instance_rate_limit})"
        )

    # 2. Check dedup against exact payload in last N seconds
    payload_hash = compute_payload_hash(payload)
    if table.has_exact(payload_hash, window_seconds=dedup_window):
        # Already seen this exact payload. DEBUG only: dedup is normal
        # traffic, but it must stay observable when chasing a missing event.
        logger.debug(
            "dedup drop iid=%s ver=%s payload_hash=%s",
            _log_field(payload, "iid", 16),
            _log_field(payload, "ver", 32),
            payload_hash[:12],
        )
        return

    # 3. Store (pass the precomputed hash — no recomputation)
    ip_hash = hash_source_ip(source_ip)
    table.store(payload, ip_hash, payload_hash)

    # 4. Enforce row cap and TTL
    table.enforce_row_cap(max_rows)
    table.cleanup_ttl(retention_days)


# --- Core entry points ---


def process_event(
    data: dict,
    source_ip: str,
    storage: StorageBackend,
    *,
    instance_rate_limit: int = INSTANCE_RATE_LIMIT,
    max_rows: int = MAX_ROWS,
    dedup_window: int = DEDUP_WINDOW_SECONDS,
) -> None:
    """Validate, rate-limit, deduplicate, and store a telemetry event.

    Args:
        data: Raw JSON body (validated & parsed internally).
        source_ip: The client's IP address (for rate-limiting & logging).
        storage: A StorageBackend implementation.
        instance_rate_limit: Max events per instance_id per 24h.
        max_rows: Hard ceiling on total stored rows.
        dedup_window: Seconds within which an exact payload match is
            considered a duplicate.

    Raises:
        ValidationError: Payload failed schema validation.
        RateLimitError: Sender exceeded rate limit.
    """
    # Parse and validate payload (type discrimination)
    if data.get("type") == "auth":
        payload = AuthPayload.from_dict(data)
    else:
        payload = TelemetryPayload.from_dict(data)

    _ingest(
        payload,
        source_ip,
        _EventTable(storage),
        instance_rate_limit=instance_rate_limit,
        max_rows=max_rows,
        retention_days=RETENTION_DAYS,
        dedup_window=dedup_window,
    )


def process_feedback(
    data: dict,
    source_ip: str,
    storage: StorageBackend,
    *,
    instance_rate_limit: int = FEEDBACK_INSTANCE_RATE_LIMIT,
    max_rows: int = MAX_FEEDBACK_ROWS,
    dedup_window: int = DEDUP_WINDOW_SECONDS,
) -> None:
    """Validate, rate-limit, deduplicate, and store agent feedback.

    Same pipeline as :func:`process_event`, against the separate
    ``feedback`` table with its own limits (20/24h per instance).

    Args:
        data: Raw JSON body (the heartbeat envelope + ``message`` and
            optional ``contact``).
        source_ip: The client's IP address (hashed before storage/logging).
        storage: A StorageBackend implementation.
        instance_rate_limit: Max feedback rows per instance_id per 24h.
        max_rows: Hard ceiling on total stored feedback rows.
        dedup_window: Seconds within which an exact payload match is
            considered a duplicate.

    Raises:
        ValidationError: Payload failed schema validation.
        RateLimitError: Sender exceeded rate limit.
    """
    payload = FeedbackPayload.from_dict(data)

    _ingest(
        payload,
        source_ip,
        _FeedbackTable(storage),
        instance_rate_limit=instance_rate_limit,
        max_rows=max_rows,
        retention_days=FEEDBACK_RETENTION_DAYS,
        dedup_window=dedup_window,
    )
