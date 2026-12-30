from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import AsyncGenerator, Callable
from contextlib import suppress
from itertools import islice
from typing import TYPE_CHECKING, Literal, NamedTuple, Self

from google.protobuf.message import DecodeError

import s2_sdk._generated.s2.v1.s2_pb2 as pb
from s2_sdk._client import _STOP_BODY, HttpClient, StreamingResponse, _BodyChunk
from s2_sdk._exceptions import (
    AbortedError,
    ConnectionLostError,
    IndefiniteAppendError,
    ProtocolError,
    S2Error,
    SessionClosedError,
    TimeoutError,
    fallible,
    format_error_for_log,
    normalize_exception,
    set_and_retrieve_future_exception,
)
from s2_sdk._mappers import (
    append_input_to_proto,
    validated_append_ack,
)
from s2_sdk._retrier import (
    AdvisedReconnectLimiter,
    compute_backoff,
    notify_retry,
    requires_reconnect,
)
from s2_sdk._s2s import _stream_records_path
from s2_sdk._s2s._protocol import (
    Message,
    MessageDecoder,
    frame_message,
    maybe_compress,
)
from s2_sdk._timing import AppendTimer, notify_callback
from s2_sdk._types import (
    _S2_ENCRYPTION_KEY_HEADER,
    _S2_STREAM_CONFIG_HEADER,
    AppendAck,
    AppendInput,
    AppendRetryPolicy,
    AppendSessionState,
    AppendTimingEvent,
    Compression,
    Retry,
    _AppendStatus,
)
from s2_sdk._validators import validate_append_input_and_meter

if TYPE_CHECKING:
    from s2_sdk._producer import Producer

logger = logging.getLogger(__name__)

# How long a request stays open with nothing pending.
_IDLE_TIMEOUT = 90.0


class _State(NamedTuple):
    # The event loop publishes all fields together. Counts are in batches for
    # a standalone session and in records for a producer's owned session.
    status: _AppendStatus = "open"
    failure: S2Error | None = None
    unacked_bytes: int = 0
    unacked: int = 0
    acked: int = 0
    last_ack: AppendAck | None = None

    @property
    def ended(self) -> bool:
        return self.status in ("closed", "failed")

    def copy_last_ack(self) -> AppendAck | None:
        return None if self.last_ack is None else self.last_ack._copy()


class _Batch:
    __slots__ = (
        "encoded",
        "fut",
        "match_seq_num",
        "maybe_appended",
        "metered_bytes",
        "num_records",
        "on_settle",
        "timing",
    )

    def __init__(
        self,
        encoded: bytes,
        num_records: int,
        metered_bytes: int,
        match_seq_num: int | None,
        on_settle: Callable[[AppendAck | S2Error], None] | None,
        timing: AppendTimer | None = None,
    ) -> None:
        self.encoded = encoded
        self.num_records = num_records
        self.metered_bytes = metered_bytes
        self.match_seq_num = match_seq_num
        self.on_settle = on_settle
        self.timing = timing
        self.fut: asyncio.Future[AppendAck] = asyncio.get_running_loop().create_future()
        # Sent during an attempt that ended with an indefinite error.
        self.maybe_appended = False

    def settle(self, outcome: AppendAck | S2Error) -> None:
        if self.on_settle is not None:
            self.on_settle(outcome)
        if isinstance(outcome, S2Error):
            set_and_retrieve_future_exception(self.fut, outcome)
        else:
            self.fut.set_result(outcome)


class _Attempt:
    __slots__ = ("advised", "definite_error", "ended", "progress", "reader", "retired")

    def __init__(self) -> None:
        # Ended: nothing more is sent on this request.
        self.ended = False
        # Failed with a definite (no-side-effects) error before teardown completed.
        self.definite_error = False
        # Acting on reconnect advice: no further batch starts on this request.
        self.advised = False
        # Received at least one ack.
        self.progress = False
        self.retired = False
        # The task that handles this request's acks.
        self.reader: asyncio.Task[None] | None = None


class AppendSession:
    """Session for high-throughput appending with backpressure control.

    Supports pipelining multiple :class:`AppendInput`\\ s while preserving
    submission order. The session sends batches, handles acknowledgements and
    retries on its own, whether or not anything is awaiting it. No request is
    open until the first batch is submitted, or while the session has been idle
    for a while.

    Use it as an async context manager, or call :meth:`close` explicitly to
    wait for everything submitted to be appended.

    Caution:
        Returned by :meth:`S2Stream.append_session`. Do not instantiate directly.
    """

    __slots__ = (
        "__weakref__",
        "_attempt",
        "_basin",
        "_capacity_used",
        "_client",
        "_compression",
        "_done",
        "_driver",
        "_encryption_key",
        "_idle_since",
        "_lost",
        "_max_unacked_bytes",
        "_name",
        "_oldest_since",
        "_on_append",
        "_owner",
        "_pending",
        "_read_deadline",
        "_read_wake",
        "_reconnect_limiter",
        "_retries",
        "_retry",
        "_send_wake",
        "_sent",
        "_settling",
        "_state",
        "_stream_config",
        "_stream_name",
        "_turn_due",
        "_waiters",
    )

    def __init__(
        self,
        client: HttpClient,
        stream_name: str,
        retry: Retry,
        compression: Compression,
        max_unacked_bytes: int,
        encryption_key: str | None = None,
        stream_config: str | None = None,
        on_append: Callable[[AppendTimingEvent], object] | None = None,
    ) -> None:
        assert client._basin is not None
        self._client = client
        self._basin: str = client._basin
        self._stream_name = stream_name
        self._retry = retry
        self._compression = compression
        self._encryption_key = encryption_key
        self._stream_config = stream_config
        self._on_append = on_append
        self._max_unacked_bytes = max_unacked_bytes
        self._name: Literal["AppendSession", "Producer"] = "AppendSession"
        self._owner: Producer | None = None

        self._state = _State()
        self._done = asyncio.Event()

        # Accepted batches without an outcome, in acceptance order. The first
        # `_sent` of them were handed to the current attempt's request.
        self._pending: deque[_Batch] = deque()
        self._sent = 0
        # Batch whose ack is committed and currently running on_append / settling.
        self._settling: _Batch | None = None
        # Includes capacity granted to waiters whose submit() hasn't resumed.
        # A reservation only appears in state() once the work is accepted.
        self._capacity_used = 0
        # Closed with accepted work that was never acknowledged.
        self._lost = False
        self._waiters: deque[tuple[asyncio.Future[None], int]] = deque()

        self._driver: asyncio.Task[None] | None = None
        self._attempt = _Attempt()
        self._retries = 0
        self._reconnect_limiter = AdvisedReconnectLimiter()
        self._send_wake = asyncio.Event()
        self._read_wake: asyncio.Future[None] | None = None
        self._read_deadline: float | None = None
        # A producer batch was queued since submitters last let the event loop run.
        self._turn_due = False
        self._oldest_since = 0.0
        self._idle_since = 0.0

        client._pool.register_session(self)

    def state(self) -> AppendSessionState:
        """Return the current lifecycle, pending work, and acknowledgements together."""
        state = self._state
        return AppendSessionState(
            status=state.status,
            failure=state.failure,
            unacked_bytes=state.unacked_bytes,
            unacked_batches=state.unacked,
            acked_batches=state.acked,
            last_ack=state.copy_last_ack(),
        )

    @fallible
    async def submit(self, inp: AppendInput) -> BatchSubmitTicket:
        """Submit a batch of records for appending.

        Waits when backpressure limits are reached. Returns once the batch is
        accepted; await the ticket for the acknowledgement.

        Raises:
            SessionClosedError: The session is closing or closed. Nothing was
                accepted.
        """
        has_timing = self._on_append is not None
        submitted_at = time.perf_counter() if has_timing else 0.0
        self._check_open()
        nbytes = validate_append_input_and_meter(inp)
        encoded = _encode_input(inp, self._compression)
        num_records = len(inp.records)
        match_seq_num = inp.match_seq_num
        if self._reserve_now(nbytes):
            accepted_at = submitted_at
        else:
            await self._reserve(nbytes)
            accepted_at = time.perf_counter() if has_timing else 0.0
        timing = AppendTimer(submitted_at, accepted_at) if has_timing else None
        batch = self._accept(encoded, num_records, nbytes, match_seq_num, timing=timing)
        return BatchSubmitTicket(batch.fut)

    @fallible
    async def flush(self) -> None:
        """Wait for every batch submitted before this call to be acknowledged.

        Raises:
            S2Error: The session's failure, if one of those batches was not
                acknowledged.
        """
        await self._flush()

    async def _flush(self) -> None:
        if self._pending:
            fut = self._pending[-1].fut
            await asyncio.wait((fut,))
            if fut.exception() is None:
                return
        elif self._settling is not None:
            # Capture loss state at the flush cut point so work submitted and
            # aborted during on_append cannot fail an earlier covered flush.
            lost_before = self._lost
            failure_before = self._state.failure
            fut = self._settling.fut
            await asyncio.wait((fut,))
            if fut.exception() is None and not lost_before:
                return
            if lost_before and failure_before is not None:
                raise failure_before
        if self._lost and self._state.failure is not None:
            raise self._state.failure

    @fallible
    async def close(self) -> None:
        """Stop accepting batches and wait for all submitted batches to be
        appended.

        Raises:
            S2Error: The session's failure, if it did not close cleanly. Every
                call reports the same result.
        """
        if self._state.status == "open":
            if self._pending:
                self._state = self._state._replace(status="closing")
                self._fail_waiters()
            else:
                self._close(None)
        await self._done.wait()
        if self._state.failure is not None:
            raise self._state.failure

    def abort(self) -> None:
        """Close the session immediately, without waiting for pending batches.

        Pending batches that were sent fail with :class:`AbortedError`, since
        they may still be appended; the rest fail with
        :class:`SessionClosedError`. Has no effect on a closed session.
        """
        self._abort(None)

    def _abort(self, cause: BaseException | None = None) -> None:
        if self._state.ended:
            return
        if not self._attempt.definite_error:
            for batch in islice(self._pending, self._sent):
                batch.maybe_appended = True
        error = AbortedError(f"{self._name} was aborted")
        error.__cause__ = cause
        lingering = self._owner is not None and self._owner._has_lingering()
        self._close(error if self._pending or lingering else None, error)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        if exc_val is not None and not isinstance(exc_val, Exception):
            self._abort(exc_val)
            return
        try:
            await self.close()
        except asyncio.CancelledError as e:
            self._abort(e)
            raise
        except S2Error:
            # The body's own exception wins; tickets and close() still report
            # the session's failure.
            if exc_val is None:
                raise

    def _check_open(self) -> None:
        if self._state.status != "open":
            raise SessionClosedError(f"{self._name} is closed", self._state.failure)

    def _record_acceptance(self, nbytes: int) -> None:
        state = self._state
        # Runs for every record of a producer, where _replace() is too slow.
        self._state = _State(
            state.status,
            state.failure,
            state.unacked_bytes + nbytes,
            state.unacked + 1,
            state.acked,
            state.last_ack,
        )

    def _wake_reader(self, new_deadline: float | None = None) -> None:
        """Make the running attempt work out its deadline again, unless it
        will already wake on or before ``new_deadline``."""
        if self._read_wake is not None and not self._read_wake.done():
            if (
                new_deadline is not None
                and self._read_deadline is not None
                and new_deadline >= self._read_deadline
            ):
                return
            self._read_wake.set_result(None)

    def _reserve_now(self, nbytes: int) -> bool:
        """Take ``nbytes`` of capacity if that needs no wait."""
        if (
            self._waiters
            or self._turn_due
            or self._capacity_used + nbytes > self._max_unacked_bytes
        ):
            return False
        self._capacity_used += nbytes
        return True

    async def _reserve(self, nbytes: int) -> None:
        """Take ``nbytes`` of capacity, waiting in FIFO order for it."""
        if self._reserve_now(nbytes):
            return
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        waiter = (fut, nbytes)
        self._waiters.append(waiter)
        if self._turn_due:
            # A caller that submits in a loop would otherwise run until the
            # capacity is used up before any batch is sent or acknowledged.
            self._turn_due = False
            loop.call_soon(self._grant)
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled() and fut.exception() is None:
                # Granted, but the caller is gone.
                self._release(nbytes)
            else:
                with suppress(ValueError):
                    self._waiters.remove(waiter)
                self._grant()
            raise
        if self._state.status != "open":
            self._release(nbytes)
            self._check_open()

    def _release(self, nbytes: int) -> None:
        if not self._state.ended:
            self._capacity_used -= nbytes
            self._grant()

    def _grant(self) -> None:
        while self._waiters:
            fut, nbytes = self._waiters[0]
            if not fut.done():
                if self._capacity_used + nbytes > self._max_unacked_bytes:
                    return
                self._capacity_used += nbytes
                fut.set_result(None)
            self._waiters.popleft()

    def _fail_waiters(self) -> None:
        waiters = tuple(self._waiters)
        self._waiters.clear()
        for fut, _ in waiters:
            set_and_retrieve_future_exception(
                fut, SessionClosedError(f"{self._name} is closed", self._state.failure)
            )

    def _accept(
        self,
        encoded: bytes,
        num_records: int,
        nbytes: int,
        match_seq_num: int | None,
        on_settle: Callable[[AppendAck | S2Error], None] | None = None,
        timing: AppendTimer | None = None,
    ) -> _Batch:
        """Queue a batch whose capacity is already reserved."""
        batch = _Batch(encoded, num_records, nbytes, match_seq_num, on_settle, timing)
        self._pending.append(batch)
        # Only for a producer: its batches are small, and a session caller
        # that queues several batches before one is sent gets fewer writes.
        self._turn_due = on_settle is not None
        if self._owner is None:
            self._record_acceptance(nbytes)
        if len(self._pending) == 1:
            self._oldest_since = asyncio.get_running_loop().time()
            self._wake_reader(self._oldest_since + self._client._request_timeout)
        if self._driver is None:
            self._driver = asyncio.get_running_loop().create_task(self._run())
        else:
            self._send_wake.set()
        return batch

    @property
    def _error_scope(self) -> tuple[str | None, str | None]:
        return self._client._basin, self._stream_name

    def _close(self, failure: S2Error | None, error: S2Error | None = None) -> None:
        """Close with ``failure``. ``error`` is what ended the last attempt, and
        decides the outcome of each pending batch."""
        for e in (error, failure):
            if e is not None:
                attempts = None if isinstance(e, AbortedError) else self._retries + 1
                e._in(self._name, self._error_scope, attempts)
        batches = tuple(self._pending)
        self._pending.clear()
        self._sent = 0
        self._capacity_used = 0
        self._state = self._state._replace(
            status="closed" if failure is None else "failed",
            failure=failure,
            unacked_bytes=0,
            unacked=0,
        )
        self._lost = bool(batches)
        if self._owner is not None and self._owner._session_closed(failure):
            self._lost = True
        for i, batch in enumerate(batches):
            assert error is not None and failure is not None
            if batch.maybe_appended:
                outcome = failure if error.has_no_side_effects else error
            elif i == 0 and error.has_no_side_effects:
                outcome = error
            else:
                outcome = SessionClosedError(f"{self._name} is closed", failure)
            batch.settle(outcome)
        self._fail_waiters()
        if self._settling is None:
            self._done.set()
        driver = self._driver
        if driver is not None and asyncio.current_task() not in (
            driver,
            self._attempt.reader,
        ):
            driver.cancel()

    def _fail(self, error: S2Error) -> None:
        failure = error
        if error.has_no_side_effects and any(b.maybe_appended for b in self._pending):
            failure = IndefiniteAppendError(error)
        self._close(failure, error)

    async def _run(self) -> None:
        try:
            while self._pending and not self._state.ended:
                try:
                    await self._run_attempt(self._retries + 1)
                except Exception as e:
                    if self._state.ended:
                        return
                    if not await self._handle_attempt_error(normalize_exception(e)):
                        return
                else:
                    self._sent = 0
        finally:
            if self._driver is asyncio.current_task():
                self._driver = None

    async def _handle_attempt_error(self, error: S2Error) -> bool:
        """Whether the session continues after an attempt ended with ``error``."""
        attempt = self._attempt
        sent = self._sent
        self._sent = 0
        if (
            attempt.progress
            and sent == 0
            and not isinstance(error, (ProtocolError, TimeoutError))
        ):
            # Nothing was in flight on a request that had been working, so
            # there is nothing to fail: the next batch opens a new request.
            logger.debug(
                "append session request ended while idle: error=%s",
                format_error_for_log(error),
            )
            return True

        if sent == 0 and isinstance(error, ConnectionLostError):
            error._unprocessed = True
        definite = error.has_no_side_effects
        if not definite:
            for batch in islice(self._pending, sent):
                batch.maybe_appended = True

        safe = (
            self._retry.append_retry_policy == AppendRetryPolicy.ALL
            or definite
            or sent == 0
        )
        # A planned move off a draining server costs no retry if the request
        # had been working.
        planned = requires_reconnect(error) and attempt.progress
        if not (
            error.is_retryable
            and safe
            and (planned or self._retries < self._retry._max_retries())
        ):
            logger.debug(
                "not retrying append session: error=%s", format_error_for_log(error)
            )
            self._fail(error)
            return False
        if planned:
            logger.debug("reconnecting append session while server drains")
            return True
        backoff = compute_backoff(
            self._retries,
            min_base_delay=self._retry.min_base_delay.total_seconds(),
            max_base_delay=self._retry.max_base_delay.total_seconds(),
        )
        retry_after = getattr(error, "_retry_after", None)
        if retry_after is not None:
            backoff = max(backoff, retry_after)
        logger.debug(
            "retrying append session: error=%s backoff=%.3fs retries_remaining=%d",
            format_error_for_log(error),
            backoff,
            self._retry._max_retries() - self._retries - 1,
        )
        if self._retry.on_retry is not None:
            notify_retry(
                self._retry.on_retry,
                error,
                self._retries + 1,
                self._retry.max_attempts,
                backoff,
                self._name,
                self._error_scope,
            )
            # The callback may have aborted the session.
            if self._state.ended:
                return False
        await asyncio.sleep(backoff)
        self._retries += 1
        return True

    async def _run_attempt(self, number: int) -> None:
        """Run one request. Returns when it is handed over or closed for being
        idle, or when the session closes; raises when it fails."""
        attempt = self._attempt = _Attempt()
        headers = {"content-type": "s2s/proto", "accept": "s2s/proto"}
        if self._encryption_key is not None:
            headers[_S2_ENCRYPTION_KEY_HEADER] = self._encryption_key
        if self._stream_config is not None:
            headers[_S2_STREAM_CONFIG_HEADER] = self._stream_config
        loop = asyncio.get_running_loop()
        ack_timeout = self._client._request_timeout
        async with self._client.streaming_request(
            "POST",
            _stream_records_path(self._stream_name),
            headers=headers,
            content=self._body(attempt),
            attempt=number,
        ) as response:
            try:
                if response.status_code != 200:
                    if 200 <= response.status_code < 300:
                        raise ProtocolError(
                            f"Append session got unexpected status {response.status_code}"
                        )
                    await response.raise_error()
                response.check_session_headers()

                started = loop.time()
                decoder = MessageDecoder(self._compression)

                async def read_acks() -> None:
                    try:
                        while True:
                            chunk = await response._next_chunk()
                            if chunk is None:
                                if decoder.has_partial:
                                    raise ConnectionLostError(
                                        "Session ended inside a message"
                                    )
                                raise ConnectionLostError(
                                    "Append session response ended"
                                )
                            decoder.feed(chunk)
                            while (message := decoder.next()) is not None:
                                self._handle_ack(message, attempt, response)
                                if self._state.ended:
                                    return
                                if attempt.advised and self._sent == 0:
                                    # Planned T6a handover with nothing left in flight:
                                    # half-close before ending the attempt (skips if peer ended).
                                    response._half_close()
                                    return
                                if not self._pending:
                                    # The idle deadline can be sooner than the timer set
                                    # for the ack deadline.
                                    self._wake_reader(
                                        max(self._idle_since, started) + _IDLE_TIMEOUT
                                    )
                    finally:
                        attempt.ended = True
                        self._send_wake.set()
                        response._wake_sender()

                def deadline() -> float:
                    if self._pending:
                        return max(self._oldest_since, started) + ack_timeout
                    return max(self._idle_since, started) + _IDLE_TIMEOUT

                # One task reads every ack: a task and a timed wait per ack cost
                # more than handling the ack.
                reader = attempt.reader = loop.create_task(read_acks())
                try:
                    while not self._state.ended:
                        if attempt.advised and self._sent == 0:
                            logger.debug("reconnecting append session on server advice")
                            return
                        target = deadline()
                        wake = self._read_wake = loop.create_future()
                        self._read_deadline = target
                        try:
                            await asyncio.wait(
                                (reader, wake),
                                timeout=max(0.0, target - loop.time()),
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        finally:
                            self._read_wake = None
                            self._read_deadline = None
                        if reader.done():
                            reader.result()
                        elif not wake.done() and loop.time() >= deadline():
                            # Acks move the deadline later without resetting the
                            # timer, so it is checked again when the timer fires.
                            if self._pending:
                                response.retire_connection()
                                raise TimeoutError("Append session ack timeout")
                            return
                finally:
                    attempt.ended = True
                    if not reader.done():
                        reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
            except Exception as e:
                if normalize_exception(e).has_no_side_effects:
                    attempt.definite_error = True
                raise

    def _handle_ack(
        self, message: Message, attempt: _Attempt, response: StreamingResponse
    ) -> None:
        proto = pb.AppendAck()
        try:
            proto.ParseFromString(message.body)
        except DecodeError as e:
            raise ProtocolError(f"Append session ack could not be decoded: {e}") from e
        if self._sent == 0:
            raise ProtocolError("Invalid ack: no batch in flight")
        batch = self._pending[0]
        state = self._state
        ack = validated_append_ack(
            proto, batch.num_records, batch.match_seq_num, state.last_ack
        )
        acked_at = time.perf_counter() if self._on_append is not None else 0.0

        self._pending.popleft()
        self._sent -= 1
        count = 1 if self._owner is None else batch.num_records
        final_ack = state.status == "closing" and not self._pending
        self._state = _State(
            "closed" if final_ack else state.status,
            state.failure,
            state.unacked_bytes - batch.metered_bytes,
            state.unacked - count,
            state.acked + count,
            # The caller owns the ticket's ack and can modify its positions.
            ack._copy(),
        )
        self._retries = 0
        attempt.progress = True
        self._capacity_used -= batch.metered_bytes
        if message.reconnect_advised:
            if not attempt.retired:
                attempt.retired = True
                response.retire_connection()
            if (
                not attempt.advised
                and self._reconnect_limiter.try_acquire_advised_reconnect()
            ):
                attempt.advised = True
                self._send_wake.set()
                response._wake_sender()
        self._settling = batch
        try:
            if self._on_append is not None:
                assert batch.timing is not None
                event = batch.timing.build_event(
                    operation=self._name,
                    basin=self._basin,
                    stream=self._stream_name,
                    ack=ack._copy(),
                    metered_bytes=batch.metered_bytes,
                    num_records=batch.num_records,
                    acked_at=acked_at,
                )
                notify_callback("on_append", self._on_append, event)
        finally:
            # Refresh after inline on_append returns so a slow observer cannot
            # trigger a spurious T7c ack timeout on the next pipelined batch.
            self._oldest_since = self._idle_since = asyncio.get_running_loop().time()
            batch.settle(ack)
            self._settling = None
            if final_ack:
                self._close(None)
            elif self._state.ended:
                self._done.set()
            else:
                self._grant()

    async def _body(self, attempt: _Attempt) -> AsyncGenerator[_BodyChunk | object]:
        """The request body: every pending batch, oldest first, as it arrives."""

        def can_continue() -> bool:
            return not (attempt.ended or self._state.ended)

        def can_send() -> bool:
            return not attempt.advised and can_continue()

        while True:
            while can_send() and self._sent < len(self._pending):
                batch = self._pending[self._sent]
                timing = batch.timing

                def on_first_data(
                    ts: float, _timing: AppendTimer | None = timing
                ) -> None:
                    self._sent += 1
                    if _timing is not None:
                        _timing.record_send(ts)

                yield _BodyChunk(
                    batch.encoded,
                    can_send=can_send,
                    can_continue=can_continue,
                    capture_send_time=timing is not None,
                    on_first_data=on_first_data,
                )
            if not can_continue():
                yield _STOP_BODY
                return
            if not can_send():
                return
            self._send_wake.clear()
            await self._send_wake.wait()


class BatchSubmitTicket:
    """Awaitable that resolves to an :class:`AppendAck` once the batch is appended.

    Awaiting it again gives the same outcome.
    """

    __slots__ = ("_ack_fut",)

    def __init__(self, ack_fut: asyncio.Future[AppendAck]) -> None:
        self._ack_fut = ack_fut

    def __await__(self):
        # Shielded, so canceling one wait leaves the outcome for the next.
        return asyncio.shield(self._ack_fut).__await__()


def _encode_input(inp: AppendInput, compression: Compression) -> bytes:
    return _encode_proto(append_input_to_proto(inp), compression)


def _encode_proto(proto: pb.AppendInput, compression: Compression) -> bytes:
    body = proto.SerializeToString()
    body, compression = maybe_compress(body, compression)
    return frame_message(Message(body, terminal=False, compression=compression))
