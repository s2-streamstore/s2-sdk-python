from __future__ import annotations

import asyncio
import builtins
import copy
import functools
import json as json_lib
import logging
import os
import ssl
import time
import weakref
from collections import deque
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from importlib.metadata import version
from typing import Any, Final, NamedTuple, Never, Protocol, cast
from urllib.parse import urlencode, urlsplit

import h2.config
import h2.connection
import h2.errors
import h2.events
import h2.settings
from h2.events import (
    ConnectionTerminated,
    DataReceived,
    PingAckReceived,
    RemoteSettingsChanged,
    ResponseReceived,
    StreamEnded,
    StreamReset,
    WindowUpdated,
)
from hpack import Encoder as _HpackEncoder
from hpack import NeverIndexedHeaderTuple
from hyperframe.frame import DataFrame

from s2_sdk._compression import compress, decompress
from s2_sdk._exceptions import (
    AbortedError,
    ClientClosedError,
    ConnectError,
    ConnectionLostError,
    ProtocolError,
    S2Error,
    ServerError,
    TimeoutError,
    ValidationError,
    server_error,
    set_and_retrieve_future_exception,
)
from s2_sdk._types import Compression

logger = logging.getLogger(__name__)

_VERSION = version("s2-sdk")
_USER_AGENT = f"s2-sdk-python/{_VERSION}"

DEFAULT_MAX_STREAMS_PER_CONN = 50
IDLE_TIMEOUT = 90.0
KEEPALIVE_INTERVAL = 20.0
KEEPALIVE_TIMEOUT = 10.0
REAPER_INTERVAL = 30.0
_MAX_BYTES_BETWEEN_DRAINS = 65536  # 64 KiB (TODO: revisit)
_MAX_AUTO_REPLY_BUFFER_BYTES = 256 * 1024  # 256 KiB cap for unsent protocol replies
_READ_SIZE = 256 * 1024
_INITIAL_WINDOW_SIZE = 10 * 1024 * 1024  # 10 MiB — stream-level flow control window
_CONNECTION_WINDOW_SIZE = 2**31 - 1
_ACK_THRESHOLD = (
    256 * 1024
)  # 256 KiB — batch h2 flow-control acknowledgements (2.5% of stream window)
_MAX_CLOSED_STREAMS = 1024
_NEVER_INDEXED_HEADERS = frozenset(
    ("authorization", "proxy-authorization", "s2-encryption-key")
)


_SUPPRESS_HPACK_LOGS: ContextVar[bool] = ContextVar(
    "s2_sdk_suppress_hpack_logs", default=False
)


def _allow_hpack_log(_record: logging.LogRecord) -> bool:
    return not _SUPPRESS_HPACK_LOGS.get()


class _RedactingHpackEncoder(_HpackEncoder):
    """HPACK encoder that suppresses hpack debug header-block logs (L3)."""

    def encode(self, headers: Any, huffman: bool = True) -> bytes:
        token = _SUPPRESS_HPACK_LOGS.set(True)
        try:
            return super().encode(headers, huffman=huffman)
        finally:
            _SUPPRESS_HPACK_LOGS.reset(token)


class _H2Connection(h2.connection.H2Connection):
    # Upstream defaults to 65,536 (~6.8 MiB/conn for long-lived unary pools).
    # 1,024 still absorbs late frames on recently-closed streams while keeping
    # steady-state memory bounded to ~100 KiB per connection.
    MAX_CLOSED_STREAMS = _MAX_CLOSED_STREAMS

    def __init__(self, config: h2.config.H2Configuration | None = None) -> None:
        super().__init__(config=config)
        for name in ("hpack.hpack", "hpack.table"):
            logging.getLogger(name).addFilter(_allow_hpack_log)
        self.encoder = _RedactingHpackEncoder()

    def _receive_frame(self, frame: Any) -> list[h2.events.Event]:
        # Base H2Connection._receive_frame evaluates repr(frame) eagerly for
        # DummyLogger.trace(), which hex-encodes every inbound DATA payload just
        # to truncate and discard it. Bypass that for open-stream DATA frames.
        if (
            type(frame) is DataFrame
            and type(self.config.logger) is h2.config.DummyLogger
            and frame.stream_id in self.streams
        ):
            frames, events = self._receive_data_frame(frame)
            if frames:
                self._prepare_for_sending(frames)
            return events
        return super()._receive_frame(frame)


def _normalize_header(name: str, value: str) -> tuple[str, str]:
    k = (name if type(name) is str else str.__str__(name)).lower()
    v = (value if type(value) is str else str.__str__(value)).strip(" \t")
    if k in _NEVER_INDEXED_HEADERS:
        return cast(tuple[str, str], NeverIndexedHeaderTuple(k, v))
    return (k, v)


_COMPRESSION_ENCODING = {
    Compression.NONE: "identity",
    Compression.ZSTD: "zstd",
    Compression.GZIP: "gzip",
}


# How long a stream reset or connection close may wait on the socket.
_CLEANUP_WRITE_TIMEOUT = 5.0

# Minimum unary request body size compressed (C6).
_MIN_COMPRESS_BYTES = 1024

# A small compressed body can expand to a very large one.
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_ERROR_RESPONSE_BYTES = 1024 * 1024


def _content_encodings(
    headers: Iterable[tuple[str, str]],
    allowed: Compression,
) -> list[Compression] | None:
    """Ordered list of non-identity encodings to undo (last-applied first),
    or ``None`` if any Content-Encoding token is empty or not ``identity`` or
    ``allowed``."""
    encodings: list[Compression] = []
    allowed_name = _COMPRESSION_ENCODING[allowed]
    for k, v in headers:
        if k != "content-encoding":
            continue
        parts = [p.strip(" \t").lower() for p in v.split(",")]
        if not parts or any(not p for p in parts):
            return None
        for part in parts:
            if part == "identity":
                continue
            if allowed is Compression.NONE or part != allowed_name:
                return None
            encodings.append(allowed)
    encodings.reverse()
    return encodings


def _decode_body_with_encodings(
    body: bytes,
    encodings: list[Compression] | None,
    max_size: int,
) -> bytes | None:
    if encodings is None or len(body) > max_size:
        return None
    for enc in encodings:
        try:
            body = decompress(body, enc, max_size)
        except ValueError:
            return None
    return body


def _decode_body(
    body: bytes,
    headers: Iterable[tuple[str, str]],
    compression: Compression,
    max_size: int,
) -> bytes | None:
    """The response body decoded, or ``None`` if it is not in ``identity`` or
    the configured encoding, does not decode, or exceeds ``max_size`` bytes."""
    return _decode_body_with_encodings(
        body, _content_encodings(headers, compression), max_size
    )


class HttpClient:
    __slots__ = (
        "_base_url",
        "_origin_key",
        "_pool",
        "_request_timeout",
        "_scheme",
        "_authority",
        "_headers",
        "_static_headers",
        "_compression",
        "_basin",
    )

    def __init__(
        self,
        pool: ConnectionPool,
        base_url: str,
        request_timeout: float,
        headers: dict[str, str] | None = None,
        compression: Compression = Compression.NONE,
        basin: str | None = None,
    ) -> None:
        self._basin = basin
        self._pool = pool
        self._base_url = base_url
        self._request_timeout = request_timeout
        origin = _origin(base_url)
        self._scheme = origin.scheme
        default_port = 443 if origin.scheme == "https" else 80
        host = f"[{origin.host}]" if ":" in origin.host else origin.host
        self._authority = (
            host if origin.port == default_port else f"{host}:{origin.port}"
        )
        self._origin_key = f"{self._scheme}://{self._authority}"
        self._compression = compression
        static_headers: list[tuple[str, str]] = [
            (":scheme", self._scheme),
            (":authority", self._authority),
            ("user-agent", _USER_AGENT),
            ("accept-encoding", _COMPRESSION_ENCODING[self._compression]),
        ]
        normalized_headers: dict[str, str] | None = None
        if headers:
            normalized_headers = {}
            for k, v in headers.items():
                normalized = _normalize_header(k, v)
                static_headers.append(normalized)
                normalized_headers[normalized[0]] = normalized[1]
        self._headers = normalized_headers
        self._static_headers = tuple(static_headers)

    def _with_access_token(self, access_token: str) -> HttpClient:
        auth_header = _normalize_header("authorization", f"Bearer {access_token}")
        client = copy.copy(self)
        client._headers = {**(self._headers or {}), "authorization": auth_header[1]}
        client._static_headers = (
            *(h for h in self._static_headers if h[0] != "authorization"),
            auth_header,
        )
        return client

    async def unary_request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        attempt: int = 1,
        extra_timeout: float = 0.0,
        on_body_send: Callable[[float], None] | None = None,
    ) -> Response:
        pc, state = await self._pool.checkout(self._origin_key)
        conn = pc._conn
        stream_id: int | None = None
        status_code: int | None = None
        resp_headers: list[tuple[str, str]] | None = None
        loop = asyncio.get_running_loop()
        try:
            url_path = _build_path(path, params)
            h2_headers = self._build_headers(method, url_path, headers, attempt)

            # Build body
            body: bytes | None = None
            if json is not None:
                body = json_lib.dumps(json).encode("utf-8")
                h2_headers.append(("content-type", "application/json"))
            elif content is not None:
                body = content

            # Compress unary request bodies >= 1 KiB only when smaller (C6).
            if (
                body is not None
                and len(body) >= _MIN_COMPRESS_BYTES
                and self._compression != Compression.NONE
            ):
                compressed = compress(body, self._compression)
                if len(compressed) < len(body):
                    body = compressed
                    h2_headers.append(
                        ("content-encoding", _COMPRESSION_ENCODING[self._compression])
                    )

            if body is not None:
                h2_headers.append(("content-length", str(len(body))))

            # One deadline covers sending the request and reading the whole
            # response, not each part of it.
            deadline = loop.time() + self._request_timeout + extra_timeout
            chunks: list[bytes] = []
            pending_ack = 0
            wire_bytes = 0
            body_too_large = False
            body_sent = False
            ok = False
            encodings: list[Compression] | None = None
            cancelled = False
            timed_out = False
            async with asyncio.timeout_at(deadline):
                if body is None:
                    stream_id = await conn.send_headers(
                        state, h2_headers, end_stream=True
                    )
                else:
                    stream_id, remaining = await conn.send_headers_with_body(
                        state,
                        h2_headers,
                        body,
                        capture_send_time=on_body_send is not None,
                        on_first_data=on_body_send,
                    )
                    body_sent = len(remaining) < len(body)
                    if remaining:

                        def _on_first_remaining_data(ts: float) -> None:
                            nonlocal body_sent
                            body_sent = True
                            if on_body_send is not None:
                                on_body_send(ts)

                        try:
                            await conn.send_data(
                                stream_id,
                                remaining,
                                end_stream=True,
                                stop_on_response=True,
                                capture_send_time=(
                                    not body_sent and on_body_send is not None
                                ),
                                on_first_data=(
                                    None if body_sent else _on_first_remaining_data
                                ),
                            )
                        except ConnectionLostError:
                            if not _has_early_response(state):
                                raise

                resp_headers = await state.response_headers
                status_code = _status_from_headers(resp_headers)
                ok = 200 <= status_code < 300
                encodings = _content_encodings(resp_headers, self._compression)
                if ok and encodings is None:
                    raise ProtocolError(
                        "Response body has an unexpected content-encoding"
                    )
                max_bytes = _MAX_RESPONSE_BYTES if ok else _MAX_ERROR_RESPONSE_BYTES

                # Read full body (bounded on the wire)
                queue = state.data_queue
                while True:
                    item = (
                        queue.get_nowait() if not queue.empty() else await queue.get()
                    )
                    if item is None:
                        break
                    chunk, flow_bytes = _queue_item_parts(item)
                    wire_bytes += len(chunk)
                    if wire_bytes > max_bytes:
                        body_too_large = True
                        break
                    chunks.append(chunk)
                    if flow_bytes > 0:
                        pending_ack += flow_bytes
                        if pending_ack >= _ACK_THRESHOLD:
                            state.unacked_flow_bytes -= pending_ack
                            await conn.ack_data(stream_id, pending_ack)
                            pending_ack = 0

            assert resp_headers is not None and status_code is not None
            if not ok:
                # Once non-2xx headers arrived, any body read/size/decode error
                # falls back to a plain ServerError preserving status (E2/T9).
                if body_too_large or (
                    state.error is not None and not state.end_stream_received
                ):
                    decoded: bytes | None = None
                else:
                    decoded = _decode_body_with_encodings(
                        b"".join(chunks), encodings, _MAX_ERROR_RESPONSE_BYTES
                    )
                _raise_response_error(
                    Response(status_code, decoded or b"", resp_headers)
                )

            if body_too_large:
                raise ProtocolError(
                    f"Response body exceeds {_MAX_RESPONSE_BYTES} bytes"
                )
            if state.error is not None and not state.end_stream_received:
                raise state.error

            decoded = _decode_body_with_encodings(
                b"".join(chunks), encodings, _MAX_RESPONSE_BYTES
            )
            if decoded is None:
                raise ProtocolError(
                    "Response body has an unexpected content-encoding, does not "
                    "decode, or is too large"
                )
            response = Response(
                status_code,
                decoded,
                resp_headers,
                attempt=attempt,
                body_sent=body_sent,
            )
        except asyncio.CancelledError:
            cancelled = True
            raise
        except S2Error as e:
            if isinstance(e, ServerError) and e._retires_connection():
                pc.retire()
            raise
        except builtins.TimeoutError:
            # A stalled connection would also stall the retry (T7).
            timed_out = True
            pc.retire()
            if status_code is not None and not 200 <= status_code < 300:
                # The server did answer; only its error body is missing.
                error = ServerError(status_code, str(status_code))
                if resp_headers is not None:
                    error._retry_after = _parse_retry_after_ms(resp_headers)
                raise error from None
            raise TimeoutError("Request timed out") from None
        finally:
            try:
                if stream_id is not None:
                    if state.unacked_flow_bytes > 0:
                        try:
                            await conn.ack_all_data(stream_id, state)
                        except Exception:
                            pass
                    if not (state.ended.is_set() and state.local_ended):
                        await conn.reset_stream(stream_id)
            finally:
                conn.release_stream(stream_id, state)
                pc.touch_idle()
                if (pc.is_retired or not conn.is_available) and pc.is_idle:
                    self._pool._evict(self._origin_key, pc)
                    await pc.close(immediate=cancelled or timed_out or conn.is_dead)
        return response

    @asynccontextmanager
    async def streaming_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        content: Any = None,
        frame_signal: Any = None,
        attempt: int = 1,
    ) -> AsyncGenerator[StreamingResponse, None]:
        pc, state = await self._pool.checkout(self._origin_key)
        conn = pc._conn
        stream_id: int | None = None
        send_task: asyncio.Task[None] | None = None
        response: StreamingResponse | None = None
        cancelled = False
        timed_out = False
        try:
            url_path = _build_path(path, params)
            h2_headers = self._build_headers(method, url_path, headers, attempt)

            has_body = content is not None
            deadline = asyncio.get_running_loop().time() + self._request_timeout
            async with asyncio.timeout_at(deadline):
                stream_id = await conn.send_headers(
                    state, h2_headers, end_stream=not has_body
                )

                if has_body:
                    on_write = frame_signal.signal if frame_signal is not None else None
                    send_task = asyncio.get_running_loop().create_task(
                        # stream_id is assigned by send_headers above.
                        _drain_body(conn, stream_id, content, on_write)
                    )

                    # Propagate sender errors to stream state so the response
                    # reader doesn't hang forever on data_queue.get().
                    def _on_send_done(
                        task: asyncio.Task[None], _state: Any = state
                    ) -> None:
                        if task.cancelled():
                            return
                        e = task.exception()
                        if e is not None:
                            conn._fail_stream(_state, e)

                    assert send_task is not None
                    send_task.add_done_callback(_on_send_done)

                resp_headers = await state.response_headers
            status_code = _status_from_headers(resp_headers)

            async def _ack_stream_data(nbytes: int) -> None:
                assert stream_id is not None
                # A dead connection has no window to refill, and the data
                # already buffered from it is still delivered.
                if not conn.is_dead:
                    await conn.ack_data(stream_id, nbytes)

            def _half_close_stream() -> None:
                if stream_id is not None and not conn.is_dead:
                    conn._end_stream_nowait(stream_id, state)

            response = StreamingResponse(
                status_code=status_code,
                data_queue=state.data_queue,
                ended=state.ended,
                stream_state=state,
                ack=_ack_stream_data,
                retire_connection=pc.retire,
                half_close=_half_close_stream,
                headers=resp_headers,
                deadline=deadline,
                compression=self._compression,
            )
            yield response
        except asyncio.CancelledError:
            cancelled = True
            raise
        except S2Error as e:
            if isinstance(e, ServerError) and e._retires_connection():
                pc.retire()
            raise
        except builtins.TimeoutError:
            timed_out = True
            pc.retire()
            raise TimeoutError("Streaming request timed out") from None
        finally:
            try:
                if send_task is not None and not send_task.done():
                    send_task.cancel()
                    try:
                        await send_task
                    except (asyncio.CancelledError, Exception):
                        pass
                if response is not None:
                    # What the response has not acknowledged is acknowledged below;
                    # an iterator finalized later must not acknowledge it again.
                    response._ack = None
                    response._half_close_cb = None
                    response._set_signal(None)
                # Ack remaining flow bytes to keep connection window healthy
                if stream_id is not None:
                    if state.unacked_flow_bytes > 0:
                        try:
                            await conn.ack_all_data(stream_id, state)
                        except Exception:
                            pass
                    if not (state.ended.is_set() and state.local_ended):
                        await conn.reset_stream(stream_id)
            finally:
                conn.release_stream(stream_id, state)
                pc.touch_idle()
                if (pc.is_retired or not conn.is_available) and pc.is_idle:
                    self._pool._evict(self._origin_key, pc)
                    await pc.close(immediate=cancelled or timed_out or conn.is_dead)

    def _build_headers(
        self,
        method: str,
        url_path: str,
        extra_headers: dict[str, str] | None = None,
        attempt: int = 1,
    ) -> list[tuple[str, str]]:
        headers: list[tuple[str, str]] = [
            (":method", method),
            (":path", url_path),
            *self._static_headers,
            ("s2-attempt", "1" if attempt == 1 else str(attempt)),
        ]
        if extra_headers:
            for k, v in extra_headers.items():
                headers.append(_normalize_header(k, v))
        return headers


class _Abortable(Protocol):
    def _abort(self) -> None: ...


class _Call:
    """Scope of one unary call, retries included. Closing the client while the
    call is inside it fails the call with :class:`AbortedError`."""

    __slots__ = ("_aborted", "_cancelling", "_pool", "_task")

    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool
        self._aborted = False

    def __enter__(self) -> None:
        self._pool.check_open()
        task = asyncio.current_task()
        assert task is not None
        self._task = task
        self._cancelling = task.cancelling()
        self._pool._calls.add(self)

    def __exit__(self, exc_type, exc, tb) -> None:
        self._pool._calls.discard(self)
        if not self._aborted:
            return
        if exc_type is asyncio.CancelledError:
            # Same accounting as asyncio.timeout(): the cancellation is ours unless
            # the caller has canceled the task as well.
            if self._task.uncancel() > self._cancelling:
                return
            raise AbortedError(
                "Client was closed while the call was in flight"
            ) from None
        if isinstance(exc, Exception):
            raise AbortedError(
                "Client was closed while the call was in flight"
            ) from None

    def _abort(self) -> None:
        self._aborted = True
        if asyncio.current_task() is not self._task:
            self._task.cancel()


class ConnectionPool:
    __slots__ = (
        "_calls",
        "_closed",
        "_sessions",
        "_connect_timeout",
        "_hosts",
        "_dials",
        "_reaper_task",
        "_ssl_context",
    )

    def __init__(self, connect_timeout: float) -> None:
        self._connect_timeout = connect_timeout
        self._hosts: dict[str, list[_PooledConnection]] = {}
        self._dials: dict[str, list[_Dial]] = {}
        self._reaper_task: asyncio.Task[None] | None = None
        self._closed = False
        self._calls: set[_Call] = set()
        self._sessions: weakref.WeakSet[_Abortable] = weakref.WeakSet()
        self._ssl_context = ssl.create_default_context()
        self._ssl_context.set_alpn_protocols(["h2"])

    async def checkout(self, base_url: str) -> _Checkout:
        origin_key = _origin_key(base_url)
        while True:
            if self._closed:
                raise ClientClosedError("Client is closed")

            self._ensure_reaper()

            checkout = self._try_checkout(origin_key)
            if checkout is not None:
                return checkout

            # Callers share a dial up to the requests its connection can
            # carry; the rest dial further connections at the same time.
            dials = self._dials.setdefault(origin_key, [])
            dial = next(
                (
                    d
                    for d in dials
                    if not d.abandoned
                    and d.joined < DEFAULT_MAX_STREAMS_PER_CONN
                    and not d.task.cancelling()
                    and not d.task.cancelled()
                ),
                None,
            )
            if dial is None:
                dial = _Dial(asyncio.create_task(self._dial(origin_key)))
                dials.append(dial)
                dial.task.add_done_callback(
                    functools.partial(self._dial_done, origin_key, dial)
                )
            dial.joined += 1
            dial.waiting += 1
            task = asyncio.current_task()
            cancelling = task.cancelling() if task is not None else 0
            try:
                pc = await asyncio.shield(dial.task)
            except asyncio.CancelledError:
                if (
                    self._closed
                    and dial.task.cancelled()
                    and (task is None or task.cancelling() <= cancelling)
                ):
                    raise ClientClosedError("Client is closed") from None
                raise
            finally:
                dial.waiting -= 1
                if dial.waiting == 0 and not dial.task.done():
                    dial.abandoned = True
                    dial.task.cancel()

            conn = pc._conn
            if not pc.is_retired and conn.is_available:
                if conn.open_stream_count < conn.max_concurrent_streams:
                    return _Checkout(pc, conn.reserve_stream())
            elif not pc.is_retired and conn.open_stream_count == 0:
                # Fail rather than dial in a loop against a peer that drops
                # each new connection.
                raise ConnectError(
                    f"Connection to {origin_key} closed before a request could be sent"
                )

    def _dial_done(
        self, base_url: str, dial: _Dial, _task: asyncio.Task[_PooledConnection]
    ) -> None:
        dials = self._dials.get(base_url)
        if dials is not None:
            dials.remove(dial)
            if not dials:
                del self._dials[base_url]
        if not dial.task.cancelled():
            # Every waiter may have left; the failure is theirs to report.
            dial.task.exception()

    def _evict(self, origin_key: str, pc: _PooledConnection) -> None:
        conns = self._hosts.get(origin_key)
        if conns is None:
            return
        try:
            conns.remove(pc)
        except ValueError:
            return
        if not conns:
            self._hosts.pop(origin_key, None)

    async def _dial(self, base_url: str) -> _PooledConnection:
        scheme, host, port = _origin(base_url)
        use_ssl = self._ssl_context if scheme == "https" else None
        conn = Connection(
            host=host,
            port=port,
            ssl_context=use_ssl,
            connect_timeout=self._connect_timeout,
        )
        owned_by_pool = False
        try:
            deadline = asyncio.get_running_loop().time() + self._connect_timeout
            await conn.connect()

            # Wait briefly for the server's initial SETTINGS frame so
            # max_concurrent_streams reflects the real limit, sharing the same
            # connection_timeout budget (T7a).
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining > 0:
                try:
                    await asyncio.wait_for(
                        conn._settings_received.wait(),
                        timeout=remaining,
                    )
                except builtins.TimeoutError:
                    pass  # Proceed with h2 defaults

            if conn._goaway_received:
                raise ConnectError(
                    f"Server sent GOAWAY on connection to {host}:{port} before "
                    "an HTTP/2 request stream could be reserved"
                )
            if conn._recv_dead:
                raise ConnectError(
                    f"HTTP/2 receive loop for connection to {host}:{port} "
                    "terminated before a request stream could be reserved"
                )
            if conn._settings_received.is_set() and conn.max_concurrent_streams <= 0:
                raise ConnectError(
                    f"Server's initial HTTP/2 SETTINGS for {host}:{port} "
                    "advertised zero concurrent streams"
                )
            if self._closed:
                raise ClientClosedError("Client is closed")

            pc = _PooledConnection(conn)
            conn._on_dead = functools.partial(self._evict, base_url, pc)
            pc.touch_idle()
            self._hosts.setdefault(base_url, []).append(pc)
            owned_by_pool = True
            return pc
        finally:
            if not owned_by_pool:
                await conn.close(immediate=True)

    def _try_checkout(self, base_url: str) -> _Checkout | None:
        conns = self._hosts.get(base_url)
        if conns is not None:
            for pc in conns:
                if pc.has_capacity:
                    state = pc._conn.reserve_stream()
                    return _Checkout(pc, state)
        return None

    def _ensure_reaper(self) -> None:
        if self._reaper_task is None or self._reaper_task.done():
            reaper_task = asyncio.get_running_loop().create_task(self._reap_idle())
            reaper_task.add_done_callback(_on_reaper_done)
            self._reaper_task = reaper_task

    async def _reap_idle(self) -> None:
        while not self._closed:
            await asyncio.sleep(REAPER_INTERVAL)
            empty_hosts: list[str] = []
            for base_url, conns in tuple(self._hosts.items()):
                to_close: list[_PooledConnection] = []
                for pc in conns:
                    if pc.is_retired or not pc._conn.is_available:
                        # A live connection that takes no new requests, as
                        # after a GOAWAY, still carries the ones it has.
                        if pc.is_idle or pc._conn.is_dead:
                            to_close.append(pc)
                        continue

                    if pc.is_idle and pc.idle_for() > IDLE_TIMEOUT:
                        to_close.append(pc)
                for pc in to_close:
                    conns.remove(pc)
                for pc in to_close:
                    await pc.close()
                if not conns:
                    empty_hosts.append(base_url)
            for base_url in empty_hosts:
                self._hosts.pop(base_url, None)

    def check_open(self) -> None:
        if self._closed:
            raise ClientClosedError("Client is closed")

    def call(self) -> _Call:
        return _Call(self)

    def register_session(self, session: _Abortable) -> None:
        """Have :meth:`close` abort ``session`` for as long as it is alive."""
        self.check_open()
        self._sessions.add(session)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for call in tuple(self._calls):
            call._abort()
        for session in tuple(self._sessions):
            session._abort()
        self._sessions.clear()
        try:
            if self._reaper_task is not None:
                self._reaper_task.cancel()
                await asyncio.gather(self._reaper_task, return_exceptions=True)

            dial_tasks = [dial.task for dials in self._dials.values() for dial in dials]
            for task in dial_tasks:
                task.cancel()
            await asyncio.gather(*dial_tasks, return_exceptions=True)

            for conns in tuple(self._hosts.values()):
                for pc in tuple(conns):
                    await pc.close(immediate=True)
            self._hosts.clear()
        except BaseException:
            # Cancelled part way. A later close() returns early, so drop the
            # sockets now without waiting.
            for dials in tuple(self._dials.values()):
                for dial in tuple(dials):
                    dial.task.cancel()
            for conns in tuple(self._hosts.values()):
                for pc in tuple(conns):
                    pc._conn._abort_socket()
            self._hosts.clear()
            raise


def _on_reaper_done(task: asyncio.Task[None]) -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.debug(
            "connection pool reaper failed; it will restart on the next pool operation",
            exc_info=(type(error), error, error.__traceback__),
        )


class Response:
    __slots__ = ("status_code", "content", "headers", "attempt", "body_sent")

    def __init__(
        self,
        status_code: int,
        content: bytes,
        headers: Iterable[tuple[str, str]] = (),
        *,
        attempt: int = 1,
        body_sent: bool = True,
    ) -> None:
        self.status_code = status_code
        self.content = content
        self.headers = tuple(headers)
        self.attempt = attempt
        self.body_sent = body_sent

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json_lib.loads(self.content)


_EMPTY: Final = object()


class StreamingResponse:
    __slots__ = (
        "status_code",
        "_data_queue",
        "_ended",
        "_stream_state",
        "_buf",
        "_ack",
        "_pending_ack",
        "_retire_connection",
        "_half_close_cb",
        "_deadline",
        "_compression",
        "headers",
    )

    def __init__(
        self,
        status_code: int,
        data_queue: asyncio.Queue[tuple[bytes, int] | bytes | None],
        ended: asyncio.Event,
        stream_state: Any,
        ack: Callable[[int], Any] | None = None,
        retire_connection: Callable[[], None] | None = None,
        half_close: Callable[[], None] | None = None,
        headers: Iterable[tuple[str, str]] = (),
        deadline: float | None = None,
        compression: Compression = Compression.NONE,
    ) -> None:
        self._deadline = deadline
        self._compression = compression
        self.status_code = status_code
        self.headers = tuple(headers)
        self._data_queue = data_queue
        self._ended = ended
        self._stream_state = stream_state
        self._buf = bytearray()
        self._ack = ack
        self._pending_ack = 0
        self._retire_connection = retire_connection
        self._half_close_cb = half_close

    def check_session_headers(self) -> None:
        """Reject HTTP Content-Encoding other than identity on a 200 OK s2s response."""
        if _content_encodings(self.headers, Compression.NONE) is None:
            raise ProtocolError(
                "Session response has an unexpected HTTP content-encoding"
            )

    async def raise_error(self) -> Never:
        """Raise the ``ServerError`` of a non-2xx response."""
        timeout = None
        if self._deadline is not None:
            # request_timeout covers a non-2xx response through its last byte.
            timeout = max(0.0, self._deadline - asyncio.get_running_loop().time())
        try:
            body = await asyncio.wait_for(
                self.aread(max_bytes=_MAX_ERROR_RESPONSE_BYTES), timeout
            )
        except builtins.TimeoutError:
            self.retire_connection()
            body = b""
        except (ConnectionLostError, _BodyTooLarge):
            body = b""
        # An unreadable error body leaves a plain ServerError (E2).
        body = (
            _decode_body(
                body, self.headers, self._compression, _MAX_ERROR_RESPONSE_BYTES
            )
            or b""
        )
        error = server_error(self.status_code, body)
        error._retry_after = _parse_retry_after_ms(self.headers)
        raise error

    def retire_connection(self) -> None:
        if self._retire_connection is not None:
            self._retire_connection()

    def has_buffered(self) -> bool:
        """Whether response data, or the response's end, arrived and is unread."""
        return bool(self._buf) or not self._data_queue.empty()

    def _set_signal(self, signal: asyncio.Event | None) -> None:
        self._stream_state.on_readable = signal

    def _wake_sender(self) -> None:
        """Wake a sender waiting on flow-control credit (e.g. on reconnect advice)."""
        self._stream_state.window_updated.set()

    def _half_close(self) -> None:
        """Send an immediate END_STREAM half-close for a planned handover."""
        if self._half_close_cb is not None:
            self._half_close_cb()

    def _stream_error(self) -> BaseException | None:
        state = self._stream_state
        if state.error is not None and not state.end_stream_received:
            return state.error
        return None

    def _pop_chunk_nowait(self) -> bytes | None | object:
        """Pop the next buffered chunk without waiting, or ``_EMPTY`` if none is queued.

        Returns ``None`` on stream end. Callers must call :meth:`_flush_ack`
        when :meth:`_needs_ack` is true (or with ``force=True`` on stream end).
        """
        if self._buf:
            chunk = bytes(self._buf)
            self._buf.clear()
            return chunk
        queue = self._data_queue
        if queue.empty():
            return _EMPTY
        item = queue.get_nowait()
        if item is None:
            return None
        if type(item) is tuple:
            chunk, flow_bytes = item
        else:
            chunk, flow_bytes = _queue_item_parts(item)
        if self._ack is not None and flow_bytes > 0:
            self._pending_ack += flow_bytes
        return chunk

    async def _next_chunk(self) -> bytes | None:
        """Return the next response chunk, or ``None`` at stream end."""
        if self._buf:
            chunk = bytes(self._buf)
            self._buf.clear()
            return chunk
        # Flush flow-control credit from previously returned chunks before
        # reading more, so a failed write can never drop an already-received
        # chunk before the caller decodes it.
        if self._needs_ack():
            await self._flush_ack()
        queue = self._data_queue
        item = queue.get_nowait() if not queue.empty() else await queue.get()
        if item is None:
            if self._pending_ack > 0:
                await self._flush_ack(force=True)
            err = self._stream_error()
            if err is not None:
                raise err
            return None
        if type(item) is tuple:
            chunk, flow_bytes = item
        else:
            chunk, flow_bytes = _queue_item_parts(item)
        if self._ack is not None and flow_bytes > 0:
            self._pending_ack += flow_bytes
        return chunk

    def _needs_ack(self) -> bool:
        return self._ack is not None and self._pending_ack >= _ACK_THRESHOLD

    async def _flush_ack(self, *, force: bool = False) -> None:
        ack = self._ack
        pending = self._pending_ack
        if ack is None or pending <= 0 or (not force and pending < _ACK_THRESHOLD):
            return
        self._pending_ack = 0
        self._stream_state.unacked_flow_bytes -= pending
        await ack(pending)

    async def aread(self, *, max_bytes: int | None = None) -> bytes:
        chunks: list[bytes] = []
        total = 0
        if self._buf:
            total += len(self._buf)
            if max_bytes is not None and total > max_bytes:
                raise _BodyTooLarge()
            chunks.append(bytes(self._buf))
            self._buf.clear()
        while True:
            item = await self._data_queue.get()
            if item is None:
                break
            chunk, flow_bytes = _queue_item_parts(item)
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise _BodyTooLarge()
            chunks.append(chunk)
            if self._ack is not None and flow_bytes > 0:
                self._stream_state.unacked_flow_bytes -= flow_bytes
                await self._ack(flow_bytes)
        if (
            self._stream_state.error is not None
            and not self._stream_state.end_stream_received
        ):
            raise self._stream_state.error
        return b"".join(chunks)

    async def aiter_bytes(self) -> AsyncGenerator[bytes, None]:
        if self._buf:
            yield bytes(self._buf)
            self._buf.clear()
        pending_ack = 0
        queue = self._data_queue
        while True:
            item = queue.get_nowait() if not queue.empty() else await queue.get()
            if item is None:
                if self._ack is not None and pending_ack > 0:
                    self._stream_state.unacked_flow_bytes -= pending_ack
                    await self._ack(pending_ack)
                if (
                    self._stream_state.error is not None
                    and not self._stream_state.end_stream_received
                ):
                    raise self._stream_state.error
                return
            chunk, flow_bytes = _queue_item_parts(item)
            try:
                yield chunk
            finally:
                if self._ack is not None and flow_bytes > 0:
                    pending_ack += flow_bytes
                    if pending_ack >= _ACK_THRESHOLD:
                        self._stream_state.unacked_flow_bytes -= pending_ack
                        await self._ack(pending_ack)
                        pending_ack = 0


class _BodyTooLarge(Exception):
    """Raised internally when a streaming response body exceeds its byte cap."""


class _PooledConnection:
    __slots__ = ("_conn", "_idle_since", "_retired")

    def __init__(self, conn: Connection) -> None:
        self._conn = conn
        self._idle_since: float | None = None
        self._retired = False

    @property
    def has_capacity(self) -> bool:
        return (
            not self._retired
            and self._conn.is_available
            and self._conn._settings_received.is_set()
            and self._conn.open_stream_count < self._conn.max_concurrent_streams
        )

    @property
    def is_idle(self) -> bool:
        return self._conn.open_stream_count == 0

    @property
    def is_retired(self) -> bool:
        return self._retired

    def retire(self) -> None:
        if self._retired:
            return
        self._retired = True
        self._conn.retire()

    def touch_idle(self) -> None:
        if self._conn.open_stream_count == 0:
            self._idle_since = time.monotonic()

    def idle_for(self) -> float:
        if self._idle_since is None:
            return 0.0
        return time.monotonic() - self._idle_since

    async def close(self, *, immediate: bool = False) -> None:
        if immediate:
            await self._conn.close(immediate=True)
        else:
            await self._conn.close()


@dataclass(slots=True)
class _StreamState:
    response_headers: asyncio.Future[list[tuple[str, str]]] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    data_queue: asyncio.Queue[tuple[bytes, int] | bytes | None] = field(
        default_factory=asyncio.Queue
    )
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    window_updated: asyncio.Event = field(default_factory=asyncio.Event)
    on_readable: asyncio.Event | None = None
    error: BaseException | None = None
    end_stream_received: bool = False
    local_ended: bool = False
    unacked_flow_bytes: int = 0


class Connection:
    __slots__ = (
        "_host",
        "_port",
        "_ssl_context",
        "_connect_timeout",
        "_reader",
        "_writer",
        "_h2",
        "_streams",
        "_pending_streams",
        "_recv_task",
        "_keepalive_task",
        "_closed",
        "_retired",
        "_goaway_received",
        "_recv_dead",
        "_send_dead",
        "_settings_received",
        "_activity",
        "_bytes_since_drain",
        "_bytes_written",
        "_auto_reply_queue",
        "_auto_reply_bytes",
        "_last_recv",
        "_ping_deadline",
        "_on_dead",
    )

    def __init__(
        self,
        host: str,
        port: int,
        ssl_context: ssl.SSLContext | None,
        connect_timeout: float,
    ) -> None:
        self._host = host
        self._port = port
        self._ssl_context = ssl_context
        self._connect_timeout = connect_timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._h2: h2.connection.H2Connection | None = None
        self._streams: dict[int, _StreamState] = {}
        self._pending_streams: dict[int, _StreamState] = {}
        self._recv_task: asyncio.Task[None] | None = None
        self._keepalive_task: asyncio.Task[None] | None = None
        self._closed = False
        self._retired = False
        self._goaway_received = False
        self._recv_dead = False
        self._send_dead = False
        self._settings_received = asyncio.Event()
        self._activity = asyncio.Event()
        self._bytes_since_drain = 0
        self._bytes_written = 0
        # Unsent automatic protocol replies: (end_byte_offset, nbytes).
        self._auto_reply_queue: deque[tuple[int, int]] = deque()
        self._auto_reply_bytes = 0
        self._last_recv = 0.0
        # Set while a keep-alive PING awaits its acknowledgment.
        self._ping_deadline: float | None = None
        self._on_dead: Callable[[], None] | None = None

    async def connect(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._connect_timeout
        try:
            async with asyncio.timeout_at(deadline):
                self._reader, self._writer = await asyncio.open_connection(
                    self._host,
                    self._port,
                    ssl=self._ssl_context,
                    limit=_READ_SIZE,
                )
        except builtins.TimeoutError:
            raise ConnectError(f"Connection to {self._host}:{self._port} timed out")
        except OSError as e:
            raise ConnectError(str(e)) from e

        if self._ssl_context is not None:
            assert self._writer is not None
            ssl_object = self._writer.get_extra_info("ssl_object")
            if ssl_object is not None:
                alpn = ssl_object.selected_alpn_protocol()
                if alpn != "h2":
                    self._writer.close()
                    self._abort_socket()
                    raise ConnectError(
                        f"ALPN negotiation failed: expected 'h2', got {alpn!r}"
                    )

        # Outbound headers are built and normalized by HttpClient (including
        # NeverIndexedHeaderTuple for sensitive headers), so skip h2's
        # per-request outbound validation/normalization generator chain while
        # keeping inbound header validation enabled.
        config = h2.config.H2Configuration(
            client_side=True,
            header_encoding="utf-8",
            validate_outbound_headers=False,
            normalize_outbound_headers=False,
        )
        self._h2 = _H2Connection(config=config)
        # h2 treats a GOAWAY as the end of the connection and rejects every
        # later frame, but the server still answers the requests at or below
        # the GOAWAY's last stream ID.
        machine = self._h2.state_machine
        process_input = machine.process_input

        def keep_open_on_goaway(
            input_: h2.connection.ConnectionInputs,
        ) -> list[h2.events.Event]:
            if input_ is h2.connection.ConnectionInputs.RECV_GOAWAY:
                return []
            return process_input(input_)

        machine.process_input = keep_open_on_goaway  # type: ignore[method-assign]
        # h2 also drops its unsent frames on a GOAWAY, such as the
        # acknowledgment of a SETTINGS frame that arrived just before it.
        self._h2.clear_outbound_data_buffer = lambda: None  # type: ignore[method-assign]
        self._h2.initiate_connection()
        self._h2.update_settings(
            {
                h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: _INITIAL_WINDOW_SIZE,
            }
        )
        self._h2.increment_flow_control_window(
            # A read session that is not being iterated holds up to a full
            # stream window unacknowledged. The connection window is as large
            # as HTTP/2 allows so that it cannot starve the other requests.
            _CONNECTION_WINDOW_SIZE - 65535,  # delta from RFC default
        )
        try:
            async with asyncio.timeout_at(deadline):
                await self._flush(force=True)
        except builtins.TimeoutError:
            self._abort_socket()
            raise ConnectError(
                f"Connection to {self._host}:{self._port} timed out"
            ) from None
        except ConnectionLostError as e:
            raise ConnectError(str(e)) from e
        self._last_recv = loop.time()
        self._recv_task = loop.create_task(self._recv_loop())
        self._keepalive_task = loop.create_task(self._keepalive_loop())

    def reserve_stream(self) -> _StreamState:
        state = _StreamState()
        self._pending_streams[id(state)] = state
        self._activity.set()
        return state

    def retire(self) -> None:
        if self._retired:
            return
        self._retired = True
        error = ConnectionLostError(
            "Connection is retired", unprocessed=True, retired=True
        )
        for state in self._pending_streams.values():
            self._fail_stream(state, copy.copy(error))

    def _open_stream(self, state: _StreamState) -> int:
        assert self._h2 is not None
        if isinstance(state.error, S2Error) and state.error.has_no_side_effects:
            raise state.error
        if state.error is not None:
            raise ConnectionLostError(
                f"Stream failed before the request was sent: {state.error}",
                unprocessed=True,
            ) from state.error
        if self._send_dead:
            raise ConnectionLostError("Connection is closed", unprocessed=True)
        pending_state = self._pending_streams.pop(id(state), None)
        if pending_state is None:
            raise ConnectionLostError("Stream reservation missing", unprocessed=True)
        stream_id = self._h2.get_next_available_stream_id()
        self._streams[stream_id] = state
        return stream_id

    async def send_headers(
        self,
        state: _StreamState,
        headers: list[tuple[str, str]],
        end_stream: bool = False,
    ) -> int:
        assert self._h2 is not None
        stream_id = self._open_stream(state)
        opened = False
        try:
            self._h2.send_headers(stream_id, headers, end_stream=end_stream)
            opened = True
            if end_stream:
                state.local_ended = True
            await self._flush(force=True)
        except (asyncio.CancelledError, Exception):
            self._abort_opening_stream(stream_id, state, opened)
            raise
        return stream_id

    async def send_headers_with_body(
        self,
        state: _StreamState,
        headers: list[tuple[str, str]],
        body: bytes,
        *,
        capture_send_time: bool = False,
        on_first_data: Callable[[float], None] | None = None,
    ) -> tuple[int, bytes]:
        """Send HEADERS and as much of ``body`` as fits in the initial flow-control
        window in a single transport write. Returns ``(stream_id, remaining)``."""
        assert self._h2 is not None
        stream_id = self._open_stream(state)
        opened = False
        try:
            if not body:
                self._h2.send_headers(stream_id, headers, end_stream=True)
                opened = True
                state.local_ended = True
                await self._flush(force=True)
                return stream_id, b""

            self._h2.send_headers(stream_id, headers, end_stream=False)
            opened = True
            offset = 0
            body_len = len(body)
            max_frame = self._h2.max_outbound_frame_size
            while offset < body_len:
                window = self._h2.local_flow_control_window(stream_id)
                if window <= 0:
                    break
                chunk_size = min(body_len - offset, window, max_frame)
                is_last = offset + chunk_size >= body_len
                chunk = (
                    body
                    if offset == 0 and is_last
                    else body[offset : offset + chunk_size]
                )
                sent_at = (
                    time.perf_counter() if offset == 0 and capture_send_time else 0.0
                )
                self._h2.send_data(stream_id, chunk, end_stream=is_last)
                if offset == 0 and on_first_data is not None:
                    on_first_data(sent_at)
                if is_last:
                    state.local_ended = True
                offset += chunk_size
            await self._flush(force=True)
        except (asyncio.CancelledError, Exception):
            self._abort_opening_stream(stream_id, state, opened)
            raise
        return stream_id, b"" if offset >= body_len else body[offset:]

    async def send_data(
        self,
        stream_id: int,
        data: bytes,
        end_stream: bool = False,
        on_write: Callable[[], None] | None = None,
        stop_on_response: bool = False,
        *,
        can_send: Callable[[], bool] | None = None,
        can_continue: Callable[[], bool] | None = None,
        capture_send_time: bool = False,
        on_first_data: Callable[[float], None] | None = None,
    ) -> bool:
        assert self._h2 is not None
        offset = 0
        data_len = len(data)
        sent_any = False
        while offset < data_len:
            state = self._streams.get(stream_id)
            if stop_on_response and state is not None and _has_early_response(state):
                return sent_any
            if state and state.error:
                raise state.error
            if can_continue is not None and not can_continue():
                return sent_any
            if not sent_any and can_send is not None and not can_send():
                return False

            window = self._h2.local_flow_control_window(stream_id)
            if window > 0:
                max_frame = self._h2.max_outbound_frame_size
                budget = min(data_len - offset, window, _MAX_BYTES_BETWEEN_DRAINS)
                sent = 0
                while sent < budget:
                    chunk_size = min(budget - sent, max_frame)
                    is_last_chunk = offset + chunk_size >= data_len
                    chunk = (
                        data
                        if offset == 0 and is_last_chunk
                        else data[offset : offset + chunk_size]
                    )
                    last_end = end_stream and is_last_chunk
                    sent_at = (
                        time.perf_counter()
                        if not sent_any and capture_send_time
                        else 0.0
                    )
                    self._h2.send_data(
                        stream_id,
                        chunk,
                        end_stream=last_end,
                    )
                    if not sent_any:
                        sent_any = True
                        if on_first_data is not None:
                            on_first_data(sent_at)
                    if last_end and state is not None:
                        state.local_ended = True
                    offset += chunk_size
                    sent += chunk_size
                if on_write:
                    on_write()
                await self._flush()
                continue

            # Window exhausted — wait for a WINDOW_UPDATE or stream failure.
            # No await occurred between the window check and clear(), so no
            # update can be missed on this event loop.
            if state is None:
                raise ConnectionLostError("Stream is closed")
            state.window_updated.clear()
            await state.window_updated.wait()

        # Handle empty data with end_stream
        if not data and end_stream:
            self._h2.send_data(stream_id, b"", end_stream=True)
            state = self._streams.get(stream_id)
            if state is not None:
                state.local_ended = True
            if on_write:
                on_write()
            await self._flush(force=True)
        return sent_any

    async def end_stream(self, stream_id: int) -> None:
        assert self._h2 is not None
        self._h2.send_data(stream_id, b"", end_stream=True)
        state = self._streams.get(stream_id)
        if state is not None:
            state.local_ended = True
        await self._flush(force=True)

    def _end_stream_nowait(self, stream_id: int, state: _StreamState) -> None:
        """Send an empty DATA(END_STREAM) frame without awaiting drain."""
        if (
            self._h2 is None
            or self._send_dead
            or state.local_ended
            or _has_early_response(state)
        ):
            return
        try:
            self._h2.send_data(stream_id, b"", end_stream=True)
            state.local_ended = True
        except Exception:
            return
        if self._writer is not None:
            try:
                self._write_pending(max_auto_reply_buffer=_MAX_AUTO_REPLY_BUFFER_BYTES)
            except Exception:
                pass

    async def ack_data(self, stream_id: int, nbytes: int) -> None:
        assert self._h2 is not None
        # A dead connection has no window to refill, and the data already
        # buffered from it is still delivered.
        if self.is_dead:
            return
        self._h2.acknowledge_received_data(nbytes, stream_id)
        await self._flush()

    def _ack_all_data_nowait(self, stream_id: int, state: _StreamState) -> None:
        nbytes = state.unacked_flow_bytes
        if nbytes <= 0:
            return
        state.unacked_flow_bytes = 0
        if self._h2 is None or self.is_dead:
            return
        self._h2.acknowledge_received_data(nbytes, stream_id)
        if self._writer is not None:
            self._write_pending(max_auto_reply_buffer=_MAX_AUTO_REPLY_BUFFER_BYTES)

    async def ack_all_data(self, stream_id: int, state: _StreamState) -> None:
        assert self._h2 is not None
        self._ack_all_data_nowait(stream_id, state)

    def _abort_opening_stream(
        self, stream_id: int, state: _StreamState, opened: bool
    ) -> None:
        self._streams.pop(stream_id, None)
        if opened:
            self._reset_stream_nowait(stream_id)
        # Return connection flow-control credit for any DATA buffered by
        # _recv_loop while send_headers/send_headers_with_body was awaiting
        # drain() (after reset so no stream-level WINDOW_UPDATE is emitted).
        try:
            self._ack_all_data_nowait(stream_id, state)
        except Exception:
            pass

    def _reset_stream_nowait(self, stream_id: int) -> None:
        """Reset ``stream_id`` in h2 and write RST_STREAM without awaiting drain."""
        if self._h2 is None:
            return
        try:
            self._h2.reset_stream(stream_id)
        except Exception:
            return
        if self._writer is not None and not self._send_dead:
            try:
                self._write_pending(max_auto_reply_buffer=_MAX_AUTO_REPLY_BUFFER_BYTES)
            except Exception:
                pass

    async def reset_stream(self, stream_id: int) -> None:
        assert self._h2 is not None
        self._reset_stream_nowait(stream_id)

    async def _send_last(self, queue_frame: Callable[[], None]) -> None:
        """Send a frame that ends a stream or the connection, best effort.

        The caller is past its own deadline or closing, so a socket that no
        longer accepts writes is aborted, not waited on."""

        try:
            async with asyncio.timeout(_CLEANUP_WRITE_TIMEOUT):
                queue_frame()
                await self._flush(force=True)
        except builtins.TimeoutError:
            self._abort_socket()
        except Exception:
            pass

    def _abort_socket(self) -> None:
        self._send_dead = True
        if self._writer is not None:
            self._writer.transport.abort()

    def release_stream(
        self, stream_id: int | None, state: _StreamState | None = None
    ) -> None:
        if stream_id is not None:
            self._streams.pop(stream_id, None)
        if state is not None:
            self._pending_streams.pop(id(state), None)

    @property
    def is_available(self) -> bool:
        return (
            not self._closed
            and not self._retired
            and not self._goaway_received
            and not self._recv_dead
            and not self._send_dead
        )

    @property
    def is_dead(self) -> bool:
        """Whether the connection can no longer carry even its open requests."""
        return self._closed or self._recv_dead or self._send_dead

    @property
    def is_retired(self) -> bool:
        return self._retired

    @property
    def max_concurrent_streams(self) -> int:
        assert self._h2 is not None
        advertised = self._h2.remote_settings.max_concurrent_streams
        if advertised is None:
            return DEFAULT_MAX_STREAMS_PER_CONN
        return min(DEFAULT_MAX_STREAMS_PER_CONN, int(advertised))

    @property
    def open_stream_count(self) -> int:
        return len(self._streams) + len(self._pending_streams)

    async def close(self, *, immediate: bool = False) -> None:
        """Send GOAWAY, cancel recv_loop, close socket.

        When ``immediate`` is true (used by :meth:`ConnectionPool.close`),
        avoids waiting on stalled socket drains or TLS teardown (C12).
        """
        if self._closed:
            return
        self._closed = True
        self._fail_all_streams(ConnectionLostError("Connection closed"))

        try:
            if self._h2 is not None and self._writer is not None:
                if immediate:
                    try:
                        self._h2.close_connection()
                        if self._writer.transport.get_write_buffer_size() == 0:
                            self._write_pending()
                    except Exception:
                        pass
                else:
                    await self._send_last(self._h2.close_connection)

            tasks = [
                t for t in (self._keepalive_task, self._recv_task) if t is not None
            ]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

            if self._writer is not None:
                try:
                    self._send_dead = True
                    if immediate:
                        if self._writer.transport.get_write_buffer_size() > 0:
                            self._abort_socket()
                        else:
                            self._writer.close()
                            self._abort_socket()
                    else:
                        self._writer.close()
                        await asyncio.wait_for(
                            self._writer.wait_closed(), _CLEANUP_WRITE_TIMEOUT
                        )
                except builtins.TimeoutError:
                    self._abort_socket()
                except Exception:
                    pass
        except BaseException:
            for bg_task in (self._keepalive_task, self._recv_task):
                if bg_task is not None and not bg_task.done():
                    bg_task.cancel()
            self._abort_socket()
            raise

    def _write_pending(self, *, max_auto_reply_buffer: int | None = None) -> bool:
        """Write queued h2 frames to the transport without awaiting drain."""
        assert self._h2 is not None
        assert self._writer is not None
        data = self._h2.data_to_send()
        if not data:
            return False
        if self._send_dead:
            raise ConnectionLostError("Connection is closed")
        transport = self._writer.transport
        if max_auto_reply_buffer is not None:
            drained_through = self._bytes_written - transport.get_write_buffer_size()
            while (
                self._auto_reply_queue
                and self._auto_reply_queue[0][0] <= drained_through
            ):
                _, nbytes = self._auto_reply_queue.popleft()
                self._auto_reply_bytes -= nbytes
            if self._auto_reply_bytes + len(data) > max_auto_reply_buffer:
                self._send_dead = True
                transport.abort()
                raise ConnectionLostError("Write buffer limit exceeded")
        try:
            self._writer.write(data)
        except OSError as e:
            self._send_dead = True
            raise ConnectionLostError(str(e)) from e
        n = len(data)
        self._bytes_since_drain += n
        self._bytes_written += n
        if max_auto_reply_buffer is not None and transport.get_write_buffer_size() > 0:
            self._auto_reply_queue.append((self._bytes_written, n))
            self._auto_reply_bytes += n
        return True

    async def _flush(self, *, force: bool = False) -> None:
        assert self._h2 is not None
        assert self._writer is not None
        if self._send_dead:
            raise ConnectionLostError("Connection is closed")

        wrote = self._write_pending()
        if not force and (
            not wrote or self._bytes_since_drain < _MAX_BYTES_BETWEEN_DRAINS
        ):
            return

        try:
            await self._writer.drain()
            self._bytes_since_drain = 0
        except OSError as e:
            self._send_dead = True
            raise ConnectionLostError(str(e)) from e

    async def _recv_loop(self) -> None:
        assert self._reader is not None
        assert self._h2 is not None
        loop = asyncio.get_running_loop()
        try:
            while not self._closed:
                data = await self._reader.read(_READ_SIZE)
                if not data:
                    self._fail_all_streams(
                        ConnectionLostError("Connection closed by remote")
                    )
                    return
                self._last_recv = loop.time()
                events = self._h2.receive_data(data)
                for event in events:
                    self._handle_event(event)
                # Flush protocol-level frames (e.g. SETTINGS/PING ACKs) without
                # awaiting drain(), so a full send buffer cannot stall reads,
                # while capping unsent automatic replies separately from
                # application writes so slow uploads cannot trigger a false abort
                # and a peer flooding control frames cannot exhaust memory.
                self._write_pending(max_auto_reply_buffer=_MAX_AUTO_REPLY_BUFFER_BYTES)
        except Exception as e:
            if not self._closed:
                err = (
                    e
                    if isinstance(e, ConnectionLostError)
                    else ConnectionLostError(f"recv_loop error: {e}")
                )
                self._fail_all_streams(err)
        finally:
            self._recv_dead = True
            if (
                not self._closed
                and self._writer is not None
                and not self._writer.transport.is_closing()
            ):
                # Nothing else closes a connection the pool no longer holds.
                self._abort_socket()
            if self._on_dead is not None:
                self._on_dead()
            if (
                self._keepalive_task is not None
                and not self._keepalive_task.done()
                and asyncio.current_task() is not self._keepalive_task
            ):
                self._keepalive_task.cancel()

    def _fail_keepalive(self) -> None:
        self._send_dead = True
        self._recv_dead = True
        self._fail_all_streams(
            ConnectionLostError("Keep-alive PING was not acknowledged")
        )
        self._abort_socket()
        if self._on_dead is not None:
            self._on_dead()
        if self._recv_task is not None and not self._recv_task.done():
            self._recv_task.cancel()

    async def _keepalive_loop(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            while not self._closed and not self._recv_dead:
                now = loop.time()
                if self._ping_deadline is not None:
                    delay = self._ping_deadline - now
                    if delay > 0:
                        await asyncio.sleep(delay)
                        continue
                    self._fail_keepalive()
                    return

                remaining = KEEPALIVE_INTERVAL - (now - self._last_recv)
                if remaining > 0:
                    await asyncio.sleep(remaining)
                    continue

                if not self._streams and not self._pending_streams:
                    self._activity.clear()
                    await self._activity.wait()
                    continue

                if not await self._ping():
                    self._fail_keepalive()
                    return
        except asyncio.CancelledError:
            return

    async def _ping(self) -> bool:
        """Send a keep-alive PING if any request is active. False if it cannot be sent."""
        assert self._h2 is not None
        if not self._streams and not self._pending_streams:
            return True
        # Set the deadline before awaiting flush so a PING ACK arriving while
        # flush() is draining can clear it instead of being overwritten.
        self._ping_deadline = asyncio.get_running_loop().time() + KEEPALIVE_TIMEOUT
        try:
            self._h2.ping(os.urandom(8))
            await asyncio.wait_for(self._flush(force=True), KEEPALIVE_TIMEOUT)
        except (builtins.TimeoutError, ConnectionLostError):
            return False
        return True

    def _handle_event(self, event: h2.events.Event) -> None:
        event_type = type(event)
        if event_type is DataReceived:
            assert isinstance(event, DataReceived)
            state = self._streams.get(event.stream_id)
            if state is not None:
                state.data_queue.put_nowait((event.data, event.flow_controlled_length))
                state.unacked_flow_bytes += event.flow_controlled_length
                if state.on_readable is not None:
                    state.on_readable.set()
            elif event.flow_controlled_length > 0 and self._h2 is not None:
                # Return connection-level flow-control credit for data arriving
                # on a stream that was already released or reset (C13d).
                self._h2.increment_flow_control_window(event.flow_controlled_length)

        elif event_type is WindowUpdated:
            assert isinstance(event, WindowUpdated)
            if event.stream_id == 0:
                # Connection-level window update — wake all streams.
                for state in self._streams.values():
                    state.window_updated.set()
            else:
                state = self._streams.get(event.stream_id)
                if state is not None:
                    state.window_updated.set()

        elif event_type is ResponseReceived:
            assert isinstance(event, ResponseReceived)
            state = self._streams.get(event.stream_id)
            if state is not None and not state.response_headers.done():
                # h2 returns str tuples when header_encoding is set,
                # but type stubs declare bytes.
                state.response_headers.set_result(
                    cast(list[tuple[str, str]], event.headers)
                )
                state.window_updated.set()

        elif event_type is StreamEnded:
            assert isinstance(event, StreamEnded)
            state = self._streams.get(event.stream_id)
            if state is not None:
                state.end_stream_received = True
                state.data_queue.put_nowait(None)
                state.ended.set()
                state.window_updated.set()
                if state.on_readable is not None:
                    state.on_readable.set()

        elif event_type is PingAckReceived:
            self._ping_deadline = None

        elif event_type is StreamReset:
            assert isinstance(event, StreamReset)
            state = self._streams.get(event.stream_id)
            if state is not None:
                message = f"Stream reset with error code {event.error_code}"
                self._fail_stream(
                    state,
                    ConnectionLostError(message, unprocessed=True)
                    if event.error_code == h2.errors.ErrorCodes.REFUSED_STREAM
                    else ConnectionLostError(message),
                )

        elif event_type is ConnectionTerminated:
            assert isinstance(event, ConnectionTerminated)
            self._goaway_received = True
            message = (
                f"GOAWAY received: error_code={event.error_code}, "
                f"last_stream_id={event.last_stream_id}"
            )
            # Only fail streams the server never processed.
            if event.last_stream_id is not None:
                unprocessed = ConnectionLostError(message, unprocessed=True)
                for stream_id, state in self._streams.items():
                    if stream_id > event.last_stream_id:
                        self._fail_stream(state, copy.copy(unprocessed))
                for state in self._pending_streams.values():
                    self._fail_stream(state, copy.copy(unprocessed))
            else:
                self._fail_all_streams(ConnectionLostError(message))

        elif event_type is RemoteSettingsChanged:
            self._settings_received.set()
            for state in self._streams.values():
                state.window_updated.set()

    def _fail_stream(self, state: _StreamState, e: BaseException) -> None:
        if state.error is None:
            state.error = e
        set_and_retrieve_future_exception(state.response_headers, state.error)
        if not state.ended.is_set():
            state.data_queue.put_nowait(None)
            state.ended.set()
            if state.on_readable is not None:
                state.on_readable.set()
        state.window_updated.set()

    def _fail_all_streams(self, e: BaseException) -> None:
        # Each request gets its own error: a request marks its error with what
        # it was doing, such as that it only read.
        for state in self._streams.values():
            self._fail_stream(state, copy.copy(e))
        for state in self._pending_streams.values():
            self._fail_stream(state, copy.copy(e))


_STOP_BODY: Final = object()


class _BodyChunk(NamedTuple):
    """Streaming body chunk with first-DATA handoff and stop hooks."""

    data: bytes
    can_send: Callable[[], bool] | None = None
    can_continue: Callable[[], bool] | None = None
    capture_send_time: bool = False
    on_first_data: Callable[[float], None] | None = None


async def _drain_body(
    conn: Connection,
    stream_id: int,
    content: Any,
    on_write: Any | None,
) -> None:
    try:
        stopped = False
        last_can_continue: Callable[[], bool] | None = None
        async for chunk in content:
            if chunk is _STOP_BODY:
                stopped = True
                break
            if isinstance(chunk, _BodyChunk):
                last_can_continue = chunk.can_continue
                await conn.send_data(
                    stream_id,
                    chunk.data,
                    on_write=on_write,
                    stop_on_response=True,
                    can_send=chunk.can_send,
                    can_continue=chunk.can_continue,
                    capture_send_time=chunk.capture_send_time,
                    on_first_data=chunk.on_first_data,
                )
                if chunk.can_continue is not None and not chunk.can_continue():
                    stopped = True
                    break
                state = conn._streams.get(stream_id)
                if state is not None and _has_early_response(state):
                    stopped = True
                    break
            else:
                await conn.send_data(stream_id, chunk, on_write=on_write)
        if not stopped and last_can_continue is not None:
            state = conn._streams.get(stream_id)
            if not last_can_continue() or (
                state is not None and (state.local_ended or _has_early_response(state))
            ):
                stopped = True
        if not stopped:
            await conn.end_stream(stream_id)
    except (asyncio.CancelledError, Exception):
        await conn.reset_stream(stream_id)
        raise


def _queue_item_parts(item: tuple[bytes, int] | bytes) -> tuple[bytes, int]:
    if isinstance(item, tuple):
        return item
    return item, len(item)


_MAX_RETRY_AFTER_MS = 60_000


def _parse_retry_after_ms(headers: Iterable[tuple[str, str]]) -> float | None:
    """Delay in seconds asked for by a single, all-digit ``retry-after-ms`` header,
    capped at 60 s. Anything else, including a repeated header, is ignored."""
    values = [v for k, v in headers if k == "retry-after-ms"]
    if len(values) != 1:
        return None
    digits = values[0].strip(" \t")
    if not digits or not digits.isascii() or not digits.isdigit():
        return None
    digits = digits.lstrip("0")
    # Comparing lengths first keeps an arbitrarily long value from being parsed.
    if len(digits) > len(str(_MAX_RETRY_AFTER_MS)):
        return _MAX_RETRY_AFTER_MS / 1000.0
    return min(int(digits or "0"), _MAX_RETRY_AFTER_MS) / 1000.0


def _raise_response_error(response: Response) -> Never:
    error = server_error(response.status_code, response.content)
    error._retry_after = _parse_retry_after_ms(response.headers)
    raise error


class _Dial:
    """A connection being established, and the checkouts waiting for it."""

    __slots__ = ("abandoned", "joined", "task", "waiting")

    def __init__(self, task: asyncio.Task[_PooledConnection]) -> None:
        self.task = task
        # Checkouts that ever joined, and those still waiting.
        self.joined = 0
        self.waiting = 0
        self.abandoned = False


class _Checkout(NamedTuple):
    connection: _PooledConnection
    state: _StreamState


class _Origin(NamedTuple):
    scheme: str
    host: str
    port: int


def _origin(base_url: str) -> _Origin:
    url = base_url if "://" in base_url else f"https://{base_url}"
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValidationError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValidationError("Endpoint URL must be an origin without path or query")
    if parsed.username is not None or parsed.password is not None:
        raise ValidationError("Endpoint URL must not include userinfo")
    if parsed.hostname is None:
        raise ValidationError("Endpoint URL must include a host")
    default_port = 443 if scheme == "https" else 80
    try:
        port = parsed.port if parsed.port is not None else default_port
    except ValueError as e:
        raise ValidationError(f"Invalid endpoint URL: {e}") from e
    return _Origin(scheme, parsed.hostname.lower(), port)


def _origin_key(base_url: str) -> str:
    origin = _origin(base_url)
    default_port = 443 if origin.scheme == "https" else 80
    host = f"[{origin.host}]" if ":" in origin.host else origin.host
    authority = host if origin.port == default_port else f"{host}:{origin.port}"
    return f"{origin.scheme}://{authority}"


def _build_path(path: str, params: dict[str, Any] | None) -> str:
    if not params:
        return path
    qs = urlencode({k: v for k, v in params.items() if v is not None}, doseq=True)
    return f"{path}?{qs}" if qs else path


def _has_early_response(state: _StreamState) -> bool:
    """Whether the peer already ended the stream or sent non-2xx response headers."""
    if state.end_stream_received:
        return True
    if (
        state.response_headers.done()
        and not state.response_headers.cancelled()
        and state.response_headers.exception() is None
    ):
        try:
            status = _status_from_headers(state.response_headers.result())
        except ProtocolError:
            return True
        return not (200 <= status < 300)
    return False


def _status_from_headers(headers: list[tuple[str, str]]) -> int:
    for name, value in headers:
        if name == ":status":
            return int(value)
    raise ProtocolError("No :status header in response")
