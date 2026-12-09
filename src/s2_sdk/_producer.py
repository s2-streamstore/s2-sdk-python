from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from typing import Self

from s2_sdk._append_session import AppendSession, BatchSubmitTicket
from s2_sdk._batching import BatchAccumulator
from s2_sdk._client import HttpClient
from s2_sdk._exceptions import (
    AbortedError,
    S2Error,
    SessionClosedError,
    fallible,
    normalize_exception,
    retrieve_task_exception_if_present,
    set_and_retrieve_future_exception,
)
from s2_sdk._types import (
    AppendAck,
    AppendInput,
    Batching,
    Compression,
    IndexedAppendAck,
    Record,
    Retry,
    StreamConfig,
)


@dataclass(slots=True)
class _UnackedBatch:
    ticket: BatchSubmitTicket
    indexed_ack_futs: tuple[asyncio.Future[IndexedAppendAck], ...]
    indexed_acks_resolved_fut: asyncio.Future[None]


class Producer:
    """High-level interface for submitting individual records.

    Handles batching into :class:`AppendInput` automatically and uses an
    append session internally.

    Use it as an async context manager, or call :meth:`close` explicitly to close the producer.

    Caution:
        Returned by :meth:`S2Stream.producer`. Do not instantiate directly.
    """

    __slots__ = (
        "__weakref__",
        "_accumulator",
        "_indexed_ack_futs",
        "_last_batch_indexed_acks_resolved_fut",
        "_drain_task",
        "_drain_task_wakeup",
        "_batch_submit_lock",
        "_final_batch_submit_done",
        "_fencing_token",
        "_linger_task",
        "_match_seq_num",
        "_unacked",
        "_session",
        "_closed",
        "_error",
    )

    def __init__(
        self,
        client: HttpClient,
        stream_name: str,
        retry: Retry,
        compression: Compression,
        fencing_token: str | None,
        match_seq_num: int | None,
        max_unacked_bytes: int,
        batching: Batching,
        encryption_key: str | None = None,
        stream_config: StreamConfig | None = None,
    ) -> None:
        self._session = AppendSession(
            client=client,
            stream_name=stream_name,
            retry=retry,
            compression=compression,
            max_unacked_bytes=max_unacked_bytes,
            max_unacked_batches=None,
            encryption_key=encryption_key,
            stream_config=stream_config,
        )
        self._fencing_token = fencing_token
        self._match_seq_num = match_seq_num
        self._accumulator = BatchAccumulator(batching)

        self._indexed_ack_futs: list[asyncio.Future[IndexedAppendAck]] = []
        self._batch_submit_lock = asyncio.Lock()
        self._last_batch_indexed_acks_resolved_fut: asyncio.Future[None] | None = None
        self._linger_task: asyncio.Task[None] | None = None
        self._unacked: deque[_UnackedBatch] = deque()
        self._drain_task_wakeup = asyncio.Event()
        self._drain_task = asyncio.get_running_loop().create_task(self._drain_acks())
        self._closed = False
        self._final_batch_submit_done = False
        self._error: BaseException | None = None
        client._pool.register_session(self)

    @fallible
    async def submit(self, record: Record) -> RecordSubmitTicket:
        """Submit a record for appending.

        Waits when backpressure limits are reached.
        """
        if self._closed:
            failure = self._error if isinstance(self._error, S2Error) else None
            raise SessionClosedError("Producer is closed", failure)
        if self._error is not None:
            raise self._error

        if (
            not self._accumulator.is_empty()
            and self._accumulator.would_exceed_max_bytes(record)
        ):
            await self._submit_batch_now()

        loop = asyncio.get_running_loop()
        ack_fut: asyncio.Future[IndexedAppendAck] = loop.create_future()
        self._indexed_ack_futs.append(ack_fut)

        first_in_batch = self._accumulator.is_empty()
        self._accumulator.add(record)
        if self._accumulator.is_full():
            await self._submit_batch_now()
        elif first_in_batch and self._accumulator.linger > 0:
            linger_task = loop.create_task(self._submit_batch_after_linger())
            linger_task.add_done_callback(retrieve_task_exception_if_present)
            self._linger_task = linger_task

        return RecordSubmitTicket(ack_fut)

    @fallible
    async def flush(self) -> None:
        """Wait for all submitted records to be appended."""
        if self._closed:
            raise SessionClosedError("Producer is closed")
        if self._error is not None:
            raise self._error

        await self._submit_batch_now()
        indexed_acks_resolved_fut = self._last_batch_indexed_acks_resolved_fut
        if indexed_acks_resolved_fut is not None:
            await asyncio.shield(indexed_acks_resolved_fut)

    @fallible
    async def close(self) -> None:
        """Close the producer and wait for all submitted records to be appended."""
        if self._closed:
            await self._drain_task
        else:
            self._closed = True
            try:
                await self._submit_batch_now()
                await self._session.close()
            finally:
                self._final_batch_submit_done = True
                self._drain_task_wakeup.set()
                await self._drain_task
        if self._error is not None:
            raise self._error

    def _abort(self) -> None:
        """Close immediately. Submitted batches fail with :class:`AbortedError`
        and lingering records with :class:`SessionClosedError`; the producer
        fails with :class:`AbortedError` if anything was pending."""
        if self._closed:
            return
        self._closed = True
        lingering = tuple(self._indexed_ack_futs)
        self._indexed_ack_futs.clear()
        aborted = None
        if lingering or self._unacked or self._batch_submit_lock.locked():
            self._error = aborted = AbortedError("Producer was aborted")
        if lingering:
            self._accumulator.take()
            closed = SessionClosedError("Producer is closed", aborted)
            for ack_fut in lingering:
                set_and_retrieve_future_exception(ack_fut, closed)
        if self._linger_task is not None:
            self._linger_task.cancel()
            self._linger_task = None
        self._session._abort()
        self._final_batch_submit_done = True
        self._drain_task_wakeup.set()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> bool:
        await self.close()
        return False

    async def _submit_batch_now(self) -> None:
        await self._cancel_linger_task()
        await self._submit_accumulated_records()

    async def _submit_accumulated_records(self) -> None:
        async with self._batch_submit_lock:
            if self._accumulator.is_empty():
                return

            records = self._accumulator.take()
            indexed_ack_futs = tuple(self._indexed_ack_futs)
            self._indexed_ack_futs.clear()

            batch = AppendInput(
                records=records,
                fencing_token=self._fencing_token,
                match_seq_num=self._match_seq_num,
            )
            if self._match_seq_num is not None:
                self._match_seq_num += len(records)

            try:
                ticket = await self._session.submit(batch)
            except BaseException as e:
                e = normalize_exception(e)
                if self._error is None:
                    self._error = e
                for ack_fut in indexed_ack_futs:
                    set_and_retrieve_future_exception(ack_fut, e)
                raise e

            indexed_acks_resolved_fut: asyncio.Future[None] = (
                asyncio.get_running_loop().create_future()
            )
            self._unacked.append(
                _UnackedBatch(
                    ticket=ticket,
                    indexed_ack_futs=indexed_ack_futs,
                    indexed_acks_resolved_fut=indexed_acks_resolved_fut,
                )
            )
            self._last_batch_indexed_acks_resolved_fut = indexed_acks_resolved_fut
            self._drain_task_wakeup.set()

    async def _cancel_linger_task(self) -> None:
        linger_task = self._linger_task
        if linger_task is None:
            return
        self._linger_task = None
        if linger_task is asyncio.current_task():
            return
        linger_task.cancel()
        with suppress(asyncio.CancelledError):
            await linger_task

    async def _drain_acks(self) -> None:
        while True:
            while not self._unacked:
                if self._closed and self._final_batch_submit_done:
                    return
                self._drain_task_wakeup.clear()
                if self._unacked:
                    break
                await self._drain_task_wakeup.wait()

            unacked = self._unacked.popleft()
            try:
                ack: AppendAck = await unacked.ticket  # type: ignore[assignment]
                for i, ack_fut in enumerate(unacked.indexed_ack_futs):
                    if not ack_fut.done():
                        ack_fut.set_result(
                            IndexedAppendAck(
                                seq_num=ack.start.seq_num + i,
                                batch=ack,
                            )
                        )
                if not unacked.indexed_acks_resolved_fut.done():
                    unacked.indexed_acks_resolved_fut.set_result(None)
            except BaseException as e:
                e = normalize_exception(e)
                self._error = e
                for ack_fut in unacked.indexed_ack_futs:
                    set_and_retrieve_future_exception(ack_fut, e)
                set_and_retrieve_future_exception(unacked.indexed_acks_resolved_fut, e)
                unacked_batches = tuple(self._unacked)
                self._unacked.clear()
                for batch in unacked_batches:
                    for ack_fut in batch.indexed_ack_futs:
                        set_and_retrieve_future_exception(ack_fut, e)
                    set_and_retrieve_future_exception(
                        batch.indexed_acks_resolved_fut, e
                    )
                await asyncio.gather(
                    *(batch.ticket for batch in unacked_batches),
                    return_exceptions=True,
                )
                return

    async def _submit_batch_after_linger(self) -> None:
        assert self._accumulator.linger is not None
        await asyncio.sleep(self._accumulator.linger)
        self._linger_task = None
        await self._submit_accumulated_records()


class RecordSubmitTicket:
    """Awaitable that resolves to an :class:`IndexedAppendAck` once the record is appended."""

    __slots__ = ("_ack_fut",)

    def __init__(self, ack_fut: asyncio.Future[IndexedAppendAck]) -> None:
        self._ack_fut = ack_fut

    def __await__(self):
        return self._ack_fut.__await__()
