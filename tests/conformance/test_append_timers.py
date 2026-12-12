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
            await asyncio.sleep(1.5 * idle_timeout)
            assert request.closed.is_set()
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
