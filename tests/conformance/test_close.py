import asyncio
from datetime import timedelta
from typing import Any

import pytest

from s2_sdk import (
    S2,
    AbortedError,
    AppendInput,
    Batching,
    ClientClosedError,
    Record,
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
    return AppendInput([Record(b"x")])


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


@pytest.mark.rule("C12", "A8c")
async def test_close_aborts_append_session(monkeypatch: pytest.MonkeyPatch) -> None:
    started = _hang_requests(monkeypatch)
    client = S2("token")
    stream = client.basin("my-basin-1").stream("s")
    idle = stream.append_session()
    session = stream.append_session()
    ticket = await session.submit(_input())
    await started.wait()

    await client.close()

    with pytest.raises(AbortedError):
        await ticket
    with pytest.raises(SessionClosedError) as closed:
        await session.submit(_input())
    assert isinstance(closed.value.failure, AbortedError)
    for _ in range(2):
        with pytest.raises(AbortedError):
            await session.close()
    # Nothing was pending, so this one closed cleanly.
    await idle.close()


@pytest.mark.rule("C12", "A8c")
async def test_close_aborts_producer(monkeypatch: pytest.MonkeyPatch) -> None:
    started = _hang_requests(monkeypatch)
    client = S2("token")
    stream = client.basin("my-basin-1").stream("s")
    producer = stream.producer(
        batching=Batching(max_records=1, linger=timedelta(hours=1))
    )
    lingering = stream.producer(batching=Batching(linger=timedelta(hours=1)))
    sent = await producer.submit(Record(b"x"))
    held = await lingering.submit(Record(b"x"))
    await started.wait()

    await client.close()

    with pytest.raises(AbortedError):
        await sent
    with pytest.raises(SessionClosedError) as closed:
        await held
    assert isinstance(closed.value.failure, AbortedError)
    for p in (producer, lingering):
        with pytest.raises(SessionClosedError):
            await p.submit(Record(b"x"))
        with pytest.raises(AbortedError):
            await p.close()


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
    # The failure is reported once.
    with pytest.raises(StopAsyncIteration):
        await session.__anext__()
