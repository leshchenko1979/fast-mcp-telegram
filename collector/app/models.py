"""Payload model for the telemetry collector.

Replaced Pydantic v2 with stdlib ``dataclasses`` to reduce RSS
(~15-20 MB saved by not loading pydantic-core Rust .so).

Validation runs in ``__post_init__`` — no type coercion, strict
type checks.  All errors are collected and reported at once.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from app.payload_validation import (
    ValidationError,
    construct_from_dict,
    validate_iid,
    validate_ts,
    validate_ver,
)

# Free-text feedback bounds (ADR 0013).  The client enforces the same caps
# and the same floor before sending; the collector rejects anything outside
# them.  The floor is mirrored client-side (src/tools/feedback.py) on purpose:
# the collector must not be the first thing that rejects a hollow report.
MIN_FEEDBACK_MESSAGE_CHARS = 20
"""Floor on a usable report — a bare token like "agentavow" carries no report.

A report has to say what was tried, what happened and what was expected;
anything shorter cannot be acted on, so it is rejected rather than stored.
"""
MAX_FEEDBACK_MESSAGE_CHARS = 4000
MAX_FEEDBACK_CONTACT_CHARS = 200


def _validate_envelope(payload: TelemetryPayload, errors: list[str]) -> None:
    """Validate the shared heartbeat/feedback envelope fields into *errors*.

    ``Literal[1]`` on ``v`` is not enforced by ``dataclass`` init —
    Python does not check type annotations at runtime — so we
    validate it manually along with length bounds and non-negativity.

    Shared by ``TelemetryPayload`` and ``FeedbackPayload`` so the
    null-``runtime`` / strict-int ``counters`` rules cannot drift apart
    between the two models.
    """
    # --- v (Literal[1]) ---
    if payload.v != 1:
        errors.append(f"v must be 1, got {payload.v!r}")

    # --- iid ---
    validate_iid(payload.iid, errors)

    # --- ts ---
    validate_ts(payload.ts, errors)

    # --- started_at ---
    if not isinstance(payload.started_at, int) or isinstance(payload.started_at, bool):
        errors.append("started_at must be an integer")
    elif payload.started_at < 0:
        errors.append(f"started_at must be >= 0, got {payload.started_at}")

    # --- ver ---
    validate_ver(payload.ver, errors)

    # --- os ---
    if not isinstance(payload.os, str):
        errors.append("os must be a string")
    elif len(payload.os) > 128:
        errors.append(f"os exceeds 128 chars ({len(payload.os)})")

    # --- py ---
    if not isinstance(payload.py, str):
        errors.append("py must be a string")
    elif len(payload.py) > 32:
        errors.append(f"py exceeds 32 chars ({len(payload.py)})")

    # --- features ---
    if not isinstance(payload.features, dict):
        errors.append("features must be a dict")
    else:
        if len(payload.features) > 256:
            errors.append(f"features has {len(payload.features)} keys (max 256)")
        for k in payload.features:
            if not isinstance(k, str) or not k:
                errors.append("feature keys must be non-empty strings")
                break
            if len(k) > 128:
                errors.append(f"feature key {k!r} exceeds 128 chars")
                break

    # --- runtime / counters ---
    #
    # Two different rules, deliberately not shared:
    #
    # ``runtime`` values may be ``int`` *or* ``None``.  ``memory_kb``
    # is the RSS of the client process, read from /proc/self/status,
    # which only exists on Linux — non-Linux clients (macOS/Windows)
    # send ``null`` for it by design (see ADR 0005 and
    # ``src.telemetry._get_rss_kb``).  The key is optional and null
    # is a valid value, so rejecting it silently drops every event
    # from those platforms.
    #
    # ``counters`` values are strictly non-negative ints: they are
    # accumulating totals, never absent by platform.
    if not isinstance(payload.runtime, dict):
        errors.append("runtime must be a dict")
    else:
        for k, val in payload.runtime.items():
            if val is None:
                continue
            if not isinstance(val, int) or isinstance(val, bool):
                errors.append(
                    f"runtime.{k!r} must be int or null, got {type(val).__name__}"
                )
                break
            if val < 0:
                errors.append(f"runtime.{k!r} must be >= 0, got {val}")
                break

    if not isinstance(payload.counters, dict):
        errors.append("counters must be a dict")
    else:
        for k, val in payload.counters.items():
            if not isinstance(val, int) or isinstance(val, bool):
                errors.append(f"counters.{k!r} must be int, got {type(val).__name__}")
                break
            if val < 0:
                errors.append(f"counters.{k!r} must be >= 0, got {val}")
                break


@dataclass
class TelemetryPayload:
    """Schema for incoming anonymous telemetry events.

    Matches the payload sent by fast-mcp-telegram library clients
    (see ``src.telemetry.gather_payload`` and ADR 0005).

    No extra fields are allowed — use ``.from_dict()`` for construction
    (it checks for unknown keys).
    """

    v: Literal[1]
    iid: str
    ts: int
    started_at: int
    ver: str
    os: str
    py: str
    features: dict[str, Any] = field(default_factory=dict)
    runtime: dict[str, int | None] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)
    tools: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validate all field constraints."""
        errors: list[str] = []
        _validate_envelope(self, errors)
        if errors:
            raise ValidationError("; ".join(errors))

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dict.

        Replaces ``pydantic.BaseModel.model_dump(mode="json")``.
        """
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TelemetryPayload:
        """Construct and validate from a raw dict.

        Rejects extra keys not in the schema (like pydantic's
        ``model_config = {"extra": "forbid"}``).

        Raises ``ValidationError`` on any issue.
        """
        return construct_from_dict(cls, data)


@dataclass
class FeedbackPayload(TelemetryPayload):
    """Schema for agent-authored feedback (ADR 0013).

    The same envelope as ``TelemetryPayload`` (the client sends
    ``gather_payload()`` with two extra keys) plus the free-text
    ``message`` and an optional ``contact`` handle so the maintainer can
    reply.  Subclassing keeps the envelope rules in one place; the
    feedback-specific bounds are checked in :func:`_validate_feedback`.
    """

    message: str = ""
    contact: str | None = None

    def __post_init__(self) -> None:
        """Validate envelope + feedback fields, collecting every error."""
        errors: list[str] = []
        _validate_envelope(self, errors)
        _validate_feedback(self, errors)
        if errors:
            raise ValidationError("; ".join(errors))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FeedbackPayload:
        """Construct and validate from a raw dict, rejecting extra keys."""
        return construct_from_dict(cls, data)


def _validate_feedback(payload: FeedbackPayload, errors: list[str]) -> None:
    """Validate the free-text feedback fields into *errors*."""
    message = payload.message
    if not isinstance(message, str):
        errors.append("message must be a string")
    elif len(message.strip()) < MIN_FEEDBACK_MESSAGE_CHARS:
        errors.append(
            f"message is too short ({len(message.strip())} chars, minimum "
            f"{MIN_FEEDBACK_MESSAGE_CHARS}) — a report needs what was tried, "
            "what happened, and what was expected"
        )
    elif len(message) > MAX_FEEDBACK_MESSAGE_CHARS:
        errors.append(
            f"message exceeds {MAX_FEEDBACK_MESSAGE_CHARS} chars ({len(message)})"
        )

    contact = payload.contact
    if contact is not None:
        if not isinstance(contact, str):
            errors.append("contact must be a string or null")
        elif len(contact) > MAX_FEEDBACK_CONTACT_CHARS:
            errors.append(
                f"contact exceeds {MAX_FEEDBACK_CONTACT_CHARS} chars ({len(contact)})"
            )
