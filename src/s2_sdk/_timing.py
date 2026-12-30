from __future__ import annotations

import asyncio
import logging
import types
from collections.abc import Callable, Sequence
from typing import Any

from s2_sdk._types import (
    AppendAck,
    AppendTimingEvent,
    AppendTimingOperation,
    RecordTiming,
    SequencedRecord,
)

logger = logging.getLogger(__name__)


def _log_observer_debug(msg: str, *args: object) -> None:
    try:
        logger.debug(msg, *args)
    except (Exception, asyncio.CancelledError):
        pass


def notify_callback(
    name: str,
    callback: Callable[[Any], object],
    event: Any,
) -> None:
    """Invoke a synchronous observer callback without letting failures escape."""
    try:
        result = callback(event)
        if type(result) is types.CoroutineType:
            result.close()
            _log_observer_debug("%s returned a coroutine, which was not awaited", name)
    except (Exception, asyncio.CancelledError) as e:
        _log_observer_debug("%s raised %s", name, type(e).__name__)


class AppendTimer:
    """Per-batch monotonic lifecycle instants for ``Timing.on_append``."""

    __slots__ = (
        "submitted_at",
        "accepted_at",
        "first_sent_at",
        "sent_at",
        "send_attempts",
        "record_timings",
    )

    def __init__(
        self,
        submitted_at: float,
        accepted_at: float,
        record_timings: list[tuple[float, float]] | None = None,
    ) -> None:
        self.submitted_at = submitted_at
        self.accepted_at = accepted_at
        self.first_sent_at: float | None = None
        self.sent_at: float | None = None
        self.send_attempts = 0
        self.record_timings = record_timings

    def record_send(self, sent_at: float) -> None:
        if self.first_sent_at is None:
            self.first_sent_at = sent_at
        self.sent_at = sent_at
        self.send_attempts += 1

    def build_event(
        self,
        *,
        operation: AppendTimingOperation,
        basin: str,
        stream: str,
        ack: AppendAck,
        metered_bytes: int,
        num_records: int,
        acked_at: float,
    ) -> AppendTimingEvent:
        assert (
            self.first_sent_at is not None
            and self.sent_at is not None
            and self.send_attempts >= 1
        ), "append settled without transport handoff"
        records: tuple[RecordTiming, ...] | None = None
        if self.record_timings is not None:
            base_seq = ack.start.seq_num
            records = tuple(
                RecordTiming(
                    seq_num=base_seq + i,
                    submitted_at=sub,
                    accepted_at=acc,
                )
                for i, (sub, acc) in enumerate(self.record_timings)
            )
        return AppendTimingEvent(
            operation=operation,
            basin=basin,
            stream=stream,
            ack=ack,
            metered_bytes=metered_bytes,
            num_records=num_records,
            submitted_at=self.submitted_at,
            accepted_at=self.accepted_at,
            first_sent_at=self.first_sent_at,
            sent_at=self.sent_at,
            acked_at=acked_at,
            send_attempts=self.send_attempts,
            records=records,
        )


def seq_num_ranges(records: Sequence[SequencedRecord]) -> tuple[range, ...]:
    """Ordered, maximal contiguous half-open ranges covering ``records``."""
    ranges: list[range] = []
    start = records[0].seq_num
    end = start + 1
    for i in range(1, len(records)):
        seq = records[i].seq_num
        if seq == end:
            end += 1
        else:
            ranges.append(range(start, end))
            start = seq
            end = seq + 1
    ranges.append(range(start, end))
    return tuple(ranges)
