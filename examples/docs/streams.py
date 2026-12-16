"""Documentation examples for Streams page.

These snippets are extracted by the docs build script.

Run with: python examples/docs/streams.py
Requires: S2_ACCESS_TOKEN, S2_BASIN environment variables
"""

import asyncio
import os
import time
from datetime import timedelta

from s2_sdk import (
    S2,
    AppendInput,
    AppendRecord,
    Batching,
    SeqNum,
    StreamConfig,
    TailOffset,
    Timestamp,
)

access_token = os.environ["S2_ACCESS_TOKEN"]
basin_name = os.environ["S2_BASIN"]


async def main():
    async with S2(access_token) as client:
        basin = client.basin(basin_name)
        stream_name = f"docs-streams-{int(time.time())}"

        # Ensure stream exists
        try:
            await basin.create_stream(stream_name)
        except Exception:
            pass

        # ANCHOR: simple-append
        stream = basin.stream(stream_name)
        ack = await stream.append(
            AppendInput(
                records=[
                    AppendRecord(body=b"first event"),
                    AppendRecord(body=b"second event"),
                ]
            )
        )

        # ack tells us where the records landed
        print(f"Wrote records {ack.start.seq_num} through {ack.end.seq_num - 1}")
        # ANCHOR_END: simple-append

        # ANCHOR: simple-read
        batch = await stream.read(
            start=SeqNum(0),
            count=100,
        )

        for record in batch.records:
            print(f"[{record.seq_num}] {record.body!r}")
        # ANCHOR_END: simple-read

        await append_session_example(stream)
        await producer_example(stream)
        await check_tail_example(stream)

        # Cleanup
        await basin.delete_stream(stream_name)

    print("Streams examples completed")


async def append_session_example(stream):
    # ANCHOR: append-session
    async with stream.append_session() as session:
        # Submit a batch — this enqueues it and returns a ticket
        ticket = await session.submit(
            AppendInput(
                records=[
                    AppendRecord(body=b"event-1"),
                    AppendRecord(body=b"event-2"),
                ]
            )
        )

        # The ticket resolves when the batch is durable
        ack = await ticket
        print(f"Durable at seq_num {ack.start.seq_num}")
    # ANCHOR_END: append-session


async def producer_example(stream):
    # ANCHOR: producer
    async with stream.producer(
        batching=Batching(linger=timedelta(milliseconds=5)),
    ) as producer:
        # Submit individual records
        ticket = await producer.submit(AppendRecord(body=b"my event"))

        # Get the exact sequence number for this record
        ack = await ticket
        print(f"Record durable at seq_num {ack.seq_num}")
    # ANCHOR_END: producer


async def check_tail_example(stream):
    # ANCHOR: check-tail
    tail = await stream.check_tail()
    print(f"Stream has {tail.seq_num} records")
    # ANCHOR_END: check-tail


async def auto_create_config_example(basin):
    # ANCHOR: auto-create-config
    # Applied only if the stream is created by an append or read on this
    # handle; ignored if it exists. Unset fields inherit the basin's default
    # stream configuration.
    stream = basin.stream(
        "my-stream", stream_config=StreamConfig(retention_policy=3600)
    )

    await stream.append(AppendInput(records=[AppendRecord(body=b"hello")]))
    await stream.read(start=SeqNum(0))

    # Sessions send the config each time they connect (read sessions on first pull).
    async with stream.append_session() as session:
        await session.submit(AppendInput(records=[AppendRecord(body=b"hello")]))
    async with stream.read_session(start=SeqNum(0), count=1) as session:
        async for record in session:
            print(record.body)
    # ANCHOR_END: auto-create-config


async def read_session_example(stream):
    # ANCHOR: read-session
    async with stream.read_session(start=SeqNum(0)) as session:
        async for record in session:
            print(f"[{record.seq_num}] {record.body!r}")
    # ANCHOR_END: read-session


async def read_session_tail_offset(stream):
    # ANCHOR: read-session-tail-offset
    # Start reading from 10 records before the current tail
    async with stream.read_session(start=TailOffset(10)) as session:
        async for record in session:
            print(f"[{record.seq_num}] {record.body!r}")
    # ANCHOR_END: read-session-tail-offset


async def read_session_timestamp(stream):
    # ANCHOR: read-session-timestamp
    # Start reading from a specific timestamp
    one_hour_ago_ms = int((time.time() - 3600) * 1000)
    async with stream.read_session(start=Timestamp(one_hour_ago_ms)) as session:
        async for record in session:
            print(f"[{record.seq_num}] {record.body!r}")
    # ANCHOR_END: read-session-timestamp


async def read_session_until(stream):
    # ANCHOR: read-session-until
    # Read records until a specific timestamp
    one_hour_ago_ms = int((time.time() - 3600) * 1000)
    async with stream.read_session(
        start=SeqNum(0),
        until=one_hour_ago_ms,
    ) as session:
        async for record in session:
            print(f"[{record.seq_num}] {record.body!r}")
    # ANCHOR_END: read-session-until


async def read_session_wait(stream):
    # ANCHOR: read-session-wait
    # Read all available records, then wait up to 30 seconds for new ones
    async with stream.read_session(
        start=SeqNum(0),
        wait=30,
    ) as session:
        async for record in session:
            print(f"[{record.seq_num}] {record.body!r}")
    # ANCHOR_END: read-session-wait


if __name__ == "__main__":
    asyncio.run(main())
