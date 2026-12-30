from __future__ import annotations

import asyncio
import builtins
import logging
import math
import time
import weakref
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from enum import Enum, auto
from typing import Any, Generic, Literal, Self, TypeVar

from google.protobuf.message import DecodeError

import s2_sdk._generated.s2.v1.s2_pb2 as pb
from s2_sdk._client import _EMPTY, HttpClient, StreamingResponse
from s2_sdk._exceptions import (
    AbortedError,
    ConnectionLostError,
    ProtocolError,
    S2Error,
    ServerError,
    SessionClosedError,
    TimeoutError,
    format_error_for_log,
    normalize_exception,
)
from s2_sdk._mappers import read_batch_from_proto, read_params
from s2_sdk._retrier import (
    AdvisedReconnectLimiter,
    compute_backoff,
    notify_retry,
    requires_reconnect,
)
from s2_sdk._s2s import _stream_records_path
from s2_sdk._s2s._protocol import Message, MessageDecoder
from s2_sdk._timing import notify_callback, seq_num_ranges
from s2_sdk._types import (
    _S2_ENCRYPTION_KEY_HEADER,
    _S2_STREAM_CONFIG_HEADER,
    BatchEvent,
    Compression,
    HeartbeatEvent,
    ReadBatch,
    ReadBatchEvent,
    ReadEvent,
    ReadRetryPolicy,
    ReadTimingEvent,
    RecordEvent,
    Retry,
    SeqNum,
    SequencedRecord,
    StreamPosition,
    TailOffset,
    Timestamp,
    metered_bytes,
)
from s2_sdk._validators import validate_read_retry_policy

logger = logging.getLogger(__name__)

_HEARTBEAT_TIMEOUT = 20.0  # seconds
_U64_MAX = (1 << 64) - 1
# Keeps cancelled tasks of abandoned sessions alive until their cleanup finishes.
_ABANDONED_TASKS: set[asyncio.Task[None]] = set()


def _cancel_abandoned(attempt: _Attempt) -> None:
    response = attempt.response
    if response is not None:
        response._set_signal(None)
    attempt.closed.set()
    task = attempt.task
    if task is not None and not task.done():
        _ABANDONED_TASKS.add(task)
        task.add_done_callback(_ABANDONED_TASKS.discard)
        if response is None:
            task.cancel()


def _abandon_attempt(box: list[_Attempt | None]) -> None:
    attempt = box[0]
    if attempt is None:
        return
    box[0] = None
    attempt.ended = True
    task = attempt.task
    if task is not None and not task.done():
        loop = task.get_loop()
        if not loop.is_closed():
            try:
                loop.call_soon_threadsafe(_cancel_abandoned, attempt)
            except RuntimeError:
                pass


async def _run_read_attempt(
    client: HttpClient,
    stream_name: str,
    headers: dict[str, str],
    signal: asyncio.Event,
    attempt: _Attempt,
    params: dict[str, Any],
    number: int,
) -> None:
    try:
        async with client.streaming_request(
            "GET",
            _stream_records_path(stream_name),
            params=params,
            headers=headers,
            attempt=number,
        ) as response:
            if response.status_code != 200:
                if 200 <= response.status_code < 300:
                    raise ProtocolError(
                        f"Read session got unexpected status {response.status_code}"
                    )
                await response.raise_error()
            response.check_session_headers()
            response._set_signal(signal)
            attempt.response = response
            signal.set()
            try:
                await attempt.closed.wait()
            finally:
                response._set_signal(None)
    except Exception as e:
        attempt.error = normalize_exception(e)
    finally:
        if not attempt.ended:
            signal.set()


class _State(Enum):
    OPEN = auto()
    # A stop condition was reached.
    FINISHED = auto()
    FAILED = auto()
    # Closed by the caller.
    CLOSED = auto()


class _Attempt:
    """One request. Its task owns the streaming request lifetime while
    iteration pulls chunks directly from the response queue."""

    __slots__ = (
        "closed",
        "decoder",
        "deadline",
        "ended",
        "eof",
        "error",
        "fetched",
        "progress",
        "response",
        "sent_wait",
        "task",
    )

    def __init__(self, sent_wait: int | None, compression: Compression) -> None:
        self.closed = asyncio.Event()
        self.decoder = MessageDecoder(compression)
        # When the heartbeat timer expires, while one is running.
        self.deadline: float | None = None
        self.ended = False
        self.eof = False
        self.error: S2Error | None = None
        # Whether this request fetched a record.
        self.fetched = False
        # Whether this request received a valid batch or heartbeat.
        self.progress = False
        self.response: StreamingResponse | None = None
        self.sent_wait = sent_wait
        self.task: asyncio.Task[None] | None = None


_T = TypeVar("_T")


class _ReadSessionBase(Generic[_T]):
    """What a session that yields records and one that yields batches share:
    everything except the unit handed to the caller."""

    _name: Literal["ReadSession", "ReadBatchSession"] = "ReadSession"

    __slots__ = (
        "__weakref__",
        "_attempt",
        "_attempt_box",
        "_basin",
        "_batch_tail",
        "_buffer",
        "_caught_up",
        "_client",
        "_ending",
        "_exhausted",
        "_failure",
        "_floor_timestamp",
        "_headers",
        "_idle_since",
        "_last_tail",
        "_next_seq_num",
        "_on_read",
        "_pending_batch",
        "_pending_timing",
        "_reconnect_limiter",
        "_remaining_bytes",
        "_remaining_count",
        "_resolved",
        "_retries",
        "_retry",
        "_retry_at",
        "_signal",
        "_start",
        "_clamp",
        "_state",
        "_stream_name",
        "_unbounded",
        "_until",
        "_wait",
    )

    def __init__(
        self,
        client: HttpClient,
        stream_name: str,
        start: SeqNum | Timestamp | TailOffset | None,
        count: int | None,
        bytes: int | None,
        until: int | None,
        clamp: bool,
        wait: int | None,
        retry: Retry,
        retry_policy: ReadRetryPolicy,
        encryption_key: str | None = None,
        stream_config: str | None = None,
        on_read: Callable[[ReadTimingEvent], object] | None = None,
    ) -> None:
        # Reject invalid options here rather than when the session first connects.
        validate_read_retry_policy(retry_policy)
        read_params(start, count, bytes, until, clamp, wait)
        assert client._basin is not None
        self._client = client
        self._basin: str = client._basin
        self._stream_name = stream_name
        self._on_read = on_read
        self._start = None if start is None else replace(start)
        self._until = until
        self._clamp = clamp
        self._wait = wait
        self._retry = retry
        self._unbounded = retry_policy == ReadRetryPolicy.UNBOUNDED
        self._headers = {"content-type": "s2s/proto"}
        if encryption_key is not None:
            self._headers[_S2_ENCRYPTION_KEY_HEADER] = encryption_key
        if stream_config is not None:
            self._headers[_S2_STREAM_CONFIG_HEADER] = stream_config

        self._state = _State.OPEN
        self._failure: S2Error | None = None

        self._next_seq_num: int | None = None
        # Whether the position to resume from is known.
        self._resolved = False
        if isinstance(start, SeqNum) and not clamp:
            self._next_seq_num = start.value
            self._resolved = True
        self._last_tail: StreamPosition | None = None
        self._caught_up = False
        # Lower bound for the timestamp of the next record.
        self._floor_timestamp: int | None = None

        # Fetched records not delivered yet, and the tail their batch carried.
        self._buffer: deque[SequencedRecord] = deque()
        self._pending_batch: ReadBatch | None = None
        self._pending_timing: ReadTimingEvent | None = None
        self._batch_tail: StreamPosition | None = None
        self._remaining_count = count
        self._remaining_bytes = bytes
        # Whether the buffered records are the last of a count or bytes limit.
        self._exhausted = False

        self._attempt: _Attempt | None = None
        # Indirection so a finalizer can cancel an abandoned attempt without
        # referencing the session.
        self._attempt_box: list[_Attempt | None] = [None]
        weakref.finalize(self, _abandon_attempt, self._attempt_box)
        # Tasks of ended requests that are still releasing their stream.
        self._ending: set[asyncio.Task[None]] = set()
        self._retries = 0
        self._retry_at: float | None = None
        self._idle_since: float | None = None
        self._reconnect_limiter = AdvisedReconnectLimiter()
        self._signal = asyncio.Event()

    @property
    def is_open(self) -> bool:
        """Whether the session is open. ``False`` once it finished, failed or was closed."""
        return self._state is _State.OPEN

    @property
    def next_seq_num(self) -> int | None:
        """Sequence number one past the last yielded record: where a new session
        would continue from. ``None`` until known, which for a start other than
        an unclamped sequence number is once something was received."""
        return self._next_seq_num

    @property
    def last_observed_tail(self) -> StreamPosition | None:
        """Latest tail position reported to this session, or ``None`` if none was yet.

        The stream's tail may have advanced since.
        Use :meth:`S2Stream.check_tail` if you need the current tail.
        """
        tail = self._last_tail
        return None if tail is None else StreamPosition(tail.seq_num, tail.timestamp)

    @property
    def is_caught_up(self) -> bool:
        """Whether the latest message carried a tail and this session has
        yielded all records up to it."""
        return self._caught_up

    async def close(self) -> None:
        """Close the session. Awaiting the next record then fails with
        :class:`SessionClosedError`."""
        self._settle(_State.CLOSED)
        if self._ending:
            await asyncio.gather(
                *(asyncio.shield(task) for task in tuple(self._ending)),
                return_exceptions=True,
            )

    def _abort(self) -> None:
        """Close immediately, failing iteration with :class:`AbortedError`."""
        self._settle(_State.FAILED, AbortedError(f"{self._name} was aborted"))

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> _T:
        return await self._pull(until_caught_up=False)

    async def _next_event(self) -> _T | StreamPosition | None:
        """The next item, the tail of a heartbeat, or ``None`` at a clean end."""
        while True:
            if self._has_buffered():
                return self._deliver()
            if self._state is not _State.OPEN:
                ending = self._ending_of_iteration()
                if isinstance(ending, StopAsyncIteration):
                    return None
                raise ending
            heartbeat = await self._advance()
            if heartbeat is not None:
                return heartbeat

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close()

    async def _pull(self, *, until_caught_up: bool) -> _T:
        while True:
            if until_caught_up and self._caught_up:
                raise StopAsyncIteration
            if self._has_buffered():
                return self._deliver()
            if self._state is not _State.OPEN:
                raise self._ending_of_iteration()
            await self._advance()

    def _has_buffered(self) -> bool:
        return bool(self._buffer)

    def _clear_buffer(self) -> None:
        self._buffer.clear()
        self._pending_timing = None

    def _store_batch(self, batch: ReadBatch) -> None:
        self._buffer.extend(batch.records)
        self._batch_tail = batch.tail

    def _deliver(self) -> _T:
        """Hand over buffered records, updating the session's position."""
        raise NotImplementedError

    def _delivered(self, last: SequencedRecord) -> None:
        event = self._pending_timing
        self._pending_timing = None
        self._next_seq_num = last.seq_num + 1
        self._resolved = True
        tail = self._batch_tail
        self._caught_up = tail is not None and tail.seq_num == self._next_seq_num
        if not self._has_buffered() and self._exhausted:
            self._settle(_State.FINISHED)
        if event is not None and self._on_read is not None:
            notify_callback("on_read", self._on_read, event)

    @property
    def _error_scope(self) -> tuple[str | None, str | None]:
        return self._client._basin, self._stream_name

    def _ending_of_iteration(self) -> BaseException:
        if self._state is _State.CLOSED:
            err = SessionClosedError(f"{self._name} is closed")
            err._read_only = True
            err._in(self._name, self._error_scope)
            return err
        if self._failure is not None:
            return self._failure.with_traceback(None)
        return StopAsyncIteration()

    def _settle(self, state: _State, failure: S2Error | None = None) -> None:
        if self._state is not _State.OPEN:
            return
        self._state = state
        if failure is not None:
            failure._read_only = True
            attempts = None if isinstance(failure, AbortedError) else self._retries + 1
            failure._in(self._name, self._error_scope, attempts)
        self._failure = failure
        self._clear_buffer()
        self._end_attempt()
        self._signal.set()

    def _end_attempt(self) -> None:
        attempt = self._attempt
        if attempt is None:
            return
        self._attempt = None
        self._attempt_box[0] = None
        attempt.ended = True
        response = attempt.response
        if response is not None:
            response._set_signal(None)
        attempt.closed.set()
        task = attempt.task
        if task is not None and not task.done():
            if response is None:
                task.cancel()
            self._ending.add(task)
            task.add_done_callback(self._ending.discard)

    async def _advance(self) -> StreamPosition | None:
        """Take one step towards the next record: returns once a batch is
        buffered, a heartbeat was applied or the session is no longer open.

        Returns the tail of a heartbeat that was applied."""
        loop = asyncio.get_running_loop()
        while self._state is _State.OPEN:
            self._signal.clear()
            if self._retry_at is not None:
                if self._retry_at > loop.time():
                    await self._wait_for_signal_until(self._retry_at)
                    continue
                self._retry_at = None

            attempt = self._attempt
            if attempt is None:
                attempt = self._open_attempt()

            decoder = attempt.decoder
            response = attempt.response
            while True:
                try:
                    message = decoder.next()
                    if message is not None:
                        attempt.deadline = None
                        return self._handle_message(message, attempt, loop)
                except S2Error as e:
                    self._attempt_failed(attempt, e)
                    break

                if attempt.error is not None:
                    self._attempt_failed(attempt, attempt.error)
                    break
                if attempt.eof:
                    self._response_ended(attempt)
                    break
                if response is None:
                    break

                if response._needs_ack():
                    if not await self._flush_response_ack(attempt, response, loop):
                        if self._state is not _State.OPEN:
                            return None
                        break

                chunk = response._pop_chunk_nowait()
                if chunk is _EMPTY:
                    break
                if chunk is None:
                    err = response._stream_error()
                    if err is not None:
                        if not isinstance(err, Exception):
                            raise err
                        attempt.error = normalize_exception(err)
                    else:
                        attempt.eof = True
                    if response._pending_ack > 0:
                        if not await self._flush_response_ack(
                            attempt, response, loop, force=True
                        ):
                            if self._state is not _State.OPEN:
                                return None
                    continue
                assert isinstance(chunk, bytes)
                decoder.feed(chunk)

            if attempt.ended or self._state is not _State.OPEN:
                continue

            deadline: float | None = None
            if response is not None:
                now = loop.time()
                if attempt.deadline is None:
                    attempt.deadline = now + _HEARTBEAT_TIMEOUT
                if now >= attempt.deadline:
                    if not response.has_buffered():
                        self._attempt_failed(
                            attempt, TimeoutError("Read session heartbeat timeout")
                        )
                        continue
                    # What already arrived is consumed before the timer counts.
                    continue
                deadline = attempt.deadline

            if self._signal.is_set() or (
                response is not None and response.has_buffered()
            ):
                continue

            await self._wait_for_signal_until(deadline)
        return None

    async def _flush_response_ack(
        self,
        attempt: _Attempt,
        response: StreamingResponse,
        loop: asyncio.AbstractEventLoop,
        *,
        force: bool = False,
    ) -> bool:
        """Flush flow-control credit within the heartbeat deadline.

        Returns ``False`` if the attempt failed or the session is no longer open.
        """
        now = loop.time()
        if attempt.deadline is None:
            attempt.deadline = now + _HEARTBEAT_TIMEOUT
        deadline = attempt.deadline
        if response.has_buffered() and deadline <= now:
            # Buffered data arrived before the timer was checked: still bound
            # any stalled socket drain rather than failing immediately.
            deadline = now + _HEARTBEAT_TIMEOUT
        try:
            async with asyncio.timeout_at(deadline):
                await response._flush_ack(force=force)
        except builtins.TimeoutError:
            err = TimeoutError("Read session heartbeat timeout")
            if force:
                if attempt.error is None:
                    attempt.error = err
            else:
                self._attempt_failed(attempt, err)
            return False
        except Exception as e:
            normalized = normalize_exception(e)
            if force:
                if attempt.error is None:
                    attempt.error = normalized
            else:
                self._attempt_failed(attempt, normalized)
            return False
        return self._state is _State.OPEN

    async def _wait_for_signal_until(self, deadline: float | None) -> bool:
        """Whether something happened before ``deadline`` elapsed."""
        # Not asyncio.wait_for(): on Python 3.11 it swallows a cancellation that
        # lands as the signal fires, handing the next record to a canceled wait.
        try:
            async with asyncio.timeout_at(deadline):
                await self._signal.wait()
        except builtins.TimeoutError:
            return False
        return True

    def _request_params(self) -> dict[str, Any]:
        if self._resolved:
            assert self._next_seq_num is not None
            start: SeqNum | Timestamp | TailOffset | None = SeqNum(self._next_seq_num)
            clamp = False
        else:
            start = self._start
            clamp = self._clamp
        return read_params(
            start,
            self._remaining_count,
            self._remaining_bytes,
            self._until,
            clamp,
            self._remaining_wait(),
        )

    def _remaining_wait(self) -> int | None:
        if self._wait is None or self._idle_since is None:
            return self._wait
        elapsed = asyncio.get_running_loop().time() - self._idle_since
        return max(0, math.ceil(self._wait - elapsed))

    def _open_attempt(self) -> _Attempt:
        params = self._request_params()
        attempt = self._attempt = _Attempt(
            params.get("wait"), self._client._compression
        )
        self._attempt_box[0] = attempt
        attempt.task = asyncio.get_running_loop().create_task(
            _run_read_attempt(
                self._client,
                self._stream_name,
                self._headers,
                self._signal,
                attempt,
                params,
                self._retries + 1,
            )
        )
        return attempt

    def _handle_message(
        self, message: Message, attempt: _Attempt, loop: asyncio.AbstractEventLoop
    ) -> StreamPosition | None:
        """Apply a batch or heartbeat. Returns the tail of a heartbeat."""
        proto = pb.ReadBatch()
        try:
            proto.ParseFromString(message.body)
        except DecodeError as e:
            raise ProtocolError(f"Invalid read batch: {e}") from e
        batch = read_batch_from_proto(proto)
        self._validate(batch)

        # Capture attempt number before T5a resets the retry budget (R11).
        delivery_attempt = self._retries + 1
        on_read = self._on_read
        received_at = (
            time.perf_counter() if batch.records and on_read is not None else 0.0
        )

        attempt.progress = True
        self._retries = 0
        now = loop.time()
        tail = batch.tail
        if tail is not None:
            self._last_tail = tail

        if batch.records:
            attempt.fetched = True
            self._idle_since = now
            self._store_batch(batch)
            self._floor_timestamp = batch.records[-1].timestamp
            if self._remaining_count is not None:
                self._remaining_count = max(
                    0, self._remaining_count - len(batch.records)
                )
            batch_bytes = (
                metered_bytes(batch.records)
                if self._remaining_bytes is not None or on_read is not None
                else 0
            )
            if self._remaining_bytes is not None:
                self._remaining_bytes = max(0, self._remaining_bytes - batch_bytes)
            if on_read is not None:
                self._pending_timing = ReadTimingEvent(
                    operation=self._name,
                    basin=self._basin,
                    stream=self._stream_name,
                    seq_num_ranges=seq_num_ranges(batch.records),
                    num_records=len(batch.records),
                    metered_bytes=batch_bytes,
                    attempt=delivery_attempt,
                    received_at=received_at,
                )
            if self._remaining_count == 0 or self._remaining_bytes == 0:
                self._exhausted = True
                self._end_attempt()
        else:
            assert tail is not None
            self._next_seq_num = tail.seq_num
            self._resolved = True
            self._caught_up = True
            self._floor_timestamp = tail.timestamp
            if self._idle_since is None:
                self._idle_since = now

        if message.reconnect_advised:
            assert attempt.response is not None
            attempt.response.retire_connection()
            if (
                not attempt.ended
                and self._reconnect_limiter.try_acquire_advised_reconnect()
            ):
                logger.debug("reconnecting read session on server advice")
                self._end_attempt()
        return None if batch.records else tail

    def _validate(self, batch: ReadBatch) -> None:
        records = batch.records
        tail = batch.tail
        next_seq_num = self._next_seq_num
        floor = self._floor_timestamp
        if records:
            first = records[0]
            if next_seq_num is not None and first.seq_num < next_seq_num:
                raise ProtocolError(
                    f"Invalid read batch: starts at seq num {first.seq_num}, before {next_seq_num}"
                )
            if floor is not None and first.timestamp < floor:
                raise ProtocolError("Invalid read batch: timestamp goes back")
            if len(records) > 1:
                prev_seq = first.seq_num
                prev_ts = first.timestamp
                for i in range(1, len(records)):
                    record = records[i]
                    if record.seq_num <= prev_seq or record.timestamp < prev_ts:
                        raise ProtocolError(
                            "Invalid read batch: records are out of order"
                        )
                    prev_seq = record.seq_num
                    prev_ts = record.timestamp
            last = records[-1]
            if last.seq_num >= _U64_MAX:
                raise ProtocolError("Invalid read batch: seq num is out of range")
            next_seq_num = last.seq_num + 1
            floor = last.timestamp
        elif tail is None:
            raise ProtocolError("Invalid read batch: no records and no tail")
        if tail is not None:
            last_tail = self._last_tail
            if (
                (next_seq_num is not None and tail.seq_num < next_seq_num)
                or (floor is not None and tail.timestamp < floor)
                or (
                    last_tail is not None
                    and (
                        tail.seq_num < last_tail.seq_num
                        or tail.timestamp < last_tail.timestamp
                    )
                )
            ):
                raise ProtocolError("Invalid read batch: tail goes back")

    def _response_ended(self, attempt: _Attempt) -> None:
        """The response ended without an error."""
        if attempt.decoder.has_partial:
            self._attempt_failed(
                attempt, ConnectionLostError("Session ended inside a message")
            )
            return
        if (
            self._remaining_count is None
            and self._remaining_bytes is None
            and self._until is None
            and self._wait is None
        ):
            self._attempt_failed(
                attempt, ConnectionLostError("Read session response ended")
            )
            return
        remaining_wait = self._remaining_wait()
        if (
            self._wait is not None
            and attempt.sent_wait is not None
            and attempt.sent_wait < self._wait
            and attempt.fetched
            and self._caught_up
            and remaining_wait
        ):
            # The server waited for less than the whole wait since the last
            # record, because this request asked for only what was left then.
            self._idle_since = asyncio.get_running_loop().time()
            self._end_attempt()
            return
        self._settle(_State.FINISHED)

    def _attempt_failed(self, attempt: _Attempt, error: S2Error) -> None:
        self._end_attempt()
        error._read_only = True
        if attempt.response is not None and (
            isinstance(error, TimeoutError)
            or (isinstance(error, ServerError) and error._retires_connection())
        ):
            attempt.response.retire_connection()
        # A planned move off a draining server costs no retry if the request
        # had been working.
        planned = requires_reconnect(error) and attempt.progress
        if not error.is_retryable or not (
            planned or self._unbounded or self._retries < self._retry._max_retries()
        ):
            logger.debug(
                "not retrying read session: error=%s", format_error_for_log(error)
            )
            self._settle(_State.FAILED, error)
            return
        if planned:
            logger.debug("reconnecting read session while server drains")
            return
        backoff = compute_backoff(
            self._retries,
            min_base_delay=self._retry.min_base_delay.total_seconds(),
            max_base_delay=self._retry.max_base_delay.total_seconds(),
        )
        retry_after = getattr(error, "_retry_after", None)
        if retry_after is not None:
            backoff = max(backoff, retry_after)
        logger.debug(
            "retrying read session: error=%s backoff=%.3fs",
            format_error_for_log(error),
            backoff,
        )
        if self._retry.on_retry is not None:
            notify_retry(
                self._retry.on_retry,
                error,
                self._retries + 1,
                None if self._unbounded else self._retry.max_attempts,
                backoff,
                self._name,
                self._error_scope,
            )
            # The callback may have closed the session.
            if self._state is not _State.OPEN:
                return
        self._retry_at = asyncio.get_running_loop().time() + backoff
        self._retries += 1


class ReadSession(_ReadSessionBase[SequencedRecord], AsyncIterator[SequencedRecord]):
    """Async iterator that yields the records of a stream one at a time, in order.

    Records are fetched only while the next one is being awaited. Cancelling that
    wait leaves the session open, and awaiting again loses no record.

    Use it as an async context manager, or call :meth:`close` explicitly to close the session.
    The session is meant for a single consumer.

    Caution:
        Returned by :meth:`S2Stream.read_session`. Do not instantiate directly.
    """

    __slots__ = ()

    def until_caught_up(self) -> AsyncIterator[SequencedRecord]:
        """Iterate this session's records until it is caught up.

        Ends at once, without any I/O, if the session :attr:`is_caught_up`
        already. A session limit or wait expiry can also end iteration, even
        short of the tail. Check :attr:`is_caught_up` to tell whether the
        observed tail was reached. If :attr:`is_open` is still true, iterating
        the session afterwards continues with the next record.
        """
        return _UntilCaughtUp(self)

    async def next_event(self) -> ReadEvent | None:
        """Wait for the next record or heartbeat, or ``None`` once the session
        has finished.

        Iterating the session hides heartbeats. Use this method to see them,
        for example to tell a quiet stream from a stalled session. It reads from
        the same position as iteration, so the two can be mixed without losing
        or repeating a record. A heartbeat received while iterating is not
        returned here later.

        Raises what iteration would raise if the session failed or was closed.
        """
        event = await self._next_event()
        if event is None:
            return None
        if isinstance(event, StreamPosition):
            return HeartbeatEvent(StreamPosition(event.seq_num, event.timestamp))
        return RecordEvent(event)

    async def __anext__(self) -> SequencedRecord:
        # Runs for every record, and most are already buffered.
        if self._buffer:
            return self._deliver()
        return await self._pull(until_caught_up=False)

    def _deliver(self) -> SequencedRecord:
        record = self._buffer.popleft()
        self._delivered(record)
        return record


class ReadBatchSession(_ReadSessionBase[ReadBatch], AsyncIterator[ReadBatch]):
    """Async iterator that yields the records of a stream in batches, in order.

    Each batch holds the records the service sent together, and is never empty.
    Where one batch ends and the next begins carries no meaning: it is not the
    batches the records were appended in. Use this session in place of
    :class:`ReadSession` to handle many records per step, for example to write
    them to a database in one transaction.

    A ``count`` or ``bytes`` limit still counts records, not batches. The
    session's position moves a whole batch at a time: :attr:`next_seq_num` is
    one past the last record of the last batch yielded.

    Batches are fetched only while the next one is being awaited. Cancelling
    that wait leaves the session open, and awaiting again loses no record.

    Use it as an async context manager, or call :meth:`close` explicitly to close the session.
    The session is meant for a single consumer.

    Caution:
        Returned by :meth:`S2Stream.read_batch_session`. Do not instantiate directly.
    """

    _name = "ReadBatchSession"

    __slots__ = ()

    def until_caught_up(self) -> AsyncIterator[ReadBatch]:
        """Iterate this session's batches until it is caught up.

        Behaves as :meth:`ReadSession.until_caught_up` does, a batch at a time.
        """
        return _UntilCaughtUp(self)

    async def next_event(self) -> ReadBatchEvent | None:
        """Wait for the next batch or heartbeat, or ``None`` once the session
        has finished.

        Behaves as :meth:`ReadSession.next_event` does, a batch at a time.
        """
        event = await self._next_event()
        if event is None:
            return None
        if isinstance(event, StreamPosition):
            return HeartbeatEvent(StreamPosition(event.seq_num, event.timestamp))
        return BatchEvent(event)

    async def __anext__(self) -> ReadBatch:
        if self._pending_batch is not None:
            return self._deliver()
        return await self._pull(until_caught_up=False)

    def _has_buffered(self) -> bool:
        return self._pending_batch is not None

    def _clear_buffer(self) -> None:
        self._pending_batch = None
        self._pending_timing = None

    def _store_batch(self, batch: ReadBatch) -> None:
        self._pending_batch = batch
        self._batch_tail = batch.tail

    def _deliver(self) -> ReadBatch:
        batch = self._pending_batch
        assert batch is not None
        self._pending_batch = None
        if batch.tail is not None:
            batch.tail = StreamPosition(batch.tail.seq_num, batch.tail.timestamp)
        self._delivered(batch.records[-1])
        return batch


class _UntilCaughtUp(AsyncIterator[_T]):
    __slots__ = ("_session",)

    def __init__(self, session: _ReadSessionBase[_T]) -> None:
        self._session = session

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> _T:
        return await self._session._pull(until_caught_up=True)
