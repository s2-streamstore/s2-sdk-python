import asyncio
from datetime import timedelta
from typing import Any

import pytest

from s2_sdk import (
    S2,
    AbortedError,
    AppendInput,
    AppendRecord,
    Batching,
    ClientClosedError,
    RecordSubmitTicket,
    S2Error,
    SeqNum,
    SessionClosedError,
)
from s2_sdk._client import ConnectionPool


def _hang_requests(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Make every request wait forever; the event is set once one has started."""
    started = asyncio.Event()

    async def checkout(self: ConnectionPool, base_url: str) -> Any:
        self.check_open()
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(ConnectionPool, "checkout", checkout)
    return started


def _input() -> AppendInput:
    return AppendInput([AppendRecord(b"x")])


@pytest.mark.rule("C12")
async def test_close_fails_in_flight_and_later_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = _hang_requests(monkeypatch)
    client = S2("token")
    stream = client.basin("my-basin-1").stream("s")
    in_flight = asyncio.create_task(stream.append(_input()))
    pages = client.list_all_basins()
    await started.wait()

    await client.close()
    await client.close()

    with pytest.raises(AbortedError) as aborted:
        await in_flight
    assert not aborted.value.has_no_side_effects
    assert aborted.value.__cause__ is None
    assert not in_flight.cancelled()

    calls: list[Any] = [
        client.list_basins,
        stream.check_tail,
        lambda: stream.append(_input()),
        pages.__anext__,
    ]
    for call in calls:
        with pytest.raises(ClientClosedError):
            await call()
    for open_session in (stream.append_session, stream.producer):
        with pytest.raises(ClientClosedError):
            open_session()
    with pytest.raises(ClientClosedError):
        stream.read_session(start=SeqNum(0))


@pytest.mark.rule("C12")
async def test_caller_cancellation_is_not_reported_as_abort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = _hang_requests(monkeypatch)
    client = S2("token")
    in_flight = asyncio.create_task(client.list_basins())
    await started.wait()
    in_flight.cancel()
    await client.close()
    with pytest.raises(asyncio.CancelledError):
        await in_flight


@pytest.mark.rule("C12")
async def test_caller_cancellation_during_dial_is_not_reported_as_abort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()

    async def slow_dial(self: ConnectionPool, base_url: str) -> Any:
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(ConnectionPool, "_dial", slow_dial)
    client = S2("token")
    in_flight = asyncio.create_task(client.list_basins())
    await started.wait()
    in_flight.cancel()
    await client.close()
    with pytest.raises(asyncio.CancelledError):
        await in_flight


@pytest.mark.rule("C12", "R9d")
async def test_close_aborts_read_session(monkeypatch: pytest.MonkeyPatch) -> None:
    started = _hang_requests(monkeypatch)
    client = S2("token")
    stream = client.basin("my-basin-1").stream("s")
    unstarted = stream.read_session(start=SeqNum(0))
    session = stream.read_session(start=SeqNum(0))
    parked = asyncio.create_task(session.__anext__())
    await started.wait()

    await client.close()

    error: S2Error
    with pytest.raises(AbortedError) as aborted:
        await parked
    error = aborted.value
    assert error.has_no_side_effects
    with pytest.raises(AbortedError):
        await unstarted.__anext__()
    # Later pulls keep failing: only a stop condition ends iteration cleanly.
    with pytest.raises(AbortedError) as again:
        await session.__anext__()
    assert again.value is error


@pytest.mark.rule("A8c")
async def test_cancelled_worker_aborts_its_lingering_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = _hang_requests(monkeypatch)
    async with S2("token") as client:
        stream = client.basin("my-basin-1").stream("s")
        producer = stream.producer(batching=Batching(linger=timedelta(minutes=1)))
        accepted: asyncio.Future[RecordSubmitTicket] = (
            asyncio.get_running_loop().create_future()
        )

        async def worker() -> None:
            async with producer:
                accepted.set_result(await producer.submit(AppendRecord(b"work")))
                await asyncio.Event().wait()

        task = asyncio.create_task(worker())
        ticket = await accepted
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        with pytest.raises(SessionClosedError) as unsent:
            await ticket
        with pytest.raises(AbortedError) as aborted:
            await producer.close()
        assert unsent.value.failure is aborted.value
        assert isinstance(aborted.value.__cause__, asyncio.CancelledError)
        assert not started.is_set()
