"""Tests for the negative-result cache in src.s3_session.exists().

A request carrying an unknown (but well-formed) bearer token must not issue an
S3 HEAD on every call: distinct-token traffic would multiply S3 requests,
latency and cost. Negative results are cached briefly and cleared on upload.
"""

from unittest.mock import AsyncMock, patch

import pytest
from botocore.exceptions import ClientError

from src import s3_session

TEST_BUCKET = "test-session-bucket"
TOKEN = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFg"


@pytest.fixture(autouse=True)
def _reset_state():
    """Reset S3 client state and the negative cache between tests."""
    s3_session._manager.reset_for_testing()
    s3_session.reset_negative_cache()
    s3_session.configure(TEST_BUCKET)
    yield
    s3_session._manager.reset_for_testing()
    s3_session.reset_negative_cache()


def _not_found_error():
    return ClientError(
        {"Error": {"Code": "404", "Message": "Not Found"}},
        "HeadObject",
    )


@pytest.mark.asyncio
async def test_exists_true_when_object_present():
    client = AsyncMock()
    client.head_object.return_value = {"ContentLength": 1}

    with patch.object(s3_session, "_get_client", return_value=client):
        assert await s3_session.exists(TOKEN) is True

    client.head_object.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_token_is_cached_after_first_lookup():
    client = AsyncMock()
    client.head_object.side_effect = _not_found_error()

    with patch.object(s3_session, "_get_client", return_value=client):
        assert await s3_session.exists(TOKEN) is False
        assert await s3_session.exists(TOKEN) is False
        assert await s3_session.exists(TOKEN) is False

    # One HEAD for three calls — the cache absorbs the repeats.
    assert client.head_object.await_count == 1


@pytest.mark.asyncio
async def test_cached_miss_expires_after_ttl():
    client = AsyncMock()
    client.head_object.side_effect = _not_found_error()

    with (
        patch.object(s3_session, "_get_client", return_value=client),
        patch.object(s3_session, "time") as mock_time,
    ):
        mock_time.monotonic.return_value = 100.0
        await s3_session.exists(TOKEN)
        mock_time.monotonic.return_value = (
            100.0 + s3_session._NEGATIVE_EXISTS_TTL_SECS + 1
        )
        await s3_session.exists(TOKEN)

    assert client.head_object.await_count == 2


@pytest.mark.asyncio
async def test_upload_clears_cached_miss(tmp_path):
    client = AsyncMock()
    client.head_object.side_effect = _not_found_error()
    client.put_object.return_value = {}
    session_file = tmp_path / "x.session"
    session_file.write_bytes(b"session-data")

    with patch.object(s3_session, "_get_client", return_value=client):
        assert await s3_session.exists(TOKEN) is False
        await s3_session.upload(TOKEN, session_file)
        assert await s3_session.exists(TOKEN) is False

    # upload cleared the entry, so exists() looked again.
    assert client.head_object.await_count == 2


@pytest.mark.asyncio
async def test_negative_cache_is_bounded():
    client = AsyncMock()
    client.head_object.side_effect = _not_found_error()

    with (
        patch.object(s3_session, "_get_client", return_value=client),
        patch.object(s3_session, "time") as mock_time,
    ):
        mock_time.monotonic.return_value = 100.0
        for i in range(s3_session._NEGATIVE_EXISTS_MAX + 50):
            await s3_session.exists(f"token{i:04d}")

    assert len(s3_session._negative_exists) <= s3_session._NEGATIVE_EXISTS_MAX


@pytest.mark.asyncio
async def test_non_404_client_error_propagates():
    client = AsyncMock()
    client.head_object.side_effect = ClientError(
        {"Error": {"Code": "500", "Message": "InternalError"}},
        "HeadObject",
    )

    with (
        patch.object(s3_session, "_get_client", return_value=client),
        pytest.raises(ClientError),
    ):
        await s3_session.exists(TOKEN)

    # A server error is not a "missing session" — it must not be cached.
    assert TOKEN not in s3_session._negative_exists
