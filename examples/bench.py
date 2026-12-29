"""Benchmark a temporary S2 stream, like s2 bench."""

import argparse
import asyncio
import math
import random
import re
import sys
from collections import Counter
from datetime import timedelta
from hashlib import sha256
from time import perf_counter
from uuid import uuid4

from s2_sdk import (
    S2,
    AppendRecord,
    AppendRetryPolicy,
    AppendTimingEvent,
    Batching,
    ReadTimingEvent,
    Retry,
    S2Stream,
    SeqNum,
    SequencedRecord,
    StreamConfig,
    Timestamping,
    TimestampingMode,
    metered_bytes,
)

MIB = 1024**2
MAX_PENDING = 262_144
READ_TIMEOUT = 300
OVERHEAD = metered_bytes(AppendRecord(body=b"", headers=[(b"hash", bytes(8))]))


def duration(value: str) -> float:
    units = {"ms": 1, "s": 1000, "m": 60_000, "h": 3_600_000}
    parts = re.findall(r"(\d+)(ms|s|m|h)", value)
    if not parts or "".join(n + unit for n, unit in parts) != value:
        raise argparse.ArgumentTypeError("expected a duration like 5ms, 1m30s or 1h")
    millis = sum(int(n) * units[unit] for n, unit in parts)
    if millis > 2_147_483_647:
        raise argparse.ArgumentTypeError("duration exceeds 2147483647ms")
    return millis / 1000


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="uv run poe bench", description=__doc__)
    parser.add_argument("basin", help="existing basin name or s2:// URI")
    parser.add_argument("-c", "--storage-class", help="defaults to the basin setting")
    parser.add_argument(
        "-b", "--record-size", type=int, default=8192, help="metered bytes (8192)"
    )
    parser.add_argument(
        "-t", "--target-mibps", type=int, default=1, help="write rate in MiB/s (1)"
    )
    parser.add_argument(
        "-d", "--duration", type=duration, default="60s", help="measurement time (60s)"
    )
    parser.add_argument(
        "--warmup",
        type=duration,
        default="0s",
        help="additional time before sampling (0s)",
    )
    parser.add_argument(
        "-w",
        "--catchup-delay",
        type=duration,
        default="20s",
        help="pause before replay (20s)",
    )
    parser.add_argument(
        "--linger", type=duration, help="0ms up to 200 records/s, otherwise 5ms"
    )
    args = parser.parse_args()
    if not 128 <= args.record_size < MIB:
        parser.error("record size must be between 128 and 1048575 bytes")
    if args.target_mibps < 1 or not args.duration:
        parser.error("target MiB/s and duration must be positive")
    args.basin = args.basin.removeprefix("s2://")
    args.rate = args.target_mibps * MIB / args.record_size
    if args.linger is None:
        args.linger = 0 if args.rate <= 200 else 0.005
    return args


class Chain:
    """Use the Node example's 64-bit truncated SHA-256 for a dependency-free check."""

    def __init__(self, record_size: int):
        self.body_size = record_size - OVERHEAD
        self.count = 0
        self.digest = bytes(8)

    def advance(self, body: bytes) -> None:
        self.digest = sha256(self.digest + body).digest()[:8]
        self.count += 1

    def verify(self, record: SequencedRecord) -> None:
        if record.seq_num != self.count or len(record.body) != self.body_size:
            raise ValueError(
                f"Expected record {self.count}, got invalid record {record.seq_num}"
            )
        self.advance(record.body)
        if record.headers != [(b"hash", self.digest)]:
            raise ValueError(f"Hash mismatch at {record.seq_num}")

    def check(self, written: "Chain") -> None:
        if self.count != written.count or self.digest != written.digest:
            raise ValueError(
                f"Verification failed ({self.count} read, {written.count} written)"
            )


class Histogram:
    """Count microseconds instead of retaining every record's latency."""

    def __init__(self) -> None:
        self.buckets: Counter[int] = Counter()

    def record(self, seconds: float) -> None:
        self.buckets[round(seconds * 1_000_000)] += 1

    def report(self, label: str) -> None:
        total = self.buckets.total()
        ranks = [
            1,
            math.ceil(total * 0.5),
            math.ceil(total * 0.9),
            math.ceil(total * 0.99),
            total,
        ]
        seen = 0
        values = []
        for us, count in sorted(self.buckets.items()):
            seen += count
            while ranks and seen >= ranks[0]:
                values.append(f"{us / 1000:10.3f}")
                ranks.pop(0)
        print(f"{label:20}", *values)


class Timings:
    def __init__(self) -> None:
        self.cutoff = 0.0
        self.appends: dict[int, tuple[float, float]] = {}
        self.reads: dict[int, float] = {}
        self.to_accept = Histogram()
        self.to_send = Histogram()
        self.ack_total = Histogram()
        self.ack_wire = Histogram()
        self.e2e_total = Histogram()
        self.e2e_wire = Histogram()
        self.matched = 0
        self.overflow = False

    # A read can beat its ack, and the batch boundaries can differ. Only
    # submission time determines whether a matched record belongs to warmup.
    def match(self, submitted: float, sent: float, received: float) -> None:
        self.matched += 1
        if submitted >= self.cutoff:
            self.e2e_total.record(received - submitted)
            self.e2e_wire.record(received - sent)

    def on_append(self, event: AppendTimingEvent) -> None:
        for record in event.records or ():
            submitted = record.submitted_at
            if submitted >= self.cutoff:
                self.to_accept.record(record.accepted_at - submitted)
                self.to_send.record(event.sent_at - submitted)
                self.ack_total.record(event.acked_at - submitted)
                self.ack_wire.record(event.acked_at - event.sent_at)
            received = self.reads.pop(record.seq_num, None)
            if received is not None:
                self.match(submitted, event.sent_at, received)
            elif len(self.appends) < MAX_PENDING:
                self.appends[record.seq_num] = submitted, event.sent_at
            else:
                self.overflow = True

    def on_read(self, event: ReadTimingEvent) -> None:
        for seq_nums in event.seq_num_ranges:
            for seq in seq_nums:
                append = self.appends.pop(seq, None)
                if append is not None:
                    self.match(*append, event.received_at)
                elif len(self.reads) < MAX_PENDING:
                    self.reads[seq] = event.received_at
                else:
                    self.overflow = True

    def report(self, count: int, lag: float) -> None:
        rows = {
            "Submit to accept": self.to_accept,
            "Submit to send": self.to_send,
            "Ack total": self.ack_total,
            "Ack wire": self.ack_wire,
            "End-to-end total": self.e2e_total,
            "End-to-end wire": self.e2e_wire,
        }
        # The SDK isolates callback errors. Fail visibly if samples are missing.
        n = self.ack_total.buckets.total()
        if self.overflow:
            raise RuntimeError(f"More than {MAX_PENDING} unmatched timings")
        if (
            self.matched != count
            or self.appends
            or self.reads
            or any(h.buckets.total() != n for h in rows.values())
        ):
            raise RuntimeError(f"Incomplete timings: matched {self.matched} of {count}")
        if not n:
            raise RuntimeError("No records submitted after warmup")
        print(f"Latency in ms (n={n}, max schedule lag {lag * 1000:.1f}ms)")
        print(
            " " * 20, *(f"{name:>10}" for name in ("min", "p50", "p90", "p99", "max"))
        )
        for label, histogram in rows.items():
            histogram.report(label)


def throughput(label: str, chain: Chain, start: float) -> None:
    seconds = perf_counter() - start
    rate = chain.count / seconds
    mibps = rate * (chain.body_size + OVERHEAD) / MIB
    print(
        f"{label}: {mibps:.2f} MiB/s, {rate:.0f} records/s ({chain.count} records in {seconds:.2f}s)"
    )


async def write(
    stream: S2Stream, args: argparse.Namespace, written: Chain, start: float
) -> float:
    rng = random.Random(42)
    deadline = start + args.warmup + args.duration
    lag = 0.0
    batching = Batching(linger=timedelta(seconds=args.linger))
    async with stream.producer(batching=batching) as producer:
        while (now := perf_counter()) < deadline:
            due = start + written.count / args.rate
            if due > now:
                await asyncio.sleep(min(deadline, due) - now)
                continue
            if now >= start + args.warmup:
                lag = max(lag, now - due)
            body = rng.randbytes(written.body_size)
            written.advance(body)
            # Pipeline submissions. Exiting the context waits for all acks.
            await producer.submit(
                AppendRecord(body=body, headers=[(b"hash", written.digest)])
            )
            if written.count % 256 == 0:
                await asyncio.sleep(0)  # Let sockets and timers run under overload.
    return lag


async def run(stream: S2Stream, args: argparse.Namespace) -> None:
    timings = Timings()
    live = stream.with_timing(on_append=timings.on_append, on_read=timings.on_read)
    written = Chain(args.record_size)
    read = Chain(args.record_size)
    done = False

    async with live.read_batch_session(start=SeqNum(0)) as session:
        # Establish the live read before starting the clock.
        async for _ in session.until_caught_up():
            raise RuntimeError("Temporary stream was not empty")

        async def read_live() -> None:
            async for batch in session:
                for record in batch.records:
                    read.verify(record)
                if done and read.count == written.count:
                    return
            raise RuntimeError("Live read ended early")

        start = perf_counter()
        timings.cutoff = start + args.warmup
        async with asyncio.TaskGroup() as tasks:
            reader = tasks.create_task(read_live())
            lag = await write(live, args, written, start)
            throughput("Write", written, start)
            done = True
            if read.count == written.count:
                reader.cancel()  # Already blocked waiting for the next batch.
            else:
                async with asyncio.timeout(READ_TIMEOUT):
                    await reader
        read.check(written)
        throughput("Read", read, start)
    timings.report(written.count, lag)

    await asyncio.sleep(args.catchup_delay)
    replay = Chain(args.record_size)
    async with (
        asyncio.timeout(READ_TIMEOUT),
        stream.read_batch_session(start=SeqNum(0), wait=0) as catchup,
    ):
        start = perf_counter()
        async for batch in catchup:
            for record in batch.records:
                replay.verify(record)
        replay.check(written)
        throughput("Catchup", replay, start)


async def main(args: argparse.Namespace) -> None:
    retry = Retry(append_retry_policy=AppendRetryPolicy.NO_SIDE_EFFECTS)
    async with S2.from_env(retry=retry) as s2:
        basin = s2[args.basin]
        name = f"bench/{uuid4()}"
        # Allow time for producer shutdown, live drain and replay.
        retention = max(
            3600, math.ceil(args.warmup + args.duration + args.catchup_delay) + 900
        )
        config = StreamConfig(
            storage_class=args.storage_class,
            retention_policy=retention,
            delete_on_empty_min_age=60,
            timestamping=Timestamping(mode=TimestampingMode.ARRIVAL),
        )
        print(f"Creating temporary stream s2://{args.basin}/{name}")
        await basin.create_stream(name, config=config)
        try:
            print(
                f"Target {args.target_mibps} MiB/s, {args.record_size} bytes, {args.linger * 1000:g}ms linger, {args.warmup:g}s warmup + {args.duration:g}s"
            )
            await run(basin[name], args)
        finally:
            await basin.delete_stream(name)


if __name__ == "__main__":
    try:
        asyncio.run(main(parse_args()))
    except KeyboardInterrupt:
        sys.exit(130)
