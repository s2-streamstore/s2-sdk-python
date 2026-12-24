import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from s2_sdk import (
    S2,
    AbortedError,
    AccessTokenScope,
    AccountMetricSet,
    AppendInput,
    AppendRecord,
    BasinMetricSet,
    BasinReconfiguration,
    Batcher,
    Batching,
    ClientClosedError,
    ConnectError,
    Encryption,
    Endpoints,
    EnsureStatus,
    IndefiniteAppendError,
    NetworkPolicy,
    ProtocolError,
    PublicNetCidrs,
    ReadRetryPolicy,
    RecordMetric,
    Retry,
    RetryEvent,
    S2Basin,
    S2Error,
    SeqNum,
    ServerError,
    SessionClosedError,
    StreamConfig,
    StreamMetricSet,
    StreamReconfiguration,
    Timeout,
    TimeoutError,
    TimestampingMode,
    TimestampingReconfiguration,
    Unknown,
    ValidationError,
    batch_records,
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


@pytest.mark.rule("C9")
async def test_basin_name_validated_across_all_basin_taking_ops() -> None:
    client = _client()
    for bad in ("bad", "abcdefgh\n", "Bad-Basin"):
        with pytest.raises(ValidationError):
            await client.delete_basin(bad)
        with pytest.raises(ValidationError):
            await client.get_basin_config(bad)
        with pytest.raises(ValidationError):
            await client.reconfigure_basin(bad, config=BasinReconfiguration())
        with pytest.raises(ValidationError):
            await client.basin_metrics(bad, set=BasinMetricSet.STORAGE)
        with pytest.raises(ValidationError):
            await client.stream_metrics(bad, "s", set=StreamMetricSet.STORAGE)
    await client.close()


@pytest.mark.rule("C1", "C3", "E7")
def test_access_token_ows_and_trailing_dot_ipv4_and_fallible_constructors() -> None:
    for bad_token in (" ", "\t", " tok", "tok ", "tok\t", "\ttok"):
        with pytest.raises(ValidationError):
            S2(bad_token)

    with pytest.raises(ValidationError) as ep_err:
        Endpoints(account="127.0.0.1.", basin="127.0.0.1.")
    assert str(ep_err.value).startswith("Endpoints:")

    with pytest.raises(ValidationError) as br_err:
        batch_records([], batching=Batching(max_batch_records=0))
    assert "max_batch_records" in str(br_err.value)

    async def empty():
        return
        yield

    with pytest.raises(ValidationError) as b_err:
        Batcher(empty(), batching=Batching(max_batch_records=0))
    assert "max_batch_records" in str(b_err.value)


@pytest.mark.rule("D4")
async def test_issue_access_token_rejects_naive_expires_at() -> None:
    client = _client()
    with pytest.raises(ValidationError, match="timezone-aware"):
        await client.issue_access_token(
            "tok",
            scope=AccessTokenScope(),
            expires_at=datetime(2026, 1, 1, 0, 0, 0),
        )
    await client.close()


@pytest.mark.rule("M6", "M7")
async def test_list_page_rejects_empty_with_has_more_and_empty_key_loop() -> None:
    async with MockServer() as server:
        client = _mock_client(server, retry=Retry(max_attempts=1))
        basin = client.basin(_BASIN)

        # M6: empty page with has_more=True fails on all 4 list_* page methods.
        cases = [
            (lambda: client.list_basins(), b'{"basins":[],"has_more":true}'),
            (
                lambda: client.list_access_tokens(),
                b'{"access_tokens":[],"has_more":true}',
            ),
            (
                lambda: client.list_network_policies(),
                b'{"network_policies":[],"has_more":true}',
            ),
            (lambda: basin.list_streams(), b'{"streams":[],"has_more":true}'),
        ]
        for call, payload in cases:
            task: asyncio.Future[Any] = asyncio.ensure_future(call())
            req = await server.next_request()
            req.respond(200, payload, headers={"content-type": "application/json"})
            with pytest.raises(ProtocolError):
                await task

        # M7: non-empty page whose last key is "" with has_more=True would loop on page 1.
        async def drain_streams() -> None:
            async for _ in basin.list_all_streams():
                pass

        drain_task = asyncio.ensure_future(drain_streams())
        req = await server.next_request()
        req.respond(
            200,
            b'{"streams":[{"name":"","created_at":"2026-01-01T00:00:00Z"}],"has_more":true}',
            headers={"content-type": "application/json"},
        )
        with pytest.raises(ProtocolError):
            await drain_task
        await client.close()


@pytest.mark.rule("E4", "E7", "T11")
async def test_retry_event_read_only_and_argument_scopes_and_closed_client() -> None:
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
        basin = client.basin(_BASIN)
        stream = basin.stream("my-stream")

        # Read-only on_retry sees has_no_side_effects == True on indefinite errors.
        call: asyncio.Future[Any] = asyncio.ensure_future(stream.check_tail())
        req = await server.next_request()
        req.respond(503, b'{"code":"unavailable","message":"busy"}')
        req = await server.next_request()
        req.respond(
            200,
            b'{"tail":{"seq_num":1,"timestamp":2}}',
            headers={"content-type": "application/json"},
        )
        await call
        assert len(events) == 1
        assert events[0].error.has_no_side_effects is True
        assert events[0].basin == _BASIN and events[0].stream == "my-stream"

        # Argument-scoped basin on S2.get_basin_config and S2.basin_metrics.
        events.clear()
        call = asyncio.ensure_future(client.get_basin_config(_BASIN))
        for _ in range(2):
            req = await server.next_request()
            req.respond(503, b'{"code":"unavailable","message":"busy"}')
        with pytest.raises(ServerError) as err:
            await call
        assert f"basin={_BASIN!r}" in str(err.value)
        assert "(after 2 attempts)" in str(err.value)
        assert (
            len(events) == 1 and events[0].basin == _BASIN and events[0].stream is None
        )

        # Argument-scoped basin + stream on S2.stream_metrics and S2Basin.reconfigure_stream.
        events.clear()
        call = asyncio.ensure_future(
            client.stream_metrics(_BASIN, "my-stream", set=StreamMetricSet.STORAGE)
        )
        for _ in range(2):
            req = await server.next_request()
            req.respond(503, b'{"code":"unavailable","message":"busy"}')
        with pytest.raises(ServerError) as err:
            await call
        assert f"basin={_BASIN!r}" in str(err.value)
        assert "stream='my-stream'" in str(err.value)
        assert events[0].basin == _BASIN and events[0].stream == "my-stream"

        events.clear()
        call = asyncio.ensure_future(
            basin.reconfigure_stream("my-stream", config=StreamReconfiguration())
        )
        for _ in range(2):
            req = await server.next_request()
            req.respond(503, b'{"code":"unavailable","message":"busy"}')
        with pytest.raises(ServerError) as err:
            await call
        assert f"basin={_BASIN!r}" in str(err.value)
        assert "stream='my-stream'" in str(err.value)
        assert events[0].basin == _BASIN and events[0].stream == "my-stream"

        # Post-retry ProtocolError reports attempt count (E7).
        call = asyncio.ensure_future(stream.check_tail())
        req = await server.next_request()
        req.respond(503, b'{"code":"unavailable","message":"busy"}')
        req = await server.next_request()
        req.respond(
            200,
            b'{"tail":{"seq_num":-1,"timestamp":0}}',
            headers={"content-type": "application/json"},
        )
        with pytest.raises(ProtocolError) as proto_err:
            await call
        assert "(after 2 attempts)" in str(proto_err.value)

        # IndefiniteAppendError locates final_attempt_error too (E7).
        call = asyncio.ensure_future(
            stream.append(AppendInput([AppendRecord(b"hi")], match_seq_num=0))
        )
        req = await server.next_request()
        req.respond(503, b'{"code":"unavailable","message":"busy"}')
        req = await server.next_request()
        req.respond(412, b'{"seq_num_mismatch":5}')
        with pytest.raises(IndefiniteAppendError) as indef_err:
            await call
        assert f"basin={_BASIN!r}" in str(indef_err.value.final_attempt_error)
        assert "stream='my-stream'" in str(indef_err.value.final_attempt_error)
        assert "(after 2 attempts)" in str(indef_err.value.final_attempt_error)

        # Clean-close ReadSession and ReadBatchSession SessionClosedError carry scope (E7).
        rs = stream.read_session(start=SeqNum(0))
        await rs.close()
        with pytest.raises(SessionClosedError) as rs_err:
            await anext(rs)
        assert f"ReadSession basin={_BASIN!r} stream='my-stream':" in str(rs_err.value)

        rbs = stream.read_batch_session(start=SeqNum(0))
        await rbs.close()
        with pytest.raises(SessionClosedError) as rbs_err:
            await anext(rbs)
        assert f"ReadBatchSession basin={_BASIN!r} stream='my-stream':" in str(
            rbs_err.value
        )

        # Out-of-band AbortedError on session after retry does not report attempts (E7).
        rs2 = stream.read_session(start=SeqNum(0))
        pull = asyncio.ensure_future(anext(rs2))
        req = await server.next_request()
        req.respond(503, b'{"code":"unavailable","message":"busy"}')
        req = await server.next_request()
        await client.close()
        with pytest.raises(AbortedError) as ab_err:
            await pull
        assert "after 2 attempts" not in str(ab_err.value)


@pytest.mark.rule("T11")
async def test_on_retry_skipped_when_client_closes_as_attempt_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[RetryEvent] = []
    client = S2(
        "token",
        retry=Retry(
            max_attempts=3,
            min_base_delay=timedelta(0),
            max_base_delay=timedelta(0),
            on_retry=events.append,
        ),
    )

    async def fail_and_close(self, *args, **kwargs):
        await client.close()
        raise ServerError(503, "busy", "unavailable")

    monkeypatch.setattr(HttpClient, "unary_request", fail_and_close)
    with pytest.raises(AbortedError):
        await client.list_basins()
    assert events == []


@pytest.mark.rule("C3")
async def test_endpoints_single_routes_both_and_rejects_placeholder() -> None:
    with pytest.raises(ValidationError):
        Endpoints.single("https://{basin}.b.s2.dev")
    with pytest.raises(ValidationError):
        Endpoints.single("http://example.com/v1")

    async with MockServer() as server:
        ep = Endpoints.single(f"http://127.0.0.1:{server.port}")
        async with S2("token", endpoints=ep) as client:
            acct = asyncio.ensure_future(client.list_locations())
            req = await server.next_request()
            assert "s2-basin" not in req.headers
            req.respond(200, b"[]", headers={"content-type": "application/json"})
            assert await acct == []

            tail = asyncio.ensure_future(client.basin(_BASIN).stream("s").check_tail())
            req = await server.next_request()
            assert req.headers.get("s2-basin") == _BASIN
            req.respond(
                200,
                b'{"tail":{"seq_num":0,"timestamp":0}}',
                headers={"content-type": "application/json"},
            )
            await tail


@pytest.mark.rule("C13", "C14", "C12", "C2", "C4", "T11")
async def test_derived_handles_share_pool_inherit_settings_and_validate_eagerly() -> (
    None
):
    parent_events: list[RetryEvent] = []
    child_events: list[RetryEvent] = []

    async with MockServer() as server:
        ep = Endpoints.single(f"http://127.0.0.1:{server.port}")
        parent = S2(
            "parent-token",
            endpoints=ep,
            retry=Retry(
                max_attempts=3,
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(milliseconds=10),
                on_retry=parent_events.append,
            ),
        )

        # Validation is eager on every derivation method.
        with pytest.raises(ValidationError):
            parent.with_access_token("")
        with pytest.raises(ValidationError):
            parent.with_retry(max_attempts=0)
        with pytest.raises(ValidationError):
            # Cross-field constraint checked against inherited max_base_delay (10 ms).
            parent.with_retry(min_base_delay=timedelta(seconds=1))
        with pytest.raises(ValidationError):
            parent.basin(_BASIN).with_retry(max_attempts=0)
        base_stream = parent.basin(_BASIN).stream(
            "s",
            stream_config=StreamConfig(retention_policy=60),
            encryption_key=b"\x01" * 32,
        )
        with pytest.raises(ValidationError):
            base_stream.with_retry(min_base_delay=timedelta(seconds=1))
        with pytest.raises(ValidationError):
            base_stream.with_stream_config(StreamConfig(retention_policy=-1))
        with pytest.raises(ValidationError):
            base_stream.with_encryption_key(b"")

        # with_access_token sends new token on both account and basin ops, sharing pool.
        alt = parent.with_access_token("child-token")
        assert alt._pool is parent._pool

        t1 = asyncio.ensure_future(parent.list_locations())
        r1 = await server.next_request()
        assert r1.headers.get("authorization") == "Bearer parent-token"
        r1.respond(200, b"[]", headers={"content-type": "application/json"})
        await t1

        t2 = asyncio.ensure_future(alt.basin(_BASIN).stream("s").check_tail())
        r2 = await server.next_request()
        assert r2.headers.get("authorization") == "Bearer child-token"
        r2.respond(
            200,
            b'{"tail":{"seq_num":0,"timestamp":0}}',
            headers={"content-type": "application/json"},
        )
        await t2
        # Both requests reused the same pooled connection.
        assert len(server.connections) == 1

        # with_retry inherits unset fields (delays + on_retry) without mutating parent.
        fast = parent.with_retry(max_attempts=2)
        call = asyncio.ensure_future(fast.list_locations())
        for _ in range(2):
            req = await server.next_request()
            req.respond(503, b'{"code":"unavailable","message":"busy"}')
        with pytest.raises(ServerError):
            await call
        assert len(parent_events) == 1 and parent_events[0].max_attempts == 2

        # Replacing on_retry replaces rather than chaining; None clears it.
        parent_events.clear()
        replaced = parent.basin(_BASIN).with_retry(
            max_attempts=2, on_retry=child_events.append
        )
        call2 = asyncio.ensure_future(replaced.stream("s").check_tail())
        for _ in range(2):
            req = await server.next_request()
            req.respond(503, b'{"code":"unavailable","message":"busy"}')
        with pytest.raises(ServerError):
            await call2
        assert parent_events == [] and len(child_events) == 1

        child_events.clear()
        silenced = replaced.stream("s").with_retry(on_retry=None)
        call3 = asyncio.ensure_future(silenced.check_tail())
        for _ in range(2):
            req = await server.next_request()
            req.respond(503, b'{"code":"unavailable","message":"busy"}')
        with pytest.raises(ServerError):
            await call3
        assert parent_events == [] and child_events == []

        # with_stream_config and with_encryption_key override and clear headers cleanly.
        cleared = base_stream.with_stream_config(None).with_encryption_key(None)
        t_cleared = asyncio.ensure_future(cleared.read(start=SeqNum(0)))
        req = await server.next_request()
        assert "s2-stream-config" not in req.headers
        assert "s2-encryption-key" not in req.headers
        req.respond(200, b"")
        await t_cleared

        # Parent stream handle still sends its original headers.
        t_orig = asyncio.ensure_future(base_stream.read(start=SeqNum(0)))
        req = await server.next_request()
        assert "s2-stream-config" in req.headers
        assert "s2-encryption-key" in req.headers
        req.respond(200, b"")
        await t_orig

        # Closing derived client closes the shared lifecycle for parent too.
        await alt.close()
        with pytest.raises(ClientClosedError):
            await parent.list_locations()


@pytest.mark.rule("D4", "C10")
async def test_account_metrics_token_activity_and_record_metric() -> None:
    async with MockServer() as server:
        client = _mock_client(
            server,
            retry=Retry(
                max_attempts=2,
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
            ),
        )

        # Validate token_ids eagerly.
        with pytest.raises(ValidationError):
            await client.account_metrics(
                set=AccountMetricSet.TOKEN_ACTIVITY,
                token_ids="tok-1",  # type: ignore[arg-type]
            )
        with pytest.raises(ValidationError):
            await client.account_metrics(
                set=AccountMetricSet.TOKEN_ACTIVITY, token_ids=[]
            )
        with pytest.raises(ValidationError):
            await client.account_metrics(
                set=AccountMetricSet.TOKEN_ACTIVITY,
                token_ids=[f"t-{i}" for i in range(51)],
            )
        with pytest.raises(ValidationError):
            await client.account_metrics(
                set=AccountMetricSet.TOKEN_ACTIVITY, token_ids=["bad\0id"]
            )

        ids = ["tok-1", "tok-2"]
        task = asyncio.ensure_future(
            client.account_metrics(
                set=AccountMetricSet.TOKEN_ACTIVITY,
                token_ids=ids,
            )
        )
        req1 = await server.next_request()
        assert (
            req1.headers[":path"]
            == "/v1/metrics?set=token-activity&token_id=tok-1&token_id=tok-2"
        )
        # Mutate caller list while in flight before retry; retry keeps snapshot.
        ids.append("tok-3")
        req1.respond(503, b'{"code":"unavailable","message":"busy"}')
        req2 = await server.next_request()
        assert (
            req2.headers[":path"]
            == "/v1/metrics?set=token-activity&token_id=tok-1&token_id=tok-2"
        )
        req2.respond(
            200,
            b'{"values":[{"record":{"name":"token-activity","timestamp":1700000000,"fields":{"token_id":"tok-1","last_used":"now"}}}]}',
            headers={"content-type": "application/json"},
        )
        metrics = await task
        assert metrics == [
            RecordMetric(
                name="token-activity",
                timestamp=datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc),
                fields={"token_id": "tok-1", "last_used": "now"},
            )
        ]
        await client.close()
