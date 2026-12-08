from datetime import timedelta
from typing import Any

import pytest

from s2_sdk import (
    S2,
    AccessTokenScope,
    ConnectError,
    NetworkPolicy,
    PublicNetCidrs,
    Retry,
    S2Error,
    ServerError,
    TimeoutError,
)
from s2_sdk._client import HttpClient

_BASIN = "my-basin-1"


def _client() -> S2:
    return S2("token", retry=Retry(min_base_delay=timedelta(0)))


def _fail_with(monkeypatch: pytest.MonkeyPatch, error: S2Error) -> list[int]:
    """Make every request fail with ``error``; returns the attempts as they are made."""
    attempts: list[int] = []

    async def unary_request(self: HttpClient, *args: Any, **kwargs: Any) -> Any:
        attempts.append(kwargs["attempt"])
        raise error

    monkeypatch.setattr(HttpClient, "unary_request", unary_request)
    return attempts


@pytest.mark.rule("T4")
async def test_attempt_number_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client()
    headers = client._account_client._build_headers("GET", "/v1/basins", None, 2)
    assert ("s2-attempt", "2") in headers

    attempts = _fail_with(monkeypatch, TimeoutError("x"))
    with pytest.raises(TimeoutError):
        await client.list_basins()
    assert attempts == [1, 2, 3]


@pytest.mark.rule("T2d")
async def test_tokenless_creates_retry_only_definite_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    calls = {
        "issue_access_token": lambda: client.issue_access_token(
            "id", scope=AccessTokenScope()
        ),
        "create_network_policy": lambda: client.create_network_policy(
            "slug", policy=NetworkPolicy(public_net=PublicNetCidrs(["203.0.113.0/24"]))
        ),
    }
    for call in calls.values():
        attempts = _fail_with(monkeypatch, TimeoutError("x"))
        with pytest.raises(TimeoutError):
            await call()
        assert attempts == [1]

        attempts = _fail_with(monkeypatch, ConnectError("x"))
        with pytest.raises(ConnectError):
            await call()
        assert attempts == [1, 2, 3]


@pytest.mark.rule("M4")
async def test_delete_succeeds_only_on_own_not_found_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client()
    basin = client.basin(_BASIN)
    deletes = {
        "basin_not_found": lambda: client.delete_basin(_BASIN),
        "stream_not_found": lambda: basin.delete_stream("s"),
        "access_token_not_found": lambda: client.revoke_access_token("id"),
        "network_policy_not_found": lambda: client.delete_network_policy("slug"),
    }
    for code, delete in deletes.items():
        _fail_with(monkeypatch, ServerError(404, "gone", code))
        await delete()

        other = "stream_not_found" if code == "basin_not_found" else "basin_not_found"
        for error in (
            ServerError(404, "missing parent", other),
            ServerError(404, "proxy"),
            ServerError(409, "in use", "network_policy_in_use"),
        ):
            _fail_with(monkeypatch, error)
            with pytest.raises(ServerError) as raised:
                await delete()
            assert raised.value is error
