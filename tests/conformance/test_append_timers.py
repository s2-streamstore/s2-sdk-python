"""The ack and idle timers of an append session's request (T7c, A3)."""

import asyncio
from datetime import timedelta

import pytest

from s2_sdk import (
    S2,
    AppendInput,
    AppendRecord,
    Batching,
    Endpoints,
    Retry,
    Timeout,
    TimeoutError,
    _append_session,
)
from tests.conformance._mock_server import STEP_TIMEOUT, MockServer


def _ack(seq_num: int) -> dict[str, dict[str, int]]:
    return {
        "start": {"seq_num": seq_num, "timestamp": 100},
        "end": {"seq_num": seq_num + 1, "timestamp": 100},
        "tail": {"seq_num": seq_num + 1, "timestamp": 100},
    }


@pytest.mark.rule("T7c")
async def test_ack_timer_restarts_with_each_ack_and_idle_timer_follows_the_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_timeout, idle_timeout = 0.5, 0.2
    monkeypatch.setattr(_append_session, "_IDLE_TIMEOUT", idle_timeout)
    inp = AppendInput([AppendRecord(b"x")])
    loop = asyncio.get_running_loop()
    async with MockServer() as server:
        url = f"http://127.0.0.1:{server.port}"
        async with S2(
            "token",
            endpoints=Endpoints(account=url, basin=url),
            timeout=Timeout(request=timedelta(seconds=request_timeout)),
            retry=Retry(max_attempts=1),
        ) as client:
            stream = client.basin("my-basin-1").stream("test")

            # Acks that each arrive in time keep the request going for longer
            # than request_timeout in total.
            session = stream.append_session()
            tickets = [await session.submit(inp) for _ in range(4)]
            request = await server.next_request()
            request.respond(200)
            for seq_num, ticket in enumerate(tickets[:3]):
                await asyncio.sleep(0.6 * request_timeout)
                request.send_ack(_ack(seq_num))
                await asyncio.wait_for(ticket, STEP_TIMEOUT)
            # The last batch is timed from the ack before it.
            last_ack = loop.time()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(tickets[3], STEP_TIMEOUT)
            assert 0.8 * request_timeout <= loop.time() - last_ack < 2 * request_timeout

            # Once nothing is pending, the request ends after the idle timeout
            # and not after the longer ack timeout.
            session = stream.append_session()
            ticket = await session.submit(inp)
            request = await server.next_request()
            request.respond(200)
            request.send_ack(_ack(0))
            await asyncio.wait_for(ticket, STEP_TIMEOUT)
            acked_at = loop.time()
            await asyncio.wait_for(request.closed.wait(), STEP_TIMEOUT)
            assert loop.time() - acked_at < request_timeout
            await session.close()


async def test_producer_submit_loop_lets_the_event_loop_run_between_batches() -> None:
    # Without this, a caller that only awaits submit() queues batches until
    # the capacity is used up before any of them is sent.
    turns = 0

    async def count_turns() -> None:
        nonlocal turns
        while True:
            await asyncio.sleep(0)
            turns += 1

    async with MockServer() as server:
        url = f"http://127.0.0.1:{server.port}"
        async with S2("token", endpoints=Endpoints(account=url, basin=url)) as client:
            stream = client.basin("my-basin-1").stream("test")
            producer = stream.producer(batching=Batching(max_batch_records=1))
            counter = asyncio.ensure_future(count_turns())
            for _ in range(20):
                await producer.submit(AppendRecord(b"x"))
            counter.cancel()
            producer.abort()
            assert turns >= 19


@pytest.mark.rule("T6a")
async def test_append_session_acts_on_reconnect_advice_after_cooldown_on_same_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from s2_sdk import _retrier

    monkeypatch.setattr(_retrier, "_RECONNECT_RECENCY_THRESHOLD", 0.1)
    inp = AppendInput([AppendRecord(b"x")])
    async with MockServer() as server:
        url = f"http://127.0.0.1:{server.port}"
        async with S2("token", endpoints=Endpoints(account=url, basin=url)) as client:
            stream = client.basin("my-basin-1").stream("test")
            session = stream.append_session()

            # Attempt 1: receives reconnect_advised -> hands over to Attempt 2.
            t0 = await session.submit(inp)
            req1 = await server.next_request()
            req1.respond(200)
            req1.send_ack({**_ack(0), "reconnect_advised": True})
            await asyncio.wait_for(t0, STEP_TIMEOUT)

            # Attempt 2: receives reconnect_advised DURING cooldown -> retires
            # connection but keeps Attempt 2 alive.
            t1 = await session.submit(inp)
            req2 = await server.next_request()
            assert req2.conn is not req1.conn
            req2.respond(200)
            req2.send_ack({**_ack(1), "reconnect_advised": True})
            await asyncio.wait_for(t1, STEP_TIMEOUT)

            # Wait for cooldown to expire, then receive reconnect_advised again
            # on the SAME Attempt 2 -> must hand over to Attempt 3 now.
            await asyncio.sleep(0.15)
            t2 = await session.submit(inp)
            req2.send_ack({**_ack(2), "reconnect_advised": True})
            await asyncio.wait_for(t2, STEP_TIMEOUT)

            t3 = await session.submit(inp)
            req3 = await asyncio.wait_for(server.next_request(), STEP_TIMEOUT)
            assert req3.conn is not req2.conn
            req3.respond(200)
            req3.send_ack(_ack(3))
            await asyncio.wait_for(t3, STEP_TIMEOUT)
            await session.close()


@pytest.mark.rule("A3")
def test_append_session_and_producer_open_without_running_event_loop() -> None:
    client = S2("token")
    stream = client.basin("my-basin-1").stream("test")
    session = stream.append_session()
    producer = stream.producer()
    assert session.state().status == "open"
    assert producer.state().status == "open"


@pytest.mark.rule("C10", "D1")
async def test_bytearray_and_in_flight_mutation_snapshotted_for_append() -> None:
    async with MockServer() as server:
        url = f"http://127.0.0.1:{server.port}"
        async with S2("token", endpoints=Endpoints(account=url, basin=url)) as client:
            stream = client.basin("my-basin-1").stream("test")

            # Unary append accepts bytearray and snapshots records/match_seq_num.
            body = bytearray(b"hello")
            hdr_k = bytearray(b"k")
            hdr_v = bytearray(b"v")
            inp = AppendInput(
                records=[
                    AppendRecord(
                        body=body,
                        headers=[(hdr_k, hdr_v)],  # type: ignore[list-item]
                    )
                ],
                match_seq_num=0,
            )
            call = asyncio.ensure_future(stream.append(inp))
            req = await server.next_request()
            # Mutate caller input while unary append is in flight.
            body[:] = b"XXXXX"
            hdr_k[:] = b"Z"
            inp.records.append(AppendRecord(b"extra"))
            inp.match_seq_num = 99
            import s2_sdk._generated.s2.v1.s2_pb2 as pb

            ack_proto = pb.AppendAck(
                start=pb.StreamPosition(seq_num=0, timestamp=1),
                end=pb.StreamPosition(seq_num=1, timestamp=1),
                tail=pb.StreamPosition(seq_num=1, timestamp=1),
            )
            req.respond(200, ack_proto.SerializeToString())
            ack = await asyncio.wait_for(call, STEP_TIMEOUT)
            assert ack.start.seq_num == 0 and ack.end.seq_num == 1
            sent = pb.AppendInput()
            sent.ParseFromString(bytes(req.raw_body))
            assert sent.records[0].body == b"hello"
            assert sent.records[0].headers[0].name == b"k"
            assert sent.records[0].headers[0].value == b"v"

            # AppendSession.submit also accepts bytearray and snapshots immediately.
            body2 = bytearray(b"world")
            session = stream.append_session()
            ticket = await session.submit(AppendInput([AppendRecord(body=body2)]))
            body2[:] = b"YYYYY"
            req2 = await server.next_request()
            req2.respond(200)
            req2.send_ack(_ack(1))
            await asyncio.wait_for(ticket, STEP_TIMEOUT)
            await session.close()


async def test_producer_record_acks_have_independent_batch_acks() -> None:
    async with MockServer() as server:
        url = f"http://127.0.0.1:{server.port}"
        async with S2("token", endpoints=Endpoints(account=url, basin=url)) as client:
            stream = client.basin("my-basin-1").stream("test")
            producer = stream.producer(
                batching=Batching(max_batch_records=2, linger=timedelta(seconds=5))
            )
            t0 = await producer.submit(AppendRecord(b"a"))
            t1 = await producer.submit(AppendRecord(b"b"))
            req = await server.next_request()
            req.respond(200)
            req.send_ack(
                {
                    "start": {"seq_num": 0, "timestamp": 100},
                    "end": {"seq_num": 2, "timestamp": 100},
                    "tail": {"seq_num": 2, "timestamp": 100},
                }
            )
            ack0 = await asyncio.wait_for(t0, STEP_TIMEOUT)
            ack1 = await asyncio.wait_for(t1, STEP_TIMEOUT)
            ack0.batch.tail.seq_num = 9999
            assert ack1.batch.tail.seq_num == 2
            await producer.close()


async def test_abort_during_definite_error_teardown_gives_session_closed_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import s2_sdk._client as client_module
    from s2_sdk import SessionClosedError

    teardown_entered = asyncio.Event()
    release_teardown = asyncio.Event()
    real_reset = client_module.Connection.reset_stream

    async def slow_reset(self: client_module.Connection, stream_id: int) -> None:
        teardown_entered.set()
        await release_teardown.wait()
        await real_reset(self, stream_id)

    monkeypatch.setattr(client_module.Connection, "reset_stream", slow_reset)

    async with MockServer() as server:
        url = f"http://127.0.0.1:{server.port}"
        async with S2("token", endpoints=Endpoints(account=url, basin=url)) as client:
            stream = client.basin("my-basin-1").stream("test")
            session = stream.append_session()
            ticket = await session.submit(AppendInput([AppendRecord(b"x")]))
            req = await server.next_request()
            req.respond(404, b'{"code":"stream_not_found","message":"missing"}')
            await asyncio.wait_for(teardown_entered.wait(), STEP_TIMEOUT)

            session.abort()
            release_teardown.set()
            with pytest.raises(SessionClosedError):
                await asyncio.wait_for(ticket, STEP_TIMEOUT)
