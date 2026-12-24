"""Tests for the FeedbackPayload dataclass model (ADR 0013)."""

from __future__ import annotations

import pytest
from app.models import (
    MAX_FEEDBACK_CONTACT_CHARS,
    MAX_FEEDBACK_MESSAGE_CHARS,
    MIN_FEEDBACK_MESSAGE_CHARS,
    FeedbackPayload,
    ValidationError,
)

# A report body comfortably above the floor — fixtures must never be
# shortened to fit the bound; the bound exists so token-like strings fail.
REPORT_BODY = "get_messages ignored reply_to_id on a forum topic"


class TestFeedbackPayload:
    """Schema validation for agent-authored feedback."""

    def test_valid_payload(self, valid_feedback_data):
        """A heartbeat envelope + message passes validation."""
        payload = FeedbackPayload.from_dict(valid_feedback_data)
        assert payload.message == valid_feedback_data["message"]
        assert payload.contact is None
        assert payload.iid == valid_feedback_data["iid"]
        assert payload.v == 1

    def test_contact_string_is_accepted(self, valid_feedback_data):
        """An optional contact handle is carried verbatim."""
        valid_feedback_data["contact"] = "@alice"
        payload = FeedbackPayload.from_dict(valid_feedback_data)
        assert payload.contact == "@alice"

    def test_contact_null_is_accepted(self, valid_feedback_data):
        """contact: null is explicitly allowed."""
        valid_feedback_data["contact"] = None
        payload = FeedbackPayload.from_dict(valid_feedback_data)
        assert payload.contact is None

    def test_message_missing_fails(self, valid_feedback_data):
        """message is required — omitting it raises."""
        del valid_feedback_data["message"]
        with pytest.raises(ValidationError):
            FeedbackPayload.from_dict(valid_feedback_data)

    def test_message_empty_fails(self, valid_feedback_data):
        """An empty (whitespace-only) message is rejected."""
        valid_feedback_data["message"] = "   "
        with pytest.raises(ValidationError):
            FeedbackPayload.from_dict(valid_feedback_data)

    def test_message_too_short_fails(self, valid_feedback_data):
        """A bare token carries no report and is rejected (the 9-char case)."""
        valid_feedback_data["message"] = "agentavow"
        with pytest.raises(ValidationError) as excinfo:
            FeedbackPayload.from_dict(valid_feedback_data)
        assert "too short" in str(excinfo.value)
        assert f"minimum {MIN_FEEDBACK_MESSAGE_CHARS}" in str(excinfo.value)

    def test_message_one_below_floor_fails(self, valid_feedback_data):
        """MIN-1 chars is rejected — the floor is exact."""
        valid_feedback_data["message"] = "x" * (MIN_FEEDBACK_MESSAGE_CHARS - 1)
        with pytest.raises(ValidationError):
            FeedbackPayload.from_dict(valid_feedback_data)

    def test_message_at_floor_accepted(self, valid_feedback_data):
        """Exactly MIN_FEEDBACK_MESSAGE_CHARS is accepted (boundary)."""
        valid_feedback_data["message"] = "x" * MIN_FEEDBACK_MESSAGE_CHARS
        payload = FeedbackPayload.from_dict(valid_feedback_data)
        assert len(payload.message) == MIN_FEEDBACK_MESSAGE_CHARS

    def test_message_whitespace_padded_to_floor_is_rejected(self, valid_feedback_data):
        """The floor is applied after stripping, like the cap."""
        valid_feedback_data["message"] = "  agentavow  " + " " * 40
        with pytest.raises(ValidationError):
            FeedbackPayload.from_dict(valid_feedback_data)

    def test_message_over_cap_fails(self, valid_feedback_data):
        """A message longer than 4000 chars is rejected."""
        valid_feedback_data["message"] = "x" * (MAX_FEEDBACK_MESSAGE_CHARS + 1)
        with pytest.raises(ValidationError):
            FeedbackPayload.from_dict(valid_feedback_data)

    def test_message_at_cap_accepted(self, valid_feedback_data):
        """Exactly 4000 chars is accepted (boundary)."""
        valid_feedback_data["message"] = "x" * MAX_FEEDBACK_MESSAGE_CHARS
        payload = FeedbackPayload.from_dict(valid_feedback_data)
        assert len(payload.message) == MAX_FEEDBACK_MESSAGE_CHARS

    def test_contact_over_cap_fails(self, valid_feedback_data):
        """A contact longer than 200 chars is rejected."""
        valid_feedback_data["contact"] = "a" * (MAX_FEEDBACK_CONTACT_CHARS + 1)
        with pytest.raises(ValidationError):
            FeedbackPayload.from_dict(valid_feedback_data)

    def test_contact_non_string_fails(self, valid_feedback_data):
        """contact must be a string or null — a number is rejected."""
        valid_feedback_data["contact"] = 123
        with pytest.raises(ValidationError):
            FeedbackPayload.from_dict(valid_feedback_data)

    def test_extra_field_fails(self, valid_feedback_data):
        """extra='forbid' rejects unknown keys."""
        valid_feedback_data["hacked"] = "yes"
        with pytest.raises(ValidationError):
            FeedbackPayload.from_dict(valid_feedback_data)

    def test_runtime_accepts_null_values(self, valid_feedback_data):
        """The null-memory_kb fix is inherited: runtime values may be null."""
        valid_feedback_data["runtime"] = {"sessions": 1, "memory_kb": None}
        payload = FeedbackPayload.from_dict(valid_feedback_data)
        assert payload.runtime["memory_kb"] is None

    def test_counters_reject_null_values(self, valid_feedback_data):
        """counters stay strictly int — null is not a counter."""
        valid_feedback_data["counters"] = {"total_calls": None}
        with pytest.raises(ValidationError):
            FeedbackPayload.from_dict(valid_feedback_data)

    def test_tools_block_round_trips(self, valid_feedback_data):
        """The tools breakdown from gather_payload is carried through."""
        valid_feedback_data["tools"] = {
            "send_message": {"calls": 2, "errors": 1, "duration_ms": 12.5}
        }
        payload = FeedbackPayload.from_dict(valid_feedback_data)
        assert payload.tools["send_message"]["calls"] == 2

    def test_invalid_envelope_field_fails(self, valid_feedback_data):
        """Envelope rules still apply (e.g. iid missing)."""
        del valid_feedback_data["iid"]
        with pytest.raises(ValidationError):
            FeedbackPayload.from_dict(valid_feedback_data)

    def test_to_dict_includes_feedback_fields(self, valid_feedback_data):
        """to_dict serializes message and contact alongside the envelope."""
        valid_feedback_data["contact"] = "me@example.com"
        payload = FeedbackPayload.from_dict(valid_feedback_data)
        d = payload.to_dict()
        assert d["message"] == valid_feedback_data["message"]
        assert d["contact"] == "me@example.com"
        assert d["iid"] == valid_feedback_data["iid"]
