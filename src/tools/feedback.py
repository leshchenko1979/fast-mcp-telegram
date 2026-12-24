"""Agent-authored feedback tool (ADR 0013).

The calling agent composes a self-contained report about a bug, a missing
capability, or a result that contradicted expectations and ships it to the
maintainer's collector endpoint.  The tool call IS the consent — no
confirmation prompt, and ``DO_NOT_TRACK=1`` does not suppress it because
this is a message the agent wrote, not tracking.

On a transport failure the JSON payload is spooled to a local file so
nothing is lost and the caller gets the exact path.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any

from src import telemetry
from src.telemetry import FEEDBACK_ENDPOINT, gather_payload
from src.utils.error_handling import (
    MCPErrorCode,
    log_and_build_error,
)

logger = logging.getLogger(__name__)

OPERATION = "report_issue"

MAX_FEEDBACK_MESSAGE_CHARS = 4000
"""Maximum length of the feedback message body."""

MAX_FEEDBACK_CONTACT_CHARS = 200
"""Maximum length of the optional contact handle."""

MIN_FEEDBACK_MESSAGE_CHARS = 20
"""Minimum length of a usable report — shorter strings carry no information.

A bare token such as ``agentavow`` is not a report: it names neither what was
tried nor what happened, so the maintainer cannot act on it.  The floor is
mirrored in the collector (``collector/app/models.py``).
"""

FEEDBACK_TIMEOUT_SECONDS = 10.0
"""Socket timeout for the feedback POST."""

_SPOOL_DIRNAME = "feedback"


def _spool_dir() -> Path:
    """Directory where undelivered feedback payloads are written.

    Defaults to ``~/.config/fast-mcp-telegram/feedback`` (same config
    directory that holds ``instance_id`` and session files).  Override
    with ``MCP_FEEDBACK_SPOOL_DIR`` (tests, unusual deployments).
    """
    override = os.environ.get("MCP_FEEDBACK_SPOOL_DIR", "").strip()
    if override:
        return Path(override)
    return telemetry._DEFAULT_CONFIG_DIR / _SPOOL_DIRNAME


def build_feedback_payload(message: str, contact: str | None = None) -> dict[str, Any]:
    """Return the heartbeat envelope plus ``message`` and optional ``contact``.

    Reuses ``gather_payload()`` verbatim so the collector sees the same
    fields as a heartbeat — plus the two feedback fields.  No new tracking
    fields are invented.
    """
    payload = gather_payload()
    payload["message"] = message
    if contact is not None:
        payload["contact"] = contact
    return payload


def _spool_payload(payload: dict[str, Any]) -> Path:
    """Write *payload* to a JSON file under the spool directory.

    Returns the absolute path.  Raises ``OSError`` if the directory or
    file cannot be written.
    """
    directory = _spool_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    path = directory / f"feedback-{stamp}-{uuid.uuid4().hex[:8]}.json"
    body = json.dumps(payload, ensure_ascii=True, indent=2)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(body)
    return path.resolve()


def _deliver(payload: dict[str, Any]) -> int | None:
    """POST *payload* to the feedback endpoint; return the HTTP status or None.

    Blocking — callers run this in a worker thread.  Uses the shared
    ``_post_json`` urllib path (never raises).
    """
    return telemetry._post_json(
        payload,
        "FEEDBACK",
        endpoint=FEEDBACK_ENDPOINT,
        timeout=FEEDBACK_TIMEOUT_SECONDS,
        honor_debug=False,
    )


def _validation_error(error_message: str, **params: Any) -> dict[str, Any]:
    return log_and_build_error(
        operation=OPERATION,
        error_message=error_message,
        params=params or None,
        log_level="warning",
        code=MCPErrorCode.INVALID_PARAMS_ERROR,
    )


def _validate(message: Any, contact: Any) -> tuple[str, str | None, dict | None]:
    """Validate inputs.

    Returns ``(trimmed_message, contact_or_None, error_dict)`` — error_dict
    is ``None`` when valid.
    """
    if not isinstance(message, str):
        return "", None, _validation_error("message must be a string")
    trimmed = message.strip()
    if len(trimmed) < MIN_FEEDBACK_MESSAGE_CHARS:
        return (
            "",
            None,
            _validation_error(
                f"message is too short ({len(trimmed)} chars, minimum "
                f"{MIN_FEEDBACK_MESSAGE_CHARS}). Write a self-contained report: "
                "what you tried, what happened, what you expected, and the exact "
                "call + error text.",
                message_length=len(trimmed),
            ),
        )
    if len(trimmed) > MAX_FEEDBACK_MESSAGE_CHARS:
        return (
            "",
            None,
            _validation_error(
                f"message exceeds {MAX_FEEDBACK_MESSAGE_CHARS} chars "
                f"({len(trimmed)}). Shorten the report; keep the exact call "
                "and error text.",
                message_length=len(trimmed),
            ),
        )

    if contact is not None:
        if not isinstance(contact, str):
            return "", None, _validation_error("contact must be a string or null")
        if len(contact) > MAX_FEEDBACK_CONTACT_CHARS:
            return (
                "",
                None,
                _validation_error(
                    f"contact exceeds {MAX_FEEDBACK_CONTACT_CHARS} chars "
                    f"({len(contact)})",
                    contact_length=len(contact),
                ),
            )

    return trimmed, contact, None


async def report_issue_impl(
    message: str,
    contact: str | None = None,
) -> dict[str, Any]:
    """Send an agent-authored feedback report to the maintainer.

    Args:
        message: Self-contained report (what was tried, what happened,
            what was expected, exact call + error text).  Never include
            credentials, tokens, phone numbers, or message contents.
        contact: Optional handle/email so the maintainer can reply.

    Returns:
        ``{"ok": true, "status": "delivered", ...}`` on HTTP 2xx;
        ``{"ok": true, "status": "queued", "path": "<abs path>", ...}`` when
        the POST failed and the payload was spooled locally;
        ``{"ok": false, "error": ...}`` on validation or spool failure.
    """
    message, contact, error = _validate(message, contact)
    if error is not None:
        return error

    message_length = len(message)
    try:
        payload = await asyncio.to_thread(build_feedback_payload, message, contact)
    except Exception:
        return {
            "ok": False,
            "error": "Could not prepare the feedback payload; nothing was sent.",
            "operation": OPERATION,
        }

    try:
        http_status = await asyncio.to_thread(_deliver, payload)
    except Exception:
        http_status = None
        delivery_note = "request failed"
    else:
        delivery_note = (
            f"HTTP {http_status}" if http_status is not None else "network error"
        )

    if http_status is not None and 200 <= http_status < 300:
        return {
            "ok": True,
            "status": "delivered",
            "endpoint": FEEDBACK_ENDPOINT,
            "message_length": message_length,
            "http_status": http_status,
        }

    # Delivery failed (network error, non-2xx, or unexpected exception):
    # spool the exact payload so nothing is lost, and name the file.
    try:
        spool_path = await asyncio.to_thread(_spool_payload, payload)
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "error": (
                f"Feedback was not delivered ({delivery_note}) and could not "
                f"be spooled ({type(exc).__name__})."
            ),
            "operation": OPERATION,
            "endpoint": FEEDBACK_ENDPOINT,
            "message_length": message_length,
            "http_status": http_status,
        }

    logger.info(
        "report_issue: queued to %s (delivery failed: %s, len=%d)",
        spool_path,
        delivery_note,
        message_length,
    )
    return {
        "ok": True,
        "status": "queued",
        "path": str(spool_path),
        "endpoint": FEEDBACK_ENDPOINT,
        "message_length": message_length,
        "http_status": http_status,
        "detail": delivery_note,
    }
