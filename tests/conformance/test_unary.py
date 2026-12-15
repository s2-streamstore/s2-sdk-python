import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from s2_sdk import (
    S2,
    AccessTokenScope,
    AppendInput,
    AppendRecord,
    BasinReconfiguration,
    ConnectError,
    Encryption,
    Endpoints,
    EnsureStatus,
    NetworkPolicy,
    ProtocolError,
    PublicNetCidrs,
    ReadRetryPolicy,
    Retry,
    RetryEvent,
    S2Basin,
    S2Error,
    SeqNum,
    ServerError,
    StreamConfig,
    StreamReconfiguration,
    Timeout,
    TimeoutError,
    TimestampingMode,
    TimestampingReconfiguration,
    Unknown,
    ValidationError,
)
from s2_sdk._client import HttpClient
from s2_sdk._mappers import (
    basin_reconfiguration_to_json,
    ensured_basin_info_from_json_and_headers,
    stream_reconfiguration_to_json,
)
from tests.conformance._mock_server import MockServer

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


def _mock_client(server: MockServer, **kwargs: Any) -> S2:
    endpoint = f"http://127.0.0.1:{server.port}"
    kwargs.setdefault(
        "retry", Retry(min_base_delay=timedelta(0), max_base_delay=timedelta(0))
    )
    return S2("token", endpoints=Endpoints(account=endpoint, basin=endpoint), **kwargs)


@pytest.mark.rule("E7")
async def test_message_names_operation_resources_and_attempts() -> None:
    async with MockServer() as server:
        client = _mock_client(server)
        call = asyncio.ensure_future(client.basin(_BASIN).stream("s").check_tail())
        for _ in range(3):
            request = await server.next_request()
            request.respond(500, b'{"code":"storage","message":"boom"}')
        with pytest.raises(ServerError) as failed:
            await call
        message = str(failed.value)
        assert "check_tail" in message and "boom" in message
        assert _BASIN in message and "'s'" in message and "3 attempts" in message
        assert failed.value.message == "boom"
        await client.close()


@pytest.mark.rule("T7b")
async def test_request_timeout_bounds_the_whole_response() -> None:
    async with MockServer() as server:
        client = _mock_client(
            server,
            timeout=Timeout(request=timedelta(seconds=0.3)),
            retry=Retry(max_attempts=1),
        )
        stream = client.basin(_BASIN).stream("s")

        async def trickle(status: int) -> None:
            request = await server.next_request()
            request.respond(status)
            for _ in range(8):
                await asyncio.sleep(0.1)
                if request.closed.is_set():
                    return
                request.send(b" ")

        # Each chunk arrives within the timeout; the response as a whole does not.
        server_side = asyncio.ensure_future(trickle(200))
        with pytest.raises(TimeoutError):
            await stream.append(AppendInput([AppendRecord(b"x")]))
        await server_side

        # An error response that never completes is still that error.
        server_side = asyncio.ensure_future(trickle(404))
        with pytest.raises(ServerError) as failed:
            await stream.append(AppendInput([AppendRecord(b"x")]))
        assert failed.value.status == 404 and failed.value.code is None
        await server_side

        # A read may take `wait` longer.
        read = asyncio.ensure_future(stream.read(start=SeqNum(0), wait=1))
        request = await server.next_request()
        await asyncio.sleep(0.6)
        assert not read.done()
        request.respond(200, b"")
        assert (await read).records == []
        await client.close()


@pytest.mark.rule("M7")
async def test_list_all_rejects_pages_that_cannot_advance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def pages(*names: list[str]) -> None:
        remaining = iter(names)

        async def list_streams(self: Any, **kwargs: Any) -> Any:
            items = [SimpleNamespace(name=n, deleted_at=None) for n in next(remaining)]
            return SimpleNamespace(items=items, has_more=True)

        monkeypatch.setattr(S2Basin, "list_streams", list_streams)

    basin = _client().basin(_BASIN)
    for served, yielded in (
        ([["a", "b"], []], ["a", "b"]),
        ([["a", "b"], ["c", "b"]], ["a", "b"]),
    ):
        pages(*served)
        seen = []
        with pytest.raises(ProtocolError):
            async for info in basin.list_all_streams():
                seen.append(info.name)
        assert seen == yielded


@pytest.mark.rule("M2")
def test_ensure_status_uses_canonical_values_and_header_fallbacks() -> None:
    payload = {"name": _BASIN, "created_at": "2026-01-01T00:00:00Z"}
    assert EnsureStatus.CREATED.value == "created"
    assert EnsureStatus.UPDATED.value == "updated"
    assert EnsureStatus.NOOP.value == "noop"

    assert (
        ensured_basin_info_from_json_and_headers(
            payload, 200, [("s2-provision-result", " created ")]
        ).status
        is EnsureStatus.CREATED
    )
    assert (
        ensured_basin_info_from_json_and_headers(
            payload, 200, [("s2-provision-result", "updated")]
        ).status
        is EnsureStatus.UPDATED
    )
    assert (
        ensured_basin_info_from_json_and_headers(
            payload, 200, [("s2-provision-result", "noop")]
        ).status
        is EnsureStatus.NOOP
    )
    assert (
        ensured_basin_info_from_json_and_headers(payload, 201, []).status
        is EnsureStatus.CREATED
    )
    assert (
        ensured_basin_info_from_json_and_headers(
            payload, 200, [("s2-provision-result", "future-value")]
        ).status
        is EnsureStatus.UPDATED
    )


@pytest.mark.rule("M3")
def test_reconfiguration_supports_three_states() -> None:
    assert stream_reconfiguration_to_json(StreamReconfiguration()) == {}
    assert stream_reconfiguration_to_json(
        StreamReconfiguration(
            storage_class=None,
            retention_policy=None,
            timestamping=TimestampingReconfiguration(
                mode=TimestampingMode.ARRIVAL, uncapped=None
            ),
            delete_on_empty_min_age=None,
        )
    ) == {
        "storage_class": None,
        "retention_policy": None,
        "timestamping": {"mode": "arrival", "uncapped": None},
        "delete_on_empty": None,
    }
    assert basin_reconfiguration_to_json(
        BasinReconfiguration(
            create_stream_on_append=None,
            default_stream_config=StreamReconfiguration(retention_policy=3600),
            stream_cipher=Encryption.AEGIS_256,
        )
    ) == {
        "create_stream_on_append": None,
        "default_stream_config": {"retention_policy": {"age": 3600}},
        "stream_cipher": "aegis-256",
    }
    assert basin_reconfiguration_to_json(
        BasinReconfiguration(default_stream_config=None, stream_cipher=None)
    ) == {"default_stream_config": None, "stream_cipher": None}


@pytest.mark.rule("F2")
async def test_unknown_tagged_union_inputs_fail_with_validation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_if_sent(self: HttpClient, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("request must not be sent for Unknown tagged union")

    monkeypatch.setattr(HttpClient, "unary_request", fail_if_sent)
    client = _client()
    basin = client.basin(_BASIN)

    with pytest.raises(ValidationError):
        basin.stream("s", stream_config=StreamConfig(retention_policy=Unknown("other")))
    with pytest.raises(ValidationError):
        await basin.create_stream(
            "s", config=StreamConfig(retention_policy=Unknown("other"))
        )
    with pytest.raises(ValidationError):
        await basin.reconfigure_stream(
            "s", config=StreamReconfiguration(retention_policy=Unknown("other"))
        )
    with pytest.raises(ValidationError):
        await client.issue_access_token(
            "tok", scope=AccessTokenScope(basins=Unknown("other"))
        )
    with pytest.raises(ValidationError):
        await client.create_network_policy(
            "pol", policy=NetworkPolicy(public_net=Unknown("other"))
        )
    with pytest.raises(ValidationError):
        await client.create_network_policy(
            "pol", policy=NetworkPolicy(private_net=Unknown("other"))
        )
    await client.close()


@pytest.mark.rule("T5b")
async def test_unary_read_supports_unbounded_retry_policy() -> None:
    events: list[RetryEvent] = []
    async with MockServer() as server:
        client = _mock_client(
            server,
            retry=Retry(
                max_attempts=2,
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
                on_retry=events.append,
            ),
        )
        stream = client.basin(_BASIN).stream("s")

        # Budgeted read gives up after 2 attempts.
        budgeted = asyncio.ensure_future(stream.read(start=SeqNum(0)))
        for _ in range(2):
            req = await server.next_request()
            req.respond(503, b'{"code":"unavailable","message":"busy"}')
        with pytest.raises(ServerError):
            await budgeted
        assert len(events) == 1 and events[0].max_attempts == 2

        # Unbounded read retries past max_attempts until it succeeds.
        events.clear()
        unbounded = asyncio.ensure_future(
            stream.read(start=SeqNum(0), retry_policy=ReadRetryPolicy.UNBOUNDED)
        )
        for _ in range(4):
            req = await server.next_request()
            req.respond(503, b'{"code":"unavailable","message":"busy"}')
        req = await server.next_request()
        req.respond(200, b"")
        batch = await unbounded
        assert batch.records == []
        assert len(events) == 4
        assert all(e.max_attempts is None for e in events)
        await client.close()


@pytest.mark.rule("C2")
async def test_enum_and_bool_settings_validate_eagerly() -> None:
    with pytest.raises(ValidationError):
        S2("token", compression="gzip")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        S2("token", retry=Retry(append_retry_policy="all"))  # type: ignore[arg-type]
    client = _client()
    stream = client.basin(_BASIN).stream("s")
    with pytest.raises(ValidationError):
        await stream.read(start=SeqNum(0), retry_policy="unbounded")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        stream.read_session(start=SeqNum(0), retry_policy="unbounded")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        await stream.read(start=SeqNum(0), clamp=1)  # type: ignore[arg-type]
    await client.close()
