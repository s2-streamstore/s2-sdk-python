"""Conformance tests for monotonic timing callbacks (A10, R11, C13, T7c, T11, A1, R3)."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import time
import warnings
import weakref
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest

import s2_sdk._append_session as append_session_mod
import s2_sdk._generated.s2.v1.s2_pb2 as pb
from s2_sdk import (
    S2,
    AbortedError,
    AppendInput,
    AppendRecord,
    AppendRetryPolicy,
    AppendTimingEvent,
    Batching,
    ClientClosedError,
    Compression,
    Endpoints,
    ProtocolError,
    ReadBatch,
    ReadTimingEvent,
    RecordEvent,
    RecordTiming,
    Retry,
    RetryEvent,
    SeqNum,
    SessionClosedError,
    StreamConfig,
    Timeout,
    Timing,
    ValidationError,
    metered_bytes,
)
from s2_sdk._client import _H2Connection
from s2_sdk._s2s._protocol import Message, frame_message
from tests.conformance._mock_server import MockServer

_BASIN = "my-basin-1"
_STREAM = "my-stream"
_BUSY_503 = b'{"code":"unavailable","message":"busy"}'
_U64_MAX = (1 << 64) - 1


def _ack_bytes(start: int, count: int = 1, *, tail: int | None = None) -> bytes:
    end = start + count
    tail_seq = end if tail is None else tail
    return pb.AppendAck(
        start=pb.StreamPosition(seq_num=start, timestamp=100),
        end=pb.StreamPosition(seq_num=end, timestamp=100),
        tail=pb.StreamPosition(seq_num=tail_seq, timestamp=100),
    ).SerializeToString()


def _ack_step(
    start: int,
    count: int = 1,
    *,
    tail: int | None = None,
    reconnect_advised: bool = False,
) -> dict[str, Any]:
    end = start + count
    tail_seq = end if tail is None else tail
    return {
        "start": {"seq_num": start, "timestamp": 100},
        "end": {"seq_num": end, "timestamp": 100},
        "tail": {"seq_num": tail_seq, "timestamp": 100},
        "reconnect_advised": reconnect_advised,
    }


def _read_batch_bytes(
    seq_nums: list[int],
    *,
    body: bytes = b"payload",
    tail: int | None = None,
) -> bytes:
    batch = pb.ReadBatch()
    for seq in seq_nums:
        rec = batch.records.add()
        rec.seq_num = seq
        rec.timestamp = 100
        rec.body = body
    if tail is not None:
        batch.tail.seq_num = tail
        batch.tail.timestamp = 100
    return batch.SerializeToString()


def _read_frame(
    seq_nums: list[int],
    *,
    body: bytes = b"payload",
    tail: int | None = None,
    reconnect_advised: bool = False,
) -> bytes:
    return frame_message(
        Message(
            _read_batch_bytes(seq_nums, body=body, tail=tail),
            terminal=False,
            compression=Compression.NONE,
            reconnect_advised=reconnect_advised,
        )
    )


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 5.0,
    interval: float = 0.005,
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(interval)


def _client(
    server: MockServer,
    *,
    timing: Timing | None = None,
    retry: Retry | None = None,
    timeout: Timeout | None = None,
) -> S2:
    return S2(
        "token",
        endpoints=Endpoints.single(f"http://127.0.0.1:{server.port}"),
        retry=retry
        or Retry(
            max_attempts=3,
            min_base_delay=timedelta(0),
            max_base_delay=timedelta(0),
        ),
        timeout=timeout,
        timing=timing,
    )


class _SteppingClock:
    """Deterministic monotonic perf_counter replacement."""

    def __init__(self, start: float = 100.0, step: float = 1.0) -> None:
        self.value = start
        self.step = step
        self.calls = 0

    def __call__(self) -> float:
        self.calls += 1
        out = self.value
        self.value += self.step
        return out


@pytest.mark.rule("C2", "C10", "C12", "C13", "A10", "R11", "T11")
async def test_timing_validation_snapshotting_inheritance_and_suppression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def async_cb(_event: Any) -> None:
        return None

    class AsyncCallable:
        async def __call__(self, _event: Any) -> None:
            return None

    class FalsyCallable:
        def __init__(self) -> None:
            self.events: list[Any] = []

        def __bool__(self) -> bool:
            return False

        def __call__(self, event: Any) -> None:
            self.events.append(event)

    # Eager validation on client construction, from_env, and every with_timing().
    with pytest.raises(ValidationError):
        S2("token", timing="bad")  # type: ignore[arg-type]
    for bad in (
        123,
        async_cb,
        AsyncCallable(),
        functools.partial(async_cb),
        functools.partial(AsyncCallable()),
    ):
        with pytest.raises(ValidationError):
            S2("token", timing=Timing(on_append=bad))  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            S2("token", timing=Timing(on_read=bad))  # type: ignore[arg-type]
        monkeypatch.setenv("S2_ACCESS_TOKEN", "token")
        monkeypatch.delenv("S2_ACCOUNT_ENDPOINT", raising=False)
        monkeypatch.delenv("S2_BASIN_ENDPOINT", raising=False)
        with pytest.raises(ValidationError):
            S2.from_env(timing=Timing(on_append=bad))  # type: ignore[arg-type]

    parent_a: list[AppendTimingEvent] = []
    parent_r: list[ReadTimingEvent] = []
    child_a: list[AppendTimingEvent] = []
    falsy_r = FalsyCallable()

    async with MockServer() as server:
        # C10: Timing object is snapshotted at client construction.
        cfg = Timing(on_append=parent_a.append, on_read=parent_r.append)
        parent = _client(server, timing=cfg)
        cfg.on_append = child_a.append
        cfg.on_read = None

        basin = parent.basin(_BASIN)
        stream = basin.stream(_STREAM)

        for target in (parent, basin, stream):
            with pytest.raises(ValidationError):
                target.with_timing(on_append=async_cb)  # type: ignore[arg-type]
            with pytest.raises(ValidationError):
                target.with_timing(on_read=123)  # type: ignore[arg-type]

        # Derived handles inherit, replace (never chain), suppress with None,
        # preserve timing across with_access_token/with_retry on S2, S2Basin,
        # and S2Stream, and share the connection pool.
        derived_client = parent.with_timing(on_append=child_a.append)
        derived_basin = derived_client.basin(_BASIN).with_timing(on_read=falsy_r)
        preserved_stream = (
            derived_basin.stream(_STREAM)
            .with_access_token("other-token")
            .with_retry(max_attempts=2)
            .with_stream_config(StreamConfig(delete_on_empty_min_age=60))
            .with_encryption_key(b"\x02" * 32)
        )
        suppressed_stream = preserved_stream.with_timing(on_append=None, on_read=None)

        async def do_append(s: Any) -> None:
            task = asyncio.create_task(s.append(AppendInput([AppendRecord(b"x")])))
            req = await server.next_request()
            req.respond(200, _ack_bytes(0, 1))
            await task

        async def do_read(s: Any) -> None:
            task = asyncio.create_task(s.read(start=SeqNum(0)))
            req = await server.next_request()
            req.respond(200, _read_batch_bytes([0], tail=1))
            await task

        # Parent still uses its snapshotted callbacks (not mutated cfg).
        await do_append(stream)
        await do_read(stream)
        assert len(parent_a) == 1 and len(parent_r) == 1 and child_a == []

        # S2.with_access_token and S2.with_retry preserve timing.
        for derived_root in (
            parent.with_access_token("tok-2"),
            parent.with_retry(max_attempts=2),
        ):
            before_a, before_r = len(parent_a), len(parent_r)
            s = derived_root.basin(_BASIN).stream(_STREAM)
            await do_append(s)
            await do_read(s)
            assert len(parent_a) == before_a + 1 and len(parent_r) == before_r + 1

        # S2Basin.with_access_token and S2Basin.with_retry preserve timing.
        for derived_b in (
            basin.with_access_token("tok-3"),
            basin.with_retry(max_attempts=2),
        ):
            before_a, before_r = len(parent_a), len(parent_r)
            s = derived_b.stream(_STREAM)
            await do_append(s)
            await do_read(s)
            assert len(parent_a) == before_a + 1 and len(parent_r) == before_r + 1

        # Derived stream uses replaced on_append (not chained) and falsy on_read.
        before_parent_a, before_parent_r = len(parent_a), len(parent_r)
        await do_append(preserved_stream)
        await do_read(preserved_stream)
        assert len(parent_a) == before_parent_a and len(child_a) == 1
        assert len(parent_r) == before_parent_r and len(falsy_r.events) == 1

        # Suppressed stream emits neither callback.
        await do_append(suppressed_stream)
        await do_read(suppressed_stream)
        assert len(parent_a) == before_parent_a and len(child_a) == 1
        assert len(parent_r) == before_parent_r and len(falsy_r.events) == 1

        # All derived handles shared a single pooled HTTP/2 connection (C13).
        assert len(server.connections) == 1

        # Closing a derived client closes the shared pool for parent & siblings (C12).
        await derived_client.close()
        with pytest.raises(ClientClosedError):
            await stream.append(AppendInput([AppendRecord(b"x")]))


@pytest.mark.rule("A10", "R11", "C13")
async def test_disabled_or_suppressed_timing_reads_no_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _SteppingClock()
    monkeypatch.setattr(time, "perf_counter", clock)

    async with MockServer() as server:
        # 1. Unset timing on root client.
        unset_client = _client(server)
        # 2. Explicitly suppressed on a derived handle from a timing-enabled parent.
        enabled_parent = _client(
            server,
            timing=Timing(on_append=lambda _: None, on_read=lambda _: None),
        )
        suppressed_stream = (
            enabled_parent.basin(_BASIN)
            .stream(_STREAM)
            .with_timing(on_append=None, on_read=None)
        )

        for stream in (unset_client.basin(_BASIN).stream(_STREAM), suppressed_stream):
            # Unary append
            t = asyncio.create_task(stream.append(AppendInput([AppendRecord(b"a")])))
            req = await server.next_request()
            req.respond(200, _ack_bytes(0, 1))
            await t

            # AppendSession
            async with stream.append_session() as sess:
                ticket = await sess.submit(AppendInput([AppendRecord(b"b")]))
                req = await server.next_request()
                req.respond(200)
                await req.inputs.get()
                req.send_ack(_ack_step(0, 1))
                await ticket

            # Producer
            async with stream.producer(batching=Batching(linger=timedelta(0))) as prod:
                assert prod._lingering_timings is None
                pticket = await prod.submit(AppendRecord(b"c"))
                req = await server.next_request()
                req.respond(200)
                await req.inputs.get()
                assert prod._lingering_timings is None
                req.send_ack(_ack_step(0, 1))
                await pticket

            # Unary read
            t_read = asyncio.create_task(stream.read(start=SeqNum(0)))
            req = await server.next_request()
            req.respond(200, _read_batch_bytes([0], tail=1))
            await t_read

            # ReadSession
            async with stream.read_session(start=SeqNum(0), count=1) as rs:
                pull = asyncio.create_task(rs.__anext__())
                req = await server.next_request()
                req.respond(200)
                req.send(_read_frame([0], tail=1), end=True)
                await pull

            # ReadBatchSession
            async with stream.read_batch_session(start=SeqNum(0), count=1) as rbs:
                bpull = asyncio.create_task(rbs.__anext__())
                req = await server.next_request()
                req.respond(200)
                req.send(_read_frame([0], tail=1), end=True)
                await bpull

        assert clock.calls == 0

        # Independent suppression: on_append disabled, on_read enabled -> append reads 0 clocks.
        read_only_events: list[ReadTimingEvent] = []
        read_only_stream = (
            enabled_parent.basin(_BASIN)
            .stream(_STREAM)
            .with_timing(on_append=None, on_read=read_only_events.append)
        )
        t = asyncio.create_task(
            read_only_stream.append(AppendInput([AppendRecord(b"d")]))
        )
        req = await server.next_request()
        req.respond(200, _ack_bytes(0, 1))
        await t
        assert clock.calls == 0

        t_read = asyncio.create_task(read_only_stream.read(start=SeqNum(0)))
        req = await server.next_request()
        req.respond(200, _read_batch_bytes([0], tail=1))
        await t_read
        assert clock.calls == 1 and len(read_only_events) == 1

        await unset_client.close()
        await enabled_parent.close()


@pytest.mark.rule("A1", "A10", "T11")
async def test_unary_append_timing_retries_multi_frame_and_early_2xx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _SteppingClock(start=10.0, step=1.0)
    monkeypatch.setattr(time, "perf_counter", clock)

    h2_send_clock_at: list[float] = []
    orig_h2_send_data = _H2Connection.send_data

    def traced_h2_send_data(self: Any, *args: Any, **kwargs: Any) -> Any:
        # Clock value observed inside h2.send_data must already be past sent_at.
        h2_send_clock_at.append(clock.value)
        return orig_h2_send_data(self, *args, **kwargs)

    monkeypatch.setattr(_H2Connection, "send_data", traced_h2_send_data)

    append_events: list[AppendTimingEvent] = []
    retry_events: list[RetryEvent] = []

    def observe(event: AppendTimingEvent) -> None:
        append_events.append(event)
        # Mutating event.ack must not mutate the AppendAck returned to caller.
        event.ack.start.seq_num = 999999

    # 1. Pre-DATA 503 (zero window) excluded from send_attempts; post-DATA 503 counted;
    #    multi-frame DATA counts as a single send attempt.
    async with MockServer(initial_window_size=0, auto_ack_flow=False) as server:
        async with _client(
            server,
            timing=Timing(on_append=observe),
            retry=Retry(
                max_attempts=4,
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
                on_retry=retry_events.append,
            ),
        ) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            inp = AppendInput([AppendRecord(b"0123456789abcdef" * 4)])
            task = asyncio.create_task(stream.append(inp))

            # Attempt 1: window is 0 -> server sends 503 before any DATA is handed to h2.
            req1 = await server.next_request()
            assert req1.raw_body == b""
            req1.respond(503, _BUSY_503)

            # Attempt 2: grant partial window (16 bytes), receive first DATA, then send 503.
            req2 = await server.next_request()
            req2.conn.open_window(16, stream_id=req2.stream_id)
            await _wait_until(lambda: len(req2.raw_body) > 0)
            req2.respond(503, _BUSY_503)

            # Attempt 3: grant window in two chunks -> multi-frame upload still counts once.
            req3 = await server.next_request()
            req3.conn.open_window(16, stream_id=req3.stream_id)
            await _wait_until(lambda: len(req3.raw_body) >= 16)
            req3.conn.open_window(4096, stream_id=req3.stream_id)
            await _wait_until(lambda: req3._client_ended)
            req3.respond(200, _ack_bytes(7, 1))

            ack = await task
            assert ack.start.seq_num == 7  # unaffected by callback mutation
            assert len(append_events) == 1
            ev = append_events[0]
            assert ev.operation == "S2Stream.append"
            assert [(r.attempt, r.operation) for r in retry_events] == [
                (1, "S2Stream.append"),
                (2, "S2Stream.append"),
            ]
            assert (ev.basin, ev.stream) == (_BASIN, _STREAM)
            assert ev.num_records == 1
            assert ev.metered_bytes == metered_bytes(inp)
            assert ev.records is None
            assert ev.send_attempts == 2
            assert ev.submitted_at == ev.accepted_at
            assert ev.accepted_at < ev.first_sent_at < ev.sent_at < ev.acked_at
            # sent_at was captured strictly before h2.send_data() ran for the first chunk.
            assert ev.first_sent_at < h2_send_clock_at[0]

    # 2. Early 200 OK before any DATA is handed to h2 fails with ProtocolError (A1),
    #    on attempt 1, on attempt 2 after attempt 1 sent DATA, and with timing disabled.
    for with_timing in (True, False):
        events_early: list[AppendTimingEvent] = []
        async with MockServer(initial_window_size=0, auto_ack_flow=False) as server:
            async with _client(
                server,
                timing=Timing(on_append=events_early.append) if with_timing else None,
            ) as client:
                stream = client.basin(_BASIN).stream(_STREAM)

                # Attempt 1 early 200 before DATA.
                t1 = asyncio.create_task(
                    stream.append(AppendInput([AppendRecord(b"early-1")]))
                )
                r1 = await server.next_request()
                r1.respond(200, _ack_bytes(0, 1))
                with pytest.raises(ProtocolError):
                    await t1
                assert events_early == []

                # Attempt 1 sends DATA then fails with 503; attempt 2 gets early 200 before DATA.
                t2 = asyncio.create_task(
                    stream.append(AppendInput([AppendRecord(b"early-2")]))
                )
                r2a = await server.next_request()
                r2a.conn.open_window(1024, stream_id=r2a.stream_id)
                await _wait_until(lambda: r2a._client_ended)
                r2a.respond(503, _BUSY_503)

                r2b = await server.next_request()
                assert r2b.raw_body == b""
                r2b.respond(200, _ack_bytes(0, 1))
                with pytest.raises(ProtocolError):
                    await t2
                assert events_early == []


@pytest.mark.rule("A10", "T6b", "T7c", "T11")
async def test_append_session_timing_backpressure_t6b_and_t7c(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _SteppingClock(start=200.0, step=1.0)
    monkeypatch.setattr(time, "perf_counter", clock)

    # 1. Backpressure, T6b resend after progress (cumulative send_attempts across T5a),
    #    and isolated event.ack copy on sessions.
    events: list[AppendTimingEvent] = []
    retry_events: list[RetryEvent] = []

    def observe_and_mutate(ev: AppendTimingEvent) -> None:
        events.append(ev)
        ev.ack.start.seq_num = 888888

    async with MockServer() as server:
        async with _client(
            server,
            timing=Timing(on_append=observe_and_mutate),
            retry=Retry(
                max_attempts=3,
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
                on_retry=retry_events.append,
            ),
        ) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            # 600 KiB + 100 B fits inside 1 MiB; a second 600 KiB batch waits for batch 1's ack.
            big = AppendInput([AppendRecord(b"x" * (600 * 1024))])
            small = AppendInput([AppendRecord(b"y" * 100)])
            async with stream.append_session(max_unacked_bytes=1024 * 1024) as session:
                t1 = await session.submit(big)
                t2 = await session.submit(small)
                submit3 = asyncio.create_task(session.submit(big))
                await asyncio.sleep(0.01)
                assert not submit3.done()

                req1 = await server.next_request()
                req1.respond(200)
                await asyncio.wait_for(req1.inputs.get(), 5.0)
                await asyncio.wait_for(req1.inputs.get(), 5.0)

                req1.send_ack(_ack_step(0, 1))
                ack1 = await t1
                assert ack1.start.seq_num == 0
                last_ack = session.state().last_ack
                assert last_ack is not None and last_ack.start.seq_num == 0

                t3 = await submit3
                await asyncio.wait_for(req1.inputs.get(), 5.0)

                # Server drains (T6b) after progress while batches 2 and 3 are in flight.
                req1.send_error(
                    {"status": 503, "code": "server_draining", "message": "draining"}
                )

                # Attempt 2 resends batches 2 and 3 (planned handover, no retry event).
                req2 = await server.next_request()
                assert req2.headers.get("s2-attempt") == "1"
                req2.respond(200)
                await asyncio.wait_for(req2.inputs.get(), 5.0)
                await asyncio.wait_for(req2.inputs.get(), 5.0)

                # Trigger an ordinary retryable 503 to verify RetryEvent.operation matches.
                req2.send_error(
                    {"status": 503, "code": "unavailable", "message": "busy"}
                )

                req3 = await server.next_request()
                assert req3.headers.get("s2-attempt") == "2"
                req3.respond(200)
                await asyncio.wait_for(req3.inputs.get(), 5.0)
                await asyncio.wait_for(req3.inputs.get(), 5.0)
                req3.send_ack(_ack_step(1, 1))
                req3.send_ack(_ack_step(2, 1))
                assert (await t2).start.seq_num == 1
                assert (await t3).start.seq_num == 2

    assert len(events) == 3
    assert [e.ack.end.seq_num for e in events] == [1, 2, 3]
    assert all(e.operation == "AppendSession" for e in events)
    assert [(r.attempt, r.operation) for r in retry_events] == [(1, "AppendSession")]
    # Batch 1: uncontended, sent once.
    assert events[0].submitted_at == events[0].accepted_at
    assert events[0].send_attempts == 1
    assert events[0].first_sent_at == events[0].sent_at < events[0].acked_at
    # Batch 2: uncontended, sent on req1 + req2 (T6b) + req3 (retry) => 3 send attempts.
    assert events[1].submitted_at == events[1].accepted_at
    assert events[1].send_attempts == 3
    assert events[1].first_sent_at < events[1].sent_at < events[1].acked_at
    # Batch 3: waited for capacity => submitted_at < accepted_at; sent on all 3 attempts.
    assert events[2].submitted_at < events[2].accepted_at
    assert events[2].send_attempts == 3
    assert events[2].first_sent_at < events[2].sent_at < events[2].acked_at

    # 2. T7c: slow inline on_append (> request_timeout) with tiny pipelined batches
    #    must not cause a spurious ack timeout on batch 2.
    t7c_events: list[AppendTimingEvent] = []
    slept = False

    def slow_observer(ev: AppendTimingEvent) -> None:
        nonlocal slept
        t7c_events.append(ev)
        if not slept:
            slept = True
            time.sleep(0.22)

    async with MockServer() as server:
        async with _client(
            server,
            timing=Timing(on_append=slow_observer),
            retry=Retry(max_attempts=1),
            timeout=Timeout(request=timedelta(milliseconds=150)),
        ) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            async with stream.append_session() as session:
                t1 = await session.submit(AppendInput([AppendRecord(b"b1")]))
                t2 = await session.submit(AppendInput([AppendRecord(b"b2")]))
                req = await server.next_request()
                req.respond(200)
                await asyncio.wait_for(req.inputs.get(), 5.0)
                await asyncio.wait_for(req.inputs.get(), 5.0)
                req.send_ack(_ack_step(0, 1))
                await t1
                req.send_ack(_ack_step(1, 1))
                await t2

    assert [e.ack.start.seq_num for e in t7c_events] == [0, 1]


@pytest.mark.rule("A10", "T6a", "T10", "A6a", "A8c")
async def test_append_session_zero_window_advice_response_end_partial_frame_and_abort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _SteppingClock(start=300.0, step=1.0)
    monkeypatch.setattr(time, "perf_counter", clock)

    # 1a. T6a wake: batches 1 and 2 sent, batch 3 blocked at window == 0.
    #     Acking batch 1 with reconnect_advised=True while batch 2 is still in flight
    #     must wake the blocked sender and half-close req1 while window is STILL 0.
    events: list[AppendTimingEvent] = []
    async with MockServer(initial_window_size=0, auto_ack_flow=False) as server:
        async with _client(server, timing=Timing(on_append=events.append)) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            async with stream.append_session() as session:
                t1 = await session.submit(AppendInput([AppendRecord(b"aaaa")]))
                t2 = await session.submit(AppendInput([AppendRecord(b"bbbb")]))
                t3 = await session.submit(AppendInput([AppendRecord(b"cccc")]))

                req1 = await server.next_request()
                req1.respond(200)
                f12 = len(session._pending[0].encoded) + len(
                    session._pending[1].encoded
                )
                req1.conn.open_window(f12, stream_id=req1.stream_id)
                await asyncio.wait_for(req1.inputs.get(), 5.0)
                await asyncio.wait_for(req1.inputs.get(), 5.0)
                await asyncio.sleep(0.02)
                assert session._sent == 2

                # Ack batch 1 with reconnect_advised while batch 2 keeps req1 open and window == 0.
                req1.send_ack(_ack_step(0, 1, reconnect_advised=True))
                await t1
                # Without _wake_sender(), send_data stays parked on window_updated and never half-closes.
                await _wait_until(lambda: req1._client_ended)
                assert req1.inputs.empty()

                # Now ack batch 2 so req1 finishes and req2 sends batch 3 with send_attempts == 1.
                req1.send_ack(_ack_step(1, 1))
                await t2
                req2 = await server.next_request()
                req2.respond(200)
                req2.conn.open_window(4096, stream_id=req2.stream_id)
                got3 = await asyncio.wait_for(req2.inputs.get(), 5.0)
                assert got3.records[0].body == b"cccc"
                req2.send_ack(_ack_step(2, 1))
                await t3

    assert [e.send_attempts for e in events] == [1, 1, 1]
    assert events[2].first_sent_at == events[2].sent_at

    # 1b. T6a veto: same setup, except WINDOW_UPDATE arrives immediately after advised ack
    #     while batch 2 is still in flight. Batch 3 must NOT leak onto req1.
    events.clear()
    async with MockServer(initial_window_size=0, auto_ack_flow=False) as server:
        async with _client(server, timing=Timing(on_append=events.append)) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            async with stream.append_session() as session:
                t1 = await session.submit(AppendInput([AppendRecord(b"1111")]))
                t2 = await session.submit(AppendInput([AppendRecord(b"2222")]))
                t3 = await session.submit(AppendInput([AppendRecord(b"3333")]))

                req1 = await server.next_request()
                req1.respond(200)
                f12 = len(session._pending[0].encoded) + len(
                    session._pending[1].encoded
                )
                req1.conn.open_window(f12, stream_id=req1.stream_id)
                await asyncio.wait_for(req1.inputs.get(), 5.0)
                await asyncio.wait_for(req1.inputs.get(), 5.0)
                await asyncio.sleep(0.02)
                assert session._sent == 2

                # Send advised ack AND open window in the same flush while batch 2 is in flight.
                ack_msg = Message(
                    _ack_bytes(0, 1),
                    terminal=False,
                    compression=Compression.NONE,
                    reconnect_advised=True,
                )
                req1.conn.h2.send_data(
                    req1.stream_id, frame_message(ack_msg), end_stream=False
                )
                req1.conn.h2.increment_flow_control_window(
                    4096, stream_id=req1.stream_id
                )
                req1.conn.flush()
                await t1
                await _wait_until(lambda: req1._client_ended)
                assert req1.inputs.empty()

                req1.send_ack(_ack_step(1, 1))
                await t2
                req2 = await server.next_request()
                req2.respond(200)
                req2.conn.open_window(4096, stream_id=req2.stream_id)
                got3 = await asyncio.wait_for(req2.inputs.get(), 5.0)
                assert got3.records[0].body == b"3333"
                req2.send_ack(_ack_step(2, 1))
                await t3

    assert [e.send_attempts for e in events] == [1, 1, 1]

    # 1c. T6a last-in-flight advised ack: when the advised ack is the ONLY in-flight
    #     batch and the peer leaves its response open, the client must still half-close
    #     (END_STREAM) before resetting; when the peer already sent END_STREAM, skip it.
    for with_timing in (True, False):
        advised_events: list[AppendTimingEvent] = []
        async with MockServer() as server:
            async with _client(
                server,
                timing=Timing(on_append=advised_events.append) if with_timing else None,
            ) as client:
                stream = client.basin(_BASIN).stream(_STREAM)
                async with stream.append_session() as session:
                    t1 = await session.submit(AppendInput([AppendRecord(b"only-1")]))
                    req1 = await server.next_request()
                    req1.respond(200)
                    await asyncio.wait_for(req1.inputs.get(), 5.0)
                    # Peer leaves response open -> client half-closes on advised ack.
                    req1.send_ack(_ack_step(0, 1, reconnect_advised=True))
                    await t1
                    await asyncio.wait_for(req1.closed.wait(), 5.0)
                    assert req1._client_ended is True

                    t2 = await session.submit(AppendInput([AppendRecord(b"only-2")]))
                    req2 = await server.next_request()
                    req2.respond(200)
                    await asyncio.wait_for(req2.inputs.get(), 5.0)
                    req2.send_ack(_ack_step(1, 1))
                    await t2
        if with_timing:
            assert [e.send_attempts for e in advised_events] == [1, 1]

    # Peer sends advised ack + END_STREAM together -> client skips half-close.
    async with MockServer() as server:
        async with _client(server) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            async with stream.append_session() as session:
                t1 = await session.submit(AppendInput([AppendRecord(b"peer-eof")]))
                req1 = await server.next_request()
                req1.respond(200)
                await asyncio.wait_for(req1.inputs.get(), 5.0)
                ack_msg = Message(
                    _ack_bytes(0, 1),
                    terminal=False,
                    compression=Compression.NONE,
                    reconnect_advised=True,
                )
                req1.send(frame_message(ack_msg), end=True)
                await t1
                await asyncio.wait_for(req1.closed.wait(), 5.0)
                assert req1._client_ended is False

    # 2. Batch 2 partially written when batch 1 ack carries reconnect_advised:
    #    batch 2 finishes on attempt 1 (send_attempts == 1), batch 3 goes to attempt 2.
    events.clear()
    async with MockServer(initial_window_size=0, auto_ack_flow=False) as server:
        async with _client(server, timing=Timing(on_append=events.append)) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            async with stream.append_session() as session:
                t1 = await session.submit(AppendInput([AppendRecord(b"1111")]))
                t2 = await session.submit(AppendInput([AppendRecord(b"2" * 64)]))
                t3 = await session.submit(AppendInput([AppendRecord(b"3333")]))

                req1 = await server.next_request()
                req1.respond(200)
                f1 = len(session._pending[0].encoded)
                # Open window for all of batch 1 + 10 bytes (partial) of batch 2.
                req1.conn.open_window(f1 + 10, stream_id=req1.stream_id)
                await asyncio.wait_for(req1.inputs.get(), 5.0)
                await _wait_until(lambda: len(req1.raw_body) >= f1 + 10)
                assert session._sent == 2

                # Ack batch 1 with reconnect_advised=True; grant window to finish batch 2.
                req1.send_ack(_ack_step(0, 1, reconnect_advised=True))
                await t1
                req1.conn.open_window(4096, stream_id=req1.stream_id)
                got2 = await asyncio.wait_for(req1.inputs.get(), 5.0)
                assert got2.records[0].body == b"2" * 64
                req1.send_ack(_ack_step(1, 1))
                await t2

                # Batch 3 must be sent on req2, never req1.
                req2 = await server.next_request()
                assert req1.inputs.empty()
                req2.respond(200)
                req2.conn.open_window(4096, stream_id=req2.stream_id)
                got3 = await asyncio.wait_for(req2.inputs.get(), 5.0)
                assert got3.records[0].body == b"3333"
                req2.send_ack(_ack_step(2, 1))
                await t3

    assert [e.send_attempts for e in events] == [1, 1, 1]

    # 3. T10: END_STREAM + WINDOW_UPDATE sent together on zero-window request must NOT
    #    let an unsent batch transmit (safe under NO_SIDE_EFFECTS, send_attempts == 1)
    #    or let a partially sent batch advance further bytes.
    events.clear()
    async with MockServer(initial_window_size=0, auto_ack_flow=False) as server:
        async with _client(
            server,
            timing=Timing(on_append=events.append),
            retry=Retry(
                max_attempts=3,
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
                append_retry_policy=AppendRetryPolicy.NO_SIDE_EFFECTS,
            ),
        ) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            async with stream.append_session() as session:
                t1 = await session.submit(AppendInput([AppendRecord(b"unsent")]))
                req1 = await server.next_request()
                req1.respond(200)
                await asyncio.sleep(0.02)
                assert session._sent == 0

                # Send END_STREAM + WINDOW_UPDATE in the same flush.
                req1.conn.h2.send_data(req1.stream_id, b"", end_stream=True)
                req1.conn.h2.increment_flow_control_window(
                    4096, stream_id=req1.stream_id
                )
                req1.conn.flush()

                # Under NO_SIDE_EFFECTS, retry only happens if attempt 1 sent 0 bytes.
                req2 = await server.next_request()
                assert req1.raw_body == b""
                req2.respond(200)
                req2.conn.open_window(4096, stream_id=req2.stream_id)
                got = await asyncio.wait_for(req2.inputs.get(), 5.0)
                assert got.records[0].body == b"unsent"
                req2.send_ack(_ack_step(0, 1))
                await t1

    assert [e.send_attempts for e in events] == [1]

    # Partially sent batch stops immediately on END_STREAM + WINDOW_UPDATE.
    events.clear()
    async with MockServer(initial_window_size=0, auto_ack_flow=False) as server:
        async with _client(server, timing=Timing(on_append=events.append)) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            async with stream.append_session() as session:
                t1 = await session.submit(AppendInput([AppendRecord(b"p" * 64)]))
                req1 = await server.next_request()
                req1.respond(200)
                req1.conn.open_window(4, stream_id=req1.stream_id)
                await _wait_until(lambda: len(req1.raw_body) == 4)

                req1.conn.h2.send_data(req1.stream_id, b"", end_stream=True)
                req1.conn.h2.increment_flow_control_window(
                    4096, stream_id=req1.stream_id
                )
                req1.conn.flush()

                req2 = await server.next_request()
                assert len(req1.raw_body) == 4
                req2.respond(200)
                req2.conn.open_window(4096, stream_id=req2.stream_id)
                await asyncio.wait_for(req2.inputs.get(), 5.0)
                req2.send_ack(_ack_step(0, 1))
                await t1

    assert [e.send_attempts for e in events] == [2]

    # 3b. T10: parked sender (waiting for next batch after transmitting batch 1) must
    #     reset rather than send END_STREAM when the peer closes before acking batch 1.
    for with_timing in (True, False):
        parked_events: list[AppendTimingEvent] = []
        async with MockServer() as server:
            async with _client(
                server,
                timing=Timing(on_append=parked_events.append) if with_timing else None,
            ) as client:
                stream = client.basin(_BASIN).stream(_STREAM)
                async with stream.append_session() as session:
                    t1 = await session.submit(AppendInput([AppendRecord(b"parked")]))
                    req1 = await server.next_request()
                    req1.respond(200)
                    await asyncio.wait_for(req1.inputs.get(), 5.0)
                    # Sender is now parked waiting on _send_wake. Peer ends response cleanly
                    # without acking batch 1 -> client must reset, NOT send END_STREAM.
                    req1.send(b"", end=True)
                    await asyncio.wait_for(req1.closed.wait(), 5.0)
                    assert req1._client_ended is False

                    req2 = await server.next_request()
                    req2.respond(200)
                    await asyncio.wait_for(req2.inputs.get(), 5.0)
                    req2.send_ack(_ack_step(0, 1))
                    await t1
        if with_timing:
            assert [e.send_attempts for e in parked_events] == [2]

    # 3c. T10: invalid ack + WINDOW_UPDATE arriving together while batch 2 is blocked at
    #     window == 0 must stop via attempt.ended without transmitting batch 2.
    events.clear()
    async with MockServer(initial_window_size=0, auto_ack_flow=False) as server:
        async with _client(
            server,
            timing=Timing(on_append=events.append),
            retry=Retry(max_attempts=1),
        ) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            session = stream.append_session()
            t1 = await session.submit(AppendInput([AppendRecord(b"b1")]))
            t2 = await session.submit(AppendInput([AppendRecord(b"b2")]))
            req1 = await server.next_request()
            req1.respond(200)
            f1 = len(session._pending[0].encoded)
            req1.conn.open_window(f1, stream_id=req1.stream_id)
            await asyncio.wait_for(req1.inputs.get(), 5.0)
            await asyncio.sleep(0.02)
            assert session._sent == 1

            # Send invalid ack (wrong record count: covers 2 instead of 1) + WINDOW_UPDATE.
            bad_ack = Message(
                _ack_bytes(0, 2),
                terminal=False,
                compression=Compression.NONE,
            )
            req1.conn.h2.send_data(
                req1.stream_id, frame_message(bad_ack), end_stream=False
            )
            req1.conn.h2.increment_flow_control_window(4096, stream_id=req1.stream_id)
            req1.conn.flush()

            with pytest.raises(ProtocolError):
                await t1
            with pytest.raises(SessionClosedError) as exc_b2:
                await t2
            assert exc_b2.value.has_no_side_effects is True
            assert len(req1.raw_body) == f1
            assert req1._client_ended is False
            assert events == []

    # 4. Zero-window block followed by abort() before any DATA:
    #    batch settles as definite SessionClosedError (not AbortedError), no on_append.
    events.clear()
    async with MockServer(initial_window_size=0, auto_ack_flow=False) as server:
        async with _client(server, timing=Timing(on_append=events.append)) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            session = stream.append_session()
            ticket = await session.submit(AppendInput([AppendRecord(b"blocked")]))
            req = await server.next_request()
            req.respond(200)
            await asyncio.sleep(0.02)
            assert session._sent == 0
            session.abort()
            with pytest.raises(SessionClosedError) as exc_info:
                await ticket
            assert exc_info.value.has_no_side_effects is True
            assert isinstance(exc_info.value.failure, AbortedError)
            assert events == []


@pytest.mark.rule("A7", "A8a", "A8c", "A9", "A10")
async def test_append_session_reentrant_abort_close_and_flush_barrier() -> None:
    # 1. Final ack during close(): A9 state is "closed" inside on_append, ticket &
    #    eager close()/flush() do not settle until on_append returns; reentrant abort is a no-op.
    async with MockServer() as server:
        observed: list[dict[str, Any]] = []
        session_ref: list[Any] = []
        ticket_ref: list[Any] = []

        def on_append(ev: AppendTimingEvent) -> None:
            sess = session_ref[0]
            st = sess.state()
            close_coro = sess.close()
            flush_coro = sess.flush()
            close_done = False
            flush_done = False
            try:
                close_coro.send(None)
            except StopIteration:
                close_done = True
            finally:
                close_coro.close()
            try:
                flush_coro.send(None)
            except StopIteration:
                flush_done = True
            finally:
                flush_coro.close()
            observed.append(
                {
                    "status": st.status,
                    "acked": st.acked_batches,
                    "unacked": st.unacked_batches,
                    "ticket_done": ticket_ref[0]._ack_fut.done(),
                    "close_done": close_done,
                    "flush_done": flush_done,
                }
            )
            sess.abort()

        async with _client(server, timing=Timing(on_append=on_append)) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            session = stream.append_session()
            session_ref.append(session)
            ticket = await session.submit(AppendInput([AppendRecord(b"only")]))
            ticket_ref.append(ticket)
            close_task = asyncio.create_task(session.close())
            req = await server.next_request()
            req.respond(200)
            await asyncio.wait_for(req.inputs.get(), 5.0)
            req.send_ack(_ack_step(0, 1))
            await close_task
            ack = await ticket
            assert ack.start.seq_num == 0

        assert observed == [
            {
                "status": "closed",
                "acked": 1,
                "unacked": 0,
                "ticket_done": False,
                "close_done": False,
                "flush_done": False,
            }
        ]

    # 2. Reentrant abort() from on_append on batch 1 with batch 2 pending:
    #    batch 1's committed ack still succeeds, batch 2 fails, and eager close()/flush()
    #    still wait until on_append returns and batch 1 settles.
    async with MockServer() as server:
        callback_checks: list[dict[str, Any]] = []
        session_ref2: list[Any] = []
        ticket1_ref: list[Any] = []

        def on_append_abort(ev: AppendTimingEvent) -> None:
            sess = session_ref2[0]
            sess.abort()
            close_coro = sess.close()
            flush_coro = sess.flush()
            close_done = False
            flush_done = False
            try:
                close_coro.send(None)
            except (StopIteration, Exception):
                close_done = True
            finally:
                close_coro.close()
            try:
                flush_coro.send(None)
            except (StopIteration, Exception):
                flush_done = True
            finally:
                flush_coro.close()
            callback_checks.append(
                {
                    "status_after_abort": sess.state().status,
                    "ticket1_done": ticket1_ref[0]._ack_fut.done(),
                    "close_done": close_done,
                    "flush_done": flush_done,
                }
            )

        async with _client(server, timing=Timing(on_append=on_append_abort)) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            session = stream.append_session()
            session_ref2.append(session)
            t1 = await session.submit(AppendInput([AppendRecord(b"b1")]))
            t2 = await session.submit(AppendInput([AppendRecord(b"b2")]))
            ticket1_ref.append(t1)
            req = await server.next_request()
            req.respond(200)
            await asyncio.wait_for(req.inputs.get(), 5.0)
            await asyncio.wait_for(req.inputs.get(), 5.0)
            req.send_ack(_ack_step(0, 1))
            ack1 = await t1
            assert ack1.start.seq_num == 0
            with pytest.raises(AbortedError):
                await t2
            with pytest.raises(AbortedError):
                await session.close()
            with pytest.raises(AbortedError):
                await session.flush()

        assert callback_checks == [
            {
                "status_after_abort": "failed",
                "ticket1_done": False,
                "close_done": False,
                "flush_done": False,
            }
        ]

    # 3. A7 cut-point: flush() started eagerly during on_append (when nothing else is
    #    pending) covers only the committed batch; submitting another batch and aborting
    #    afterward must NOT fail that earlier flush().
    async with MockServer() as server:
        session_ref3: list[Any] = []
        early_flush: list[tuple[contextvars.Context, Any, asyncio.Future[Any]]] = []
        late_ticket: list[Any] = []

        def on_append_cutpoint(ev: AppendTimingEvent) -> None:
            sess = session_ref3[0]
            # Prime flush() synchronously inside its own context (matching 3.12 eager tasks)
            # before submitting batch 2 and aborting.
            flush_ctx = contextvars.copy_context()
            flush_coro = sess.flush()
            waiter = flush_ctx.run(flush_coro.send, None)
            early_flush.append((flush_ctx, flush_coro, waiter))
            # Submit batch 2 synchronously up to acceptance, then abort.
            sub_coro = sess.submit(AppendInput([AppendRecord(b"late")]))
            try:
                sub_coro.send(None)
            except StopIteration as stop:
                late_ticket.append(stop.value)
            else:
                sub_coro.close()
                raise AssertionError("uncontended submit should complete synchronously")
            sess.abort()

        async with _client(
            server, timing=Timing(on_append=on_append_cutpoint)
        ) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            session = stream.append_session()
            session_ref3.append(session)
            t1 = await session.submit(AppendInput([AppendRecord(b"b1")]))
            req = await server.next_request()
            req.respond(200)
            await asyncio.wait_for(req.inputs.get(), 5.0)
            req.send_ack(_ack_step(0, 1))
            assert (await t1).start.seq_num == 0
            # Resume the primed flush() after batch 1 settled; it covered only batch 1
            # and must complete cleanly (not raise AbortedError from late batch 2).
            flush_ctx, flush_coro, waiter = early_flush[0]
            await waiter
            with pytest.raises(StopIteration):
                flush_ctx.run(flush_coro.send, None)
            # Late batch 2 was dropped by abort().
            with pytest.raises(SessionClosedError):
                await late_ticket[0]


@pytest.mark.rule("A10", "A8c", "A9", "T11")
async def test_producer_timing_per_record_backpressure_and_reentrant_abort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _SteppingClock(start=500.0, step=1.0)
    monkeypatch.setattr(time, "perf_counter", clock)

    encode_clock_at: list[float] = []
    orig_encode_proto = append_session_mod._encode_proto

    def traced_encode_proto(*args: Any, **kwargs: Any) -> bytes:
        # Clock value when encoding starts must already be past batch submitted_at.
        encode_clock_at.append(clock.value)
        return orig_encode_proto(*args, **kwargs)

    monkeypatch.setattr("s2_sdk._producer._encode_proto", traced_encode_proto)

    events: list[AppendTimingEvent] = []
    retry_events: list[RetryEvent] = []

    async with MockServer() as server:
        async with _client(
            server,
            timing=Timing(on_append=events.append),
            retry=Retry(
                max_attempts=3,
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
                on_retry=retry_events.append,
            ),
        ) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            # max_batch_bytes=512 KiB, max_unacked_bytes=1 MiB (minimum 2x).
            half = 512 * 1024
            async with stream.producer(
                batching=Batching(
                    max_batch_records=2,
                    max_batch_bytes=half,
                    linger=timedelta(seconds=10),
                ),
                max_unacked_bytes=2 * half,
            ) as prod:
                # Batch 1: two 200 KiB records coalesce into 1 batch.
                r1 = await prod.submit(AppendRecord(b"a" * (200 * 1024)))
                r2 = await prod.submit(AppendRecord(b"b" * (200 * 1024)))
                # Batch 2: two 250 KiB records coalesce into 1 batch (total ~900 KiB unacked).
                r3 = await prod.submit(AppendRecord(b"c" * (250 * 1024)))
                r4 = await prod.submit(AppendRecord(b"d" * (250 * 1024)))
                # Record 5 (200 KiB) exceeds 1 MiB -> waits for backpressure.
                submit5 = asyncio.create_task(
                    prod.submit(AppendRecord(b"e" * (200 * 1024)))
                )
                await asyncio.sleep(0.01)
                assert not submit5.done()

                req1 = await server.next_request()
                req1.respond(503, _BUSY_503)

                req2 = await server.next_request()
                req2.respond(200)
                await asyncio.wait_for(req2.inputs.get(), 5.0)
                await asyncio.wait_for(req2.inputs.get(), 5.0)
                req2.send_ack(_ack_step(10, 2))
                ack1, ack2 = await r1, await r2
                assert (ack1.seq_num, ack2.seq_num) == (10, 11)

                r5 = await submit5
                req2.send_ack(_ack_step(12, 2))
                await r3
                await r4

                # Close flushes lingering record 5.
                close_task = asyncio.create_task(prod.close())
                await asyncio.wait_for(req2.inputs.get(), 5.0)
                req2.send_ack(_ack_step(14, 1))
                await close_task
                assert (await r5).seq_num == 14

    # Exactly 3 Producer events (never duplicated for owned AppendSession).
    assert len(events) == 3
    assert all(e.operation == "Producer" for e in events)
    assert [(r.attempt, r.operation) for r in retry_events] == [(1, "Producer")]
    # Producer captured batch submitted_at strictly before _encode_proto ran.
    for ev, enc_clock in zip(events, encode_clock_at, strict=True):
        assert ev.submitted_at < enc_clock

    ev1 = events[0]
    assert ev1.num_records == 2
    assert ev1.records is not None and len(ev1.records) == 2
    assert [r.seq_num for r in ev1.records] == [10, 11]
    for rec in ev1.records:
        assert isinstance(rec, RecordTiming)
        assert rec.submitted_at <= rec.accepted_at <= ev1.submitted_at
    assert (
        ev1.submitted_at
        == ev1.accepted_at
        <= ev1.first_sent_at
        <= ev1.sent_at
        <= ev1.acked_at
    )
    # Record 5 waited for capacity -> submitted_at < accepted_at.
    ev3 = events[2]
    assert ev3.records is not None and len(ev3.records) == 1
    assert ev3.records[0].seq_num == 14
    assert ev3.records[0].submitted_at < ev3.records[0].accepted_at <= ev3.submitted_at

    # Reentrant producer.abort() inside on_append (idle and with a lingering record).
    events.clear()
    async with MockServer() as server:
        prod_ref: list[Any] = []

        def abort_on_ack(ev: AppendTimingEvent) -> None:
            events.append(ev)
            prod_ref[0].abort()

        async with _client(server, timing=Timing(on_append=abort_on_ack)) as client:
            stream = client.basin(_BASIN).stream(_STREAM)

            # First: abort when nothing else is pending -> clean "closed" status.
            prod = stream.producer(
                batching=Batching(max_batch_records=1, linger=timedelta(seconds=10))
            )
            prod_ref.append(prod)
            t1 = await prod.submit(AppendRecord(b"first"))
            req = await server.next_request()
            req.respond(200)
            await asyncio.wait_for(req.inputs.get(), 5.0)
            req.send_ack(_ack_step(0, 1))
            assert (await t1).seq_num == 0
            assert prod.state().status == "closed"
            assert len(events) == 1

            # Second: abort while a lingering record is held -> committed batch succeeds,
            # lingering record fails with SessionClosedError(AbortedError), status == "failed".
            events.clear()
            prod2 = stream.producer(
                batching=Batching(max_batch_records=2, linger=timedelta(seconds=10))
            )
            prod_ref[0] = prod2
            t_a = await prod2.submit(AppendRecord(b"a"))
            t_b = await prod2.submit(AppendRecord(b"b"))
            t_lingering = await prod2.submit(AppendRecord(b"lingering"))
            req2 = await server.next_request()
            req2.respond(200)
            await asyncio.wait_for(req2.inputs.get(), 5.0)
            req2.send_ack(_ack_step(0, 2))
            assert (await t_a).seq_num == 0
            assert (await t_b).seq_num == 1
            with pytest.raises(SessionClosedError) as exc_info:
                await t_lingering
            assert isinstance(exc_info.value.failure, AbortedError)
            assert prod2.state().status == "failed"
            assert len(events) == 1


@pytest.mark.rule("R3", "R11", "T11")
async def test_unary_read_timing_sparse_ranges_retry_empty_and_r3_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _SteppingClock(start=700.0, step=1.0)
    monkeypatch.setattr(time, "perf_counter", clock)

    read_events: list[ReadTimingEvent] = []
    retry_events: list[RetryEvent] = []

    async with MockServer() as server:
        async with _client(
            server,
            timing=Timing(on_read=read_events.append),
            retry=Retry(
                max_attempts=3,
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
                on_retry=retry_events.append,
            ),
        ) as client:
            stream = client.basin(_BASIN).stream(_STREAM)

            # 1. Sparse batch delivered on retry attempt 2.
            task = asyncio.create_task(stream.read(start=SeqNum(2)))
            req1 = await server.next_request()
            req1.respond(503, _BUSY_503)
            req2 = await server.next_request()
            req2.respond(200, _read_batch_bytes([2, 3, 6, 7, 9], body=b"hi", tail=10))
            batch = await task
            assert [r.seq_num for r in batch.records] == [2, 3, 6, 7, 9]
            assert len(read_events) == 1
            ev = read_events[0]
            assert ev.operation == "S2Stream.read"
            assert [(r.attempt, r.operation) for r in retry_events] == [
                (1, "S2Stream.read")
            ]
            assert (ev.basin, ev.stream) == (_BASIN, _STREAM)
            assert ev.seq_num_ranges == (range(2, 4), range(6, 8), range(9, 10))
            assert ev.num_records == 5
            assert ev.metered_bytes == metered_bytes(batch.records)
            assert ev.attempt == 2
            assert ev.received_at == 700.0

            # 2. Empty batch emits no event and reads no clock.
            before_calls = clock.calls
            t_empty = asyncio.create_task(stream.read(start=SeqNum(10)))
            req3 = await server.next_request()
            req3.respond(200, _read_batch_bytes([], tail=10))
            empty = await t_empty
            assert empty.records == []
            assert len(read_events) == 1
            assert clock.calls == before_calls

            # 3. R3: u64::MAX in any record fails with ProtocolError (timing on & off).
            for s in (stream, stream.with_timing(on_read=None)):
                t_ovf = asyncio.create_task(s.read(start=SeqNum(0)))
                req_ovf = await server.next_request()
                req_ovf.respond(200, _read_batch_bytes([_U64_MAX, 5]))
                with pytest.raises(ProtocolError):
                    await t_ovf
            assert len(read_events) == 1


@pytest.mark.rule(
    "R6", "R6a", "R6d", "R7", "R8", "R9a", "R9b", "R9d", "R11", "T8", "T11"
)
async def test_read_session_and_batch_session_timing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _SteppingClock(start=900.0, step=1.0)
    monkeypatch.setattr(time, "perf_counter", clock)

    # 1. ReadSession: fires once per multi-record batch after atomic R7 state update,
    #    skips heartbeats, captures attempt before T5a reset (including heartbeat reset).
    events: list[ReadTimingEvent] = []
    retry_events: list[RetryEvent] = []
    r7_snapshots: list[tuple[int | None, int | None, bool, bool]] = []
    session_ref: list[Any] = []

    def on_read(ev: ReadTimingEvent) -> None:
        events.append(ev)
        s = session_ref[0]
        tail = s.last_observed_tail
        r7_snapshots.append(
            (
                s.next_seq_num,
                None if tail is None else tail.seq_num,
                s.is_caught_up,
                s.is_open,
            )
        )

    async with MockServer() as server:
        async with _client(
            server,
            timing=Timing(on_read=on_read),
            retry=Retry(
                max_attempts=3,
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
                on_retry=retry_events.append,
            ),
        ) as client:
            stream = client.basin(_BASIN).stream(_STREAM)

            # Multi-record sparse batch after retry (attempt=2), then heartbeat, then
            # retry followed by heartbeat before batch (attempt=1).
            async with stream.read_session(start=SeqNum(0)) as session:
                session_ref.append(session)
                pull0 = asyncio.create_task(session.__anext__())
                req1 = await server.next_request()
                req1.respond(503, _BUSY_503)

                req2 = await server.next_request()
                req2.respond(200)
                req2.send(_read_frame([0, 1, 5], body=b"abc", tail=6))

                rec0 = await pull0
                rec1 = await session.__anext__()
                rec2 = await session.__anext__()
                assert [rec0.seq_num, rec1.seq_num, rec2.seq_num] == [0, 1, 5]
                assert len(events) == 1
                assert events[0].operation == "ReadSession"
                assert [(r.attempt, r.operation) for r in retry_events] == [
                    (1, "ReadSession")
                ]
                assert events[0].attempt == 2
                assert events[0].seq_num_ranges == (range(0, 2), range(5, 6))
                assert events[0].num_records == 3
                assert r7_snapshots[0] == (1, 6, False, True)

                # Heartbeat via next_event() does not emit on_read.
                ev_task = asyncio.create_task(session.next_event())
                req2.send(_read_frame([], tail=6))
                hb = await ev_task
                assert not isinstance(hb, RecordEvent)
                assert len(events) == 1

                # Drop connection -> retry -> heartbeat resets T5a budget -> next batch has attempt == 1!
                pull3 = asyncio.create_task(session.__anext__())
                req2.send(b"", end=True)
                req3 = await server.next_request()
                assert req3.headers.get("s2-attempt") == "2"
                req3.respond(200)
                req3.send(_read_frame([], tail=7))
                req3.send(_read_frame([7], body=b"z", tail=8))
                rec3 = await pull3
                assert rec3.seq_num == 7
                assert len(events) == 2
                assert events[1].attempt == 1
                assert events[1].seq_num_ranges == (range(7, 8),)
                assert r7_snapshots[1] == (8, 8, True, True)

                # T8: canceling a wait during partial-frame receipt preserves bytes and
                # emits on_read exactly once when the remainder arrives.
                full_frame = _read_frame([8, 9], body=b"split", tail=10)
                split_at = len(full_frame) // 2
                pull_cancelled = asyncio.create_task(session.__anext__())
                req3.send(full_frame[:split_at])
                await asyncio.sleep(0.02)
                pull_cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pull_cancelled
                assert len(events) == 2

                pull_resumed = asyncio.create_task(session.__anext__())
                req3.send(full_frame[split_at:])
                rec8 = await pull_resumed
                rec9 = await session.__anext__()
                assert [rec8.seq_num, rec9.seq_num] == [8, 9]
                assert len(events) == 3
                assert events[2].seq_num_ranges == (range(8, 10),)

            # 2. Invalid R6 batch with timing enabled fails with ProtocolError and
            #    must NOT invoke on_read.
            events.clear()
            r7_snapshots.clear()
            async with stream.read_session(start=SeqNum(5)) as rs_bad:
                session_ref[0] = rs_bad
                p_bad = asyncio.create_task(rs_bad.__anext__())
                req_bad = await server.next_request()
                req_bad.respond(200)
                req_bad.send(_read_frame([3], tail=4))  # seq_num < next_seq_num (5)
                with pytest.raises(ProtocolError):
                    await p_bad
                assert events == []

            # 3. Final limit-exhausting 1-record batch on ReadSession:
            #    on_read MUST still fire and observe is_open == False!
            events.clear()
            r7_snapshots.clear()
            async with stream.read_session(start=SeqNum(0), count=1) as rs_one:
                session_ref[0] = rs_one
                p = asyncio.create_task(rs_one.__anext__())
                req = await server.next_request()
                req.respond(200)
                req.send(_read_frame([0], tail=1))
                rec = await p
                assert rec.seq_num == 0
                assert len(events) == 1
                assert r7_snapshots == [(1, 1, True, False)]

            # 4. ReadBatchSession final limit-exhausting batch:
            #    on_read fires with operation="ReadBatchSession" and is_open == False!
            events.clear()
            r7_snapshots.clear()
            retry_events.clear()
            async with stream.read_batch_session(start=SeqNum(0), count=2) as rbs:
                session_ref[0] = rbs
                bp = asyncio.create_task(rbs.__anext__())
                req_fail = await server.next_request()
                req_fail.respond(503, _BUSY_503)
                req_ok = await server.next_request()
                req_ok.respond(200)
                req_ok.send(_read_frame([0, 1], tail=2))
                batch = await bp
                assert isinstance(batch, ReadBatch)
                assert [r.seq_num for r in batch.records] == [0, 1]
                assert len(events) == 1
                assert events[0].operation == "ReadBatchSession"
                assert [(r.attempt, r.operation) for r in retry_events] == [
                    (1, "ReadBatchSession")
                ]
                assert events[0].attempt == 2
                assert events[0].seq_num_ranges == (range(0, 2),)
                assert r7_snapshots == [(2, 2, True, False)]

            # 5. Reentrant abort from on_read on multi-record ReadSession batch:
            #    first record is still delivered; remaining buffered records are discarded.
            abort_events: list[ReadTimingEvent] = []
            rs_abort_ref: list[Any] = []

            def abort_in_on_read(ev: ReadTimingEvent) -> None:
                abort_events.append(ev)
                rs_abort_ref[0]._abort()

            s_abort = stream.with_timing(on_read=abort_in_on_read)
            rs_abort = s_abort.read_session(start=SeqNum(0))
            rs_abort_ref.append(rs_abort)
            p_abort = asyncio.create_task(rs_abort.__anext__())
            req_a = await server.next_request()
            req_a.respond(200)
            req_a.send(_read_frame([0, 1, 2], tail=3))
            first_rec = await p_abort
            assert first_rec.seq_num == 0
            assert len(abort_events) == 1
            assert rs_abort.is_open is False
            assert rs_abort.next_seq_num == 1
            with pytest.raises(AbortedError):
                await rs_abort.__anext__()


@pytest.mark.rule("T11", "A10", "R11")
async def test_observer_isolation_exception_cancelled_error_coroutine_and_dead_proxy() -> (
    None
):
    close_ran = 0

    async def noop_coro() -> None:
        return None

    async def _primed_raising_close_coro() -> None:
        nonlocal close_ran
        try:
            await asyncio.sleep(0)
        finally:
            close_ran += 1
            raise RuntimeError("close boom")

    def make_primed_raising_coro(_e: Any) -> Any:
        coro = _primed_raising_close_coro()
        # Advance to first await so close() actually runs the finally block.
        coro.send(None)
        return coro

    def make_dead_proxy(_e: Any) -> Any:
        class _Target:
            pass

        obj = _Target()
        proxy = weakref.proxy(obj)
        del obj
        return proxy

    behaviors: list[Any] = [
        lambda _e: (_ for _ in ()).throw(RuntimeError("boom")),
        lambda _e: (_ for _ in ()).throw(asyncio.CancelledError("fake cancel")),
        lambda _e: noop_coro(),
        make_primed_raising_coro,
        make_dead_proxy,
    ]

    class _ExplodingHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise RuntimeError("logging handler boom")

    timing_logger = logging.getLogger("s2_sdk._timing")
    prev_level = timing_logger.level
    exploding_handler = _ExplodingHandler()
    timing_logger.addHandler(exploding_handler)
    timing_logger.setLevel(logging.DEBUG)
    try:
        async with MockServer() as server:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", RuntimeWarning)
                for fn in behaviors:
                    async with _client(
                        server,
                        retry=Retry(
                            max_attempts=2,
                            min_base_delay=timedelta(0),
                            max_base_delay=timedelta(0),
                            on_retry=fn,
                        ),
                        timing=Timing(on_append=fn, on_read=fn),
                    ) as client:
                        stream = client.basin(_BASIN).stream(_STREAM)

                        # Unary append (triggers on_retry + on_append)
                        t_app = asyncio.create_task(
                            stream.append(AppendInput([AppendRecord(b"x")]))
                        )
                        (await server.next_request()).respond(503, _BUSY_503)
                        (await server.next_request()).respond(200, _ack_bytes(0, 1))
                        assert (await t_app).start.seq_num == 0

                        # AppendSession (triggers on_append without stranding ticket or reader)
                        async with stream.append_session() as sess:
                            ticket = await sess.submit(
                                AppendInput([AppendRecord(b"y")])
                            )
                            req = await server.next_request()
                            req.respond(200)
                            await asyncio.wait_for(req.inputs.get(), 5.0)
                            req.send_ack(_ack_step(0, 1))
                            assert (await ticket).start.seq_num == 0

                        # Unary read (triggers on_read)
                        t_rd = asyncio.create_task(stream.read(start=SeqNum(0)))
                        (await server.next_request()).respond(
                            200, _read_batch_bytes([0], tail=1)
                        )
                        assert len((await t_rd).records) == 1

                        # ReadSession (triggers on_read)
                        async with stream.read_session(start=SeqNum(0), count=1) as rs:
                            p = asyncio.create_task(rs.__anext__())
                            req_r = await server.next_request()
                            req_r.respond(200)
                            req_r.send(_read_frame([0], tail=1))
                            assert (await p).seq_num == 0

                # Primed raising-close coroutine must have run its finally across all 5 callbacks.
                assert close_ran == 5
                unawaited = [w for w in caught if "was never awaited" in str(w.message)]
                assert unawaited == []
    finally:
        timing_logger.removeHandler(exploding_handler)
        timing_logger.setLevel(prev_level)


@pytest.mark.rule("A10", "R11")
async def test_same_process_append_read_clock_correlation() -> None:
    appends: list[AppendTimingEvent] = []
    reads: list[ReadTimingEvent] = []

    async with MockServer() as server:
        async with _client(
            server,
            timing=Timing(on_append=appends.append, on_read=reads.append),
        ) as client:
            stream = client.basin(_BASIN).stream(_STREAM)
            async with (
                stream.producer(batching=Batching(linger=timedelta(0))) as prod,
                stream.read_session(start=SeqNum(0), count=2) as reader,
            ):
                t0 = await prod.submit(AppendRecord(b"r0"))
                t1 = await prod.submit(AppendRecord(b"r1"))
                pull0 = asyncio.create_task(reader.__anext__())

                req_a = await server.next_request()
                req_b = await server.next_request()
                if req_a.headers.get(":method") == "POST":
                    append_req, read_req = req_a, req_b
                else:
                    append_req, read_req = req_b, req_a

                append_req.respond(200)
                read_req.respond(200)

                received = 0
                while received < 2:
                    inp = await asyncio.wait_for(append_req.inputs.get(), 5.0)
                    count = len(inp.records)
                    # Deliver to reader before acking writer (R11 explicitly allows
                    # received_at < acked_at while received_at >= sent_at).
                    read_req.send(
                        _read_frame(
                            list(range(received, received + count)),
                            tail=received + count,
                        )
                    )
                    append_req.send_ack(_ack_step(received, count))
                    received += count

                await t0
                await t1
                r0 = await pull0
                r1 = await reader.__anext__()
                assert (r0.seq_num, r1.seq_num) == (0, 1)

    # Join append and read events by seq_num on the shared perf_counter clock.
    sent_by_seq: dict[int, float] = {}
    for ev in appends:
        assert ev.records is not None
        for rec in ev.records:
            sent_by_seq[rec.seq_num] = ev.sent_at
    assert set(sent_by_seq) == {0, 1}
    seen_reads: set[int] = set()
    for rev in reads:
        for rng in rev.seq_num_ranges:
            for seq in rng:
                seen_reads.add(seq)
                assert rev.received_at >= sent_by_seq[seq]
    assert seen_reads == {0, 1}
