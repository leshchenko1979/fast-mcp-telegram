#!/usr/bin/env python3
"""
Decorator chain integration tests for Telegram MCP Server.

Tests that @mcp.tool, @require_auth, and @with_error_handling decorators work
together properly in the order production uses: @mcp.tool is outermost and
@require_auth sits inside it, so FastMCP actually executes the auth gate.
"""

import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from src.server_components.auth import require_auth
from src.server_components.errors import with_error_handling
from tests.conftest import VALID_TEST_BEARER_TOKEN

TOKEN = VALID_TEST_BEARER_TOKEN


def is_json_error_guidance(text: str) -> bool:
    """True if *text* is the auth-guidance dict serialized by FastMCP."""
    payload = json.loads(text)
    return (
        payload.get("isError") is True
        and "Authentication Required" in payload["content"][0]["text"]
    )


@contextmanager
def _auth_passing(token: str = TOKEN):
    """Patch require_auth so *token* is accepted without a session file."""
    with (
        patch(
            "src.server_components.auth._get_bearer_token_from_http",
            return_value=token,
        ),
        patch(
            "src.server_components.auth._session_is_stored",
            AsyncMock(return_value=True),
        ),
    ):
        yield


@pytest.mark.asyncio
async def test_decorator_chain_integration(http_auth_config):
    """Test that all decorators work together: @mcp.tool + @require_auth + @with_error_handling"""
    from src.client.connection import _current_token

    mcp = FastMCP("Decorator Chain Test Server")

    # Use the actual decorator order as in the real server:
    # @mcp.tool (outermost) -> @with_error_handling -> @require_auth (innermost)
    @mcp.tool()
    @with_error_handling("test_decorator_chain")
    @require_auth
    async def test_decorator_tool(chat_id: str, message: str):
        """Test tool that uses the full decorator chain."""
        # require_auth must have set the request token before the body runs
        return {
            "success": True,
            "chat_id": chat_id,
            "message": message,
            "token": _current_token.get(),
        }

    with _auth_passing():
        async with Client(mcp) as client:
            result = await client.call_tool(
                "test_decorator_tool",
                {"chat_id": "test_chat", "message": "test message"},
            )

    assert result.data is not None
    assert isinstance(result.data, dict)
    assert result.data["success"] is True
    assert result.data["chat_id"] == "test_chat"
    assert result.data["message"] == "test message"
    # The auth decorator ran inside the FastMCP tool registration
    assert result.data["token"] == TOKEN


@pytest.mark.asyncio
async def test_decorator_chain_error_handling(http_auth_config):
    """Test that error handling works through the full decorator chain."""

    mcp = FastMCP("Decorator Chain Error Test Server")

    @mcp.tool()
    @with_error_handling("test_error_chain")
    @require_auth
    async def failing_decorator_tool(chat_id: str):
        """Test tool that fails to test error handling in decorator chain."""
        # Simulate an error that should be caught by @with_error_handling
        raise ValueError(f"Test error in decorator chain for chat: {chat_id}")

    with _auth_passing():
        async with Client(mcp) as client:
            # Call the tool that should fail - MCP client raises ToolError by default
            with pytest.raises(ToolError) as exc_info:
                await client.call_tool(
                    "failing_decorator_tool", {"chat_id": "error_test"}
                )

            # Verify that our error message is in the ToolError
            error_message = str(exc_info.value)
            assert "Test error in decorator chain" in error_message
            assert "error_test" in error_message

            # Now test with call_tool_mcp to get the raw MCP result
            result = await client.call_tool_mcp(
                "failing_decorator_tool", {"chat_id": "error_test"}
            )

            # The MCP result should contain the error
            assert result.isError
            assert len(result.content) > 0

            # The content should be our formatted error response
            content = result.content[0]
            assert hasattr(content, "text")
            assert "Test error in decorator chain" in content.text


@pytest.mark.asyncio
async def test_authentication_in_decorator_chain(http_auth_config):
    """Test that require_auth gates the tool inside the real decorator chain."""
    from src.client.connection import _current_token

    seen_tokens: list[str | None] = []

    mcp = FastMCP("Auth Chain Test Server")

    @mcp.tool()
    @with_error_handling("test_auth_chain")
    @require_auth
    async def auth_test_tool(value: int):
        """Test tool to verify authentication context."""
        seen_tokens.append(_current_token.get())
        return {"authenticated": True, "value": value}

    with _auth_passing():
        async with Client(mcp) as client:
            # Authenticated: the tool runs and sees the caller's token
            result = await client.call_tool("auth_test_tool", {"value": 42})
            assert result.data is not None
            assert result.data["authenticated"] is True
            assert result.data["value"] == 42
            assert seen_tokens == [TOKEN]

    # Unauthenticated: require_auth returns guidance and the body never runs
    seen_tokens.clear()
    with patch(
        "src.server_components.auth._get_bearer_token_from_http",
        return_value=None,
    ):
        async with Client(mcp) as client:
            raw = await client.call_tool_mcp("auth_test_tool", {"value": 100})

    # require_auth returns the guidance dict as the tool result (no exception,
    # and the tool body never ran).
    assert is_json_error_guidance(raw.content[0].text)
    assert seen_tokens == []
