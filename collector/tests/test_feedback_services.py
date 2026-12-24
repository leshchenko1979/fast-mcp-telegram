"""Tests for the feedback service path (``process_feedback``, ADR 0013)."""

from __future__ import annotations

import pytest
from app.services import (
    FEEDBACK_INSTANCE_RATE_LIMIT,
    RateLimitError,
    process_feedback,
)
from app.services import (
    ValidationError as ServiceValidationError,
)

from collector.tests._helpers import make_feedback_payload, make_nested_payload


class TestProcessFeedback:
    """Core business logic for agent-authored feedback."""

    def test_valid_feedback_stored_in_feedback_table(
        self, storage, valid_feedback_data
    ):
        """A valid feedback payload lands in the feedback table, not telemetry."""
        process_feedback(valid_feedback_data, "192.168.1.1", storage)
        assert len(storage.feedback) == 1
        assert storage.events == []
        stored = storage.feedback[0]["payload"]
        assert stored.message == valid_feedback_data["message"]
        assert stored.iid == valid_feedback_data["iid"]

    def test_invalid_feedback_raises(self, storage, valid_feedback_data):
        """An empty message raises and stores nothing."""
        valid_feedback_data["message"] = ""
        with pytest.raises(ServiceValidationError):
            process_feedback(valid_feedback_data, "192.168.1.1", storage)
        assert storage.feedback == []

    def test_duplicate_within_window_is_deduped(self, storage, valid_feedback_data):
        """Same feedback within the dedup window is silently dropped."""
        process_feedback(valid_feedback_data, "192.168.1.1", storage)
        process_feedback(valid_feedback_data, "192.168.1.1", storage)
        assert len(storage.feedback) == 1

    def test_different_message_not_deduped(self, storage, valid_feedback_data):
        """A different message is a distinct payload and is stored."""
        process_feedback(valid_feedback_data, "192.168.1.1", storage)
        second = make_feedback_payload(message="another distinct report body")
        process_feedback(second, "192.168.1.1", storage)
        assert len(storage.feedback) == 2

    def test_rate_limit_exceeded_raises(self, storage):
        """More than 20 feedback items per instance in 24h raises."""
        for i in range(FEEDBACK_INSTANCE_RATE_LIMIT):
            data = make_feedback_payload(message=f"feedback report number {i}")
            process_feedback(data, "10.0.0.1", storage)
        assert len(storage.feedback) == FEEDBACK_INSTANCE_RATE_LIMIT
        with pytest.raises(RateLimitError):
            process_feedback(
                make_feedback_payload(message="one report too many for the window"),
                "10.0.0.1",
                storage,
            )

    def test_feedback_rate_limit_independent_of_heartbeats(
        self, storage, valid_feedback_data
    ):
        """Saturating the heartbeat limit does not block feedback."""
        from app.services import INSTANCE_RATE_LIMIT, process_event

        for i in range(INSTANCE_RATE_LIMIT):
            data = make_nested_payload(counters={"total_calls": i, "errors": 0})
            process_event(data, "10.0.0.1", storage)
        process_feedback(valid_feedback_data, "10.0.0.1", storage)
        assert len(storage.feedback) == 1

    def test_different_instance_not_rate_limited(self, storage):
        """Feedback limits are per instance_id."""
        for i in range(FEEDBACK_INSTANCE_RATE_LIMIT):
            data = make_feedback_payload(
                iid="550e8400-e29b-41d4-a716-446655440000",
                message=f"instance-scoped report {i}",
            )
            process_feedback(data, "10.0.0.1", storage)
        other = make_feedback_payload(
            iid="other-instance", message="report from another instance"
        )
        process_feedback(other, "10.0.0.1", storage)
        assert len(storage.feedback) == FEEDBACK_INSTANCE_RATE_LIMIT + 1

    def test_feedback_row_cap_enforced(self, storage):
        """The feedback table has its own row cap."""
        cap = 3
        for i in range(cap + 2):
            data = make_feedback_payload(message=f"row-cap report number {i}")
            process_feedback(data, "10.0.0.1", storage, max_rows=cap)
        assert len(storage.feedback) == cap
        assert storage.feedback[-1]["payload"].message == "row-cap report number 4"
