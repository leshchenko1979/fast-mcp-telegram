"""Feedback contract through urllib and the registered MCP tool."""

import json
from pathlib import Path
from unittest.mock import MagicMock
from urllib.error import HTTPError, URLError

import pytest
from fastmcp import Client, FastMCP

from src import telemetry
from src.server_components.tools_register import register_tools
from src.tools import feedback


@pytest.fixture
def envelope(monkeypatch, tmp_path):
    monkeypatch.setattr(telemetry, "_DEFAULT_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(feedback, "_spool_dir", lambda: tmp_path / "feedback")
    payload = telemetry.gather_payload()
    monkeypatch.setattr(feedback, "gather_payload", lambda: dict(payload))
    return payload


async def test_delivered_even_with_do_not_track(monkeypatch, envelope, capsys):
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    monkeypatch.setenv("MCP_TELEMETRY_DEBUG", "1")
    transport = MagicMock()
    transport.return_value.__enter__.return_value.status = 204
    monkeypatch.setattr("urllib.request.urlopen", transport)

    result = await feedback.send_feedback_impl("  Example report  ", " @example ")

    request = transport.call_args.args[0]
    assert request.full_url == telemetry.FEEDBACK_ENDPOINT
    assert request.method == "POST"
    assert json.loads(request.data) == envelope | {
        "message": "Example report",
        "contact": " @example ",
    }
    assert result == {
        "ok": True,
        "status": "delivered",
        "endpoint": telemetry.FEEDBACK_ENDPOINT,
        "message_length": 14,
        "http_status": 204,
    }
    assert "Example report" not in capsys.readouterr().err


@pytest.mark.parametrize("status", [None, 429])
async def test_failed_delivery_spools_exact_payload(monkeypatch, envelope, status):
    error = (
        URLError("unreachable")
        if status is None
        else HTTPError(telemetry.FEEDBACK_ENDPOINT, status, "rejected", {}, None)
    )
    monkeypatch.setattr("urllib.request.urlopen", MagicMock(side_effect=error))
    result = await feedback.send_feedback_impl("Example report")
    assert result["ok"] is True
    assert result["status"] == "queued"
    assert result["http_status"] == status
    assert result["endpoint"] == telemetry.FEEDBACK_ENDPOINT
    assert result["message_length"] == 14
    path = Path(result["path"])
    assert path.is_absolute()
    assert json.loads(path.read_text()) == envelope | {"message": "Example report"}


@pytest.mark.parametrize(
    "message,contact", [("  ", None), ("x" * 4001, None), ("valid", " " * 201)]
)
async def test_invalid_input_does_not_send(monkeypatch, message, contact):
    gather = MagicMock(side_effect=AssertionError("invalid report reached gather"))
    monkeypatch.setattr(feedback, "gather_payload", gather)
    result = await feedback.send_feedback_impl(message, contact)
    assert result["ok"] is False
    assert result["error"]
    gather.assert_not_called()


async def test_registered_contract(monkeypatch, envelope):
    monkeypatch.setattr(
        "urllib.request.urlopen", MagicMock(side_effect=URLError("unreachable"))
    )
    server = FastMCP("feedback test")
    register_tools(server)
    async with Client(server) as client:
        tools = await client.list_tools()
        assert len(tools) == 9
        tool = next(t for t in tools if t.name == "send_feedback")
        assert set(tool.inputSchema["properties"]) == {"message", "contact"}
        assert tool.inputSchema["required"] == ["message"]
        assert (
            "credentials, tokens, phone numbers, or message contents"
            in tool.description
        )
        rejected = await client.call_tool("send_feedback", {"message": " "})
        assert rejected.structured_content["ok"] is False
        queued = await client.call_tool(
            "send_feedback", {"message": "report", "contact": None}
        )
        assert queued.structured_content["status"] == "queued"
        assert Path(queued.structured_content["path"]).is_file()
