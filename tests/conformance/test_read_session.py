"""Read session rules the shared vectors cannot express: timing and cancellation."""

import asyncio
import gzip
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

import s2_sdk._generated.s2.v1.s2_pb2 as pb
import s2_sdk._read_session as read_session_module
from s2_sdk import (
    S2,
    AppendRecord,
    BatchEvent,
    Compression,
    Endpoints,
    HeartbeatEvent,
    ProtocolError,
    ReadRetryPolicy,
    RecordEvent,
    Retry,
    RetryEvent,
    SeqNum,
    ServerError,
    StreamPosition,
    Timeout,
    TimeoutError,
    ValidationError,
)
from s2_sdk._compression import compress
from s2_sdk._s2s._protocol import Message, frame_message
from tests.conformance._mock_server import MockRequest, MockServer


def _client(
    server: MockServer,
    compression: Compression = Compression.NONE,
    retry: Retry | None = None,
) -> S2:
    endpoint = f"http://127.0.0.1:{server.port}"
    return S2(
        "token",
        compression=compression,
        endpoints=Endpoints(account=endpoint, basin=endpoint),
        retry=retry or Retry(min_base_delay=timedelta(0), max_base_delay=timedelta(0)),
    )


def _frame(seq_num: int, tail: int | None = None) -> bytes:
    batch = pb.ReadBatch()
    batch.records.add(seq_num=seq_num, timestamp=100)
    if tail is not None:
        batch.tail.seq_num = tail
        batch.tail.timestamp = 100
    return frame_message(
        Message(batch.SerializeToString(), terminal=False, compression=Compression.NONE)
    )


def _query(request: MockRequest) -> dict[str, list[str]]:
    return parse_qs(urlsplit(request.headers[":path"]).query)


@pytest.mark.rule("R5", "R6b", "T8")
async def test_cancelled_wait_keeps_the_session_and_its_partial_frame() -> None:
    async with MockServer() as server:
        client = _client(server)
        session = client.basin("my-basin-1").stream("s").read_session(start=SeqNum(0))
        await asyncio.sleep(0.05)
        assert server.requests.empty()

        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        request.respond(200)
        frame = _frame(0)
        request.send(frame[:5])
        await asyncio.sleep(0.05)
        pull.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pull
        assert session.is_open

        request.send(frame[5:])
        record = await asyncio.wait_for(session.__anext__(), 5)
        assert record.seq_num == 0
        assert server.requests.empty()
        await client.close()


@pytest.mark.rule("R6b")
async def test_cancelled_wait_stops_reading_a_message_that_arrives_in_pieces() -> None:
    async with MockServer() as server:
        client = _client(server)
        session = client.basin("my-basin-1").stream("s").read_session(start=SeqNum(0))
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        request.respond(200)
        frame = _frame(0)
        request.send(frame[:4])
        await asyncio.sleep(0.05)
        pull.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pull

        # Nothing else is read while no iteration wait is active.
        for i in range(4, 8):
            request.send(frame[i : i + 1])
            await asyncio.sleep(0.02)
        assert session._attempt is not None
        assert session._attempt.decoder.buffered_bytes == 4
        assert session._attempt.response is not None
        assert session._attempt.response.has_buffered()

        request.send(frame[8:])
        record = await asyncio.wait_for(session.__anext__(), 5)
        assert record.seq_num == 0
        await client.close()


async def test_oversized_message_length_fails_before_its_body_arrives() -> None:
    async with MockServer() as server:
        endpoint = f"http://127.0.0.1:{server.port}"
        client = S2(
            "token",
            endpoints=Endpoints(account=endpoint, basin=endpoint),
            retry=Retry(max_attempts=1),
        )
        session = client.basin("my-basin-1").stream("s").read_session(start=SeqNum(0))
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        request.respond(200)
        await asyncio.sleep(0.05)
        request.send(b"\xff\xff\xff")
        with pytest.raises(ProtocolError):
            await asyncio.wait_for(pull, 5)
        await client.close()


@pytest.mark.rule("T8")
async def test_wait_cancelled_as_its_record_arrives_keeps_the_record() -> None:
    async with MockServer() as server:
        client = _client(server)
        session = client.basin("my-basin-1").stream("s").read_session(start=SeqNum(0))
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        request.respond(200)
        await asyncio.sleep(0.05)

        # Cancel in the same loop iteration that wakes the wait.
        signal = session._signal
        wake = signal.set

        def wake_and_cancel() -> None:
            wake()
            pull.cancel()

        signal.set = wake_and_cancel  # type: ignore[method-assign]
        request.send(_frame(0))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pull, 5)
        signal.set = wake  # type: ignore[method-assign]

        record = await asyncio.wait_for(session.__anext__(), 5)
        assert record.seq_num == 0
        await client.close()


@pytest.mark.rule("T7d", "T1")
async def test_heartbeat_timeout_is_retried_then_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(read_session_module, "_HEARTBEAT_TIMEOUT", 0.05)
    async with MockServer() as server:
        client = _client(server)
        session = client.basin("my-basin-1").stream("s").read_session(start=SeqNum(0))
        pull = asyncio.ensure_future(session.__anext__())
        for attempt in ("1", "2", "3"):
            request = await server.next_request()
            assert request.headers["s2-attempt"] == attempt
            request.respond(200)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(pull, 5)
        assert not session.is_open
        await client.close()


@pytest.mark.rule("R9c", "R8c")
async def test_failed_session_keeps_failing_later_pulls() -> None:
    async with MockServer() as server:
        client = _client(server)
        session = client.basin("my-basin-1").stream("s").read_session(start=SeqNum(0))
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        request.respond(404, b'{"code":"stream_not_found","message":"not found"}')
        with pytest.raises(ServerError) as first:
            await asyncio.wait_for(pull, 5)
        # A clean end would look like a stop condition.
        with pytest.raises(ServerError) as second:
            await session.__anext__()
        assert second.value is first.value
        with pytest.raises(ServerError):
            async for _ in session.until_caught_up():
                pass
        await client.close()


@pytest.mark.rule("R10d", "T9")
async def test_clean_end_of_a_reduced_wait_continues_with_the_full_wait() -> None:
    async with MockServer() as server:
        client = _client(server)
        session = (
            client.basin("my-basin-1").stream("s").read_session(start=SeqNum(0), wait=5)
        )
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        assert _query(request)["wait"] == ["5"]
        request.respond(200)
        request.send(_frame(0, tail=1))
        assert (await asyncio.wait_for(pull, 5)).seq_num == 0

        # Two seconds pass without a record, then the request breaks.
        assert session._idle_since is not None
        session._idle_since -= 2
        request.conn.abort()
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        assert _query(request)["wait"] == ["3"]
        request.respond(200)
        request.send(_frame(1, tail=2), end=True)
        assert (await asyncio.wait_for(pull, 5)).seq_num == 1

        # That request waited 3 s at most since record 1, not the 5 s asked for.
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        assert _query(request) == {"seq_num": ["2"], "wait": ["5"]}
        assert request.headers["s2-attempt"] == "1"
        request.respond(200)
        request.send(b"", end=True)
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pull, 5)
        await client.close()


@pytest.mark.rule("T7b")
async def test_request_timeout_bounds_a_stalled_error_response() -> None:
    async with MockServer() as server:
        endpoint = f"http://127.0.0.1:{server.port}"
        client = S2(
            "token",
            endpoints=Endpoints(account=endpoint, basin=endpoint),
            timeout=Timeout(request=timedelta(seconds=0.2)),
        )
        session = client.basin("my-basin-1").stream("s").read_session(start=SeqNum(0))
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        request.respond(404)
        with pytest.raises(ServerError) as failed:
            await asyncio.wait_for(pull, 2)
        assert failed.value.status == 404 and failed.value.code is None
        await client.close()


@pytest.mark.rule("C6", "E2")
async def test_oversized_decompressed_response_is_rejected() -> None:
    async with MockServer() as server:
        client = _client(server, compression=Compression.GZIP)
        stream = client.basin("my-basin-1").stream("s")
        encoded = {"content-encoding": "gzip"}
        # Valid JSON either way, so only the size can fail it.
        padding = b" " * (9 * 1024 * 1024)

        call = asyncio.ensure_future(stream.check_tail())
        request = await server.next_request()
        tail = b'{"tail":{"seq_num":1,"timestamp":1}}'
        request.respond(200, gzip.compress(tail + padding), encoded)
        with pytest.raises(ProtocolError):
            await asyncio.wait_for(call, 5)

        call = asyncio.ensure_future(stream.check_tail())
        request = await server.next_request()
        error = b'{"code":"stream_not_found","message":"not found"}'
        request.respond(404, gzip.compress(error + padding), encoded)
        with pytest.raises(ServerError) as failed:
            await asyncio.wait_for(call, 5)
        assert (failed.value.status, failed.value.code) == (404, None)
        await client.close()


@pytest.mark.rule("C6")
async def test_only_the_configured_encoding_is_accepted() -> None:
    async with MockServer() as server:
        client = _client(server)
        stream = client.basin("my-basin-1").stream("s")
        encoded = {"content-encoding": "gzip"}

        call = asyncio.ensure_future(stream.check_tail())
        request = await server.next_request()
        assert request.headers["accept-encoding"] == "identity"
        tail = gzip.compress(b'{"tail":{"seq_num":1,"timestamp":1}}')
        request.respond(200, tail, encoded)
        with pytest.raises(ProtocolError):
            await asyncio.wait_for(call, 5)

        call = asyncio.ensure_future(stream.check_tail())
        request = await server.next_request()
        body = gzip.compress(b'{"code":"stream_not_found","message":"not found"}')
        request.respond(404, body, encoded)
        with pytest.raises(ServerError) as failed:
            await asyncio.wait_for(call, 5)
        assert (failed.value.status, failed.value.code) == (404, None)

        session = stream.read_session(start=SeqNum(0))
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        assert request.headers["accept-encoding"] == "identity"
        batch = pb.ReadBatch()
        batch.records.add(seq_num=0, timestamp=100)
        frame = frame_message(
            Message(
                compress(batch.SerializeToString(), Compression.ZSTD),
                terminal=False,
                compression=Compression.ZSTD,
            )
        )
        request.respond(200)
        request.send(frame)
        with pytest.raises(ProtocolError):
            await asyncio.wait_for(pull, 5)
        await client.close()


def _heartbeat(tail: int) -> bytes:
    batch = pb.ReadBatch()
    batch.tail.seq_num = tail
    batch.tail.timestamp = 100
    return frame_message(
        Message(batch.SerializeToString(), terminal=False, compression=Compression.NONE)
    )


@pytest.mark.rule("R6d")
async def test_next_event_yields_heartbeats_between_records_and_mixes_with_iteration() -> (
    None
):
    async with MockServer() as server:
        client = _client(server)
        session = (
            client.basin("my-basin-1")
            .stream("s")
            .read_session(start=SeqNum(0), count=3)
        )
        pull = asyncio.ensure_future(session.next_event())
        request = await server.next_request()
        request.respond(200)
        request.send(_frame(0, tail=1) + _heartbeat(1) + _frame(1) + _frame(2))

        first = await asyncio.wait_for(pull, 5)
        assert isinstance(first, RecordEvent) and first.record.seq_num == 0
        assert await asyncio.wait_for(session.next_event(), 5) == HeartbeatEvent(
            StreamPosition(seq_num=1, timestamp=100)
        )
        assert session.is_caught_up
        # Iteration continues from the same position.
        assert (await asyncio.wait_for(session.__anext__(), 5)).seq_num == 1
        last = await asyncio.wait_for(session.next_event(), 5)
        assert isinstance(last, RecordEvent) and last.record.seq_num == 2
        # The count limit is reached: a clean end.
        assert await session.next_event() is None
        await client.close()


@pytest.mark.rule("T11")
async def test_on_retry_is_told_of_each_retry_but_not_the_final_error() -> None:
    events: list[RetryEvent] = []

    def on_retry(event: RetryEvent) -> None:
        events.append(event)
        raise RuntimeError("ignored")

    busy = b'{"code":"unavailable","message":"busy"}'
    async with MockServer() as server:
        endpoint = f"http://127.0.0.1:{server.port}"
        client = S2(
            "token",
            endpoints=Endpoints(account=endpoint, basin=endpoint),
            retry=Retry(
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
                on_retry=on_retry,
            ),
        )
        stream = client.basin("my-basin-1").stream("s")

        call = asyncio.ensure_future(stream.check_tail())
        for _ in range(3):
            (await server.next_request()).respond(503, busy)
        with pytest.raises(ServerError) as failure:
            await asyncio.wait_for(call, 5)
        assert [(e.attempt, e.max_attempts, e.operation) for e in events] == [
            (1, 3, "S2Stream.check_tail"),
            (2, 3, "S2Stream.check_tail"),
        ]
        assert (events[0].basin, events[0].stream) == ("my-basin-1", "s")
        assert events[0].error.status == 503  # type: ignore[attr-defined]
        assert failure.value not in [e.error for e in events]

        events.clear()
        session = stream.read_session(
            start=SeqNum(0), retry_policy=ReadRetryPolicy.UNBOUNDED
        )
        pull = asyncio.ensure_future(session.__anext__())
        (await server.next_request()).respond(503, busy)
        request = await server.next_request()
        request.respond(200)
        request.send(_frame(0))
        assert (await asyncio.wait_for(pull, 5)).seq_num == 0
        assert [(e.attempt, e.max_attempts, e.operation) for e in events] == [
            (1, None, "ReadSession")
        ]

        events.clear()
        producer = stream.producer()
        await producer.submit(AppendRecord(body=b"x"))
        (await server.next_request()).respond(503, busy)
        await server.next_request()
        assert [(e.attempt, e.max_attempts, e.operation) for e in events] == [
            (1, 3, "Producer")
        ]
        await client.close()

    async def coroutine_callback(event: RetryEvent) -> None: ...

    with pytest.raises(ValidationError):
        S2("token", retry=Retry(on_retry=coroutine_callback))


def _batch_frame(first: int, count: int, tail: int | None = None) -> bytes:
    batch = pb.ReadBatch()
    for seq_num in range(first, first + count):
        batch.records.add(seq_num=seq_num, timestamp=100)
    if tail is not None:
        batch.tail.seq_num = tail
        batch.tail.timestamp = 100
    return frame_message(
        Message(batch.SerializeToString(), terminal=False, compression=Compression.NONE)
    )


@pytest.mark.rule("R6a", "R6d", "R7", "R10")
async def test_batch_session_yields_whole_batches_and_resumes_after_the_last_one() -> (
    None
):
    async with MockServer() as server:
        client = _client(server)
        session = (
            client.basin("my-basin-1")
            .stream("s")
            .read_batch_session(start=SeqNum(0), count=5)
        )
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        request.respond(200)
        request.send(_batch_frame(0, 2, tail=3))

        batch = await asyncio.wait_for(pull, 5)
        assert [r.seq_num for r in batch.records] == [0, 1]
        assert batch.tail == StreamPosition(seq_num=3, timestamp=100)
        # The position moves past the whole batch at once.
        assert session.next_seq_num == 2
        assert not session.is_caught_up

        # A heartbeat is not a batch: only next_event() shows it.
        tail = StreamPosition(seq_num=3, timestamp=100)
        request.send(_batch_frame(2, 1, tail=3) + _heartbeat(3))
        event = await asyncio.wait_for(session.next_event(), 5)
        assert isinstance(event, BatchEvent)
        assert [r.seq_num for r in event.batch.records] == [2]
        assert session.is_caught_up
        assert await asyncio.wait_for(session.next_event(), 5) == HeartbeatEvent(tail)

        # The next request continues after the last whole batch, with what is
        # left of the count.
        pull = asyncio.ensure_future(session.__anext__())
        server.connections[-1].abort()
        request = await server.next_request()
        query = _query(request)
        assert (query["seq_num"], query["count"]) == (["3"], ["2"])
        request.respond(200)
        request.send(_batch_frame(3, 2))
        assert [r.seq_num for r in (await asyncio.wait_for(pull, 5)).records] == [3, 4]
        with pytest.raises(StopAsyncIteration):
            await session.__anext__()
        assert await session.next_event() is None
        await client.close()


@pytest.mark.rule("T7d", "R6b")
async def test_expired_heartbeat_with_buffered_partial_frame_does_not_hang(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(read_session_module, "_HEARTBEAT_TIMEOUT", 0.15)
    async with MockServer() as server:
        client = _client(server, retry=Retry(max_attempts=1))
        session = client.basin("my-basin-1").stream("s").read_session(start=SeqNum(0))

        # Start pull, get 200 OK, start the heartbeat timer, then cancel pull.
        pull = asyncio.create_task(session.__anext__())
        request = await server.next_request()
        request.respond(200)
        await asyncio.sleep(0.03)
        pull.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pull

        # Let the heartbeat deadline expire, then queue only a partial S2S frame
        # (first 2 bytes of a 3-byte length header) in the response queue.
        await asyncio.sleep(0.2)
        request.send(b"\x00\x05")
        await asyncio.sleep(0.05)

        # Next pull must drain the partial bytes and fire TimeoutError, not hang.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(session.__anext__(), 2)
        await client.close()


@pytest.mark.rule("T6a", "T6b")
async def test_server_draining_does_not_suppress_later_reconnect_advice() -> None:
    async with MockServer() as server:
        client = _client(server, retry=Retry(max_attempts=1))
        session = client.basin("my-basin-1").stream("s").read_session(start=SeqNum(0))

        pull = asyncio.ensure_future(session.__anext__())
        req1 = await server.next_request()
        req1.respond(200)
        req1.send(_batch_frame(0, 1))
        assert (await asyncio.wait_for(pull, 2)).seq_num == 0

        # Server drains after progress (T6b planned handover).
        req1.send_error({"status": 503, "code": "server_draining", "message": "drain"})

        # Next pull opens req2; server sends a record WITH reconnect_advised=True.
        pull2 = asyncio.ensure_future(session.__anext__())
        req2 = await server.next_request()
        req2.respond(200)
        batch = pb.ReadBatch()
        batch.records.add(seq_num=1, timestamp=100)
        req2.send(
            frame_message(
                Message(
                    batch.SerializeToString(),
                    terminal=False,
                    compression=Compression.NONE,
                    reconnect_advised=True,
                )
            )
        )
        assert (await asyncio.wait_for(pull2, 2)).seq_num == 1

        # Reconnect advice must take effect (not suppressed by server_draining):
        # next pull opens a brand-new request on a new connection.
        pull3 = asyncio.ensure_future(session.__anext__())
        req3 = await asyncio.wait_for(server.next_request(), 2)
        assert req3.conn is not req2.conn
        req3.respond(200)
        req3.send(_batch_frame(2, 1))
        assert (await asyncio.wait_for(pull3, 2)).seq_num == 2
        await client.close()


@pytest.mark.rule("R6", "R7", "C10")
async def test_read_session_snapshots_start_and_copies_returned_tails() -> None:
    async with MockServer() as server:
        client = _client(server)
        start = SeqNum(0)
        session = (
            client.basin("my-basin-1")
            .stream("s")
            .read_batch_session(start=start, clamp=True)
        )
        # Mutating caller's start after opening must not affect the request.
        start.value = 999
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        assert _query(request)["seq_num"] == ["0"]
        request.respond(200)
        request.send(_batch_frame(0, 1, tail=1) + _heartbeat(1))

        batch = await asyncio.wait_for(pull, 2)
        assert batch.tail is not None
        batch.tail.seq_num = 123456
        tail = session.last_observed_tail
        assert tail == StreamPosition(seq_num=1, timestamp=100)
        tail.seq_num = 654321
        assert session.last_observed_tail == StreamPosition(seq_num=1, timestamp=100)

        hb = await asyncio.wait_for(session.next_event(), 2)
        assert isinstance(hb, HeartbeatEvent)
        hb.tail.seq_num = 999999
        assert session.last_observed_tail == StreamPosition(seq_num=1, timestamp=100)
        await client.close()


async def test_abandoned_read_session_releases_stream_without_gc() -> None:
    async with MockServer() as server:
        client = _client(server)
        stream = client.basin("my-basin-1").stream("s")

        async def serve() -> MockRequest:
            req = await server.next_request()
            req.respond(200)
            req.send(_frame(0))
            return req

        serve_task = asyncio.create_task(serve())
        async for record in stream.read_session(start=SeqNum(0)):
            assert record.seq_num == 0
            break
        req = await serve_task

        # Breaking out without close() or gc.collect() releases the H2 stream.
        await asyncio.wait_for(req.closed.wait(), 2)
        (pooled,) = (pc for pcs in client._pool._hosts.values() for pc in pcs)
        async with asyncio.timeout(2):
            while pooled._conn.open_stream_count > 0:
                await asyncio.sleep(0.01)
        await client.close()


async def test_failed_session_reraises_without_growing_traceback() -> None:
    def _tb_depth(tb) -> int:
        depth = 0
        while tb is not None:
            depth += 1
            tb = tb.tb_next
        return depth

    async with MockServer() as server:
        client = _client(server)
        session = client.basin("my-basin-1").stream("s").read_session(start=SeqNum(0))
        pull = asyncio.ensure_future(session.__anext__())
        (await server.next_request()).respond(
            404, b'{"code":"stream_not_found","message":"not found"}'
        )
        with pytest.raises(ServerError) as first:
            await asyncio.wait_for(pull, 2)

        depths = []
        for _ in range(5):
            with pytest.raises(ServerError) as again:
                await session.__anext__()
            assert again.value is first.value
            depths.append(_tb_depth(again.value.__traceback__))
        assert len(set(depths)) == 1
        await client.close()


@pytest.mark.rule("T7d")
async def test_read_session_times_out_when_flow_control_ack_stalls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import s2_sdk._client as client_module

    monkeypatch.setattr(read_session_module, "_HEARTBEAT_TIMEOUT", 0.15)
    monkeypatch.setattr(client_module, "_ACK_THRESHOLD", 64)

    async def stalled_ack(
        self: client_module.Connection, stream_id: int, nbytes: int
    ) -> None:
        await asyncio.Future()

    monkeypatch.setattr(client_module.Connection, "ack_data", stalled_ack)

    async with MockServer() as server:
        client = _client(server, retry=Retry(max_attempts=1))
        session = (
            client.basin("my-basin-1").stream("s").read_batch_session(start=SeqNum(0))
        )
        batch = pb.ReadBatch()
        batch.records.add(seq_num=0, timestamp=100, body=b"x" * 128)
        frame = frame_message(
            Message(
                batch.SerializeToString(), terminal=False, compression=Compression.NONE
            )
        )

        pull1 = asyncio.create_task(session.__anext__())
        request = await server.next_request()
        request.respond(200)
        request.send(frame)
        delivered = await asyncio.wait_for(pull1, 2)
        assert len(delivered.records) == 1

        # Next pull must hit the stalled flow-control ack and time out within
        # the heartbeat deadline rather than hanging forever.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(session.__anext__(), 2)
        await client.close()
