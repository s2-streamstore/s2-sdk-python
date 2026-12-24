"""Conformance tests for SDK specification rule C14 (Access token overrides)."""

import asyncio
import base64
import json
import logging
from collections.abc import Coroutine
from datetime import timedelta
from typing import Any

import pytest
from hpack import NeverIndexedHeaderTuple

import s2_sdk._generated.s2.v1.s2_pb2 as pb
from s2_sdk import (
    S2,
    AbortedError,
    AppendInput,
    AppendRecord,
    BasinMetricSet,
    Batching,
    ClientClosedError,
    Compression,
    Endpoints,
    Retry,
    RetryEvent,
    SeqNum,
    ServerError,
    StreamConfig,
    Timeout,
    TimeoutError,
    ValidationError,
)
from s2_sdk._s2s._protocol import Message, frame_message
from tests.conformance._mock_server import MockRequest, MockServer

_BASIN = "my-basin-1"
_TAIL = json.dumps({"tail": {"seq_num": 0, "timestamp": 0}}).encode()
_EMPTY_BASINS = b'{"basins":[],"has_more":false}'
_EMPTY_STREAMS = b'{"streams":[],"has_more":false}'
_EMPTY_METRICS = b'{"values":[]}'
_RETRYABLE_503 = b'{"code":"unavailable","message":"busy"}'


def _ack_bytes(seq_num: int = 0) -> bytes:
    return pb.AppendAck(
        start=pb.StreamPosition(seq_num=seq_num, timestamp=1),
        end=pb.StreamPosition(seq_num=seq_num + 1, timestamp=1),
        tail=pb.StreamPosition(seq_num=seq_num + 1, timestamp=1),
    ).SerializeToString()


def _read_batch_frame(seq_num: int, body: bytes = b"hello") -> bytes:
    batch = pb.ReadBatch(
        records=[pb.SequencedRecord(seq_num=seq_num, body=body, timestamp=1)],
        tail=pb.StreamPosition(seq_num=seq_num + 1, timestamp=1),
    ).SerializeToString()
    return frame_message(Message(batch, terminal=False, compression=Compression.NONE))


def _ack_step(seq_num: int = 0) -> dict[str, Any]:
    return {
        "start": {"seq_num": seq_num, "timestamp": 1},
        "end": {"seq_num": seq_num + 1, "timestamp": 1},
        "tail": {"seq_num": seq_num + 1, "timestamp": 1},
    }


async def _roundtrip(
    server: MockServer,
    coro: Coroutine[Any, Any, Any],
    *,
    token: str,
    body: bytes,
    basin: str | None = _BASIN,
    encoding: str | None = None,
) -> MockRequest:
    task = asyncio.create_task(coro)
    req = await server.next_request()
    assert req.headers.get("authorization") == f"Bearer {token}"
    if basin is None:
        assert "s2-basin" not in req.headers
    else:
        assert req.headers.get("s2-basin") == basin
    if encoding is not None:
        assert req.headers.get("accept-encoding") == encoding
    req.respond(200, body)
    await task
    return req


async def _retry_with_token(
    server: MockServer, req1: MockRequest, token: str
) -> MockRequest:
    assert req1.headers.get("authorization") == f"Bearer {token}"
    req1.respond(503, _RETRYABLE_503)
    req2 = await server.next_request()
    assert req2.headers.get("s2-attempt") == "2"
    assert req2.headers.get("authorization") == f"Bearer {token}"
    return req2


@pytest.mark.rule("C14", "C13")
async def test_shared_connection_serves_distinct_tokens_across_handles_and_sessions() -> (
    None
):
    async with MockServer() as server:
        ep = Endpoints.single(f"http://127.0.0.1:{server.port}")
        async with S2(
            "tok-parent",
            endpoints=ep,
            compression=Compression.GZIP,
            retry=Retry(max_attempts=1),
        ) as parent:
            derived_client = parent.with_access_token("tok-client")
            parent_basin = parent.basin(_BASIN)
            derived_basin = parent_basin.with_access_token("tok-basin")
            direct_basin = parent.basin(_BASIN, access_token="tok-direct-basin")
            child_basin = derived_client.basin(_BASIN)

            parent_stream = parent_basin.stream("s")
            derived_stream = parent_stream.with_access_token("tok-stream")
            direct_stream = parent_basin.stream("s", access_token="tok-direct-stream")
            child_stream = derived_basin.stream("s")
            grandchild_stream = child_basin.stream("s")

            # Account, basin, and stream unary calls across direct and transitive overrides.
            for coro, token, body, basin in (
                (parent.list_basins(), "tok-parent", _EMPTY_BASINS, None),
                (derived_client.list_basins(), "tok-client", _EMPTY_BASINS, None),
                (
                    derived_client.basin_metrics(_BASIN, set=BasinMetricSet.STORAGE),
                    "tok-client",
                    _EMPTY_METRICS,
                    None,
                ),
                (parent_basin.list_streams(), "tok-parent", _EMPTY_STREAMS, _BASIN),
                (derived_basin.list_streams(), "tok-basin", _EMPTY_STREAMS, _BASIN),
                (
                    direct_basin.list_streams(),
                    "tok-direct-basin",
                    _EMPTY_STREAMS,
                    _BASIN,
                ),
                (child_basin.list_streams(), "tok-client", _EMPTY_STREAMS, _BASIN),
                (derived_stream.check_tail(), "tok-stream", _TAIL, _BASIN),
                (
                    direct_stream.append(AppendInput([AppendRecord(b"x")])),
                    "tok-direct-stream",
                    _ack_bytes(0),
                    _BASIN,
                ),
                (child_stream.read(start=SeqNum(0)), "tok-basin", b"", _BASIN),
                (grandchild_stream.check_tail(), "tok-client", _TAIL, _BASIN),
                (parent_stream.check_tail(), "tok-parent", _TAIL, _BASIN),
            ):
                await _roundtrip(
                    server,
                    coro,
                    token=token,
                    body=body,
                    basin=basin,
                    encoding="gzip",
                )

            # Concurrent read, append, and producer sessions multiplexed on the same connection.
            read_sess = derived_stream.read_session(start=SeqNum(0), count=1)
            read_task = asyncio.create_task(anext(read_sess))
            req_read = await server.next_request()
            assert req_read.headers.get("authorization") == "Bearer tok-stream"
            assert req_read.headers.get("accept-encoding") == "gzip"

            append_sess = child_stream.append_session()
            ticket = await append_sess.submit(AppendInput([AppendRecord(b"a")]))
            req_append = await server.next_request()
            assert req_append.headers.get("authorization") == "Bearer tok-basin"

            producer = grandchild_stream.producer(
                batching=Batching(linger=timedelta(0))
            )
            rec_ticket = await producer.submit(AppendRecord(b"p"))
            req_prod = await server.next_request()
            assert req_prod.headers.get("authorization") == "Bearer tok-client"

            req_read.respond(200)
            req_read.send(_read_batch_frame(0, b"r0"), end=True)
            assert (await read_task).body == b"r0"
            await read_sess.close()

            for req_s, fut, expected in (
                (req_append, ticket, 0),
                (req_prod, rec_ticket, 0),
            ):
                req_s.respond(200)
                await req_s.inputs.get()
                req_s.send_ack(_ack_step(0))
                res = await fut
                seq = res.seq_num if hasattr(res, "seq_num") else res.start.seq_num
                assert seq == expected
            await append_sess.close()
            await producer.close()

            assert len(server.connections) == 1


@pytest.mark.rule("C14")
async def test_isolates_parent_siblings_inflight_calls_and_opened_sessions() -> None:
    async with MockServer() as server:
        ep = Endpoints.single(f"http://127.0.0.1:{server.port}")
        async with S2(
            "parent-token",
            endpoints=ep,
            retry=Retry(
                max_attempts=2,
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
            ),
        ) as parent:
            parent_basin = parent.basin(_BASIN)
            parent_stream = parent_basin.stream("s")

            # Start in-flight unary calls and open sessions before deriving overrides.
            inflight_acct = asyncio.create_task(parent.list_basins())
            req_acct_1 = await server.next_request()
            inflight_tail = asyncio.create_task(parent_stream.check_tail())
            req_tail_1 = await server.next_request()
            opened_read = parent_stream.read_session(start=SeqNum(0), count=1)
            opened_append = parent_stream.append_session()

            _ = parent.with_access_token("derived-client-token")
            _ = parent.basin(_BASIN, access_token="one-off-basin-token")
            _ = parent_basin.with_access_token("derived-basin-token")
            sib_a = parent_stream.with_access_token("sibling-a-token")
            sib_b = parent_stream.with_access_token("sibling-b-token")

            # Siblings run concurrently with distinct tokens while parent calls stay in flight.
            call_a = asyncio.create_task(sib_a.check_tail())
            req_a = await server.next_request()
            call_b = asyncio.create_task(sib_b.check_tail())
            req_b = await server.next_request()
            assert req_a.headers.get("authorization") == "Bearer sibling-a-token"
            assert req_b.headers.get("authorization") == "Bearer sibling-b-token"
            req_a.respond(200, _TAIL)
            req_b.respond(200, _TAIL)
            await asyncio.gather(call_a, call_b)

            # In-flight calls keep parent-token across retries.
            (await _retry_with_token(server, req_acct_1, "parent-token")).respond(
                200, _EMPTY_BASINS
            )
            await inflight_acct
            (await _retry_with_token(server, req_tail_1, "parent-token")).respond(
                200, _TAIL
            )
            await inflight_tail

            # Already-opened sessions keep parent-token on first connect and retry.
            read_task = asyncio.create_task(anext(opened_read))
            req_r2 = await _retry_with_token(
                server, await server.next_request(), "parent-token"
            )
            req_r2.respond(200)
            req_r2.send(_read_batch_frame(0, b"kept"), end=True)
            assert (await read_task).body == b"kept"
            await opened_read.close()

            ticket = await opened_append.submit(AppendInput([AppendRecord(b"k")]))
            req_p2 = await _retry_with_token(
                server, await server.next_request(), "parent-token"
            )
            req_p2.respond(200)
            await req_p2.inputs.get()
            req_p2.send_ack(_ack_step(0))
            assert (await ticket).start.seq_num == 0
            await opened_append.close()

            # basin(..., access_token=...) did not pollute parent's cached basin client.
            await _roundtrip(
                server,
                parent.basin(_BASIN).list_streams(),
                token="parent-token",
                body=_EMPTY_STREAMS,
            )
            assert len(server.connections) == 1


@pytest.mark.rule("C14", "C4", "C10", "C13", "T11")
async def test_inherits_stream_headers_retry_timeout_and_endpoints() -> None:
    parent_events: list[RetryEvent] = []
    basin_events: list[RetryEvent] = []
    raw_key_1, raw_key_2 = b"\x01" * 32, b"\x02" * 32
    b64_key_1 = base64.b64encode(raw_key_1).decode()
    b64_key_2 = base64.b64encode(raw_key_2).decode()

    class _MutableToken(str):
        _override: str

        def __new__(cls, initial: str) -> "_MutableToken":
            obj = super().__new__(cls, initial)
            obj._override = initial
            return obj

        def __str__(self) -> str:
            return self._override

        def __format__(self, spec: str) -> str:
            return self._override

    async with MockServer() as server:
        ep = Endpoints.single(f"http://127.0.0.1:{server.port}")
        async with S2(
            "parent-token",
            endpoints=ep,
            timeout=Timeout(request=timedelta(milliseconds=150)),
            retry=Retry(
                max_attempts=2,
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
                on_retry=parent_events.append,
            ),
        ) as parent:
            basin = parent.basin(_BASIN).with_retry(
                max_attempts=3, on_retry=basin_events.append
            )
            base_stream = basin.stream(
                "s",
                encryption_key=raw_key_1,
                stream_config=StreamConfig(retention_policy=60),
            )

            # Snapshot token even if passed as a str subclass with mutable formatting (C10).
            mutable = _MutableToken("snapshotted-token")
            mutable._override = "mutated\r\ninjected"
            tok_stream = base_stream.with_access_token(mutable)

            # Unary read, check_tail (no encryption key), and read_session preserve C4 headers.
            req = await _roundtrip(
                server,
                tok_stream.read(start=SeqNum(0)),
                token="snapshotted-token",
                body=b"",
            )
            assert req.headers.get("s2-encryption-key") == b64_key_1
            assert json.loads(req.headers["s2-stream-config"]) == {
                "retention_policy": {"age": 60}
            }

            req = await _roundtrip(
                server, tok_stream.check_tail(), token="snapshotted-token", body=_TAIL
            )
            assert "s2-encryption-key" not in req.headers
            assert json.loads(req.headers["s2-stream-config"]) == {
                "retention_policy": {"age": 60}
            }

            rs = tok_stream.read_session(start=SeqNum(0), count=1)
            t_rs = asyncio.create_task(anext(rs))
            req = await server.next_request()
            assert req.headers.get("authorization") == "Bearer snapshotted-token"
            assert req.headers.get("s2-encryption-key") == b64_key_1
            assert json.loads(req.headers["s2-stream-config"]) == {
                "retention_policy": {"age": 60}
            }
            req.respond(200)
            req.send(_read_batch_frame(0), end=True)
            await t_rs
            await rs.close()

            # Chaining stream overrides on top of with_access_token keeps the overridden token.
            rekeyed = tok_stream.with_encryption_key(raw_key_2).with_stream_config(None)
            req = await _roundtrip(
                server,
                rekeyed.read(start=SeqNum(0)),
                token="snapshotted-token",
                body=b"",
            )
            assert req.headers.get("s2-encryption-key") == b64_key_2
            assert "s2-stream-config" not in req.headers

            # Retry configuration (max_attempts=3, basin_events) is inherited from parent handle.
            t_retry = asyncio.create_task(tok_stream.check_tail())
            for expected_attempt in ("1", "2"):
                req = await server.next_request()
                assert req.headers.get("authorization") == "Bearer snapshotted-token"
                assert req.headers.get("s2-attempt") == expected_attempt
                req.respond(503, _RETRYABLE_503)
            req = await server.next_request()
            assert req.headers.get("s2-attempt") == "3"
            req.respond(200, _TAIL)
            await t_retry
            assert len(basin_events) == 2 and parent_events == []

            # request_timeout (150 ms) is inherited on derived handles.
            t_timeout = asyncio.create_task(
                tok_stream.with_retry(max_attempts=1).check_tail()
            )
            await server.next_request()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(t_timeout, timeout=2.0)

    # Split {basin}. endpoints keep origin routing, omit s2-basin, and mark auth never-indexed.
    cloud_ep = Endpoints(
        account="https://a.example.test", basin="https://{basin}.b.example.test"
    )
    async with S2("cloud-parent", endpoints=cloud_ep) as cloud:
        c2 = cloud.with_access_token("cloud-client")
        b1 = cloud.basin(_BASIN).with_access_token("cloud-basin")
        s1 = b1.stream("s").with_access_token("cloud-stream")
        for http_client, expected_url, expected_tok in (
            (c2._account_client, "https://a.example.test", "cloud-client"),
            (b1._client, f"https://{_BASIN}.b.example.test", "cloud-basin"),
            (s1._client, f"https://{_BASIN}.b.example.test", "cloud-stream"),
        ):
            assert http_client._pool is cloud._pool
            assert http_client._base_url == expected_url
            by_name = {h[0]: h for h in http_client._build_headers("GET", "/v1/test")}
            assert "s2-basin" not in by_name
            assert isinstance(by_name["authorization"], NeverIndexedHeaderTuple)
            assert by_name["authorization"] == (
                "authorization",
                f"Bearer {expected_tok}",
            )


@pytest.mark.rule("C14", "C1", "C2", "L3")
async def test_validation_is_eager_and_secrets_are_redacted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad_tokens: list[Any] = [
        "",
        "   ",
        " secret-lead",
        "secret-trail ",
        "\tsecret-tab",
        "secret\nline2",
        "secret\r\nX-Injected: 1",
        "secret\x00null",
        "secret\x7fdel",
        "secret-\u0100-unicode",
        b"secret-bytes",
        123456,
    ]

    async with S2("base-secret-token") as client:
        basin = client.basin(_BASIN)
        stream = basin.stream("my-stream", encryption_key=b"\xab" * 32)

        for bad in bad_tokens:
            for call, expected_prefix in (
                (lambda b=bad: client.with_access_token(b), "S2.with_access_token:"),
                (
                    lambda b=bad: client.basin(_BASIN, access_token=b),
                    f"S2.basin basin={_BASIN!r}:",
                ),
                (
                    lambda b=bad: basin.with_access_token(b),
                    f"S2Basin.with_access_token basin={_BASIN!r}:",
                ),
                (
                    lambda b=bad: basin.stream("my-stream", access_token=b),
                    f"S2Basin.stream basin={_BASIN!r} stream='my-stream':",
                ),
                (
                    lambda b=bad: stream.with_access_token(b),
                    f"S2Stream.with_access_token basin={_BASIN!r} stream='my-stream':",
                ),
            ):
                with pytest.raises(ValidationError) as exc:
                    call()
                assert exc.value.has_no_side_effects and not exc.value.is_retryable
                assert str(exc.value).startswith(expected_prefix)
                rendered = f"{exc.value} {exc.value!r}"
                assert "secret" not in rendered and "123456" not in rendered

        none_calls: tuple[Any, ...] = (
            lambda: client.with_access_token(None),  # type: ignore[arg-type]
            lambda: basin.with_access_token(None),  # type: ignore[arg-type]
            lambda: stream.with_access_token(None),  # type: ignore[arg-type]
        )
        for none_call in none_calls:
            with pytest.raises(ValidationError):
                none_call()

        secret_tok = "derived-top-secret-token-xyz"
        b64_enc = base64.b64encode(b"\xab" * 32).decode()
        for handle in (
            client.with_access_token(secret_tok),
            client.basin(_BASIN, access_token=secret_tok),
            basin.with_access_token(secret_tok),
            basin.stream("my-stream", access_token=secret_tok),
            stream.with_access_token(secret_tok),
        ):
            text = f"{handle!r} {handle!s}"
            assert secret_tok not in text
            assert "base-secret-token" not in text
            assert b64_enc not in text

    # Application-wide DEBUG logging across unary/read/append retries must not
    # emit tokens from either echoed proxy error bodies or client HPACK encoding.
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    retry_secret = "retry-log-secret-token-999"
    echo_known = json.dumps(
        {"code": "unavailable", "message": f"proxy echoed Bearer {retry_secret}"}
    ).encode()
    echo_unknown = json.dumps(
        {"code": f"proxy_{retry_secret}", "message": retry_secret}
    ).encode()
    async with MockServer() as server:
        ep = Endpoints.single(f"http://127.0.0.1:{server.port}")
        async with S2(
            "initial-secret-token-000",
            endpoints=ep,
            retry=Retry(
                max_attempts=2,
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
            ),
        ) as parent:
            derived = parent.basin(_BASIN).stream("s").with_access_token(retry_secret)

            async def fail_twice(coro: Coroutine[Any, Any, Any], body: bytes) -> None:
                task = asyncio.create_task(coro)
                for _ in range(2):
                    (await server.next_request()).respond(503, body)
                with pytest.raises(ServerError) as err:
                    await task
                assert retry_secret in err.value.message

            await fail_twice(derived.check_tail(), echo_unknown)
            rs = derived.read_session(start=SeqNum(0))
            await fail_twice(anext(rs), echo_known)

            ap = derived.append_session()
            ticket = await ap.submit(AppendInput([AppendRecord(b"x")]))
            for _ in range(2):
                (await server.next_request()).respond(503, echo_known)
            with pytest.raises(ServerError) as append_err:
                await ticket
            assert retry_secret in append_err.value.message
            with pytest.raises(ServerError):
                await ap.close()

    sdk_logs = "\n".join(
        r.getMessage() for r in caplog.records if r.name.startswith("s2_sdk")
    )
    hpack_logs = "\n".join(
        r.getMessage() for r in caplog.records if r.name.startswith("hpack")
    )
    assert retry_secret not in sdk_logs
    assert "initial-secret-token-000" not in sdk_logs
    assert "retrying request: error=ServerError(status=503)" in sdk_logs
    assert (
        "retrying read session: error=ServerError(status=503, code='unavailable')"
        in sdk_logs
    )
    assert (
        "retrying append session: error=ServerError(status=503, code='unavailable')"
        in sdk_logs
    )
    assert "Adding b':method'" not in hpack_logs
    assert "Adding b'authorization'" not in hpack_logs
    assert (
        sum(
            1
            for r in caplog.records
            if r.name == "hpack.hpack" and r.msg == "Encoded header block to %s"
        )
        == 6
    )


@pytest.mark.rule("C14", "C12")
@pytest.mark.parametrize("close_target", ["derived", "parent"])
async def test_shared_close_lifecycle_aborts_and_blocks_all_handles(
    close_target: str,
) -> None:
    async with MockServer() as server:
        ep = Endpoints.single(f"http://127.0.0.1:{server.port}")
        parent = S2("parent-token", endpoints=ep, retry=Retry(max_attempts=1))
        derived_client = parent.with_access_token("client-token")
        parent_basin = parent.basin(_BASIN)
        derived_basin = parent_basin.with_access_token("basin-token")
        parent_stream = parent_basin.stream("s")
        derived_stream = parent_stream.with_access_token("stream-token")

        inflight_parent = asyncio.create_task(parent.list_basins())
        await server.next_request()
        inflight_derived = asyncio.create_task(derived_client.list_basins())
        await server.next_request()
        read_pull = asyncio.create_task(
            anext(derived_stream.read_session(start=SeqNum(0)))
        )
        await server.next_request()
        append_sess = derived_stream.append_session()
        append_ticket = await append_sess.submit(AppendInput([AppendRecord(b"x")]))
        await server.next_request()

        closer, other = (
            (derived_client, parent)
            if close_target == "derived"
            else (parent, derived_client)
        )
        await closer.close()
        await closer.close()
        await other.close()

        for task in (inflight_parent, inflight_derived, read_pull):
            with pytest.raises(AbortedError) as exc:
                await task
            assert exc.value.__cause__ is None
        with pytest.raises(AbortedError):
            await append_ticket
        with pytest.raises(AbortedError):
            await append_sess.close()

        for coro_fn in (
            parent.list_basins,
            derived_client.list_basins,
            parent_basin.list_streams,
            derived_basin.list_streams,
            parent_stream.check_tail,
            derived_stream.check_tail,
        ):
            with pytest.raises(ClientClosedError):
                await coro_fn()

        for stream_handle in (parent_stream, derived_stream):
            for open_fn in (
                stream_handle.append_session,
                stream_handle.producer,
                lambda s=stream_handle: s.read_session(start=SeqNum(0)),
                lambda s=stream_handle: s.read_batch_session(start=SeqNum(0)),
            ):
                with pytest.raises(ClientClosedError):
                    open_fn()

        # Deriving from a closed handle validates tokens first; valid ones bind to closed pool.
        for bad_call in (
            lambda: parent.with_access_token("bad\ntok"),
            lambda: parent_basin.with_access_token("bad\ntok"),
            lambda: parent_stream.with_access_token("bad\ntok"),
            lambda: parent.basin(_BASIN, access_token="bad\ntok"),
            lambda: parent_basin.stream("s", access_token="bad\ntok"),
        ):
            with pytest.raises(ValidationError):
                bad_call()

        with pytest.raises(ClientClosedError):
            await parent.with_access_token("post-close-client").list_basins()
        with pytest.raises(ClientClosedError):
            await parent_basin.with_access_token("post-close-basin").list_streams()
        post_stream = parent_stream.with_access_token("post-close-stream")
        with pytest.raises(ClientClosedError):
            await post_stream.check_tail()
        with pytest.raises(ClientClosedError):
            post_stream.append_session()
