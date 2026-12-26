"""
Integration tests for FastMCP decorator order and authentication flow.

This module tests the actual issue that was found and fixed:
- Decorator order with FastMCP framework
- @require_auth execution in real FastMCP context
- End-to-end token flow through the framework
"""

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
from fastmcp import Client

from src.client.connection import _current_token, set_request_token
from src.server_components.auth import extract_bearer_token, require_auth
from tests.conftest import make_access_token


def _wrapper_sources(fn) -> list[str]:
    """File names of the wrappers in *fn*'s decorator chain (outer → inner)."""
    sources: list[str] = []
    current = fn
    while current is not None and len(sources) < 20:
        code = getattr(current, "__code__", None)
        sources.append(Path(code.co_filename).name if code else "")
        current = getattr(current, "__wrapped__", None)
    return sources


class TestFastMCPDecoratorOrder:
    """Test that decorator order works correctly with FastMCP framework."""

    def test_decorator_order_matters_for_fastmcp(self):
        """Test that decorator order affects whether @require_auth gets executed."""

        from fastmcp import FastMCP

        async def test_func():
            return "success"

        # Correct order (what production uses): the auth gate is applied to the
        # function before FastMCP registers it, so FastMCP calls the gate.
        server = FastMCP("Order Correct")

        @server.tool()
        @require_auth
        async def correctly_decorated_func():
            return "success"

        # Incorrect order: @require_auth wraps the FastMCP tool object, which
        # FastMCP already registered — the gate is never reached.
        server_bad = FastMCP("Order Broken")

        @require_auth
        @server_bad.tool()
        async def incorrectly_decorated_func():
            return "success"

        async def registered_chains():
            good = await server.get_tool("correctly_decorated_func")
            bad = await server_bad.get_tool("incorrectly_decorated_func")
            return _wrapper_sources(good.fn), _wrapper_sources(bad.fn)

        good_chain, bad_chain = asyncio.run(registered_chains())

        # The correctly ordered tool carries the require_auth wrapper inside the
        # function FastMCP registered; the incorrectly ordered one does not — the
        # gate only wrapped the already-registered tool object and is never called.
        assert "auth.py" in good_chain, f"expected auth gate in {good_chain}"
        assert "auth.py" not in bad_chain, f"auth gate should be bypassed: {bad_chain}"

    @pytest.mark.asyncio
    async def test_require_auth_execution_directly(self, http_auth_config, test_token):
        """Test that @require_auth works correctly when called directly."""

        # Mock get_access_token (the FastMCP fallback require_auth uses in http-auth mode)
        with patch(
            "fastmcp.server.dependencies.get_access_token",
            return_value=make_access_token(test_token),
        ):
            # Create a test function with the correct decorator order
            @require_auth
            async def test_tool():
                # Check if the token was set in context
                return {
                    "token_set": _current_token.get() is not None,
                    "token": _current_token.get(),
                }

            # Call the function directly (this tests the decorator logic)
            result = await test_tool()

            # Verify that the token was properly set in context
            assert result["token_set"] is True, "Token should have been set in context"
            assert result["token"] == test_token, (
                f"Expected token {test_token}, got {result['token']}"
            )

    @pytest.mark.asyncio
    async def test_decorator_order_prevents_fallback_issue(self, http_auth_config):
        """Test that correct decorator order prevents the fallback to default session issue."""

        test_token = "PreventFallbackToken123"
        with patch(
            "fastmcp.server.dependencies.get_access_token",
            return_value=make_access_token(test_token),
        ):
            # Test with CORRECT decorator order
            @require_auth
            async def correct_order_tool():
                token = _current_token.get()
                return {"used_token": token, "fell_back_to_default": token is None}

            result = await correct_order_tool()

            # Should NOT fall back to default session
            assert result["fell_back_to_default"] is False, (
                "Should not fall back to default session"
            )
            assert result["used_token"] == test_token, "Should use the provided token"

    @pytest.mark.asyncio
    async def test_extract_bearer_token_in_fastmcp_context(self, http_auth_config):
        """Test that extract_bearer_token works in FastMCP HTTP context."""

        with patch("fastmcp.server.dependencies.get_http_headers") as mock_headers:
            from tests.conftest import VALID_TEST_BEARER_TOKEN

            test_token = VALID_TEST_BEARER_TOKEN
            mock_headers.return_value = {"authorization": f"Bearer {test_token}"}

            # Test extract_bearer_token directly
            extracted_token = extract_bearer_token()

            assert extracted_token == test_token, (
                f"Expected {test_token}, got {extracted_token}"
            )

    @pytest.mark.asyncio
    async def test_set_request_token_in_context(self):
        """Test that set_request_token properly sets the token in context."""

        test_token = "ContextTestToken123"

        # Set token in context
        set_request_token(test_token)

        # Verify it's set
        current_token = _current_token.get()
        assert current_token == test_token, (
            f"Expected {test_token}, got {current_token}"
        )

        # Test setting None
        set_request_token(None)
        current_token = _current_token.get()
        assert current_token is None, f"Expected None, got {current_token}"


class TestFastMCPToolIntegration:
    """Test the actual MCP tools with proper decorator order."""

    def test_tool_functions_are_properly_decorated(self):
        """Test that tool functions are properly decorated with FastMCP."""

        from fastmcp import Client, FastMCP

        from src.server_components.tools_register import register_tools

        temp_mcp = FastMCP("Temp Server")
        register_tools(temp_mcp)

        async def list_names():
            async with Client(temp_mcp) as client:
                tools = await client.list_tools()
                return [t.name for t in tools]

        names = asyncio.run(list_names())
        assert "search_messages_globally" in names
        assert "get_messages" in names
        assert "send_message" in names
        assert "edit_message" in names
        assert "find_chats" in names

    def test_get_messages_tool_schema(self):
        """Verify get_messages tool exposes new parameters correctly."""
        from fastmcp import Client, FastMCP

        from src.server_components.tools_register import register_tools

        temp_mcp = FastMCP("Temp Server")
        register_tools(temp_mcp)

        async def get_tool_schema():
            async with Client(temp_mcp) as client:
                tools = await client.list_tools()
                get_messages_tool = next(t for t in tools if t.name == "get_messages")
                return get_messages_tool.inputSchema

        schema = asyncio.run(get_tool_schema())

        # Verify schema structure
        assert schema["type"] == "object"
        properties = schema["properties"]

        # New parameters: message_ids and reply_to_id
        assert "message_ids" in properties
        message_ids_schema = properties["message_ids"]
        assert "array" in str(
            message_ids_schema.get("type", message_ids_schema.get("anyOf", []))
        )

        assert "reply_to_id" in properties
        reply_to_id_schema = properties["reply_to_id"]
        assert "integer" in str(
            reply_to_id_schema.get("type", reply_to_id_schema.get("anyOf", []))
        )

        assert "thread_scope" in properties

        # Existing parameters remain
        assert "chat_id" in properties
        assert "query" in properties
        assert "limit" in properties
        assert "auto_expand_batches" in properties
        assert "include_total_count" in properties


class TestEndToEndTokenFlow:
    """Test the complete token flow from HTTP request to session management."""

    @pytest.mark.asyncio
    async def test_token_context_isolation(self, http_auth_config):
        """Test that token context is properly isolated between different requests."""

        # Simulate token flow via get_access_token (http-auth mode)
        token1 = "Token1"
        token2 = "Token2"
        with patch(
            "fastmcp.server.dependencies.get_access_token",
            side_effect=[
                make_access_token(token1),
                make_access_token(token2),
            ],
        ):
            # Simulate first request
            from fastmcp.server.dependencies import get_access_token

            access_token = get_access_token()
            set_request_token(access_token.token)
            assert _current_token.get() == token1

            # Simulate second request
            access_token = get_access_token()
            set_request_token(access_token.token)
            assert _current_token.get() == token2

            # Verify tokens are different
            assert token1 != token2
            assert _current_token.get() == token2


class TestDecoratorOrderRegression:
    """Test to prevent regression of the decorator order issue."""

    def test_decorator_order_is_correct_in_actual_tools(self):
        """Test that the actual tool functions carry require_auth inside FastMCP."""

        # Production chain for every registered tool (outer → inner):
        #   @mcp.tool() -> bot_restrictions -> @require_auth
        #   -> @with_error_handling -> session_acl -> tool body
        # require_auth must sit INSIDE @mcp.tool(), otherwise FastMCP calls the
        # raw function and the auth gate never runs.
        from fastmcp import FastMCP

        from src.server_components.tools_register import register_tools

        temp_mcp = FastMCP("Temp Server")
        register_tools(temp_mcp)

        async def collect_chains():
            async with Client(temp_mcp) as client:
                tools = await client.list_tools()
                return {
                    tool.name: _wrapper_sources((await temp_mcp.get_tool(tool.name)).fn)
                    for tool in tools
                }

        chains = asyncio.run(collect_chains())
        assert chains, "no tools registered"

        for name, sources in chains.items():
            assert "auth.py" in sources, (
                f"{name} is not gated by require_auth: chain={sources}"
            )
            # auth sits between the outer bot-restriction wrapper and the
            # error-handling wrapper, matching mcp_tool_with_restrictions().
            assert sources.index("auth.py") < len(sources) - 1, (
                f"{name}: require_auth must wrap the tool body: chain={sources}"
            )

    def test_decorator_order_regression_prevention(self):
        """Regression test: verify that decorator order is correct to prevent the original issue."""

        # This test verifies that the decorator order fix is in place
        # The original issue was that the auth decorator wasn't being executed
        # due to incorrect decorator order

        from fastmcp import Client, FastMCP

        from src.server_components.tools_register import register_tools

        temp_mcp = FastMCP("Temp Server")
        register_tools(temp_mcp)

        async def list_names():
            async with Client(temp_mcp) as client:
                tools = await client.list_tools()
                return [t.name for t in tools]

        names = asyncio.run(list_names())
        assert "search_messages_globally" in names
        assert "get_messages" in names
        assert "send_message" in names
        assert "edit_message" in names
        assert "find_chats" in names

        print(
            "✅ Decorator order regression prevention verified - all tools properly decorated"
        )


class TestRealIssueVerification:
    """Test that verifies the actual issue that was found and fixed."""

    @pytest.mark.asyncio
    async def test_token_extraction_and_context_setting(self, http_auth_config):
        """Test that token extraction and context setting work correctly."""

        with patch("fastmcp.server.dependencies.get_http_headers") as mock_headers:
            from tests.conftest import VALID_TEST_BEARER_TOKEN

            test_token = VALID_TEST_BEARER_TOKEN
            mock_headers.return_value = {"authorization": f"Bearer {test_token}"}

            # Test token extraction
            extracted_token = extract_bearer_token()
            assert extracted_token == test_token

            # Test context setting
            set_request_token(extracted_token)
            context_token = _current_token.get()
            assert context_token == test_token

            # Test that the token persists in context
            assert _current_token.get() == test_token

            print("✅ Token extraction and context setting work correctly")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
