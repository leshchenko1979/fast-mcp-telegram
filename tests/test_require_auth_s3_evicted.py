"""require_auth in S3 mode: an evicted session has no local file but is still valid.

Idle and LRU eviction upload the session to S3 and delete the local copy, so
``require_auth`` must look in the bucket before telling the caller the token
is not registered.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.server_components.auth import require_auth


def _config(tmp_path, *, s3: bool):
    config = MagicMock()
    config.disable_auth = False
    config.session_directory = tmp_path
    config.s3_session_storage = s3
    return config


TOKEN = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFg"


@pytest.mark.asyncio
async def test_evicted_s3_session_is_accepted(tmp_path):
    tool = AsyncMock(return_value={"ok": True})
    with (
        patch(
            "src.server_components.auth.cfg", return_value=_config(tmp_path, s3=True)
        ),
        patch(
            "src.server_components.auth._get_bearer_token_from_http",
            return_value=TOKEN,
        ),
        patch("src.s3_session.exists", AsyncMock(return_value=True)) as exists,
    ):
        result = await require_auth(tool)()

    assert result == {"ok": True}
    exists.assert_awaited_once_with(TOKEN)
    tool.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_unknown_s3_session_still_gets_guidance(tmp_path):
    tool = AsyncMock()
    with (
        patch(
            "src.server_components.auth.cfg", return_value=_config(tmp_path, s3=True)
        ),
        patch(
            "src.server_components.auth._get_bearer_token_from_http",
            return_value=TOKEN,
        ),
        patch("src.s3_session.exists", AsyncMock(return_value=False)),
    ):
        result = await require_auth(tool)()

    assert result["isError"] is True
    assert "not registered" in result["content"][0]["text"]
    tool.assert_not_called()


@pytest.mark.asyncio
async def test_s3_lookup_error_is_treated_as_unknown(tmp_path):
    tool = AsyncMock()
    with (
        patch(
            "src.server_components.auth.cfg", return_value=_config(tmp_path, s3=True)
        ),
        patch(
            "src.server_components.auth._get_bearer_token_from_http",
            return_value=TOKEN,
        ),
        patch("src.s3_session.exists", AsyncMock(side_effect=RuntimeError("down"))),
    ):
        result = await require_auth(tool)()

    assert result["isError"] is True
    tool.assert_not_called()


@pytest.mark.asyncio
async def test_disk_mode_does_not_touch_s3(tmp_path):
    tool = AsyncMock()
    with (
        patch(
            "src.server_components.auth.cfg", return_value=_config(tmp_path, s3=False)
        ),
        patch(
            "src.server_components.auth._get_bearer_token_from_http",
            return_value=TOKEN,
        ),
        patch("src.s3_session.exists", AsyncMock(return_value=True)) as exists,
    ):
        result = await require_auth(tool)()

    assert result["isError"] is True
    exists.assert_not_called()


# --- the two other auth surfaces Sourcery flagged ---


@pytest.mark.asyncio
async def test_with_auth_context_accepts_evicted_s3_session(tmp_path):
    """The deprecated decorator must be S3-aware too (Sourcery #3)."""
    import warnings

    from src.server_components.auth import with_auth_context

    tool = AsyncMock(return_value={"ok": True})
    wrapped = with_auth_context(tool)

    with (
        patch(
            "src.server_components.auth.cfg", return_value=_config(tmp_path, s3=True)
        ),
        patch(
            "src.server_components.auth._get_bearer_token_from_http",
            return_value=TOKEN,
        ),
        patch("src.s3_session.exists", AsyncMock(return_value=True)) as exists,
        warnings.catch_warnings(),
    ):
        warnings.simplefilter("ignore", DeprecationWarning)
        result = await wrapped()

    assert result == {"ok": True}
    exists.assert_awaited_once_with(TOKEN)
    tool.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_verifier_accepts_evicted_s3_session(tmp_path):
    """SessionFileTokenVerifier must be S3-aware too (Sourcery #2)."""
    from src.server_components.session_token_verifier import SessionFileTokenVerifier

    config = _config(tmp_path, s3=True)
    verifier = SessionFileTokenVerifier(config)

    with patch("src.s3_session.exists", AsyncMock(return_value=True)) as exists:
        access = await verifier.verify_token(TOKEN)

    assert access is not None
    assert access.token == TOKEN
    exists.assert_awaited_once_with(TOKEN)


@pytest.mark.asyncio
async def test_verifier_rejects_unknown_token_in_s3_mode(tmp_path):
    from src.server_components.session_token_verifier import SessionFileTokenVerifier

    config = _config(tmp_path, s3=True)
    verifier = SessionFileTokenVerifier(config)

    with patch("src.s3_session.exists", AsyncMock(return_value=False)) as exists:
        access = await verifier.verify_token(TOKEN)

    assert access is None
    exists.assert_awaited_once_with(TOKEN)


@pytest.mark.asyncio
async def test_verifier_disk_mode_does_not_touch_s3(tmp_path):
    from src.server_components.session_token_verifier import SessionFileTokenVerifier

    config = _config(tmp_path, s3=False)
    verifier = SessionFileTokenVerifier(config)

    with patch("src.s3_session.exists", AsyncMock(return_value=True)) as exists:
        access = await verifier.verify_token(TOKEN)

    assert access is None
    exists.assert_not_called()
