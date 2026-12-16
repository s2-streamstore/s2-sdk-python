from __future__ import annotations

import asyncio
import inspect
import logging
import math
import random
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Callable

from s2_sdk._exceptions import (
    ConnectionLostError,
    IndefiniteAppendError,
    S2Error,
    ServerError,
    _current_read_only,
    current_operation,
    normalize_exception,
)
from s2_sdk._frame_signal import FrameSignal
from s2_sdk._types import AppendRetryPolicy, RetryEvent

if TYPE_CHECKING:
    from s2_sdk._client import ConnectionPool

logger = logging.getLogger(__name__)

_RECONNECT_COUNT_THRESHOLD = 1
_RECONNECT_RECENCY_THRESHOLD = 60.0


class Retrier:
    def __init__(
        self,
        should_retry_on: Callable[[Exception], bool],
        max_retries: int | None,
        min_base_delay: float = 0.1,
        max_base_delay: float = 1.0,
        track_append_uncertainty: bool = False,
        pool: ConnectionPool | None = None,
        on_retry: Callable[[RetryEvent], object] | None = None,
    ):
        self.on_retry = on_retry
        self.pool = pool
        self.should_retry_on = should_retry_on
        self.max_retries = max_retries
        self.min_base_delay = min_base_delay
        self.max_base_delay = max_base_delay
        self.track_append_uncertainty = track_append_uncertainty

    async def __call__(
        self,
        f: Callable,
        *args,
        _parse: Callable[[Any], Any] | None = None,
        **kwargs,
    ):
        if self.pool is None:
            return await self._call(f, *args, _parse=_parse, **kwargs)
        with self.pool.call():
            return await self._call(f, *args, _parse=_parse, **kwargs)

    async def _call(
        self,
        f: Callable,
        *args,
        _parse: Callable[[Any], Any] | None = None,
        **kwargs,
    ):
        max_retries = self.max_retries
        attempt = 0
        prior_uncertainty = False
        read_only = _current_read_only.get()
        while True:
            try:
                result = await f(*args, attempt=attempt + 1, **kwargs)
                if _parse is not None:
                    result = _parse(result)
                return result
            except Exception as e:
                if _parse is not None and not isinstance(e, S2Error):
                    e = normalize_exception(e)
                if read_only and isinstance(e, S2Error):
                    e._read_only = True
                closed = self.pool is not None and self.pool._closed
                if (
                    not closed
                    and (max_retries is None or attempt < max_retries)
                    and self.should_retry_on(e)
                ):
                    if self.track_append_uncertainty and not has_no_side_effects(e):
                        prior_uncertainty = True
                    delay = compute_backoff(
                        attempt,
                        min_base_delay=self.min_base_delay,
                        max_base_delay=self.max_base_delay,
                    )
                    retry_after = getattr(e, "_retry_after", None)
                    if retry_after is not None:
                        delay = max(delay, retry_after)
                    logger.debug(
                        "retrying request: error=%s backoff=%.3fs retries_remaining=%s",
                        e,
                        delay,
                        "unbounded"
                        if max_retries is None
                        else max_retries - attempt - 1,
                    )
                    if self.on_retry is not None and isinstance(e, S2Error):
                        operation, scope = current_operation.get() or (
                            "",
                            (None, None),
                        )
                        notify_retry(
                            self.on_retry,
                            e,
                            attempt + 1,
                            None if max_retries is None else max_retries + 1,
                            delay,
                            operation,
                            scope,
                        )
                    await asyncio.sleep(delay)
                    attempt += 1
                else:
                    logger.debug(
                        "not retrying request: error=%s is_retryable=%s retries_exhausted=%s",
                        e,
                        self.should_retry_on(e),
                        max_retries is not None and attempt >= max_retries,
                    )
                    if isinstance(e, S2Error):
                        e._attempts = attempt + 1
                    raise with_prior_uncertainty(e, prior_uncertainty)


@dataclass(slots=True)
class Attempt:
    value: int


@dataclass(slots=True)
class AdvisedReconnectLimiter:
    count: int = 0
    last_reconnect_at: float | None = None

    def try_acquire_advised_reconnect(self) -> bool:
        if (
            self._last_reconnect_is_recent()
            and self.count >= _RECONNECT_COUNT_THRESHOLD
        ):
            return False
        self.record_reconnect()
        return True

    def record_reconnect(self) -> None:
        if not self._last_reconnect_is_recent():
            self.count = 0
        self.last_reconnect_at = time.monotonic()
        self.count += 1

    def _last_reconnect_is_recent(self) -> bool:
        return (
            self.last_reconnect_at is not None
            and time.monotonic() - self.last_reconnect_at
            <= _RECONNECT_RECENCY_THRESHOLD
        )


def notify_retry(
    on_retry: Callable[[RetryEvent], object],
    error: S2Error,
    attempt: int,
    max_attempts: int | None,
    delay: float,
    operation: str,
    scope: tuple[str | None, str | None],
) -> None:
    """Tell ``on_retry`` that a failed attempt is about to be retried."""
    error._in(operation, scope)
    event = RetryEvent(
        error=error,
        attempt=attempt,
        max_attempts=max_attempts,
        delay=timedelta(seconds=delay),
        operation=operation,
        basin=scope[0],
        stream=scope[1],
    )
    try:
        result = on_retry(event)
    except Exception:
        logger.debug("on_retry raised", exc_info=True)
        return
    if inspect.iscoroutine(result):
        result.close()
        logger.debug("on_retry returned a coroutine, which was not awaited")


def compute_backoff(
    attempt: int,
    min_base_delay: float = 0.1,
    max_base_delay: float = 1.0,
) -> float:
    try:
        base_delay = min(math.ldexp(min_base_delay, attempt), max_base_delay)
    except OverflowError:
        base_delay = max_base_delay
    jitter = random.uniform(0, base_delay)
    return base_delay + jitter


def is_safe_to_retry_unary(
    e: Exception,
    policy: AppendRetryPolicy | None,
) -> bool:
    match policy:
        case None | AppendRetryPolicy.ALL:
            policy_compliant = True
        case AppendRetryPolicy.NO_SIDE_EFFECTS:
            policy_compliant = has_no_side_effects(e)
    return policy_compliant and http_retry_on(e)


def requires_reconnect(e: Exception) -> bool:
    if isinstance(e, ConnectionLostError):
        return e._retired
    return isinstance(e, ServerError) and e._is_server_draining()


def http_retry_on(e: Exception) -> bool:
    return isinstance(e, S2Error) and e.is_retryable


def definite_retry_on(e: Exception) -> bool:
    """For an operation that is neither idempotent nor carries a request token:
    repeating it is only safe when the failed attempt had no effect."""
    return http_retry_on(e) and has_no_side_effects(e)


def has_no_side_effects(e: Exception) -> bool:
    return isinstance(e, S2Error) and e.has_no_side_effects


def with_prior_uncertainty(e: Exception, prior_uncertainty: bool) -> Exception:
    """Wrap a definite final error if an earlier attempt may have taken effect.

    Already indefinite errors are returned unchanged.
    """
    if prior_uncertainty and isinstance(e, S2Error) and e.has_no_side_effects:
        return IndefiniteAppendError(e)
    return e


def attempt_may_have_side_effects(
    e: Exception, frame_signal: FrameSignal | None
) -> bool:
    """Whether this attempt may have taken effect, accounting for unsent request data.

    Without a frame signal, assume the request may have been sent.
    """
    return not has_no_side_effects(e) and (
        frame_signal is None or frame_signal.is_signalled()
    )
