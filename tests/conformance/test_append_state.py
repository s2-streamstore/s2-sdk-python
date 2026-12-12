"""Python snapshot semantics and concurrent observations of append state (A9)."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import FrozenInstanceError

import pytest

from s2_sdk import (
    S2,
    AppendAck,
    AppendInput,
    AppendRecord,
    AppendSession,
    AppendSessionState,
    Batching,
    BatchSubmitTicket,
    Endpoints,
    Producer,
    ProducerState,
    RecordAck,
    RecordSubmitTicket,
    S2Stream,
    StreamPosition,
)
from tests.conformance._mock_server import STEP_TIMEOUT, MockServer


@pytest.fixture
async def endpoint() -> AsyncIterator[tuple[S2Stream, MockServer]]:
    async with MockServer() as server:
        url = f"http://127.0.0.1:{server.port}"
        async with S2("token", endpoints=Endpoints(account=url, basin=url)) as client:
            yield client.basin("my-basin-1").stream("test"), server


def _ack(seq_num: int) -> dict[str, dict[str, int]]:
    return {
        "start": {"seq_num": seq_num, "timestamp": 100},
        "end": {"seq_num": seq_num + 1, "timestamp": 100},
        "tail": {"seq_num": seq_num + 1, "timestamp": 100},
    }


@pytest.mark.rule("A9")
@pytest.mark.parametrize("producer", [False, True], ids=["session", "producer"])
async def test_snapshot_retained_independently_of_session_and_ticket(
    endpoint: tuple[S2Stream, MockServer], producer: bool
) -> None:
    stream, server = endpoint
    record = AppendRecord(b"x")
    session: AppendSession | Producer
    ticket: BatchSubmitTicket | RecordSubmitTicket
    if producer:
        session = stream.producer(batching=Batching(max_batch_records=1))
        ticket = await session.submit(record)
    else:
        session = stream.append_session()
        ticket = await session.submit(AppendInput([record]))
    pending = session.state()
    assert isinstance(pending, ProducerState if producer else AppendSessionState)
    with pytest.raises(FrozenInstanceError):
        setattr(pending, "unacked_bytes", 0)

    request = await server.next_request()
    request.respond(200)
    await asyncio.wait_for(request.inputs.get(), STEP_TIMEOUT)
    request.send_ack(_ack(0))
    ack = await asyncio.wait_for(ticket, STEP_TIMEOUT)
    await session.close()

    assert pending.status == "open"
    assert pending.unacked_bytes == 9
    assert pending.last_ack is None
    expected = AppendAck(
        StreamPosition(0, 100), StreamPosition(1, 100), StreamPosition(1, 100)
    )
    closed = session.state()
    assert closed.status == "closed"
    assert closed.last_ack == expected
    batch_ack = ack.batch if isinstance(ack, RecordAck) else ack
    batch_ack.start.seq_num = 12
    assert closed.last_ack == expected
    closed.last_ack.end.seq_num = 34
    assert session.state().last_ack == expected


@pytest.mark.rule("A9")
@pytest.mark.rule("C10")
async def test_backpressured_submit_snapshots_input_and_counts_only_accepted_bytes(
    endpoint: tuple[S2Stream, MockServer],
) -> None:
    stream, server = endpoint
    budget = 1024 * 1024
    session = stream.append_session(max_unacked_bytes=budget)
    record = AppendRecord(bytes(budget - 8))
    first = await session.submit(AppendInput([record]))
    request = await server.next_request()
    request.respond(200)
    await asyncio.wait_for(request.inputs.get(), STEP_TIMEOUT)

    inp = AppendInput([record], match_seq_num=1)
    second = asyncio.create_task(session.submit(inp))
    await asyncio.sleep(0)
    assert not second.done()
    inp.records.append(AppendRecord(b"late"))
    inp.match_seq_num = 99
    request.send_ack(_ack(0))
    # The ack releases the full budget and wakes the waiting submit. Whichever
    # operation has run, the public byte and batch counts must agree.
    async with asyncio.timeout(STEP_TIMEOUT):
        while True:
            state = session.state()
            assert state.unacked_bytes == budget * state.unacked_batches
            if state.acked_batches == 1:
                break
            await asyncio.sleep(0)

    await first
    ticket = await asyncio.wait_for(second, STEP_TIMEOUT)
    assert session.state().unacked_batches == 1
    sent = await asyncio.wait_for(request.inputs.get(), STEP_TIMEOUT)
    assert len(sent.records) == 1
    assert sent.match_seq_num == 1
    request.send_ack(_ack(1))
    assert (await asyncio.wait_for(ticket, STEP_TIMEOUT)).start.seq_num == 1
    await session.close()


@pytest.mark.rule("C10")
async def test_producer_sends_a_lingering_record_as_it_was_when_submitted(
    endpoint: tuple[S2Stream, MockServer],
) -> None:
    stream, server = endpoint
    producer = stream.producer()
    name = bytearray(b"name")
    record = AppendRecord(b"body", [(name, b"value")], timestamp=7)  # type: ignore[list-item]
    await producer.submit(record)
    name[:] = b"late"
    record.headers.append((b"more", b"late"))
    record.body = b"late"
    record.timestamp = 99

    flush = asyncio.create_task(producer.flush())
    request = await server.next_request()
    request.respond(200)
    sent = await asyncio.wait_for(request.inputs.get(), STEP_TIMEOUT)
    assert [
        (r.body, [(h.name, h.value) for h in r.headers], r.timestamp)
        for r in sent.records
    ] == [(b"body", [(b"name", b"value")], 7)]
    request.send_ack(_ack(0))
    await asyncio.wait_for(flush, STEP_TIMEOUT)
    await producer.close()
