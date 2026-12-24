"""Tests for the POST /v1/feedback endpoint (ADR 0013)."""

from __future__ import annotations

import json
import logging

from app.main import MAX_FEEDBACK_BODY_BYTES
from app.services import FEEDBACK_INSTANCE_RATE_LIMIT

from collector.tests._helpers import make_feedback_payload, make_nested_payload

COLLECTOR_LOGGER = "collector"


class TestFeedbackEndpoint:
    """POST /v1/feedback"""

    def test_valid_feedback_returns_204_and_stores(self, client, storage):
        """A valid feedback payload is accepted and stored in its own table."""
        data = make_feedback_payload()
        resp = client.post("/v1/feedback", json=data)
        assert resp.status_code == 204
        assert len(storage.feedback) == 1
        assert storage.events == []
        stored = storage.feedback[0]["payload"]
        assert stored.message == data["message"]
        assert stored.iid == data["iid"]

    def test_contact_null_and_string_both_accepted(self, client, storage):
        """contact may be null or a string."""
        assert (
            client.post(
                "/v1/feedback",
                json=make_feedback_payload(
                    message="first contact-null report", contact=None
                ),
            ).status_code
            == 204
        )
        assert (
            client.post(
                "/v1/feedback",
                json=make_feedback_payload(
                    message="second contact-set report", contact="me@example.com"
                ),
            ).status_code
            == 204
        )
        assert len(storage.feedback) == 2
        assert storage.feedback[0]["payload"].contact is None
        assert storage.feedback[1]["payload"].contact == "me@example.com"

    def test_extra_key_returns_422(self, client, storage):
        """An unknown key is rejected with 422 and stores nothing."""
        data = make_feedback_payload()
        data["extra"] = "nope"
        resp = client.post("/v1/feedback", json=data)
        assert resp.status_code == 422
        assert storage.feedback == []

    def test_empty_message_returns_422(self, client, storage):
        """A blank message is rejected."""
        resp = client.post("/v1/feedback", json=make_feedback_payload(message="  "))
        assert resp.status_code == 422
        assert storage.feedback == []

    def test_too_short_message_returns_422(self, client, storage):
        """A bare token carries no report — the collector floors it too."""
        resp = client.post(
            "/v1/feedback", json=make_feedback_payload(message="agentavow")
        )
        assert resp.status_code == 422
        assert storage.feedback == []

    def test_over_cap_message_returns_422(self, client, storage):
        """A message over 4000 chars is rejected."""
        resp = client.post(
            "/v1/feedback", json=make_feedback_payload(message="x" * 4001)
        )
        assert resp.status_code == 422
        assert storage.feedback == []

    def test_missing_message_returns_422(self, client, storage):
        """The message field is required."""
        data = make_feedback_payload()
        del data["message"]
        resp = client.post("/v1/feedback", json=data)
        assert resp.status_code == 422
        assert storage.feedback == []

    def test_non_json_body_returns_422(self, client):
        resp = client.post(
            "/v1/feedback",
            content=b"not-json",
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 422

    def test_non_object_body_returns_422(self, client):
        resp = client.post("/v1/feedback", json=[1, 2, 3])
        assert resp.status_code == 422

    def test_dedup_within_window_returns_204(self, client, storage):
        """An identical feedback payload inside 300s is silently deduped."""
        data = make_feedback_payload()
        assert client.post("/v1/feedback", json=data).status_code == 204
        assert client.post("/v1/feedback", json=data).status_code == 204
        assert len(storage.feedback) == 1

    def test_rate_limit_returns_429(self, client):
        """The 21st feedback item from one instance in 24h is rate-limited."""
        for i in range(FEEDBACK_INSTANCE_RATE_LIMIT):
            resp = client.post(
                "/v1/feedback",
                json=make_feedback_payload(message=f"feedback report number {i}"),
            )
            assert resp.status_code == 204
        resp = client.post(
            "/v1/feedback",
            json=make_feedback_payload(message="one report too many here"),
        )
        assert resp.status_code == 429

    def test_body_cap_returns_413(self, client, storage):
        """A body above 16 KB is rejected with 413 before parsing."""
        oversized = json.dumps(
            make_feedback_payload(message="x" * MAX_FEEDBACK_BODY_BYTES)
        ).encode()
        assert len(oversized) > MAX_FEEDBACK_BODY_BYTES
        resp = client.post("/v1/feedback", content=oversized)
        assert resp.status_code == 413
        assert storage.feedback == []

    def test_health_and_event_routes_unchanged(self, client):
        """The existing routes keep working alongside the new one."""
        assert client.get("/health").status_code == 200
        assert client.post("/v1/event", json=make_nested_payload()).status_code == 204
        # A feedback payload sent to /v1/event is rejected (extra keys)
        assert client.post("/v1/event", json=make_feedback_payload()).status_code == 422


class TestFeedbackRejectionLogging:
    """Rejections log a greppable line — with ip_hash, never the raw IP or text."""

    def test_validation_rejection_logs_ip_hash_without_message(self, client, caplog):
        secret_text = "SENSITIVE-REPORT-BODY-do-not-log"
        data = make_feedback_payload(message="")
        with caplog.at_level(logging.WARNING, logger=COLLECTOR_LOGGER):
            resp = client.post("/v1/feedback", json=data)
        assert resp.status_code == 422
        text = caplog.text
        assert "reject status=422" in text
        assert "ip_hash=" in text
        assert "ip_hash=-" not in text
        assert "127.0.0.1" not in text
        assert secret_text not in text

    def test_extra_key_rejection_never_logs_contact_or_message(self, client, caplog):
        """A rejected body's user content must not appear in the log."""
        data = make_feedback_payload(
            message="PRIVATE-MESSAGE-CONTENT",
            contact="PRIVATE-CONTACT-HANDLE",
        )
        data["extra"] = "nope"
        with caplog.at_level(logging.WARNING, logger=COLLECTOR_LOGGER):
            resp = client.post("/v1/feedback", json=data)
        assert resp.status_code == 422
        assert "PRIVATE-MESSAGE-CONTENT" not in caplog.text
        assert "PRIVATE-CONTACT-HANDLE" not in caplog.text
        assert "ip_hash=" in caplog.text

    def test_accepted_feedback_logs_length_not_text(self, client, caplog):
        """The acceptance INFO line carries len + identity, never the text."""
        data = make_feedback_payload(message="UNIQUE-ACCEPTED-MESSAGE-TEXT")
        with caplog.at_level(logging.INFO, logger=COLLECTOR_LOGGER):
            resp = client.post("/v1/feedback", json=data)
        assert resp.status_code == 204
        assert "feedback accepted len=" in caplog.text
        assert str(len(data["message"])) in caplog.text
        assert "ip_hash=" in caplog.text
        assert "UNIQUE-ACCEPTED-MESSAGE-TEXT" not in caplog.text

    def test_rate_limit_logs_429(self, client, caplog):
        for i in range(FEEDBACK_INSTANCE_RATE_LIMIT):
            assert (
                client.post(
                    "/v1/feedback",
                    json=make_feedback_payload(message=f"rate-limited report {i}"),
                ).status_code
                == 204
            )
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=COLLECTOR_LOGGER):
            resp = client.post(
                "/v1/feedback",
                json=make_feedback_payload(message="rate-limited report body"),
            )
        assert resp.status_code == 429
        assert "reject status=429" in caplog.text
        assert "limit: 20" in caplog.text
        assert "blocked" not in caplog.text

    def test_body_cap_rejection_logs_413(self, client, caplog):
        oversized = json.dumps(
            make_feedback_payload(message="y" * MAX_FEEDBACK_BODY_BYTES)
        ).encode()
        with caplog.at_level(logging.WARNING, logger=COLLECTOR_LOGGER):
            resp = client.post("/v1/feedback", content=oversized)
        assert resp.status_code == 413
        assert "reject status=413" in caplog.text
        assert "ip_hash=" in caplog.text
        assert "127.0.0.1" not in caplog.text
