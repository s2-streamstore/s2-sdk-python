from __future__ import annotations

import asyncio
import builtins
import json
from contextvars import ContextVar
from functools import wraps
from inspect import isasyncgenfunction, iscoroutinefunction
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    NamedTuple,
    TypeGuard,
    TypeVar,
    cast,
    overload,
)

if TYPE_CHECKING:
    from s2_sdk._types import StreamPosition


_F = TypeVar("_F", bound=Callable[..., Any])


def set_and_retrieve_future_exception(
    future: asyncio.Future[Any], exception: BaseException
) -> None:
    """Set an exception and immediately retrieve it.

    This prevents `Future.__del__` from reporting
    "Future exception was never retrieved" when the `Future` is finalized.
    """
    if not future.done():
        future.set_exception(exception)
        future.exception()


def retrieve_task_exception_if_present(task: asyncio.Task[Any]) -> None:
    """Retrieve an exception, if present.

    This prevents `Future.__del__` from reporting
    "Task exception was never retrieved" when the `Task` is finalized.
    """
    if not task.cancelled():
        task.exception()


def format_error_for_log(error: BaseException) -> str:
    """Format an error for debug logs without verbatim server/proxy text (L3)."""
    if isinstance(error, ServerError):
        if error._code_info() is not None:
            return f"{type(error).__name__}(status={error.status}, code={error.code!r})"
        return f"{type(error).__name__}(status={error.status})"
    if isinstance(error, IndefiniteAppendError):
        return (
            f"IndefiniteAppendError({format_error_for_log(error.final_attempt_error)})"
        )
    if isinstance(error, SessionClosedError):
        if error.failure is not None:
            return f"SessionClosedError({format_error_for_log(error.failure)})"
        return "SessionClosedError"
    return type(error).__name__


class S2Error(Exception):
    """Base class of every error raised by the SDK."""

    # Set on an error raised by a call that only reads.
    _read_only = False
    # What failed, for the message: the operation, the names it acted on, and
    # the attempts made in the retry budget that ended with this error.
    _operation: str | None = None
    _basin: str | None = None
    _stream: str | None = None
    _attempts = 1

    def __str__(self) -> str:
        message = super().__str__()
        if self._operation is None:
            return message
        scope = self._operation
        if self._basin is not None:
            scope += f" basin={self._basin!r}"
        if self._stream is not None:
            scope += f" stream={self._stream!r}"
        if self._attempts > 1:
            message += f" (after {self._attempts} attempts)"
        return f"{scope}: {message}"

    def _in(
        self,
        operation: str,
        scope: tuple[str | None, str | None] = (None, None),
        attempts: int | None = None,
    ) -> None:
        """Record what failed, unless a more specific place already did."""
        if self._operation is None:
            self._operation = operation
            self._basin, self._stream = scope
        if attempts is not None and self._attempts == 1:
            self._attempts = attempts

    def _wrapping(self, inner: S2Error) -> None:
        self._operation, self._basin = inner._operation, inner._basin
        self._stream, self._attempts = inner._stream, inner._attempts

    @property
    def has_no_side_effects(self) -> bool:
        """Whether the failed call certainly had no side effects.

        When ``True``, no records were appended and no requested change took effect.
        Always ``True`` for a call that only reads.
        """
        return self._read_only or self._definite()

    def _definite(self) -> bool:
        return False

    @property
    def is_retryable(self) -> bool:
        """Whether the cause may be transient, so repeating the call might succeed.

        Whether repeating it is safe depends on :attr:`has_no_side_effects`.
        """
        return False

    def root_cause(self) -> S2Error:
        """The innermost error, unwrapping :class:`SessionClosedError` and
        :class:`IndefiniteAppendError`.

        The predicates of the returned error describe that error, not this one.
        """
        return self


class ValidationError(S2Error):
    """An input failed validation. Nothing was sent."""

    def _definite(self) -> bool:
        return True


class ConnectError(S2Error):
    """A connection could not be established. No request bytes were sent."""

    def _definite(self) -> bool:
        return True

    @property
    def is_retryable(self) -> bool:
        return True


class ConnectionLostError(S2Error):
    """A request or connection broke, or a response ended prematurely."""

    def __init__(
        self, message: str, *, unprocessed: bool = False, retired: bool = False
    ):
        super().__init__(message)
        self._unprocessed = unprocessed
        # The connection stopped accepting requests, so a retry needs another one.
        self._retired = retired

    def _definite(self) -> bool:
        return self._unprocessed

    @property
    def is_retryable(self) -> bool:
        return True


class TimeoutError(S2Error):
    """A response, an ack or a read session heartbeat did not arrive in time."""

    @property
    def is_retryable(self) -> bool:
        return True


class ProtocolError(S2Error):
    """A response or session message could not be decoded, was malformed, or
    failed an SDK check."""


class ClientClosedError(S2Error):
    """A call was made on a closed client."""

    def _definite(self) -> bool:
        return True


class AbortedError(S2Error):
    """A session was aborted, a call was canceled, or the client closed while a
    call was in flight."""


class SessionClosedError(S2Error):
    """The session closed, or began closing, before handling the call, and never
    will handle it.

    Attributes:
        failure: The session's failure, or ``None`` if it closed cleanly.
    """

    def __init__(self, message: str, failure: S2Error | None = None):
        if failure is not None:
            message = f"{message}: {Exception.__str__(failure)}"
        super().__init__(message)
        if failure is not None:
            self._wrapping(failure)
        self.failure = failure
        self.__cause__ = failure

    def _definite(self) -> bool:
        return True

    def root_cause(self) -> S2Error:
        return self if self.failure is None else self.failure.root_cause()


class _ErrorCodeInfo(NamedTuple):
    status: int
    retryable: bool
    no_side_effects: bool


# Copy of s2-specs/s2/v1/error-codes.json; tests/conformance checks they match.
_ERROR_CODES: dict[str, _ErrorCodeInfo] = {
    "access_token_not_found": _ErrorCodeInfo(404, False, True),
    "authn": _ErrorCodeInfo(401, False, True),
    "bad_frame": _ErrorCodeInfo(400, False, True),
    "bad_header": _ErrorCodeInfo(400, False, True),
    "bad_json": _ErrorCodeInfo(400, False, True),
    "bad_path": _ErrorCodeInfo(400, False, True),
    "bad_proto": _ErrorCodeInfo(400, False, True),
    "bad_query": _ErrorCodeInfo(400, False, True),
    "basin_deletion_pending": _ErrorCodeInfo(409, False, True),
    "basin_export_conflict": _ErrorCodeInfo(409, False, True),
    "basin_import_pending": _ErrorCodeInfo(409, False, True),
    "basin_not_found": _ErrorCodeInfo(404, False, True),
    "client_hangup": _ErrorCodeInfo(499, False, False),
    "decryption_failed": _ErrorCodeInfo(400, False, True),
    "export_not_found": _ErrorCodeInfo(404, False, True),
    "hot_server": _ErrorCodeInfo(502, True, True),
    "invalid": _ErrorCodeInfo(422, False, True),
    "network_policy_denied": _ErrorCodeInfo(403, False, True),
    "network_policy_in_use": _ErrorCodeInfo(409, False, True),
    "network_policy_not_found": _ErrorCodeInfo(404, False, True),
    "not_implemented": _ErrorCodeInfo(501, False, True),
    "other": _ErrorCodeInfo(500, True, False),
    "permission_denied": _ErrorCodeInfo(403, False, True),
    "quota_exhausted": _ErrorCodeInfo(403, False, True),
    "rate_limited": _ErrorCodeInfo(429, True, True),
    "request_timeout": _ErrorCodeInfo(408, True, False),
    "resource_already_exists": _ErrorCodeInfo(409, False, True),
    "server_draining": _ErrorCodeInfo(503, True, True),
    "storage": _ErrorCodeInfo(500, True, False),
    "stream_deletion_pending": _ErrorCodeInfo(409, False, True),
    "stream_not_found": _ErrorCodeInfo(404, False, True),
    "transaction_conflict": _ErrorCodeInfo(409, True, True),
    "unavailable": _ErrorCodeInfo(503, True, False),
    "unprocessed": _ErrorCodeInfo(503, True, True),
    "upstream_timeout": _ErrorCodeInfo(504, True, False),
}
_RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


class ServerError(S2Error):
    """A non-2xx response from the server.

    Attributes:
        status: HTTP status code.
        code: Error code from the server, or ``None`` if the response had none. See
            `error codes <https://s2.dev/docs/api/error-codes#standard-errors>`_
            for possible values.
        message: Human-readable message. Do not parse it.
    """

    def __init__(self, status: int, message: str, code: str | None = None):
        # The old order was (code, message, status_code).
        if not isinstance(status, int) or isinstance(status, bool):
            raise TypeError(f"status must be an int, not {type(status).__name__}")
        self.status = status
        self.code = code
        self.message = message
        self._retry_after: float | None = None
        super().__init__(message)

    def _code_info(self) -> _ErrorCodeInfo | None:
        # A code only counts at the status documented for it.
        info = _ERROR_CODES.get(self.code) if self.code is not None else None
        return info if info is not None and info.status == self.status else None

    def _definite(self) -> bool:
        # The server checks append conditions before changing the stream.
        if self.status == 412:
            return True
        info = self._code_info()
        return info is not None and info.no_side_effects

    @property
    def is_retryable(self) -> bool:
        info = self._code_info()
        if info is None:
            return self.status in _RETRYABLE_STATUSES
        return info.retryable

    def _is_server_draining(self) -> bool:
        return self.status == 503 and self.code == "server_draining"

    def _retires_connection(self) -> bool:
        """Whether the connection that got this must take no further requests."""
        return self._is_server_draining() or (
            self.status == 502 and self.code == "hot_server"
        )


class SeqNumMismatchError(ServerError):
    """The append's ``match_seq_num`` did not match.

    Attributes:
        assignable_seq_num: The sequence number the stream will assign next.
    """

    def __init__(self, message: str, assignable_seq_num: int):
        self.assignable_seq_num = assignable_seq_num
        super().__init__(412, message)


class FencingTokenMismatchError(ServerError):
    """The append's fencing token did not match.

    Attributes:
        current_fencing_token: The stream's current fencing token.
    """

    def __init__(self, message: str, current_fencing_token: str):
        self.current_fencing_token = current_fencing_token
        super().__init__(412, message)


class ReadUnwrittenError(ServerError):
    """Read from an unwritten position.

    Attributes:
        tail: The tail position of the stream.
    """

    def __init__(self, message: str, tail: StreamPosition):
        self.tail = tail
        super().__init__(416, message)


class IndefiniteAppendError(S2Error):
    """The final append attempt failed without side effects, but an earlier attempt
    may have appended the batch.

    For example, if an earlier attempt sent the batch and lost the connection
    before receiving an acknowledgement, and a retry then failed with a
    ``has_no_side_effects=True`` error such as :class:`ConnectError` or
    :class:`SeqNumMismatchError`, surfacing that final error directly would
    mislead callers into treating the append as definitely unwritten. Wrapping
    it keeps :attr:`has_no_side_effects` ``False`` while preserving the final
    attempt's error on :attr:`final_attempt_error`.

    When the final attempt itself fails with an already-uncertain error (such
    as :class:`ConnectionLostError` or :class:`TimeoutError`), that error is
    raised directly without wrapping.

    Attributes:
        final_attempt_error: The error raised by the final attempt.
    """

    def __init__(self, final_attempt_error: S2Error):
        self.final_attempt_error = final_attempt_error
        super().__init__(
            "append may have taken effect in an earlier attempt; "
            f"final attempt failed: {Exception.__str__(final_attempt_error)}"
        )
        self._wrapping(final_attempt_error)
        self.__cause__ = final_attempt_error

    @property
    def is_retryable(self) -> bool:
        return self.final_attempt_error.is_retryable

    def root_cause(self) -> S2Error:
        return self.final_attempt_error.root_cause()


_U64_MAX = (1 << 64) - 1


def _is_u64(value: Any) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= _U64_MAX


def server_error(status: int, body: bytes) -> ServerError:
    """The error for a non-2xx response, or for a session's terminal message."""
    from s2_sdk._types import StreamPosition

    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        text = ""
    text = text or str(status)
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        return ServerError(status, text)

    if status == 412:
        seq_num = parsed.get("seq_num_mismatch")
        if _is_u64(seq_num):
            return SeqNumMismatchError(text, assignable_seq_num=seq_num)
        if isinstance(token := parsed.get("fencing_token_mismatch"), str):
            return FencingTokenMismatchError(text, current_fencing_token=token)
    if status == 416 and isinstance(tail := parsed.get("tail"), dict):
        if _is_u64(tail.get("seq_num")) and _is_u64(tail.get("timestamp")):
            return ReadUnwrittenError(
                text,
                tail=StreamPosition(
                    seq_num=tail["seq_num"], timestamp=tail["timestamp"]
                ),
            )

    code, message = parsed.get("code"), parsed.get("message")
    if isinstance(code, str) and isinstance(message, str):
        return ServerError(status, message, code)
    return ServerError(status, text)


for _error in (
    S2Error,
    ValidationError,
    ConnectError,
    ConnectionLostError,
    TimeoutError,
    ProtocolError,
    ClientClosedError,
    AbortedError,
    SessionClosedError,
    ServerError,
    SeqNumMismatchError,
    FencingTokenMismatchError,
    ReadUnwrittenError,
    IndefiniteAppendError,
):
    _error.__module__ = "s2_sdk"


def _maybe_unwrap_exception_group(e: BaseException) -> BaseException:
    while isinstance(e, BaseExceptionGroup) and len(e.exceptions) == 1:
        e = e.exceptions[0]
    return e


@overload
def normalize_exception(e: Exception) -> S2Error: ...
@overload
def normalize_exception(e: BaseException) -> BaseException: ...
def normalize_exception(e: BaseException) -> BaseException:
    e = _maybe_unwrap_exception_group(e)

    if not isinstance(e, Exception):
        return e
    if isinstance(e, S2Error):
        return e

    error: S2Error
    if isinstance(e, builtins.TimeoutError):
        error = TimeoutError(str(e) or "timed out")
    elif isinstance(e, OSError):
        error = ConnectionLostError(str(e))
    else:
        # Unclassified failures are neither known to be safe nor worth repeating.
        error = ProtocolError(f"{type(e).__name__}: {e}")
    error.__cause__ = e
    return error


def _raise_normalized_exception(
    e: Exception, f: Any, scope: tuple[str | None, str | None]
):
    # A TypeError with no frame below the wrapper came from binding the call's
    # arguments. It is a bug in the calling code, so it is not turned into an S2Error.
    if (
        isinstance(e, TypeError)
        and e.__traceback__ is not None
        and e.__traceback__.tb_next is None
    ):
        raise
    normalized = normalize_exception(e)
    _locate(normalized, f, scope)
    if normalized is e:
        raise
    raise normalized from e


# True while a read-only coroutine is running, so Retrier marks errors definite
# before notifying on_retry.
_current_read_only: ContextVar[bool] = ContextVar("s2_sdk_read_only", default=False)


def read_only(f: _F) -> _F:
    """Mark the errors of a call that only reads, which makes them definite.

    Apply outside ``fallible``.
    """

    @wraps(f)
    async def async_gen_wrapper(*args, **kwargs):
        try:
            async for val in f(*args, **kwargs):
                yield val
        except S2Error as e:
            e._read_only = True
            raise

    @wraps(f)
    async def coro_wrapper(*args, **kwargs):
        token = _current_read_only.set(True)
        try:
            return await f(*args, **kwargs)
        except S2Error as e:
            e._read_only = True
            raise
        finally:
            _current_read_only.reset(token)

    return cast(_F, async_gen_wrapper if isasyncgenfunction(f) else coro_wrapper)


def _locate(e: Exception, f: Any, scope: tuple[str | None, str | None]) -> None:
    if isinstance(e, S2Error):
        op = f.__qualname__.removesuffix(".__init__")
        e._in(op, scope)
        if isinstance(e, IndefiniteAppendError):
            e.final_attempt_error._in(op, scope, e._attempts)


# The innermost public call in progress and its (basin, stream) scope.
current_operation: ContextVar[tuple[str, tuple[str | None, str | None]] | None] = (
    ContextVar("s2_sdk_operation", default=None)
)


def operation_scope(owner: Any) -> tuple[str | None, str | None]:
    """The basin and stream that ``owner``'s calls act on."""
    return getattr(owner, "_error_scope", (None, None))


def _extract_str_arg(
    args: tuple[Any, ...], kwargs: dict[str, Any], index: int, name: str
) -> str | None:
    val = args[index] if len(args) > index else kwargs.get(name)
    return val if isinstance(val, str) else None


def _resolve_scope(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    basin_arg: tuple[int, str] | None,
    stream_arg: tuple[int, str] | None,
) -> tuple[str | None, str | None]:
    owner = args[0] if args else None
    basin, stream = operation_scope(owner)
    if basin_arg is not None:
        basin = _extract_str_arg(args, kwargs, *basin_arg)
    if stream_arg is not None:
        stream = _extract_str_arg(args, kwargs, *stream_arg)
    return basin, stream


def _fallible(
    f: _F,
    requests: bool,
    *,
    basin_arg: tuple[int, str] | None = None,
    stream_arg: tuple[int, str] | None = None,
) -> _F:
    @wraps(f)
    def sync_wrapper(*args, **kwargs):
        try:
            return f(*args, **kwargs)
        except Exception as e:
            _raise_normalized_exception(
                e, f, _resolve_scope(args, kwargs, basin_arg, stream_arg)
            )

    @wraps(f)
    async def async_gen_wrapper(*args, **kwargs):
        try:
            async for val in f(*args, **kwargs):
                yield val
        except Exception as e:
            _raise_normalized_exception(
                e, f, _resolve_scope(args, kwargs, basin_arg, stream_arg)
            )

    @wraps(f)
    async def coro_wrapper(*args, **kwargs):
        scope = _resolve_scope(args, kwargs, basin_arg, stream_arg)
        token = current_operation.set((f.__qualname__, scope))
        try:
            return await f(*args, **kwargs)
        except Exception as e:
            _raise_normalized_exception(e, f, scope)
        finally:
            current_operation.reset(token)

    @wraps(f)
    async def local_coro_wrapper(*args, **kwargs):
        try:
            return await f(*args, **kwargs)
        except Exception as e:
            _raise_normalized_exception(
                e, f, _resolve_scope(args, kwargs, basin_arg, stream_arg)
            )

    if iscoroutinefunction(f):
        return cast(_F, coro_wrapper if requests else local_coro_wrapper)
    elif isasyncgenfunction(f):
        return cast(_F, async_gen_wrapper)
    else:
        return cast(_F, sync_wrapper)


@overload
def fallible(f: _F) -> _F: ...
@overload
def fallible(
    *,
    basin_arg: tuple[int, str] | None = None,
    stream_arg: tuple[int, str] | None = None,
) -> Callable[[_F], _F]: ...
def fallible(
    f: _F | None = None,
    *,
    basin_arg: tuple[int, str] | None = None,
    stream_arg: tuple[int, str] | None = None,
) -> _F | Callable[[_F], _F]:
    if f is not None:
        return _fallible(f, requests=True)
    return lambda fn: _fallible(
        fn, requests=True, basin_arg=basin_arg, stream_arg=stream_arg
    )


def fallible_local(f: _F) -> _F:
    """``fallible`` for a call that makes no request of its own.

    Such a call has no retries to report, so it skips recording itself as the
    operation in progress. That matters for a producer, which is called once
    for every record.
    """
    return _fallible(f, requests=False)
