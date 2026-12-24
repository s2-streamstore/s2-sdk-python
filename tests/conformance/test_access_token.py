"""Conformance tests for SDK specification rule C14 (Access token overrides)."""

import asyncio
import base64
import json
import logging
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
from tests.conformance._mock_server import MockServer

_BASIN = "my-basin-1"
_TAIL = json.dumps({"tail": {"seq_num": 0, "timestamp": 0}}).encode()
_EMPTY_BASINS = b'{"basins":[],"has_more":false}'
_EMPTY_STREAMS = b'{"streams":[],"has_more":false}'
_EMPTY_METRICS = b'{"values":[]}'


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


@pytest.mark.rule("C14", "C13")
async def test_shared_connection_serves_distinct_tokens_across_handles_and_sessions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="s2_sdk")
    tokens = {
        "parent": "tok-parent-secret-01",
        "client": "tok-client-secret-02",
        "basin": "tok-basin-secret-03",
        "direct_basin": "tok-direct-basin-secret-04",
        "stream": "tok-stream-secret-05",
        "direct_stream": "tok-direct-stream-secret-06",
    }

    async with MockServer() as server:
        ep = Endpoints.single(f"http://127.0.0.1:{server.port}")
        async with S2(
            tokens["parent"],
            endpoints=ep,
            compression=Compression.GZIP,
            retry=Retry(max_attempts=1),
        ) as parent:
            derived_client = parent.with_access_token(tokens["client"])
            parent_basin = parent.basin(_BASIN)
            derived_basin = parent_basin.with_access_token(tokens["basin"])
            direct_basin = parent.basin(_BASIN, access_token=tokens["direct_basin"])
            child_basin = derived_client.basin(_BASIN)

            parent_stream = parent_basin.stream("s")
            derived_stream = parent_stream.with_access_token(tokens["stream"])
            direct_stream = parent_basin.stream(
                "s", access_token=tokens["direct_stream"]
            )
            child_stream = derived_basin.stream("s")
            grandchild_stream = child_basin.stream("s")

            # Account-level unary calls on parent and derived client.
            for coro, expected_token, body in (
                (parent.list_basins(), tokens["parent"], _EMPTY_BASINS),
                (derived_client.list_basins(), tokens["client"], _EMPTY_BASINS),
                (
                    derived_client.basin_metrics(_BASIN, set=BasinMetricSet.STORAGE),
                    tokens["client"],
                    _EMPTY_METRICS,
                ),
            ):
                task = asyncio.create_task(coro)
                req = await server.next_request()
                assert req.headers.get("authorization") == f"Bearer {expected_token}"
                assert "s2-basin" not in req.headers
                assert req.headers.get("accept-encoding") == "gzip"
                req.respond(200, body, headers={"content-type": "application/json"})
                await task

            # Basin-level unary calls across parent, with_access_token, basin(access_token=...), and transitive child.
            for basin_handle, expected_token in (
                (parent_basin, tokens["parent"]),
                (derived_basin, tokens["basin"]),
                (direct_basin, tokens["direct_basin"]),
                (child_basin, tokens["client"]),
            ):
                task = asyncio.create_task(basin_handle.list_streams())
                req = await server.next_request()
                assert req.headers.get("authorization") == f"Bearer {expected_token}"
                assert req.headers.get("s2-basin") == _BASIN
                assert req.headers.get("accept-encoding") == "gzip"
                req.respond(
                    200, _EMPTY_STREAMS, headers={"content-type": "application/json"}
                )
                await task

            # Stream-level unary calls across derived, direct, transitive, and parent handles.
            for stream_call, expected_token, body in (
                (derived_stream.check_tail(), tokens["stream"], _TAIL),
                (
                    direct_stream.append(AppendInput([AppendRecord(b"x")])),
                    tokens["direct_stream"],
                    _ack_bytes(0),
                ),
                (child_stream.read(start=SeqNum(0)), tokens["basin"], b""),
                (grandchild_stream.check_tail(), tokens["client"], _TAIL),
                (parent_stream.check_tail(), tokens["parent"], _TAIL),
            ):
                task = asyncio.create_task(stream_call)
                req = await server.next_request()
                assert req.headers.get("authorization") == f"Bearer {expected_token}"
                assert req.headers.get("s2-basin") == _BASIN
                assert req.headers.get("accept-encoding") == "gzip"
                req.respond(200, body)
                await task

            # Multiplexed read, read-batch, append, and producer sessions on the same connection.
            read_sess = derived_stream.read_session(start=SeqNum(0), count=1)
            read_task = asyncio.create_task(anext(read_sess))
            req_read = await server.next_request()
            assert req_read.headers.get("authorization") == f"Bearer {tokens['stream']}"
            assert req_read.headers.get("s2-basin") == _BASIN
            assert req_read.headers.get("accept-encoding") == "gzip"

            batch_sess = child_stream.read_batch_session(start=SeqNum(0), count=1)
            batch_task = asyncio.create_task(anext(batch_sess))
            req_batch = await server.next_request()
            assert req_batch.headers.get("authorization") == f"Bearer {tokens['basin']}"
            assert req_batch.headers.get("s2-basin") == _BASIN

            append_sess = derived_stream.append_session()
            ticket = await append_sess.submit(AppendInput([AppendRecord(b"a")]))
            req_append = await server.next_request()
            assert (
                req_append.headers.get("authorization") == f"Bearer {tokens['stream']}"
            )
            assert req_append.headers.get("s2-basin") == _BASIN

            producer = grandchild_stream.producer(
                batching=Batching(linger=timedelta(0))
            )
            rec_ticket = await producer.submit(AppendRecord(b"p"))
            req_prod = await server.next_request()
            assert req_prod.headers.get("authorization") == f"Bearer {tokens['client']}"
            assert req_prod.headers.get("s2-basin") == _BASIN

            # Complete all four concurrent sessions.
            req_read.respond(200)
            req_read.send(_read_batch_frame(0, b"r0"), end=True)
            assert (await read_task).body == b"r0"
            await read_sess.close()

            req_batch.respond(200)
            req_batch.send(_read_batch_frame(0, b"b0"), end=True)
            assert (await batch_task).records[0].body == b"b0"
            await batch_sess.close()

            req_append.respond(200)
            await req_append.inputs.get()
            req_append.send_ack(_ack_step(0))
            assert (await ticket).start.seq_num == 0
            await append_sess.close()

            req_prod.respond(200)
            await req_prod.inputs.get()
            req_prod.send_ack(_ack_step(0))
            assert (await rec_ticket).seq_num == 0
            await producer.close()

            # One pooled HTTP/2 connection served every token, call, and session.
            assert len(server.connections) == 1

    for secret in tokens.values():
        assert secret not in caplog.text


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

            # Start in-flight unary calls before deriving any token overrides.
            inflight_acct = asyncio.create_task(parent.list_basins())
            req_acct_1 = await server.next_request()
            assert req_acct_1.headers.get("authorization") == "Bearer parent-token"

            inflight_tail = asyncio.create_task(parent_stream.check_tail())
            req_tail_1 = await server.next_request()
            assert req_tail_1.headers.get("authorization") == "Bearer parent-token"

            # Open sessions before deriving overrides (lazy read + idle append).
            opened_read = parent_stream.read_session(start=SeqNum(0), count=1)
            opened_append = parent_stream.append_session()

            # Derive siblings across client, basin, and stream handles.
            _ = parent.with_access_token("derived-client-token")
            _ = parent.basin(_BASIN, access_token="one-off-basin-token")
            _ = parent_basin.with_access_token("derived-basin-token")
            sib_a = parent_stream.with_access_token("sibling-a-token")
            sib_b = parent_stream.with_access_token("sibling-b-token")

            # Siblings authenticate independently while parent calls remain in flight.
            call_a = asyncio.create_task(sib_a.check_tail())
            req_a = await server.next_request()
            call_b = asyncio.create_task(sib_b.check_tail())
            req_b = await server.next_request()
            assert req_a.headers.get("authorization") == "Bearer sibling-a-token"
            assert req_b.headers.get("authorization") == "Bearer sibling-b-token"
            req_a.respond(200, _TAIL)
            req_b.respond(200, _TAIL)
            await asyncio.gather(call_a, call_b)

            # Retry the in-flight parent calls: attempt 2 still uses parent-token.
            req_acct_1.respond(503, b'{"code":"unavailable","message":"busy"}')
            req_acct_2 = await server.next_request()
            assert req_acct_2.headers.get("s2-attempt") == "2"
            assert req_acct_2.headers.get("authorization") == "Bearer parent-token"
            req_acct_2.respond(
                200, _EMPTY_BASINS, headers={"content-type": "application/json"}
            )
            await inflight_acct

            req_tail_1.respond(503, b'{"code":"unavailable","message":"busy"}')
            req_tail_2 = await server.next_request()
            assert req_tail_2.headers.get("s2-attempt") == "2"
            assert req_tail_2.headers.get("authorization") == "Bearer parent-token"
            req_tail_2.respond(200, _TAIL)
            await inflight_tail

            # Already-opened read session keeps parent-token on initial connect AND retry.
            read_task = asyncio.create_task(anext(opened_read))
            req_r1 = await server.next_request()
            assert req_r1.headers.get("authorization") == "Bearer parent-token"
            req_r1.respond(503, b'{"code":"unavailable","message":"busy"}')
            req_r2 = await server.next_request()
            assert req_r2.headers.get("s2-attempt") == "2"
            assert req_r2.headers.get("authorization") == "Bearer parent-token"
            req_r2.respond(200)
            req_r2.send(_read_batch_frame(0, b"kept"), end=True)
            assert (await read_task).body == b"kept"
            await opened_read.close()

            # Already-opened append session keeps parent-token on initial connect AND retry.
            ticket = await opened_append.submit(AppendInput([AppendRecord(b"k")]))
            req_p1 = await server.next_request()
            assert req_p1.headers.get("authorization") == "Bearer parent-token"
            req_p1.respond(503, b'{"code":"unavailable","message":"busy"}')
            req_p2 = await server.next_request()
            assert req_p2.headers.get("s2-attempt") == "2"
            assert req_p2.headers.get("authorization") == "Bearer parent-token"
            req_p2.respond(200)
            await req_p2.inputs.get()
            req_p2.send_ack(_ack_step(0))
            assert (await ticket).start.seq_num == 0
            await opened_append.close()

            # parent.basin(_BASIN, access_token=...) did not pollute parent's cached basin client.
            fresh_parent_basin = parent.basin(_BASIN)
            task = asyncio.create_task(fresh_parent_basin.list_streams())
            req = await server.next_request()
            assert req.headers.get("authorization") == "Bearer parent-token"
            req.respond(
                200, _EMPTY_STREAMS, headers={"content-type": "application/json"}
            )
            await task

            assert len(server.connections) == 1


@pytest.mark.rule("C14", "C4", "C10", "C13", "T11")
async def test_inherits_encryption_key_stream_config_retry_timeout_endpoints_and_snapshots() -> (
    None
):
    parent_events: list[RetryEvent] = []
    basin_events: list[RetryEvent] = []
    raw_key_1 = b"\x01" * 32
    raw_key_2 = b"\x02" * 32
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

            # Read preserves encryption_key and stream_config alongside overridden token.
            t_read = asyncio.create_task(tok_stream.read(start=SeqNum(0)))
            req = await server.next_request()
            assert req.headers.get("authorization") == "Bearer snapshotted-token"
            assert req.headers.get("s2-encryption-key") == b64_key_1
            assert json.loads(req.headers["s2-stream-config"]) == {
                "retention_policy": {"age": 60}
            }
            req.respond(200, b"")
            await t_read

            # check_tail preserves stream_config and omits encryption_key (C4).
            t_tail = asyncio.create_task(tok_stream.check_tail())
            req = await server.next_request()
            assert req.headers.get("authorization") == "Bearer snapshotted-token"
            assert "s2-encryption-key" not in req.headers
            assert json.loads(req.headers["s2-stream-config"]) == {
                "retention_policy": {"age": 60}
            }
            req.respond(200, _TAIL)
            await t_tail

            # Sessions opened from tok_stream preserve encryption_key and stream_config.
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
            t_rekeyed = asyncio.create_task(rekeyed.read(start=SeqNum(0)))
            req = await server.next_request()
            assert req.headers.get("authorization") == "Bearer snapshotted-token"
            assert req.headers.get("s2-encryption-key") == b64_key_2
            assert "s2-stream-config" not in req.headers
            req.respond(200, b"")
            await t_rekeyed

            # Snapshot basin name even if passed as a str subclass with mutating strip() (C10/C14).
            class _MutableBasin(str):
                calls: int

                def __new__(cls, initial: str) -> "_MutableBasin":
                    obj = super().__new__(cls, initial)
                    obj.calls = 0
                    return obj

                def strip(self, chars: str | None = None) -> str:
                    self.calls += 1
                    return "other-basin-9" if self.calls > 1 else str.__str__(self)

            weird_basin = parent.basin(_MutableBasin(_BASIN)).with_access_token(
                "basin-override-tok"
            )
            t_weird = asyncio.create_task(weird_basin.list_streams())
            req = await server.next_request()
            assert req.headers.get("authorization") == "Bearer basin-override-tok"
            assert req.headers.get("s2-basin") == _BASIN
            req.respond(
                200, _EMPTY_STREAMS, headers={"content-type": "application/json"}
            )
            await t_weird

            # Retry configuration (max_attempts=3, basin_events) is inherited from parent handle.
            t_retry = asyncio.create_task(tok_stream.check_tail())
            for expected_attempt in ("1", "2"):
                req = await server.next_request()
                assert req.headers.get("authorization") == "Bearer snapshotted-token"
                assert req.headers.get("s2-attempt") == expected_attempt
                req.respond(503, b'{"code":"unavailable","message":"busy"}')
            req = await server.next_request()
            assert req.headers.get("authorization") == "Bearer snapshotted-token"
            assert req.headers.get("s2-attempt") == "3"
            req.respond(200, _TAIL)
            await t_retry
            assert len(basin_events) == 2
            assert parent_events == []

            # request_timeout (150 ms) is inherited on derived handles.
            fast_fail = tok_stream.with_retry(max_attempts=1)
            t_timeout = asyncio.create_task(fast_fail.check_tail())
            req = await server.next_request()
            assert req.headers.get("authorization") == "Bearer snapshotted-token"
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(t_timeout, timeout=2.0)

    # Split {basin}. endpoints keep origin routing, omit s2-basin, and mark auth never-indexed.
    cloud_ep = Endpoints(
        account="https://a.example.test", basin="https://{basin}.b.example.test"
    )
    async with S2("cloud-parent", endpoints=cloud_ep) as cloud:
        c2 = cloud.with_access_token("cloud-client")
        b1 = cloud.basin(_BASIN).with_access_token("cloud-basin")
        b2 = cloud.basin(_BASIN, access_token="cloud-basin-opt")
        s1 = b1.stream("s").with_access_token("cloud-stream")
        s2 = b1.stream("s", access_token="cloud-stream-opt")

        assert c2._pool is cloud._pool
        assert b1._client._pool is cloud._pool
        assert b2._client._pool is cloud._pool
        assert s1._client._pool is cloud._pool
        assert s2._client._pool is cloud._pool
        assert c2._account_client._base_url == "https://a.example.test"

        for handle_client, expected_tok in (
            (c2._account_client, "cloud-client"),
            (b1._client, "cloud-basin"),
            (b2._client, "cloud-basin-opt"),
            (s1._client, "cloud-stream"),
            (s2._client, "cloud-stream-opt"),
        ):
            if handle_client is not c2._account_client:
                assert handle_client._base_url == f"https://{_BASIN}.b.example.test"
            headers = handle_client._build_headers("GET", "/v1/test")
            by_name = {h[0]: h for h in headers}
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
    caplog.set_level(logging.DEBUG, logger="s2_sdk")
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
                assert exc.value.has_no_side_effects is True
                assert exc.value.is_retryable is False
                rendered = f"{exc.value} {exc.value!r}"
                assert str(exc.value).startswith(expected_prefix)
                assert "secret" not in rendered
                assert "123456" not in rendered

        # None is rejected by with_access_token (unlike optional basin/stream access_token=None).
        none_calls: tuple[Any, ...] = (
            lambda: client.with_access_token(None),  # type: ignore[arg-type]
            lambda: basin.with_access_token(None),  # type: ignore[arg-type]
            lambda: stream.with_access_token(None),  # type: ignore[arg-type]
        )
        for none_call in none_calls:
            with pytest.raises(ValidationError):
                none_call()

        # L3 redaction on repr/str of every derived handle.
        secret_tok = "derived-top-secret-token-xyz"
        b64_enc = base64.b64encode(b"\xab" * 32).decode()
        handles = (
            client.with_access_token(secret_tok),
            client.basin(_BASIN, access_token=secret_tok),
            basin.with_access_token(secret_tok),
            basin.stream("my-stream", access_token=secret_tok),
            stream.with_access_token(secret_tok),
        )
        for handle in handles:
            text = f"{handle!r} {handle!s}"
            assert secret_tok not in text
            assert "base-secret-token" not in text
            assert b64_enc not in text

    # Trigger application-wide DEBUG logging across retries (unary, read session,
    # append session) when a proxy echoes the token in an error body (L3/E2).
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    retry_secret = "retry-log-secret-token-999"
    echo_body = json.dumps(
        {"code": "unavailable", "message": f"proxy echoed Bearer {retry_secret}"}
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

            # Unary retry & final error.
            task = asyncio.create_task(derived.check_tail())
            for _ in range(2):
                req = await server.next_request()
                req.respond(503, echo_body)
            with pytest.raises(ServerError) as unary_err:
                await task
            assert retry_secret in unary_err.value.message

            # Read session retry & final error.
            rs = derived.read_session(start=SeqNum(0))
            read_task = asyncio.create_task(anext(rs))
            for _ in range(2):
                req = await server.next_request()
                req.respond(503, echo_body)
            with pytest.raises(ServerError) as read_err:
                await read_task
            assert retry_secret in read_err.value.message

            # Append session retry & final error.
            ap = derived.append_session()
            ticket = await ap.submit(AppendInput([AppendRecord(b"x")]))
            for _ in range(2):
                req = await server.next_request()
                req.respond(503, echo_body)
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
    assert (
        "retrying request: error=ServerError(status=503, code='unavailable')"
        in sdk_logs
    )
    assert (
        "retrying read session: error=ServerError(status=503, code='unavailable')"
        in sdk_logs
    )
    assert (
        "retrying append session: error=ServerError(status=503, code='unavailable')"
        in sdk_logs
    )
    # Client-side HPACK encoding emits nothing; only MockServer's 6 response
    # blocks are encoded in-process.
    assert "Adding b':method'" not in hpack_logs
    assert "Adding b'authorization'" not in hpack_logs
    encoded_blocks = [
        r
        for r in caplog.records
        if r.name == "hpack.hpack" and r.msg == "Encoded header block to %s"
    ]
    assert len(encoded_blocks) == 6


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
        direct_basin = parent.basin(_BASIN, access_token="direct-basin-token")
        parent_stream = parent_basin.stream("s")
        derived_stream = parent_stream.with_access_token("stream-token")
        direct_stream = parent_basin.stream("s", access_token="direct-stream-token")

        # Put unary calls and sessions in flight on both parent and derived handles.
        inflight_parent = asyncio.create_task(parent.list_basins())
        await server.next_request()
        inflight_derived = asyncio.create_task(derived_client.list_basins())
        await server.next_request()

        read_sess = derived_stream.read_session(start=SeqNum(0))
        read_pull = asyncio.create_task(anext(read_sess))
        await server.next_request()

        append_sess = derived_stream.append_session()
        append_ticket = await append_sess.submit(AppendInput([AppendRecord(b"x")]))
        await server.next_request()

        assert len(server.connections) == 1

        # Close either the derived client or the parent client; both close the shared lifecycle.
        closer = derived_client if close_target == "derived" else parent
        other = parent if close_target == "derived" else derived_client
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

        # Operations and session opens on parent and every derived handle fail with ClientClosedError.
        for coro_fn in (
            parent.list_basins,
            derived_client.list_basins,
            parent_basin.list_streams,
            derived_basin.list_streams,
            direct_basin.list_streams,
            parent_stream.check_tail,
            derived_stream.check_tail,
            direct_stream.check_tail,
        ):
            with pytest.raises(ClientClosedError):
                await coro_fn()

        for stream_handle in (parent_stream, derived_stream, direct_stream):
            for open_fn in (
                stream_handle.append_session,
                stream_handle.producer,
                lambda s=stream_handle: s.read_session(start=SeqNum(0)),
                lambda s=stream_handle: s.read_batch_session(start=SeqNum(0)),
            ):
                with pytest.raises(ClientClosedError):
                    open_fn()

        # Deriving from a closed handle still validates tokens first, and valid
        # derivations bind to the closed lifecycle.
        for bad_call in (
            lambda: parent.with_access_token("bad\ntok"),
            lambda: derived_client.with_access_token(""),
            lambda: parent_basin.with_access_token("bad\ntok"),
            lambda: parent_stream.with_access_token("bad\ntok"),
            lambda: parent.basin(_BASIN, access_token="bad\ntok"),
            lambda: parent_basin.stream("s", access_token="bad\ntok"),
        ):
            with pytest.raises(ValidationError):
                bad_call()

        post_client = parent.with_access_token("post-close-client")
        post_basin = parent_basin.with_access_token("post-close-basin")
        post_stream = parent_stream.with_access_token("post-close-stream")
        with pytest.raises(ClientClosedError):
            await post_client.list_basins()
        with pytest.raises(ClientClosedError):
            await post_basin.list_streams()
        with pytest.raises(ClientClosedError):
            await post_stream.check_tail()
        with pytest.raises(ClientClosedError):
            post_stream.append_session()
