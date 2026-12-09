import asyncio
from datetime import timedelta

import pytest

from s2_sdk import (
    AppendRecord,
    BatchAccumulator,
    Batcher,
    Batching,
    ValidationError,
)

# The shared `batcher` vectors cover limits, chaining and termination; these
# cover what vectors cannot script: timing and the accumulator's push contract.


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
