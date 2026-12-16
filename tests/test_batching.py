import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import timedelta

import pytest

from s2_sdk import (
    AppendRecord,
    BatchAccumulator,
    Batcher,
    Batching,
    ValidationError,
)

# The shared vectors cover limits, chaining and source consumption. These
# tests also exercise Python source errors and the accumulator's push contract.


@pytest.mark.asyncio
async def test_linger_completes_partial_batch():
    # spec: r1 A5
    async def records():
        yield AppendRecord(body=b"r1")
        await asyncio.sleep(0.1)
        yield AppendRecord(body=b"r2")
        yield AppendRecord(body=b"r3")

    batches = [
        len(batch.records)
        async for batch in Batcher(
            records(), batching=Batching(linger=timedelta(seconds=0.01))
        )
    ]
    assert batches == [1, 2]


@pytest.mark.asyncio
async def test_no_input_is_read_while_a_batch_awaits_consumption():
    # spec: r1 A5b
    read = 0

    async def records():
        nonlocal read
        while True:
            read += 1
            yield AppendRecord(body=b"x")

    batcher = Batcher(records(), batching=Batching(max_batch_records=2))
    await anext(batcher)
    await asyncio.sleep(0.05)
    assert read == 2
    await batcher.aclose()


@pytest.mark.parametrize("stop", [False, True], ids=["resume", "stop"])
async def test_source_error_arriving_after_a_linger_flush(stop, caplog):
    fail = asyncio.Event()
    raised = asyncio.Event()

    async def source() -> AsyncIterator[AppendRecord]:
        yield AppendRecord(b"first")
        await fail.wait()
        raised.set()
        raise RuntimeError("source failed")

    async with aclosing(
        Batcher(source(), batching=Batching(linger=timedelta(0)))
    ) as batches:
        assert list((await anext(batches)).records) == [AppendRecord(b"first")]
        fail.set()
        await asyncio.wait_for(raised.wait(), timeout=1)
        if not stop:
            with pytest.raises(RuntimeError, match="source failed"):
                await anext(batches)

    assert "Task exception was never retrieved" not in caplog.text


def test_accumulator_push_leaves_buffer_untouched_on_full_or_error():
    # spec: r1 A5c
    acc = BatchAccumulator(
        batching=Batching(max_batch_bytes=30), match_seq_num=2**64 - 2
    )
    small = AppendRecord(body=b"x" * 10)
    assert acc.push(small)
    with pytest.raises(ValidationError):
        acc.push(AppendRecord(body=b"x" * 100))
    assert not acc.push(small)
    assert (acc.record_count, acc.metered_bytes, acc.is_full) == (1, 18, False)

    acc.clear()
    assert acc.take() is None
    assert acc.push(small)
    batch = acc.take()
    assert batch is not None and batch.match_seq_num == 2**64 - 2
    # The chained match_seq_num is now the maximum: no record can follow.
    with pytest.raises(ValidationError):
        acc.push(small)
    assert acc.record_count == 0


@pytest.mark.rule("A5b")
async def test_batcher_preserves_linger_deadline_after_cancelled_pull():
    queue: asyncio.Queue[AppendRecord] = asyncio.Queue()
    queue.put_nowait(AppendRecord(b"first"))

    async def source():
        while True:
            yield await queue.get()

    async with aclosing(
        Batcher(source(), batching=Batching(linger=timedelta(milliseconds=80)))
    ) as batches:
        pull = asyncio.create_task(anext(batches))
        await asyncio.sleep(0.02)
        pull.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pull

        # Subsequent pull must still respect the original linger deadline rather
        # than hanging with timeout=None.
        batch = await asyncio.wait_for(anext(batches), timeout=1.0)
        assert [r.body for r in batch.records] == [b"first"]


@pytest.mark.rule("C10", "A5c")
async def test_batch_records_and_batcher_snapshot_overflow_record():
    from s2_sdk import batch_records

    body1 = bytearray(b"a" * 10)
    body2 = bytearray(b"b" * 10)
    r1 = AppendRecord(body=body1)
    r2 = AppendRecord(body=body2)

    # batch_records: mutating overflow record while handling batch 1 has no effect.
    # Each record is 8 + 10 = 18 metered bytes; max_batch_bytes=30 leaves 12 bytes
    # after r1 (>= MIN_RECORD_BYTES), so r2 is pulled and overflows before batch 1 yields.
    pulled = 0

    def sync_source():
        nonlocal pulled
        pulled += 1
        yield r1
        pulled += 1
        yield r2

    it = batch_records(sync_source(), batching=Batching(max_batch_bytes=30))
    first = next(it)
    assert pulled == 2
    assert [r.body for r in first.records] == [b"a" * 10]
    body2[:] = b"X" * 10
    second = next(it)
    assert [r.body for r in second.records] == [b"b" * 10]

    # Batcher: same guarantee for async overflow records.
    body3 = bytearray(b"c" * 10)
    body4 = bytearray(b"d" * 10)
    async_pulled = 0

    async def async_source():
        nonlocal async_pulled
        async_pulled += 1
        yield AppendRecord(body=body3)
        async_pulled += 1
        yield AppendRecord(body=body4)

    async with aclosing(
        Batcher(async_source(), batching=Batching(max_batch_bytes=30))
    ) as batches:
        b1 = await anext(batches)
        assert async_pulled == 2
        assert [r.body for r in b1.records] == [b"c" * 10]
        body4[:] = b"Y" * 10
        b2 = await anext(batches)
        assert [r.body for r in b2.records] == [b"d" * 10]


@pytest.mark.rule("A5b")
async def test_batcher_async_context_manager_closes_on_exit():
    queue: asyncio.Queue[AppendRecord] = asyncio.Queue()
    queue.put_nowait(AppendRecord(b"first"))

    async def source():
        while True:
            yield await queue.get()

    async with Batcher(source(), batching=Batching(linger=timedelta(0))) as batches:
        async for batch in batches:
            assert [r.body for r in batch.records] == [b"first"]
            break

    # Closing cancelled the pending receive, so later items stay in the queue.
    queue.put_nowait(AppendRecord(b"later"))
    await asyncio.sleep(0)
    assert queue.get_nowait().body == b"later"
    with pytest.raises(StopAsyncIteration):
        await anext(batches)
