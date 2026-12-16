from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Iterable, Iterator, Sequence
from typing import Any, Self

from s2_sdk._exceptions import ValidationError, fallible
from s2_sdk._types import (
    _U64_MAX,
    MAX_BATCH_BYTES,
    MAX_BATCH_RECORDS,
    MAX_FENCING_TOKEN_BYTES,
    MAX_RECORD_BYTES,
    MIN_RECORD_BYTES,
    AppendInput,
    AppendRecord,
    Batching,
    _check_duration,
    _check_int,
    _record_metered_bytes,
    _snapshot_record,
)


def validate_fencing_token(token: str | None) -> None:
    if token is None:
        return
    if not isinstance(token, str):
        raise ValidationError(f"fencing_token must be a str or None, got {token!r}")
    if len(token.encode()) > MAX_FENCING_TOKEN_BYTES:
        raise ValidationError(
            f"Fencing token must not exceed {MAX_FENCING_TOKEN_BYTES} bytes"
        )


def validate_batching(batching: Batching) -> None:
    if not isinstance(batching, Batching):
        raise ValidationError(
            f"batching must be a Batching, got {type(batching).__name__}"
        )
    _check_int("max_batch_records", batching.max_batch_records, 1, MAX_BATCH_RECORDS)
    _check_int(
        "max_batch_bytes", batching.max_batch_bytes, MIN_RECORD_BYTES, MAX_BATCH_BYTES
    )
    _check_duration("linger", batching.linger)


def validate_record_shape(record: object) -> None:
    """Validate that ``record`` is an :class:`AppendRecord` with bytes/bytearray body and headers."""
    if not isinstance(record, AppendRecord):
        raise ValidationError(
            f"record must be an AppendRecord, got {type(record).__name__}"
        )
    if not isinstance(record.body, (bytes, bytearray)):
        raise ValidationError(
            f"record.body must be bytes or bytearray, got {type(record.body).__name__}"
        )
    headers = record.headers
    if not isinstance(headers, Sequence) or isinstance(
        headers, (str, bytes, bytearray)
    ):
        raise ValidationError(
            "record.headers must be a sequence of (bytes, bytes) pairs"
        )
    for item in headers:
        if (
            not isinstance(item, tuple)
            or len(item) != 2
            or not isinstance(item[0], (bytes, bytearray))
            or not isinstance(item[1], (bytes, bytearray))
        ):
            raise ValidationError("record.headers items must be (bytes, bytes) pairs")


def validate_record(record: AppendRecord, max_batch_bytes: int) -> int:
    """Check a record that is to be batched, returning its metered bytes."""
    validate_record_shape(record)
    nbytes = _record_metered_bytes(record)
    if nbytes > MAX_RECORD_BYTES:
        raise ValidationError(
            f"Record of {nbytes} metered bytes exceeds the limit of {MAX_RECORD_BYTES}"
        )
    if nbytes > max_batch_bytes:
        raise ValidationError(
            f"Record of {nbytes} metered bytes exceeds max_batch_bytes of "
            f"{max_batch_bytes}"
        )
    if record.timestamp is not None:
        _check_int("record timestamp", record.timestamp)
    return nbytes


class BatchAccumulator:
    """Builds batches of records one record at a time, without timers.

    .. code-block:: python

        acc = BatchAccumulator(batching=Batching(max_batch_records=100))
        for record in records:
            if not acc.push(record):
                send(acc.take())
                acc.push(record)
        if (batch := acc.take()) is not None:
            send(batch)

    Args:
        batching: Limits for a batch. ``linger`` is not used.
        match_seq_num: Expected sequence number of the first record of the
            first batch. Each batch taken advances it by its record count.
        fencing_token: Fencing token set on every batch.
    """

    __slots__ = (
        "_bytes",
        "_fencing_token",
        "_match_seq_num",
        "_max_bytes",
        "_max_records",
        "_records",
    )

    @fallible
    def __init__(
        self,
        *,
        batching: Batching | None = None,
        match_seq_num: int | None = None,
        fencing_token: str | None = None,
    ) -> None:
        if batching is None:
            batching = Batching()
        validate_batching(batching)
        validate_fencing_token(fencing_token)
        if match_seq_num is not None:
            _check_int("match_seq_num", match_seq_num)
        self._max_records = batching.max_batch_records
        self._max_bytes = batching.max_batch_bytes
        self._match_seq_num = match_seq_num
        self._fencing_token = fencing_token
        self._records: list[AppendRecord] = []
        self._bytes = 0

    @property
    def record_count(self) -> int:
        """Number of buffered records."""
        return len(self._records)

    @property
    def metered_bytes(self) -> int:
        """Metered bytes of the buffered records."""
        return self._bytes

    @property
    def is_full(self) -> bool:
        """Whether no further record could fit in the buffered batch."""
        return (
            len(self._records) >= self._max_records
            or self._max_bytes - self._bytes < MIN_RECORD_BYTES
        )

    @fallible
    def push(self, record: AppendRecord) -> bool:
        """Add ``record`` to the buffered batch.

        Returns ``False``, without taking the record, if it does not fit in
        the buffered batch: :meth:`take` the batch, then push the record again.

        Raises:
            ValidationError: The record is invalid, or is too large for any
                batch, or would be matched to a sequence number beyond the
                maximum. The buffered batch is left as it was.
        """
        validate_record_shape(record)
        record = _snapshot_record(record)
        nbytes = validate_record(record, self._max_bytes)
        if self._records and (
            len(self._records) >= self._max_records
            or self._bytes + nbytes > self._max_bytes
        ):
            return False
        if (
            self._match_seq_num is not None
            and self._match_seq_num + len(self._records) + 1 > _U64_MAX
        ):
            raise ValidationError(
                "Record would be matched to a seq num beyond the maximum"
            )
        self._records.append(record)
        self._bytes += nbytes
        return True

    def take(self) -> AppendInput | None:
        """Take the buffered batch, or ``None`` if nothing is buffered."""
        if not self._records:
            return None
        batch = AppendInput(
            records=self._records,
            match_seq_num=self._match_seq_num,
            fencing_token=self._fencing_token,
        )
        if self._match_seq_num is not None:
            self._match_seq_num += len(self._records)
        self._records = []
        self._bytes = 0
        return batch

    def clear(self) -> None:
        """Drop the buffered records. ``match_seq_num`` does not advance."""
        self._records = []
        self._bytes = 0


@fallible
def batch_records(
    records: Iterable[AppendRecord],
    *,
    batching: Batching | None = None,
    match_seq_num: int | None = None,
    fencing_token: str | None = None,
) -> Iterator[AppendInput]:
    """Lazily group ``records`` into batches, without timers.

    A batch is yielded as soon as it is full or the next record does not fit,
    and whatever remains is yielded when ``records`` ends. Options are as for
    :class:`BatchAccumulator` and are checked before any record is consumed.

    Raises:
        ValidationError: Raised from iteration at an invalid record. Batches
            before it were yielded; the partial batch is dropped.
    """
    acc = BatchAccumulator(
        batching=batching, match_seq_num=match_seq_num, fencing_token=fencing_token
    )

    def batches() -> Iterator[AppendInput]:
        for record in records:
            if not acc.push(record):
                overflow = _snapshot_record(record)
                batch = acc.take()
                assert batch is not None
                yield batch
                acc.push(overflow)
            if acc.is_full:
                batch = acc.take()
                assert batch is not None
                yield batch
        batch = acc.take()
        if batch is not None:
            yield batch

    return batches()


_END: Any = object()


class Batcher(AsyncIterator[AppendInput]):
    """Async iterator that groups an async iterable of records into batches.

    A batch is yielded once it is full, the next record does not fit, or
    ``linger`` has passed since its first record arrived. Whatever remains is
    yielded when ``records`` ends. Meant for a single consumer.

    .. code-block:: python

        async with Batcher(records, match_seq_num=0) as batches:
            async for batch in batches:
                await session.submit(batch)

    Args:
        records: Records to batch.
        batching: Limits for a batch and how long to wait for it to fill.
        match_seq_num: Expected sequence number of the first record of the
            first batch. Each batch advances it by its record count.
        fencing_token: Fencing token set on every batch.

    Note:
        If ``records`` raises or yields an invalid record, iteration raises
        and the partial batch is dropped. When linger expires, one pending
        receive can take a record while the caller handles the yielded batch.
        Use ``async with`` (or await :meth:`aclose`) when leaving the loop
        early. Closing discards any record already taken for the next batch.
    """

    __slots__ = (
        "_acc",
        "_deadline",
        "_done",
        "_linger",
        "_next",
        "_overflow",
        "_records",
    )

    @fallible
    def __init__(
        self,
        records: AsyncIterable[AppendRecord],
        *,
        batching: Batching | None = None,
        match_seq_num: int | None = None,
        fencing_token: str | None = None,
    ) -> None:
        if batching is None:
            batching = Batching()
        self._acc = BatchAccumulator(
            batching=batching, match_seq_num=match_seq_num, fencing_token=fencing_token
        )
        self._linger = batching.linger.total_seconds()
        if not hasattr(records, "__aiter__"):
            raise ValidationError(
                f"records must be an AsyncIterable, got {type(records).__name__}"
            )
        self._records = records.__aiter__()
        # The read of the next record, kept across calls when linger cuts it short.
        self._next: asyncio.Task[AppendRecord] | None = None
        # A record that did not fit in the batch just yielded.
        self._overflow: AppendRecord | None = None
        # Linger deadline for the batch currently being accumulated (preserved
        # across canceled __anext__ waits).
        self._deadline: float | None = None
        self._done = False

    def __aiter__(self) -> Self:
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.aclose()

    async def _read(self) -> AppendRecord:
        return await anext(self._records, _END)

    async def __anext__(self) -> AppendInput:
        if self._done:
            raise StopAsyncIteration
        acc = self._acc
        loop = asyncio.get_running_loop()
        try:
            if self._overflow is not None:
                record, self._overflow = self._overflow, None
                acc.push(record)
                self._deadline = loop.time() + self._linger
            while not acc.is_full:
                if self._next is None:
                    self._next = loop.create_task(self._read())
                timeout = None
                if self._deadline is not None:
                    timeout = max(0.0, self._deadline - loop.time())
                done, _ = await asyncio.wait((self._next,), timeout=timeout)
                if not done:
                    break
                task, self._next = self._next, None
                record = task.result()
                if record is _END:
                    self._done = True
                    break
                if not acc.push(record):
                    self._overflow = _snapshot_record(record)
                    break
                if self._deadline is None:
                    self._deadline = loop.time() + self._linger
        except Exception:
            await self.aclose()
            raise
        self._deadline = None
        batch = acc.take()
        if batch is None:
            raise StopAsyncIteration
        return batch

    async def aclose(self) -> None:
        """Stop batching, cancel any pending receive and discard buffered records."""
        self._done = True
        self._overflow = None
        self._deadline = None
        self._acc.clear()
        task, self._next = self._next, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
