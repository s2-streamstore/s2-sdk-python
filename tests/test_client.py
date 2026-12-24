import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import h2.errors
import h2.events
import pytest

from s2_sdk._client import (
    IDLE_TIMEOUT,
    Connection,
    ConnectionPool,
    HttpClient,
    Response,
    _PooledConnection,
    _raise_response_error,
    _StreamState,
)
from s2_sdk._exceptions import (
    ClientClosedError,
    ConnectError,
    ConnectionLostError,
    ServerError,
    TimeoutError,
    ValidationError,
)
from s2_sdk._types import Compression

_DEFAULT_MAX_STREAMS = 100


def _connection() -> Connection:
    return Connection(host="localhost", port=443, ssl_context=None, connect_timeout=5.0)


def _mock_connection(
    open_streams: int = 0,
    available: bool = True,
    max_concurrent_streams: int = _DEFAULT_MAX_STREAMS,
) -> AsyncMock:
    conn = AsyncMock()
    conn.is_available = available
    conn.open_stream_count = open_streams
    conn.max_concurrent_streams = max_concurrent_streams
    conn.connect = AsyncMock()
    conn.close = AsyncMock()
    conn._streams = {}
    conn._pending_streams = {}
    conn._goaway_received = False
    conn._recv_dead = False
    conn._settings_received = asyncio.Event()
    conn._settings_received.set()

    def _reserve_stream():
        state = MagicMock()
        conn._pending_streams[id(state)] = state
        conn.open_stream_count = len(conn._streams) + len(conn._pending_streams)
        return state

    conn.reserve_stream = _reserve_stream
    return conn


@pytest.fixture
def pool():
    return ConnectionPool(connect_timeout=5.0)


@pytest.mark.asyncio
async def test_checkout_creates_connection(pool: ConnectionPool):
    with patch("s2_sdk._client.Connection") as MockConn:
        mock_conn = _mock_connection()
        MockConn.return_value = mock_conn
        pc, state = await pool.checkout("https://example.com")
        assert isinstance(pc, _PooledConnection)
        assert state is not None
        mock_conn.connect.assert_awaited_once()
    await pool.close()


@pytest.mark.asyncio
async def test_checkout_reuses_connection_with_capacity(pool: ConnectionPool):
    with patch("s2_sdk._client.Connection") as MockConn:
        mock_conn = _mock_connection()
        MockConn.return_value = mock_conn
        pc1, _ = await pool.checkout("https://example.com")
        pc2, _ = await pool.checkout("https://example.com")
        assert pc1 is pc2
        # Only one connection created
        assert MockConn.call_count == 1
    await pool.close()


@pytest.mark.asyncio
async def test_checkout_scales_when_saturated(pool: ConnectionPool):
    with patch("s2_sdk._client.Connection") as MockConn:
        conn1 = _mock_connection()
        conn2 = _mock_connection()
        MockConn.side_effect = [conn1, conn2]

        # Fill first connection to capacity
        for _ in range(_DEFAULT_MAX_STREAMS):
            await pool.checkout("https://example.com")

        # Next checkout should create a new connection
        pc, _ = await pool.checkout("https://example.com")
        assert pc._conn is conn2
    await pool.close()


@pytest.mark.asyncio
async def test_checkout_different_hosts(pool: ConnectionPool):
    with patch("s2_sdk._client.Connection") as MockConn:
        MockConn.return_value = _mock_connection()
        pc1, _ = await pool.checkout("https://a.example.com")
        MockConn.return_value = _mock_connection()
        pc2, _ = await pool.checkout("https://b.example.com")
        assert pc1 is not pc2
    await pool.close()


@pytest.mark.asyncio
async def test_close_pool(pool: ConnectionPool):
    with patch("s2_sdk._client.Connection") as MockConn:
        MockConn.return_value = _mock_connection()
        await pool.checkout("https://example.com")
    await pool.close()
    assert pool._closed


@pytest.mark.asyncio
async def test_closed_pool_raises(pool: ConnectionPool):
    await pool.close()
    with pytest.raises(ClientClosedError):
        await pool.checkout("https://example.com")


@pytest.mark.asyncio
async def test_dead_connection_not_reused(pool: ConnectionPool):
    """A connection whose recv_loop has died should not be reused."""
    with patch("s2_sdk._client.Connection") as MockConn:
        conn1 = _mock_connection()
        conn2 = _mock_connection()
        MockConn.side_effect = [conn1, conn2]

        pc1, state1 = await pool.checkout("https://example.com")
        # Simulate release so open_stream_count goes back down
        conn1._pending_streams.pop(id(state1), None)
        conn1.open_stream_count = 0

        # Mark connection as dead (real is_available checks _recv_dead)
        conn1._recv_dead = True
        conn1.is_available = False

        # Next checkout should create a new connection
        pc2, _ = await pool.checkout("https://example.com")
        assert pc2._conn is conn2
    await pool.close()


@pytest.mark.asyncio
async def test_settings_not_received_skips_reuse(pool: ConnectionPool):
    """Connection without settings should not be reused via _try_checkout."""
    with patch("s2_sdk._client.Connection") as MockConn:
        conn1 = _mock_connection()
        conn2 = _mock_connection()
        MockConn.side_effect = [conn1, conn2]

        # First checkout creates conn1 and reserves a stream on it.
        pc1, state1 = await pool.checkout("https://example.com")
        conn1._pending_streams.pop(id(state1), None)
        conn1.open_stream_count = 0

        # Clear settings after creation so _try_checkout skips conn1 reuse.
        conn1._settings_received.clear()

        # Next checkout should skip conn1 and create conn2
        pc2, _ = await pool.checkout("https://example.com")
        assert pc2._conn is conn2
    await pool.close()


@pytest.mark.asyncio
async def test_new_connection_with_zero_stream_capacity_raises(pool: ConnectionPool):
    with patch("s2_sdk._client.Connection") as MockConn:
        conn = _mock_connection(max_concurrent_streams=0)
        MockConn.return_value = conn

        with pytest.raises(ConnectError, match="zero concurrent streams"):
            await pool.checkout("https://example.com")

        conn.close.assert_awaited_once()
        assert "https://example.com" not in pool._hosts
    await pool.close()


@pytest.mark.asyncio
async def test_new_connection_without_settings_proceeds_with_defaults():
    pool = ConnectionPool(connect_timeout=0.001)
    try:
        with patch("s2_sdk._client.Connection") as MockConn:
            conn = _mock_connection()
            conn._settings_received.clear()
            MockConn.return_value = conn

            pc, state = await pool.checkout("https://example.com")

            assert pc._conn is conn
            assert state is not None
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_unary_request_timeout_acks_and_resets_stream():
    state = _StreamState()
    state.unacked_flow_bytes = 11

    conn = AsyncMock()
    conn.send_headers = AsyncMock(return_value=1)
    conn.release_stream = MagicMock()
    conn.ack_all_data = AsyncMock()
    conn.reset_stream = AsyncMock()

    pc = MagicMock()
    pc._conn = conn
    pc.is_retired = False
    pc.touch_idle = MagicMock()

    pool = MagicMock()
    pool.checkout = AsyncMock(return_value=(pc, state))

    client = HttpClient(
        pool=pool, base_url="https://example.com", request_timeout=0.001
    )

    with pytest.raises(TimeoutError, match="Request timed out"):
        await client.unary_request("GET", "/v1/test")

    conn.ack_all_data.assert_awaited_once_with(1, state)
    conn.reset_stream.assert_awaited_once_with(1)
    conn.release_stream.assert_called_once_with(1, state)
    pc.touch_idle.assert_called_once()


@pytest.mark.asyncio
async def test_send_headers_allocates_ids_from_h2_under_lock():
    conn = _connection()
    conn._h2 = MagicMock()
    conn._h2.get_next_available_stream_id.side_effect = [1, 3]

    state1 = conn.reserve_stream()
    state2 = conn.reserve_stream()

    with patch.object(Connection, "_flush", new=AsyncMock()):
        stream1 = await conn.send_headers(state1, [(":method", "GET")], end_stream=True)
        stream2 = await conn.send_headers(state2, [(":method", "GET")], end_stream=True)

    assert stream1 == 1
    assert stream2 == 3
    assert conn.open_stream_count == 2


@pytest.mark.asyncio
async def test_reserve_stream_counts_pending_capacity():
    conn = _connection()
    conn._h2 = MagicMock()
    conn._h2.remote_settings.max_concurrent_streams = 1
    conn._settings_received.set()

    pc = _PooledConnection(conn)
    assert pc.has_capacity is True

    state = conn.reserve_stream()

    assert conn.open_stream_count == 1
    assert pc.has_capacity is False

    conn.release_stream(None, state)
    assert conn.open_stream_count == 0


@pytest.mark.asyncio
async def test_reaper_closes_every_connection_idle_past_the_timeout():
    # spec: r1 C13c
    pool = ConnectionPool(connect_timeout=5.0)
    try:
        conns = [_PooledConnection(_mock_connection()) for _ in range(3)]
        past = time.monotonic() - (IDLE_TIMEOUT + 1)
        for pc in conns:
            pc._idle_since = past
        pool._hosts["https://example.com"] = conns

        async def _sleep(_: float) -> None:
            pool._closed = True

        with patch("s2_sdk._client.asyncio.sleep", new=_sleep):
            await pool._reap_idle()

        assert "https://example.com" not in pool._hosts
        for pc in conns:
            pc._conn.close.assert_awaited_once()  # type: ignore[attr-defined]
    finally:
        pool._closed = True
        await pool.close()


@pytest.mark.asyncio
async def test_reaper_prunes_unavailable_connections():
    pool = ConnectionPool(connect_timeout=5.0)
    try:
        dead = _PooledConnection(_mock_connection(available=False))
        live = _PooledConnection(_mock_connection())
        live._idle_since = time.monotonic()
        pool._hosts["https://example.com"] = [dead, live]

        async def _sleep(_: float) -> None:
            pool._closed = True

        with patch("s2_sdk._client.asyncio.sleep", new=_sleep):
            await pool._reap_idle()

        assert pool._hosts["https://example.com"] == [live]
        dead._conn.close.assert_awaited_once()  # type: ignore[attr-defined]
    finally:
        pool._closed = True
        await pool.close()


@pytest.mark.asyncio
async def test_reaper_handles_hosts_added_during_close():
    pool = ConnectionPool(connect_timeout=5.0)
    try:
        dead = _PooledConnection(_mock_connection(available=False))
        pool._hosts["https://example.com"] = [dead]

        async def _close_and_add_host() -> None:
            pool._hosts["https://other.example.com"] = []

        dead._conn.close.side_effect = _close_and_add_host  # type: ignore[attr-defined]

        async def _sleep(_: float) -> None:
            pool._closed = True

        with patch("s2_sdk._client.asyncio.sleep", new=_sleep):
            await pool._reap_idle()

        assert "https://example.com" not in pool._hosts
        assert "https://other.example.com" in pool._hosts
    finally:
        pool._closed = True
        await pool.close()


@pytest.mark.asyncio
async def test_reaper_prunes_empty_host_lists():
    pool = ConnectionPool(connect_timeout=5.0)
    try:
        dead = _PooledConnection(_mock_connection(available=False))
        pool._hosts["https://example.com"] = [dead]

        async def _sleep(_: float) -> None:
            pool._closed = True

        with patch("s2_sdk._client.asyncio.sleep", new=_sleep):
            await pool._reap_idle()

        assert "https://example.com" not in pool._hosts
    finally:
        pool._closed = True
        await pool.close()


def test_build_headers_accepts_identity_when_compression_disabled():
    pool = MagicMock()

    client = HttpClient(pool=pool, base_url="https://example.com", request_timeout=30.0)

    headers = client._build_headers("GET", "/v1/test")

    assert [v for k, v in headers if k == "accept-encoding"] == ["identity"]


@pytest.mark.parametrize(
    ("compression", "encoding"),
    [
        (Compression.GZIP, "gzip"),
        (Compression.ZSTD, "zstd"),
    ],
)
def test_build_headers_sets_accept_encoding_from_compression(
    compression: Compression, encoding: str
):
    pool = MagicMock()

    client = HttpClient(
        pool=pool,
        base_url="https://example.com",
        request_timeout=30.0,
        compression=compression,
    )

    headers = client._build_headers("GET", "/v1/test")
    accept_encoding = [value for key, value in headers if key == "accept-encoding"]

    assert accept_encoding == [encoding]


@pytest.mark.asyncio
async def test_truncated_body_raises_error():
    """Receiving None sentinel with state.error set should raise."""
    from s2_sdk._client import StreamingResponse

    state = _StreamState()
    q = state.data_queue

    # Simulate partial data then error
    q.put_nowait(b"partial")
    error = ConnectionError("stream reset")
    state.error = error
    q.put_nowait(None)

    resp = StreamingResponse(
        status_code=200,
        data_queue=q,
        ended=state.ended,
        stream_state=state,
    )

    # aread should raise the error
    with pytest.raises(ConnectionError, match="stream reset"):
        await resp.aread()


@pytest.mark.asyncio
async def test_truncated_body_raises_in_aiter():
    """aiter_bytes should raise error on None sentinel with state.error."""
    from s2_sdk._client import StreamingResponse

    state = _StreamState()
    q = state.data_queue

    q.put_nowait(b"chunk1")
    error = ConnectionError("reset")
    state.error = error
    q.put_nowait(None)

    resp = StreamingResponse(
        status_code=200,
        data_queue=q,
        ended=state.ended,
        stream_state=state,
    )

    chunks = []
    with pytest.raises(ConnectionError, match="reset"):
        async for chunk in resp.aiter_bytes():
            chunks.append(chunk)
    assert chunks == [b"chunk1"]


@pytest.mark.asyncio
async def test_clean_eof_no_error():
    """Normal EOF (no error) should return data without raising."""
    from s2_sdk._client import StreamingResponse

    state = _StreamState()
    q = state.data_queue

    q.put_nowait(b"hello")
    q.put_nowait(None)
    state.ended.set()

    resp = StreamingResponse(
        status_code=200,
        data_queue=q,
        ended=state.ended,
        stream_state=state,
    )

    data = await resp.aread()
    assert data == b"hello"


@pytest.mark.asyncio
async def test_aread_acks_each_consumed_chunk():
    from s2_sdk._client import StreamingResponse

    state = _StreamState()
    q = state.data_queue
    q.put_nowait((b"a" * 20000, 20000))
    q.put_nowait((b"b" * 20000, 20000))
    q.put_nowait(None)
    state.unacked_flow_bytes = 40000

    ack = AsyncMock()
    resp = StreamingResponse(
        status_code=200,
        data_queue=q,
        ended=state.ended,
        stream_state=state,
        ack=ack,
    )

    data = await resp.aread()

    assert data == (b"a" * 20000) + (b"b" * 20000)
    assert state.unacked_flow_bytes == 0
    assert [call.args for call in ack.await_args_list] == [(20000,), (20000,)]


@pytest.mark.asyncio
async def test_aiter_acks_only_consumed_chunk_on_early_exit():
    from s2_sdk._client import _ACK_THRESHOLD, StreamingResponse

    state = _StreamState()
    q = state.data_queue
    first_flow = _ACK_THRESHOLD + 1024
    q.put_nowait((b"first", first_flow))
    q.put_nowait((b"second", 7))
    state.unacked_flow_bytes = first_flow + 7

    ack = AsyncMock()
    resp = StreamingResponse(
        status_code=200,
        data_queue=q,
        ended=state.ended,
        stream_state=state,
        ack=ack,
    )

    iterator = resp.aiter_bytes()
    chunk = await anext(iterator)
    assert chunk == b"first"
    await iterator.aclose()

    assert state.unacked_flow_bytes == 7
    assert [call.args for call in ack.await_args_list] == [(first_flow,)]


@pytest.mark.asyncio
async def test_drain_body_resets_stream_on_generator_error():
    from s2_sdk._client import _drain_body

    async def _broken_body():
        yield b"first"
        raise RuntimeError("boom")

    conn = AsyncMock()

    with pytest.raises(RuntimeError, match="boom"):
        await _drain_body(conn, 1, _broken_body(), None)

    conn.send_data.assert_awaited_once_with(1, b"first", on_write=None)
    conn.reset_stream.assert_awaited_once_with(1)
    conn.end_stream.assert_not_called()


@pytest.mark.asyncio
async def test_close_fails_inflight_streams():
    conn = _connection()
    state = _StreamState()
    conn._streams[1] = state

    await conn.close()

    assert isinstance(state.error, ConnectionLostError)
    assert state.response_headers.done()
    assert state.window_updated.is_set()
    assert state.data_queue.get_nowait() is None


@pytest.mark.asyncio
async def test_fail_stream_is_idempotent_for_queue_sentinel():
    conn = _connection()
    state = _StreamState()

    conn._fail_stream(state, ConnectionLostError("first"))
    conn._fail_stream(state, ConnectionLostError("second"))

    assert state.data_queue.qsize() == 1
    assert state.data_queue.get_nowait() is None


@pytest.mark.parametrize("status_code", [412, 416])
def test_raise_response_error_falls_back_to_text_for_non_json_special_status(
    status_code: int,
):
    response = Response(status_code, b"not-json")

    with pytest.raises(ServerError) as exc_info:
        _raise_response_error(response)

    assert exc_info.value.status == status_code
    assert exc_info.value.code is None
    assert str(exc_info.value) == "not-json"


@pytest.mark.asyncio
async def test_remote_settings_changed_wakes_waiters():
    conn = _connection()
    state = _StreamState()
    conn._streams[1] = state

    conn._handle_event(h2.events.RemoteSettingsChanged())

    assert conn._settings_received.is_set()
    assert state.window_updated.is_set()


def test_origin_rejects_path():
    from s2_sdk._client import _origin

    with pytest.raises(ValidationError, match="origin without path or query"):
        _origin("https://example.com/api")


def test_origin_invalid_port_is_client_error():
    from s2_sdk._client import _origin

    with pytest.raises(ValidationError, match="Invalid endpoint URL"):
        _origin("https://example.com:99999")


@pytest.mark.asyncio
async def test_connect_preface_flush_failure_is_connect_error():
    conn = _connection()
    with (
        patch(
            "s2_sdk._client.asyncio.open_connection",
            new=AsyncMock(return_value=(MagicMock(), MagicMock())),
        ),
        patch.object(
            Connection,
            "_flush",
            new=AsyncMock(side_effect=ConnectionLostError("Broken pipe")),
        ),
        pytest.raises(ConnectError),
    ):
        await conn.connect()


@pytest.mark.asyncio
async def test_send_headers_after_reserved_stream_failed_is_unprocessed():
    conn = _connection()
    conn._h2 = MagicMock()
    state = conn.reserve_stream()
    cause = ConnectionLostError("Connection closed by remote")
    conn._fail_stream(state, cause)

    with pytest.raises(ConnectionLostError) as exc_info:
        await conn.send_headers(state, [(":method", "POST")])

    assert exc_info.value.has_no_side_effects
    assert exc_info.value.__cause__ is cause
    conn._h2.send_headers.assert_not_called()


@pytest.mark.asyncio
async def test_send_headers_after_send_side_died_is_unprocessed():
    conn = _connection()
    conn._h2 = MagicMock()
    conn._send_dead = True
    state = conn.reserve_stream()

    with pytest.raises(ConnectionLostError) as exc_info:
        await conn.send_headers(state, [(":method", "POST")])

    assert exc_info.value.has_no_side_effects
    conn._h2.send_headers.assert_not_called()


@pytest.mark.asyncio
async def test_send_headers_after_retire_keeps_retired_error():
    conn = _connection()
    conn._h2 = MagicMock()
    state = conn.reserve_stream()
    conn.retire()

    with pytest.raises(ConnectionLostError) as exc_info:
        await conn.send_headers(state, [(":method", "POST")])

    assert exc_info.value._retired


@pytest.mark.asyncio
async def test_goaway_fails_unprocessed_streams_as_unprocessed():
    conn = _connection()
    processed = _StreamState()
    unprocessed = _StreamState()
    conn._streams[1] = processed
    conn._streams[3] = unprocessed
    pending = conn.reserve_stream()

    event = h2.events.ConnectionTerminated()
    event.error_code = h2.errors.ErrorCodes.NO_ERROR
    event.last_stream_id = 1
    conn._handle_event(event)

    assert processed.error is None
    for state in (unprocessed, pending):
        assert isinstance(state.error, ConnectionLostError)
        assert state.error.has_no_side_effects


@pytest.mark.parametrize(
    ("error_code", "no_side_effects"),
    [
        (h2.errors.ErrorCodes.REFUSED_STREAM, True),
        (h2.errors.ErrorCodes.CANCEL, False),
    ],
)
@pytest.mark.asyncio
async def test_stream_reset_refused_stream_is_unprocessed(
    error_code: h2.errors.ErrorCodes, no_side_effects: bool
):
    conn = _connection()
    state = _StreamState()
    conn._streams[1] = state

    event = h2.events.StreamReset.__new__(h2.events.StreamReset)
    event.stream_id = 1
    event.error_code = error_code
    event.remote_reset = True
    conn._handle_event(event)

    assert isinstance(state.error, ConnectionLostError)
    assert state.error.has_no_side_effects is no_side_effects


@pytest.mark.asyncio
async def test_event_loop_matches_option(request: pytest.FixtureRequest):
    loop = asyncio.get_running_loop()
    if request.config.getoption("--event-loop") == "uvloop":
        assert type(loop).__module__.startswith("uvloop")
    else:
        assert type(loop).__module__.startswith("asyncio")


@pytest.mark.asyncio
async def test_send_data_signals_write_before_flush():
    conn = _connection()
    conn._h2 = MagicMock()
    conn._h2.local_flow_control_window.return_value = 65535
    conn._h2.max_outbound_frame_size = 16384
    on_write = MagicMock()

    with (
        patch.object(
            Connection,
            "_flush",
            new=AsyncMock(side_effect=ConnectionLostError("Broken pipe")),
        ),
        pytest.raises(ConnectionLostError),
    ):
        await conn.send_data(1, b"record", on_write=on_write)

    on_write.assert_called_once()


def test_h2_connection_caps_closed_streams():
    from s2_sdk._client import _MAX_CLOSED_STREAMS, _H2Connection

    conn = _H2Connection()
    assert conn.MAX_CLOSED_STREAMS == _MAX_CLOSED_STREAMS
    assert getattr(conn._closed_streams, "_size_limit") == _MAX_CLOSED_STREAMS


def test_build_headers_never_indexes_sensitive_headers():
    from hpack import NeverIndexedHeaderTuple

    pool = MagicMock()
    client = HttpClient(
        pool=pool,
        base_url="https://example.com",
        request_timeout=30.0,
        headers={"Authorization": " Bearer secret "},
    )

    headers = client._build_headers(
        "POST",
        "/v1/test",
        extra_headers={"S2-Encryption-Key": " key123 "},
    )

    # All pseudo-headers must precede regular headers (RFC 9113 §8.3).
    seen_regular = False
    for name, _ in headers:
        if name.startswith(":"):
            assert not seen_regular
        else:
            seen_regular = True

    by_name = {k: h for h in headers for k in (h[0],)}
    assert isinstance(by_name["authorization"], NeverIndexedHeaderTuple)
    assert by_name["authorization"] == ("authorization", "Bearer secret")
    assert isinstance(by_name["s2-encryption-key"], NeverIndexedHeaderTuple)
    assert by_name["s2-encryption-key"] == ("s2-encryption-key", "key123")


@pytest.mark.asyncio
async def test_send_headers_with_body_coalesces_into_single_flush():
    conn = _connection()
    conn._h2 = MagicMock()
    conn._h2.get_next_available_stream_id.return_value = 1
    conn._h2.local_flow_control_window.return_value = 65535
    conn._h2.max_outbound_frame_size = 16384
    state = conn.reserve_stream()

    with patch.object(Connection, "_flush", new=AsyncMock()) as flush:
        stream_id, remaining = await conn.send_headers_with_body(
            state, [(":method", "POST")], b"payload"
        )

    assert stream_id == 1
    assert remaining == b""
    conn._h2.send_headers.assert_called_once_with(
        1, [(":method", "POST")], end_stream=False
    )
    conn._h2.send_data.assert_called_once_with(1, b"payload", end_stream=True)
    flush.assert_awaited_once_with(force=True)


@pytest.mark.asyncio
async def test_send_headers_with_body_returns_remainder_when_window_small():
    conn = _connection()
    conn._h2 = MagicMock()
    conn._h2.get_next_available_stream_id.return_value = 1
    conn._h2.local_flow_control_window.side_effect = [4, 0]
    conn._h2.max_outbound_frame_size = 16384
    state = conn.reserve_stream()

    with patch.object(Connection, "_flush", new=AsyncMock()) as flush:
        stream_id, remaining = await conn.send_headers_with_body(
            state, [(":method", "POST")], b"abcdefgh"
        )

    assert stream_id == 1
    assert remaining == b"efgh"
    conn._h2.send_data.assert_called_once_with(1, b"abcd", end_stream=False)
    flush.assert_awaited_once_with(force=True)


@pytest.mark.asyncio
async def test_recv_loop_processes_events_while_sender_blocked_in_drain():
    """Removing _write_lock means a sender paused in writer.drain() cannot block
    _recv_loop from reading incoming responses or WINDOW_UPDATE frames."""
    import h2.config
    import h2.connection

    from s2_sdk._client import _H2Connection

    server_h2 = h2.connection.H2Connection(
        h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
    )
    server_h2.initiate_connection()

    client_h2 = _H2Connection(
        h2.config.H2Configuration(
            client_side=True,
            header_encoding="utf-8",
            validate_outbound_headers=False,
            normalize_outbound_headers=False,
        )
    )
    client_h2.initiate_connection()
    server_h2.receive_data(client_h2.data_to_send())
    client_h2.receive_data(server_h2.data_to_send())
    server_h2.receive_data(client_h2.data_to_send())

    drain_started = asyncio.Event()
    release_drain = asyncio.Event()

    writer = MagicMock()
    writer.transport.get_write_buffer_size.return_value = 0
    writer.write = MagicMock(side_effect=lambda data: server_h2.receive_data(data))

    async def slow_drain() -> None:
        drain_started.set()
        await release_drain.wait()

    writer.drain = slow_drain
    writer.close = MagicMock()
    writer.wait_closed = AsyncMock()

    reader = asyncio.StreamReader()
    conn = _connection()
    conn._h2 = client_h2
    conn._writer = writer
    conn._reader = reader

    recv_task = asyncio.create_task(conn._recv_loop())
    try:
        state = conn.reserve_stream()
        send_task = asyncio.create_task(
            conn.send_headers(
                state,
                [
                    (":method", "GET"),
                    (":path", "/"),
                    (":scheme", "http"),
                    (":authority", "localhost"),
                ],
                end_stream=True,
            )
        )
        await asyncio.wait_for(drain_started.wait(), timeout=2.0)

        # While send_task is still suspended inside writer.drain(), the server
        # responds. _recv_loop must deliver the response without waiting on drain.
        server_h2.send_headers(1, [(":status", "200")], end_stream=True)
        reader.feed_data(server_h2.data_to_send())

        resp_headers = await asyncio.wait_for(state.response_headers, timeout=2.0)
        assert resp_headers == [(":status", "200")]

        release_drain.set()
        assert await asyncio.wait_for(send_task, timeout=2.0) == 1
    finally:
        conn._closed = True
        reader.feed_eof()
        await asyncio.wait_for(recv_task, timeout=2.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "request_end_stream", "response_end_stream"),
    [
        ("send_headers", True, True),
        ("send_headers", False, False),
        ("send_headers_with_body", True, False),
    ],
)
async def test_cancel_during_header_flush_acks_received_flow_control_bytes(
    method: str,
    request_end_stream: bool,
    response_end_stream: bool,
):
    """Cancelling send_headers/send_headers_with_body while suspended in
    writer.drain() must return connection-level flow-control credit for any
    DATA frames already buffered by _recv_loop, not permanently shrink the
    connection window."""
    import h2.config
    import h2.connection
    import h2.events

    from s2_sdk._client import _H2Connection

    server_h2 = h2.connection.H2Connection(
        h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
    )
    server_h2.initiate_connection()

    client_h2 = _H2Connection(
        h2.config.H2Configuration(
            client_side=True,
            header_encoding="utf-8",
            validate_outbound_headers=False,
            normalize_outbound_headers=False,
        )
    )
    client_h2.initiate_connection()
    server_h2.receive_data(client_h2.data_to_send())
    client_h2.receive_data(server_h2.data_to_send())
    server_h2.receive_data(client_h2.data_to_send())

    initial_conn_window = server_h2.outbound_flow_control_window
    payload_size = 40_000  # > half of 65,535 so h2 emits WINDOW_UPDATE on ack
    assert payload_size * 2 > initial_conn_window

    server_events: list[h2.events.Event] = []
    drain_started = asyncio.Event()

    writer = MagicMock()
    writer.transport.get_write_buffer_size.return_value = 0
    writer.write = MagicMock(
        side_effect=lambda data: server_events.extend(server_h2.receive_data(data))
    )

    async def slow_drain() -> None:
        drain_started.set()
        await asyncio.Future()

    writer.drain = slow_drain
    writer.close = MagicMock()
    writer.wait_closed = AsyncMock()

    reader = asyncio.StreamReader()
    conn = _connection()
    conn._h2 = client_h2
    conn._writer = writer
    conn._reader = reader

    headers = [
        (":method", "POST" if method == "send_headers_with_body" else "GET"),
        (":path", "/"),
        (":scheme", "http"),
        (":authority", "localhost"),
    ]

    recv_task = asyncio.create_task(conn._recv_loop())
    try:
        # Two sequential cancelled requests each receiving 40 KB (80 KB > 65,535)
        # would exhaust the connection window if unacked bytes were leaked.
        for expected_stream_id in (1, 3):
            drain_started.clear()
            server_events.clear()
            state = conn.reserve_stream()
            if method == "send_headers":
                send_task: asyncio.Task[object] = asyncio.create_task(
                    conn.send_headers(state, headers, end_stream=request_end_stream)
                )
            else:
                send_task = asyncio.create_task(
                    conn.send_headers_with_body(state, headers, b"req-body")
                )
            await asyncio.wait_for(drain_started.wait(), timeout=2.0)

            server_h2.send_headers(expected_stream_id, [(":status", "200")])
            remaining = payload_size
            while remaining > 0:
                chunk_len = min(remaining, server_h2.max_outbound_frame_size)
                remaining -= chunk_len
                server_h2.send_data(
                    expected_stream_id,
                    b"x" * chunk_len,
                    end_stream=response_end_stream and remaining == 0,
                )
            reader.feed_data(server_h2.data_to_send())

            # Wait for _recv_loop to buffer all server DATA before cancelling.
            deadline = asyncio.get_running_loop().time() + 2.0
            while state.unacked_flow_bytes < payload_size:
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0)

            assert (
                server_h2.outbound_flow_control_window
                == initial_conn_window - payload_size
            )

            send_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await send_task

            assert conn.open_stream_count == 0
            assert state.unacked_flow_bytes == 0
            assert server_h2.outbound_flow_control_window == initial_conn_window
            wm = client_h2._inbound_flow_control_window_manager
            assert wm.current_window_size + wm._bytes_processed == wm.max_window_size
            if not response_end_stream:
                assert any(
                    isinstance(ev, h2.events.StreamReset)
                    and ev.stream_id == expected_stream_id
                    for ev in server_events
                )
                assert not any(
                    isinstance(ev, h2.events.WindowUpdated)
                    and ev.stream_id == expected_stream_id
                    for ev in server_events
                )
    finally:
        conn._closed = True
        reader.feed_eof()
        await asyncio.wait_for(recv_task, timeout=2.0)


@pytest.mark.asyncio
async def test_recv_loop_aborts_when_automatic_replies_exceed_write_buffer_cap(
    monkeypatch: pytest.MonkeyPatch,
):
    """A peer flooding PING frames without reading ACKs must hit the automatic
    reply cap and have its connection aborted rather than exhausting memory."""
    import h2.config
    import h2.connection

    import s2_sdk._client as client_module
    from s2_sdk._client import _H2Connection

    monkeypatch.setattr(client_module, "_MAX_AUTO_REPLY_BUFFER_BYTES", 64)

    server_h2 = h2.connection.H2Connection(
        h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
    )
    server_h2.initiate_connection()

    client_h2 = _H2Connection(
        h2.config.H2Configuration(
            client_side=True,
            header_encoding="utf-8",
            validate_outbound_headers=False,
            normalize_outbound_headers=False,
        )
    )
    client_h2.initiate_connection()
    server_h2.receive_data(client_h2.data_to_send())
    client_h2.receive_data(server_h2.data_to_send())
    server_h2.receive_data(client_h2.data_to_send())

    buffered = 0
    writer = MagicMock()
    writer.transport.get_write_buffer_size.side_effect = lambda: buffered

    def _record_write(data: bytes) -> None:
        nonlocal buffered
        buffered += len(data)

    writer.write.side_effect = _record_write

    reader = asyncio.StreamReader()
    conn = _connection()
    conn._h2 = client_h2
    conn._writer = writer
    conn._reader = reader

    state = _StreamState()
    conn._streams[1] = state

    recv_task = asyncio.create_task(conn._recv_loop())
    # Each PING ACK is 17 bytes; 3 fit (51 B <= 64 B), the 4th (68 B > 64 B) aborts.
    for i in range(4):
        server_h2.ping(f"ping{i:04d}".encode())
        reader.feed_data(server_h2.data_to_send())
        await asyncio.sleep(0)

    await asyncio.wait_for(recv_task, timeout=2.0)

    assert conn._send_dead is True
    assert conn._recv_dead is True
    assert buffered == 51
    writer.transport.abort.assert_called_once()
    assert isinstance(state.error, ConnectionLostError)
    assert "Write buffer limit exceeded" in str(state.error)


@pytest.mark.asyncio
async def test_recv_loop_allows_server_pings_during_slow_uploads(
    monkeypatch: pytest.MonkeyPatch,
):
    """Large queued application uploads must not count against the automatic
    reply cap, and drained replies must be reclaimed even when the upload
    buffer stays non-empty."""
    import h2.config
    import h2.connection

    import s2_sdk._client as client_module
    from s2_sdk._client import _H2Connection

    monkeypatch.setattr(client_module, "_MAX_AUTO_REPLY_BUFFER_BYTES", 64)

    server_h2 = h2.connection.H2Connection(
        h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
    )
    server_h2.initiate_connection()

    client_h2 = _H2Connection(
        h2.config.H2Configuration(
            client_side=True,
            header_encoding="utf-8",
            validate_outbound_headers=False,
            normalize_outbound_headers=False,
        )
    )
    client_h2.initiate_connection()
    server_h2.receive_data(client_h2.data_to_send())
    client_h2.receive_data(server_h2.data_to_send())
    server_h2.receive_data(client_h2.data_to_send())

    # Simulate 2 MiB of queued application upload data sitting in the transport.
    upload_backlog = 2 * 1024 * 1024
    writer = MagicMock()
    writer.transport.get_write_buffer_size.side_effect = lambda: upload_backlog

    reader = asyncio.StreamReader()
    conn = _connection()
    conn._h2 = client_h2
    conn._writer = writer
    conn._reader = reader
    conn._bytes_written = upload_backlog

    recv_task = asyncio.create_task(conn._recv_loop())
    try:
        # Send 6 server PINGs (102 bytes > 64-byte cap) while the 2 MiB upload
        # buffer stays full, advancing _bytes_written between PINGs to simulate
        # steady draining of older queued bytes.
        for i in range(6):
            server_h2.ping(f"ping{i:04d}".encode())
            reader.feed_data(server_h2.data_to_send())
            await asyncio.sleep(0)
            # Simulate 2 MiB more application bytes written while buffer stayed
            # constant at 2 MiB (meaning the earlier PING ACK drained out).
            conn._bytes_written += upload_backlog

        assert conn._send_dead is False
        assert conn._recv_dead is False
        writer.transport.abort.assert_not_called()
        assert writer.write.call_count == 6
    finally:
        conn._closed = True
        reader.feed_eof()
        await asyncio.wait_for(recv_task, timeout=2.0)


def test_h2_connection_data_frame_fast_path(monkeypatch: pytest.MonkeyPatch):
    """Open-stream DATA frames bypass h2's eager repr() hex-encoding while
    closed-stream DATA frames and custom loggers still use base handling."""
    import h2.config
    import h2.connection
    import hyperframe.frame

    from s2_sdk._client import _H2Connection

    def _make_pair(logger: h2.config.DummyLogger | None = None):
        server = h2.connection.H2Connection(
            h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        server.initiate_connection()
        cfg = h2.config.H2Configuration(
            client_side=True,
            header_encoding="utf-8",
            validate_outbound_headers=False,
            normalize_outbound_headers=False,
            logger=logger,
        )
        client = _H2Connection(cfg)
        client.initiate_connection()
        server.receive_data(client.data_to_send())
        client.receive_data(server.data_to_send())
        server.receive_data(client.data_to_send())
        return client, server

    # 1. Open-stream DATA frame skips hyperframe._raw_data_repr entirely.
    client, server = _make_pair()
    client.send_headers(
        1,
        [
            (":method", "GET"),
            (":path", "/"),
            (":scheme", "http"),
            (":authority", "localhost"),
        ],
        end_stream=True,
    )
    server.receive_data(client.data_to_send())
    server.send_headers(1, [(":status", "200")])
    client.receive_data(server.data_to_send())

    called = False

    def _boom(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("_raw_data_repr must not run on open-stream DATA frames")

    monkeypatch.setattr(hyperframe.frame, "_raw_data_repr", _boom)
    server.send_data(1, b"hello world", end_stream=True)
    events = client.receive_data(server.data_to_send())
    assert not called
    data_events = [e for e in events if isinstance(e, h2.events.DataReceived)]
    ended_events = [e for e in events if isinstance(e, h2.events.StreamEnded)]
    assert len(data_events) == 1 and data_events[0].data == b"hello world"
    assert len(ended_events) == 1

    # 2. Custom logger still routes through super()._receive_frame so trace() fires.
    monkeypatch.undo()
    traces: list[str] = []

    class _RecordingLogger(h2.config.DummyLogger):
        def trace(self, fmtstr: str, *args: object) -> None:
            traces.append(fmtstr % args if args else fmtstr)

    client2, server2 = _make_pair(logger=_RecordingLogger())
    client2.send_headers(
        1,
        [
            (":method", "GET"),
            (":path", "/"),
            (":scheme", "http"),
            (":authority", "localhost"),
        ],
        end_stream=True,
    )
    server2.receive_data(client2.data_to_send())
    server2.send_headers(1, [(":status", "200")])
    server2.send_data(1, b"logged", end_stream=True)
    client2.receive_data(server2.data_to_send())
    assert any("DataFrame" in msg for msg in traces)

    # 3. Late DATA frame on a locally-reset stream falls back cleanly without
    # double-counting inbound connection flow control.
    client3, server3 = _make_pair()
    client3.send_headers(
        1,
        [
            (":method", "GET"),
            (":path", "/"),
            (":scheme", "http"),
            (":authority", "localhost"),
        ],
        end_stream=True,
    )
    server3.receive_data(client3.data_to_send())
    server3.send_headers(1, [(":status", "200")])
    client3.receive_data(server3.data_to_send())

    # Server sends DATA before observing client's RST_STREAM.
    server3.send_data(1, b"late-payload")
    wire_data = server3.data_to_send()
    client3.reset_stream(1)
    client3.data_to_send()

    before = client3._inbound_flow_control_window_manager.current_window_size
    client3.receive_data(wire_data)
    after = client3._inbound_flow_control_window_manager.current_window_size
    assert before - after == len(b"late-payload")


@pytest.mark.asyncio
async def test_streaming_response_next_chunk_returns_chunk_before_flushing_ack():
    """A failed credit flush must not drop a chunk that was already received."""
    from s2_sdk._client import _ACK_THRESHOLD, StreamingResponse

    state = _StreamState()
    q = state.data_queue
    first_flow = _ACK_THRESHOLD + 1024
    q.put_nowait((b"ack-payload", first_flow))
    q.put_nowait((b"next-payload", 16))
    state.unacked_flow_bytes = first_flow + 16

    ack = AsyncMock(side_effect=ConnectionLostError("broken pipe"))
    resp = StreamingResponse(
        status_code=200,
        data_queue=q,
        ended=state.ended,
        stream_state=state,
        ack=ack,
    )

    chunk = await resp._next_chunk()
    assert chunk == b"ack-payload"
    ack.assert_not_awaited()

    with pytest.raises(ConnectionLostError, match="broken pipe"):
        await resp._next_chunk()
    ack.assert_awaited_once_with(first_flow)


def test_http_client_with_access_token_preserves_headers_and_pool():
    from hpack import NeverIndexedHeaderTuple

    class _MutatingHeader(str):
        calls: int

        def __new__(cls, value: str) -> "_MutatingHeader":
            obj = super().__new__(cls, value)
            obj.calls = 0
            return obj

        def strip(self, chars: str | None = None) -> str:
            self.calls += 1
            return "redirected-basin" if self.calls > 1 else str.__str__(self)

    pool = MagicMock()
    initial_headers = {
        "Authorization": "Bearer old-token",
        "s2-basin": _MutatingHeader("my-basin-1"),
    }
    parent = HttpClient(
        pool=pool,
        base_url="http://localhost:8080",
        request_timeout=12.5,
        headers=initial_headers,
        compression=Compression.ZSTD,
        basin="my-basin-1",
    )
    # Mutating the input dict after construction does not affect parent or child.
    initial_headers["s2-basin"] = "mutated"

    derived = parent._with_access_token("new-token")
    assert derived._pool is pool
    assert derived._base_url == "http://localhost:8080"
    assert derived._request_timeout == 12.5
    assert derived._compression is Compression.ZSTD
    assert derived._basin == "my-basin-1"

    parent_by_name = {h[0]: h for h in parent._build_headers("GET", "/v1/streams")}
    derived_by_name = {h[0]: h for h in derived._build_headers("GET", "/v1/streams")}
    assert parent_by_name["authorization"] == ("authorization", "Bearer old-token")
    assert derived_by_name["authorization"] == ("authorization", "Bearer new-token")
    assert isinstance(derived_by_name["authorization"], NeverIndexedHeaderTuple)
    assert parent_by_name["s2-basin"] == ("s2-basin", "my-basin-1")
    assert derived_by_name["s2-basin"] == ("s2-basin", "my-basin-1")
    assert derived_by_name["accept-encoding"] == ("accept-encoding", "zstd")


def test_h2_connection_suppresses_hpack_secret_debug_logs_without_affecting_other_encoders(
    caplog: pytest.LogCaptureFixture,
):
    import logging

    import hpack
    from hpack import NeverIndexedHeaderTuple

    from s2_sdk._client import _H2Connection

    caplog.set_level(logging.DEBUG)
    conn = _H2Connection()
    conn.initiate_connection()
    conn.send_headers(
        1,
        [
            (":method", "GET"),
            (":path", "/v1/basins"),
            (":scheme", "http"),
            (":authority", "localhost:8080"),
            NeverIndexedHeaderTuple("authorization", "Bearer top-secret-token"),
            NeverIndexedHeaderTuple("s2-encryption-key", "top-secret-enc-key"),
        ],
        end_stream=True,
    )
    hpack_records = [r for r in caplog.records if r.name.startswith("hpack")]
    assert hpack_records == []

    # Unrelated HPACK encoders in the same process still log normally.
    hpack.Encoder().encode([(":method", "GET"), ("x-other", "value")])
    assert any(r.name == "hpack.hpack" for r in caplog.records)
