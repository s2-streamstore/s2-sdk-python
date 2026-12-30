from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Self

import s2_sdk._generated.s2.v1.s2_pb2 as pb
from s2_sdk._append_session import AppendSession, _encode_proto
from s2_sdk._batching import validate_record
from s2_sdk._client import HttpClient
from s2_sdk._exceptions import (
    S2Error,
    SessionClosedError,
    ValidationError,
    fallible,
    fallible_local,
    set_and_retrieve_future_exception,
)
from s2_sdk._timing import AppendTimer
from s2_sdk._types import (
    _U64_MAX,
    MIN_RECORD_BYTES,
    AppendAck,
    AppendRecord,
    AppendTimingEvent,
    Batching,
    Compression,
    ProducerState,
    RecordAck,
    Retry,
)

# Metered size of an empty record: nothing smaller fits in a batch.


class Producer:
    """High-level interface for submitting individual records.

    Groups records into batches and appends them through an append session it
    owns, whether or not anything is awaiting it.

    Use it as an async context manager, or call :meth:`close` explicitly to
    wait for everything submitted to be appended.

    Caution:
        Returned by :meth:`S2Stream.producer`. Do not instantiate directly.
    """

    __slots__ = (
        "_batching",
        "_compression",
        "_fencing_token",
        "_linger_handle",
        "_lingering",
        "_lingering_bytes",
        "_lingering_futs",
        "_lingering_timings",
        "_match_seq_num",
        "_session",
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
        stream_config: str | None = None,
        on_append: Callable[[AppendTimingEvent], object] | None = None,
    ) -> None:
        self._session = AppendSession(
            client=client,
            stream_name=stream_name,
            retry=retry,
            compression=compression,
            max_unacked_bytes=max_unacked_bytes,
            encryption_key=encryption_key,
            stream_config=stream_config,
            on_append=on_append,
        )
        self._session._name = "Producer"
        self._session._owner = self
        self._compression = compression
        self._fencing_token = fencing_token
        # For the next batch, lingering records not counted.
        self._match_seq_num = match_seq_num
        self._batching = batching

        # The partial batch: accepted records not yet submitted to the session.
        self._lingering: list[pb.AppendRecord] = []
        self._lingering_futs: list[asyncio.Future[RecordAck]] = []
        self._lingering_timings: list[tuple[float, float]] | None = (
            [] if on_append is not None else None
        )
        self._lingering_bytes = 0
        self._linger_handle: asyncio.TimerHandle | None = None

    def state(self) -> ProducerState:
        """Return the current lifecycle, pending work, and acknowledgements together."""
        state = self._session._state
        return ProducerState(
            status=state.status,
            failure=state.failure,
            unacked_bytes=state.unacked_bytes,
            unacked_records=state.unacked,
            acked_records=state.acked,
            last_ack=state.copy_last_ack(),
        )

    @property
    def _error_scope(self) -> tuple[str | None, str | None]:
        return self._session._error_scope

    @fallible_local
    async def submit(self, record: AppendRecord) -> RecordSubmitTicket:
        """Submit a record for appending.

        Waits when backpressure limits are reached. Returns once the record is
        accepted; await the ticket for the acknowledgement.

        Raises:
            SessionClosedError: The producer is closing or closed. Nothing was
                accepted.
        """
        session = self._session
        has_timing = session._on_append is not None
        submitted_at = time.perf_counter() if has_timing else 0.0
        session._check_open()
        nbytes = validate_record(record, self._batching.max_batch_bytes)
        encoded = _snapshot_as_proto(record)
        # Most records need no wait, and a coroutine for each one is costly.
        if session._reserve_now(nbytes):
            accepted_at = submitted_at
        else:
            await session._reserve(nbytes)
            accepted_at = time.perf_counter() if has_timing else 0.0

        if (
            self._match_seq_num is not None
            and self._match_seq_num + len(self._lingering) + 1 > _U64_MAX
        ):
            session._release(nbytes)
            raise ValidationError(
                "Record would be matched to a seq num beyond the maximum"
            )

        if self._lingering and (
            self._lingering_bytes + nbytes > self._batching.max_batch_bytes
        ):
            self._submit_lingering()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[RecordAck] = loop.create_future()
        self._lingering.append(encoded)
        self._lingering_futs.append(fut)
        if self._lingering_timings is not None:
            self._lingering_timings.append((submitted_at, accepted_at))
        self._lingering_bytes += nbytes
        session._record_acceptance(nbytes)
        if (
            len(self._lingering) >= self._batching.max_batch_records
            or self._batching.max_batch_bytes - self._lingering_bytes < MIN_RECORD_BYTES
        ):
            self._submit_lingering()
        elif len(self._lingering) == 1:
            self._linger_handle = loop.call_later(
                self._batching.linger.total_seconds(), self._submit_lingering
            )
        return RecordSubmitTicket(fut)

    @fallible
    async def flush(self) -> None:
        """Wait for every record submitted before this call to be acknowledged.

        Records still waiting to fill a batch are sent right away.

        Raises:
            S2Error: The producer's failure, if one of those records was not
                acknowledged.
        """
        self._submit_lingering()
        await self._session._flush()

    @fallible
    async def close(self) -> None:
        """Stop accepting records and wait for all submitted records to be
        appended.

        Raises:
            S2Error: The producer's failure, if it did not close cleanly. Every
                call reports the same result.
        """
        self._submit_lingering()
        await self._session.close()

    def abort(self) -> None:
        """Close the producer immediately, without waiting for pending records.

        Pending records that were sent fail with :class:`AbortedError`, since
        they may still be appended; the rest fail with
        :class:`SessionClosedError`. Has no effect on a closed producer.
        """
        self._session.abort()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        if exc_val is not None and not isinstance(exc_val, Exception):
            self._session._abort(exc_val)
            return
        try:
            await self.close()
        except asyncio.CancelledError as e:
            self._session._abort(e)
            raise
        except S2Error:
            if exc_val is None:
                raise

    def _has_lingering(self) -> bool:
        return bool(self._lingering)

    def _take_lingering(
        self,
    ) -> tuple[
        list[pb.AppendRecord],
        list[asyncio.Future[RecordAck]],
        list[tuple[float, float]] | None,
        int,
    ]:
        taken = (
            self._lingering,
            self._lingering_futs,
            self._lingering_timings,
            self._lingering_bytes,
        )
        self._lingering = []
        self._lingering_futs = []
        if self._lingering_timings is not None:
            self._lingering_timings = []
        self._lingering_bytes = 0
        if self._linger_handle is not None:
            self._linger_handle.cancel()
            self._linger_handle = None
        return taken

    def _submit_lingering(self) -> None:
        """Hand the partial batch to the session, which already holds its
        capacity."""
        if not self._lingering:
            return
        records, futs, record_timings, nbytes = self._take_lingering()
        timing: AppendTimer | None = None
        if self._session._on_append is not None:
            # Capture before encoding/compression so those count as pre-send delay.
            batch_submitted_at = time.perf_counter()
            timing = AppendTimer(batch_submitted_at, batch_submitted_at, record_timings)
        match_seq_num = self._match_seq_num
        if match_seq_num is not None:
            self._match_seq_num = match_seq_num + len(records)

        def settle(outcome: AppendAck | S2Error) -> None:
            if isinstance(outcome, S2Error):
                for fut in futs:
                    set_and_retrieve_future_exception(fut, outcome)
                return
            for i, fut in enumerate(futs):
                fut.set_result(
                    RecordAck(
                        seq_num=outcome.start.seq_num + i,
                        batch=outcome if i == 0 else outcome._copy(),
                    )
                )

        inp = pb.AppendInput(
            records=records,
            match_seq_num=match_seq_num,
            fencing_token=self._fencing_token,
        )
        self._session._accept(
            _encode_proto(inp, self._compression),
            len(records),
            nbytes,
            match_seq_num,
            settle,
            timing,
        )

    def _session_closed(self, failure: S2Error | None) -> bool:
        """The session closed. Returns whether lingering records were dropped."""
        _, futs, _, _ = self._take_lingering()
        for fut in futs:
            err = SessionClosedError("Producer is closed", failure)
            if failure is None:
                err._in("Producer", self._error_scope)
            set_and_retrieve_future_exception(fut, err)
        return bool(futs)


def _snapshot_as_proto(record: AppendRecord) -> pb.AppendRecord:
    """The encoded form of ``record``, which later changes by the caller
    cannot reach. Encoding at once saves making a separate copy first."""
    headers = record.headers
    return pb.AppendRecord(
        timestamp=record.timestamp,
        headers=[
            pb.Header(name=bytes(name), value=bytes(value)) for name, value in headers
        ]
        if headers
        else None,
        body=bytes(record.body),
    )


class RecordSubmitTicket:
    """Awaitable that resolves to an :class:`RecordAck` once the record
    is appended.

    Awaiting it again gives the same outcome.
    """

    __slots__ = ("_ack_fut",)

    def __init__(self, ack_fut: asyncio.Future[RecordAck]) -> None:
        self._ack_fut = ack_fut

    def __await__(self):
        # Shielded, so canceling one wait leaves the outcome for the next.
        return asyncio.shield(self._ack_fut).__await__()
