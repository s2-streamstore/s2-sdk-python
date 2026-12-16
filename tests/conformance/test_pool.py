import asyncio
import gc
import gzip
import json
import pathlib
import warnings
from datetime import timedelta

import h2.connection
import pytest
from h2.settings import SettingCodes
from hyperframe.frame import GoAwayFrame

import s2_sdk._client as client_module
import s2_sdk._generated.s2.v1.s2_pb2 as pb
import s2_sdk._read_session as read_session_module
from s2_sdk import (
    S2,
    AppendInput,
    AppendRecord,
    Compression,
    ConnectError,
    ConnectionLostError,
    Endpoints,
    ProtocolError,
    ReadUnwrittenError,
    Retry,
    SeqNum,
    ServerError,
    Timeout,
    TimeoutError,
)
from s2_sdk._s2s._protocol import Message, frame_message
from tests.conformance._mock_server import (
    MockRequest,
    MockServer,
    make_localhost_tls_contexts,
)


@pytest.mark.rule("C13b")
async def test_keep_alive_ping_detects_a_dead_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "KEEPALIVE_INTERVAL", 0.05)
    monkeypatch.setattr(client_module, "KEEPALIVE_TIMEOUT", 0.05)
    async with MockServer() as server:
        endpoint = f"http://127.0.0.1:{server.port}"
        client = S2(
            "token",
            endpoints=Endpoints(account=endpoint, basin=endpoint),
            retry=Retry(max_attempts=1),
        )
        stream = client.basin("my-basin-1").stream("s")

        # A quiet peer that still acknowledges PINGs keeps its request.
        call = asyncio.ensure_future(stream.check_tail())
        request = await server.next_request()
        await asyncio.sleep(0.3)
        assert not call.done()
        request.respond(
            200, json.dumps({"tail": {"seq_num": 0, "timestamp": 0}}).encode()
        )
        await call

        # One that stops acknowledging them loses it, long before request_timeout.
        call = asyncio.ensure_future(stream.check_tail())
        await server.next_request()
        transport = server.connections[0].transport
        assert transport is not None
        transport.pause_reading()
        with pytest.raises(ConnectionLostError):
            await asyncio.wait_for(call, 2)
        await client.close()


@pytest.mark.rule("C13d")
async def test_unread_session_does_not_stall_the_connection() -> None:
    async with MockServer() as server:
        endpoint = f"http://127.0.0.1:{server.port}"
        client = S2("token", endpoints=Endpoints(account=endpoint, basin=endpoint))
        stream = client.basin("my-basin-1").stream("s")

        session = stream.read_session(start=SeqNum(0))
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        request.respond(200)
        request.send(
            frame_message(
                Message(
                    pb.ReadBatch(records=[pb.SequencedRecord()]).SerializeToString(),
                    terminal=False,
                    compression=Compression.NONE,
                )
            )
        )
        await asyncio.wait_for(pull, 2)
        # Fill the session's whole receive window while nothing iterates it.
        h2 = request.conn.h2
        while (window := h2.local_flow_control_window(request.stream_id)) > 0:
            request.send(bytes(min(window, h2.max_outbound_frame_size)))
            await asyncio.sleep(0)

        call = asyncio.ensure_future(stream.check_tail())
        request = await server.next_request()
        request.respond(
            200, json.dumps({"tail": {"seq_num": 0, "timestamp": 0}}).encode()
        )
        await asyncio.wait_for(call, 2)
        assert len(server.connections) == 1
        await client.close()


@pytest.mark.rule("T7", "T6")
async def test_a_timed_out_attempt_is_retried_on_another_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(read_session_module, "_HEARTBEAT_TIMEOUT", 0.1)
    async with MockServer() as server:
        endpoint = f"http://127.0.0.1:{server.port}"
        client = S2(
            "token",
            endpoints=Endpoints(account=endpoint, basin=endpoint),
            timeout=Timeout(request=timedelta(seconds=0.1)),
            retry=Retry(max_attempts=2, min_base_delay=timedelta(milliseconds=1)),
        )
        stream = client.basin("my-basin-1").stream("s")

        async def attempts(*, respond: bool) -> None:
            """Let the first attempt time out; the second must not share its connection."""
            first = await server.next_request()
            if respond:
                first.respond(200)
            second = await server.next_request()
            assert second.headers["s2-attempt"] == "2"
            assert second.conn is not first.conn
            if respond:
                second.respond(200)

        # A unary call that gets no response.
        call = asyncio.ensure_future(stream.check_tail())
        await asyncio.wait_for(attempts(respond=False), 5)
        call.cancel()

        # An append session whose batch is never acknowledged.
        session = stream.append_session()
        await session.submit(AppendInput([AppendRecord(b"x")]))
        await asyncio.wait_for(attempts(respond=True), 5)
        session.abort()

        # A read session that receives nothing.
        reads = stream.read_session(start=SeqNum(0))
        pull = asyncio.ensure_future(reads.__anext__())
        await asyncio.wait_for(attempts(respond=True), 5)
        pull.cancel()
        await client.close()


@pytest.mark.rule("C13a")
async def test_a_burst_of_requests_dials_its_connections_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dialing = 0
    most_dialing = 0
    connect = client_module.Connection.connect

    async def slow_connect(self: client_module.Connection) -> None:
        nonlocal dialing, most_dialing
        dialing += 1
        most_dialing = max(most_dialing, dialing)
        try:
            await asyncio.sleep(0.05)
            await connect(self)
        finally:
            dialing -= 1

    monkeypatch.setattr(client_module.Connection, "connect", slow_connect)
    async with MockServer() as server:
        endpoint = f"http://127.0.0.1:{server.port}"
        client = S2("token", endpoints=Endpoints(account=endpoint, basin=endpoint))
        stream = client.basin("my-basin-1").stream("s")

        calls = [asyncio.ensure_future(stream.check_tail()) for _ in range(120)]
        per_connection: dict[object, int] = {}
        for _ in calls:
            request = await asyncio.wait_for(server.next_request(), 5)
            per_connection[request.conn] = per_connection.get(request.conn, 0) + 1
            request.respond(
                200, json.dumps({"tail": {"seq_num": 0, "timestamp": 0}}).encode()
            )
        await asyncio.gather(*calls)

        # 50 requests a connection, and no dial waited for another to finish.
        assert sorted(per_connection.values()) == [20, 50, 50]
        assert most_dialing == 3
        await client.close()


_TAIL = json.dumps({"tail": {"seq_num": 0, "timestamp": 0}}).encode()


def _client(server: MockServer, **options: object) -> S2:
    endpoint = f"http://127.0.0.1:{server.port}"
    options.setdefault("retry", Retry(max_attempts=1))
    return S2("token", endpoints=Endpoints(account=endpoint, basin=endpoint), **options)  # type: ignore[arg-type]


async def test_request_below_a_goaway_survives_the_idle_reaper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "REAPER_INTERVAL", 0.05)
    async with MockServer() as server:
        client = _client(server)
        stream = client.basin("my-basin-1").stream("s")

        call = asyncio.ensure_future(stream.check_tail())
        request = await server.next_request()
        transport = request.conn.transport
        assert transport is not None
        # The server will still answer this request, but takes no new ones.
        transport.write(
            GoAwayFrame(0, last_stream_id=request.stream_id, error_code=0).serialize()
        )
        await asyncio.sleep(0.3)
        request.respond(200, _TAIL)
        await asyncio.wait_for(call, 2)
        await client.close()


async def test_settings_sent_just_before_a_goaway_are_acknowledged() -> None:
    async with MockServer() as server:
        client = _client(server)
        stream = client.basin("my-basin-1").stream("s")

        call = asyncio.ensure_future(stream.check_tail())
        request = await server.next_request()
        conn = request.conn
        assert conn.transport is not None
        conn.h2.update_settings({SettingCodes.MAX_CONCURRENT_STREAMS: 10})
        goaway = GoAwayFrame(0, last_stream_id=request.stream_id, error_code=0)
        # One write, so the client reads both frames together.
        conn.transport.write(conn.h2.data_to_send() + goaway.serialize())
        await asyncio.sleep(0.2)
        # The server applies its new setting once the client acknowledges it.
        assert conn.h2.local_settings.max_concurrent_streams == 10
        request.respond(200, _TAIL)
        await asyncio.wait_for(call, 2)
        await client.close()


async def test_dead_connection_is_closed_under_a_paused_read_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "KEEPALIVE_INTERVAL", 0.05)
    monkeypatch.setattr(client_module, "KEEPALIVE_TIMEOUT", 0.05)
    monkeypatch.setattr(client_module, "REAPER_INTERVAL", 0.05)
    async with MockServer() as server:
        client = _client(server)
        stream = client.basin("my-basin-1").stream("s")

        session = stream.read_session(start=SeqNum(0))
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        request.respond(200)
        batch = pb.ReadBatch(records=[pb.SequencedRecord()]).SerializeToString()
        request.send(
            frame_message(Message(batch, terminal=False, compression=Compression.NONE))
        )
        await asyncio.wait_for(pull, 2)

        # The peer stops answering PINGs while nothing pulls from the session.
        transport = request.conn.transport
        assert transport is not None
        transport.pause_reading()
        await asyncio.sleep(0.5)
        assert not any(client._pool._hosts.values())
        await client.close()


async def test_records_buffered_on_a_closed_connection_are_still_delivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "REAPER_INTERVAL", 0.05)
    async with MockServer() as server:
        client = _client(server)
        stream = client.basin("my-basin-1").stream("s")

        session = stream.read_session(start=SeqNum(0))
        pull = asyncio.ensure_future(session.__anext__())
        request = await server.next_request()
        request.respond(200)
        for seq_num in range(5):
            record = pb.SequencedRecord(seq_num=seq_num, body=bytes(4096))
            batch = pb.ReadBatch(records=[record]).SerializeToString()
            request.send(
                frame_message(
                    Message(batch, terminal=False, compression=Compression.NONE)
                )
            )
        assert (await asyncio.wait_for(pull, 2)).seq_num == 0

        # The connection drops and is reaped while nothing pulls.
        request.conn.abort()
        await asyncio.sleep(0.3)
        for seq_num in range(1, 5):
            assert (await asyncio.wait_for(anext(session), 2)).seq_num == seq_num
        with pytest.raises(ConnectionLostError):
            await asyncio.wait_for(anext(session), 2)
        await client.close()


@pytest.mark.rule("C6")
async def test_compressed_session_error_response_is_decompressed() -> None:
    async with MockServer() as server:
        client = _client(server, compression=Compression.GZIP)
        stream = client.basin("my-basin-1").stream("s")

        pull = asyncio.ensure_future(stream.read_session(start=SeqNum(5)).__anext__())
        request = await server.next_request()
        request.conn.h2.send_headers(
            request.stream_id, [(":status", "416"), ("content-encoding", "gzip")]
        )
        body = json.dumps({"tail": {"seq_num": 3, "timestamp": 1}}).encode()
        request.send(gzip.compress(body), end=True)
        with pytest.raises(ReadUnwrittenError) as raised:
            await asyncio.wait_for(pull, 2)
        assert raised.value.tail.seq_num == 3
        await client.close()


@pytest.mark.rule("C6")
async def test_session_error_response_in_an_unrequested_encoding() -> None:
    async with MockServer() as server:
        client = _client(server, compression=Compression.ZSTD)
        stream = client.basin("my-basin-1").stream("s")

        pull = asyncio.ensure_future(stream.read_session(start=SeqNum(5)).__anext__())
        request = await server.next_request()
        request.conn.h2.send_headers(
            request.stream_id, [(":status", "416"), ("content-encoding", "gzip")]
        )
        body = json.dumps({"tail": {"seq_num": 3, "timestamp": 1}}).encode()
        request.send(gzip.compress(body), end=True)
        with pytest.raises(ServerError) as raised:
            await asyncio.wait_for(pull, 2)
        assert type(raised.value) is ServerError
        assert raised.value.status == 416
        await client.close()


@pytest.mark.rule("T7b")
async def test_request_timeout_covers_a_stalled_request_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acknowledge = h2.connection.H2Connection.acknowledge_received_data

    def server_never_acknowledges(
        self: h2.connection.H2Connection, size: int, stream_id: int
    ) -> None:
        if self.config.client_side:
            acknowledge(self, size, stream_id)

    monkeypatch.setattr(
        h2.connection.H2Connection,
        "acknowledge_received_data",
        server_never_acknowledges,
    )
    async with MockServer() as server:
        client = _client(server, timeout=Timeout(request=timedelta(seconds=0.2)))
        stream = client.basin("my-basin-1").stream("s")
        # More than the server's flow-control window, which never reopens.
        call = stream.append(AppendInput([AppendRecord(bytes(200_000))]))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(call, 3)
        await client.close()


@pytest.mark.rule("T7b")
async def test_timeout_and_close_do_not_wait_on_a_socket_that_stopped_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "_CLEANUP_WRITE_TIMEOUT", 0.05)
    async with MockServer() as server:
        client = _client(server, timeout=Timeout(request=timedelta(seconds=0.2)))
        stream = client.basin("my-basin-1").stream("s")
        call = asyncio.ensure_future(stream.check_tail())
        await server.next_request()

        async def never_drains(self: asyncio.StreamWriter) -> None:
            await asyncio.Event().wait()

        monkeypatch.setattr(asyncio.StreamWriter, "drain", never_drains)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(call, 3)
        await asyncio.wait_for(client.close(), 3)


async def test_stream_failure_wakes_a_sender_waiting_for_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        h2.connection.H2Connection,
        "acknowledge_received_data",
        lambda self, size, stream_id: None,
    )
    monkeypatch.setattr(MockRequest, "_data", lambda self, data: None)
    async with MockServer() as server:
        conn = client_module.Connection("127.0.0.1", server.port, None, 1.0)
        await conn.connect()
        state = conn.reserve_stream()
        stream_id = await conn.send_headers(
            state,
            [
                (":method", "POST"),
                (":path", "/"),
                (":scheme", "http"),
                (":authority", "x"),
            ],
        )
        assert conn._h2 is not None
        await conn.send_data(
            stream_id, bytes(conn._h2.local_flow_control_window(stream_id))
        )

        await asyncio.sleep(0.05)  # Let the settings exchange finish.

        # The stream fails while the sender waits for the flow-control window.
        send = asyncio.ensure_future(conn.send_data(stream_id, b"x"))
        await asyncio.sleep(0)
        error = ConnectionLostError("failed")
        conn._fail_stream(state, error)
        with pytest.raises(ConnectionLostError, match="failed"):
            await asyncio.wait_for(send, 2)
        await conn.close()


async def test_abandoned_response_does_not_acknowledge_data_twice() -> None:
    async with MockServer() as server:
        client = _client(server)
        http = client.basin("my-basin-1")._client

        async def serve() -> None:
            request = await server.next_request()
            request.respond(200)
            request.send(b"x" * (client_module._ACK_THRESHOLD + 1024))

        server_task = asyncio.create_task(serve())
        async with http.streaming_request("GET", "/v1/streams/s/records") as response:
            # Stop once enough bytes were yielded that closing the iterator
            # would cross _ACK_THRESHOLD, before it acknowledges the last chunk.
            chunks = response.aiter_bytes()
            received = 0
            while received < client_module._ACK_THRESHOLD:
                received += len(await asyncio.wait_for(anext(chunks), 2))
        await server_task

        (pooled,) = (pc for pcs in client._pool._hosts.values() for pc in pcs)
        assert pooled._conn._h2 is not None
        window = pooled._conn._h2._inbound_flow_control_window_manager
        acknowledged = window._bytes_processed
        del chunks
        gc.collect()
        await asyncio.sleep(0.05)
        assert window._bytes_processed == acknowledged
        await client.close()


@pytest.mark.rule("C6")
async def test_unary_request_compression_threshold_and_shrink_check() -> None:
    import os

    async with MockServer() as server:
        client = _client(server, compression=Compression.GZIP)
        stream = client.basin("my-basin-1").stream("s")

        # Body < 1 KiB stays uncompressed (no Content-Encoding).
        small = asyncio.ensure_future(stream.append(AppendInput([AppendRecord(b"hi")])))
        req = await server.next_request()
        assert "content-encoding" not in req.headers
        ack = pb.AppendAck(
            start=pb.StreamPosition(seq_num=0, timestamp=1),
            end=pb.StreamPosition(seq_num=1, timestamp=1),
            tail=pb.StreamPosition(seq_num=1, timestamp=1),
        ).SerializeToString()
        req.respond(200, ack)
        await asyncio.wait_for(small, 2)

        # Compressible body >= 1 KiB is compressed.
        large = asyncio.ensure_future(
            stream.append(AppendInput([AppendRecord(b"a" * 2048)]))
        )
        req = await server.next_request()
        assert req.headers.get("content-encoding") == "gzip"
        req.respond(200, ack)
        await asyncio.wait_for(large, 2)

        # Incompressible body >= 1 KiB stays uncompressed.
        random_payload = os.urandom(2048)
        incompressible = asyncio.ensure_future(
            stream.append(AppendInput([AppendRecord(random_payload)]))
        )
        req = await server.next_request()
        assert "content-encoding" not in req.headers
        req.respond(200, ack)
        await asyncio.wait_for(incompressible, 2)
        await client.close()


@pytest.mark.rule("C6", "T9")
async def test_unary_2xx_rejects_bad_content_encoding_before_reading_body() -> None:
    async with MockServer() as server:
        client = _client(
            server,
            timeout=Timeout(request=timedelta(seconds=5)),
            retry=Retry(max_attempts=3, min_base_delay=timedelta(0)),
        )
        stream = client.basin("my-basin-1").stream("s")

        # Server sends bad Content-Encoding and stalls body forever: must fail
        # immediately with ProtocolError on attempt 1 without waiting or retrying.
        call = asyncio.ensure_future(stream.check_tail())
        req = await server.next_request()
        req.respond(200, headers={"content-encoding": "gzip"})
        with pytest.raises(ProtocolError):
            await asyncio.wait_for(call, 1)

        # Stacked headers (identity + unsupported) are also rejected.
        call2 = asyncio.ensure_future(stream.check_tail())
        req2 = await server.next_request()
        req2.conn.h2.send_headers(
            req2.stream_id,
            [
                (":status", "200"),
                ("content-encoding", "identity"),
                ("content-encoding", "br"),
            ],
        )
        req2.conn.flush()
        with pytest.raises(ProtocolError):
            await asyncio.wait_for(call2, 1)
        await client.close()


@pytest.mark.rule("C6", "T9")
async def test_unary_2xx_rejects_empty_compressed_and_oversized_identity_bodies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "_MAX_RESPONSE_BYTES", 4096)
    async with MockServer() as server:
        client = _client(server, compression=Compression.ZSTD)
        stream = client.basin("my-basin-1").stream("s")

        # Empty body with Content-Encoding: zstd must fail with ProtocolError.
        call = asyncio.ensure_future(stream.read(start=SeqNum(0)))
        req = await server.next_request()
        req.respond(200, b"", {"content-encoding": "zstd"})
        with pytest.raises(ProtocolError):
            await asyncio.wait_for(call, 2)

        # Oversized uncompressed (identity) body fails with ProtocolError.
        call2 = asyncio.ensure_future(stream.check_tail())
        req2 = await server.next_request()
        req2.respond(200, b" " * 5000)
        with pytest.raises(ProtocolError):
            await asyncio.wait_for(call2, 2)
        await client.close()


@pytest.mark.rule("C6", "T9")
async def test_200_session_rejects_http_content_encoding() -> None:
    async with MockServer() as server:
        client = _client(server, compression=Compression.GZIP)
        stream = client.basin("my-basin-1").stream("s")

        read_pull = asyncio.ensure_future(
            stream.read_session(start=SeqNum(0)).__anext__()
        )
        req = await server.next_request()
        req.respond(200, headers={"content-encoding": "gzip"})
        with pytest.raises(ProtocolError):
            await asyncio.wait_for(read_pull, 2)

        session = stream.append_session()
        ticket = await session.submit(AppendInput([AppendRecord(b"x")]))
        req = await server.next_request()
        req.respond(200, headers={"content-encoding": "gzip"})
        with pytest.raises(ProtocolError):
            await asyncio.wait_for(ticket, 2)
        with pytest.raises(ProtocolError):
            await session.close()
        await client.close()


@pytest.mark.rule("E2", "T9")
async def test_non_2xx_mid_body_reset_preserves_server_error() -> None:
    async with MockServer() as server:
        client = _client(
            server, retry=Retry(max_attempts=3, min_base_delay=timedelta(0))
        )
        stream = client.basin("my-basin-1").stream("s")

        # Unary 412 reset mid-body stays definite ServerError(412), not retried.
        call = asyncio.ensure_future(stream.append(AppendInput([AppendRecord(b"x")])))
        req = await server.next_request()
        req.respond(412)
        req.send(b'{"seq_num_')
        req.conn.h2.reset_stream(req.stream_id, error_code=8)
        req.conn.flush()
        with pytest.raises(ServerError) as raised:
            await asyncio.wait_for(call, 2)
        assert raised.value.status == 412 and raised.value.has_no_side_effects

        # Session 404 reset mid-body stays ServerError(404).
        pull = asyncio.ensure_future(stream.read_session(start=SeqNum(0)).__anext__())
        req = await server.next_request()
        req.respond(404)
        req.send(b'{"code":')
        req.conn.h2.reset_stream(req.stream_id, error_code=8)
        req.conn.flush()
        with pytest.raises(ServerError) as raised:
            await asyncio.wait_for(pull, 2)
        assert raised.value.status == 404 and raised.value.code is None
        await client.close()


@pytest.mark.rule("C13")
async def test_pool_shares_connections_across_normalized_origins() -> None:
    async with MockServer() as server:
        client = S2(
            "token",
            endpoints=Endpoints(
                account=f"http://LOCALHOST:{server.port}",
                basin=f"http://localhost:{server.port}/",
            ),
        )
        t1 = asyncio.ensure_future(client.list_basins())
        req1 = await server.next_request()
        req1.respond(200, b'{"basins":[],"has_more":false}')
        await asyncio.wait_for(t1, 2)

        t2 = asyncio.ensure_future(client.basin("my-basin-1").stream("s").check_tail())
        req2 = await server.next_request()
        req2.respond(200, _TAIL)
        await asyncio.wait_for(t2, 2)
        assert req1.conn is req2.conn
        await client.close()


async def test_connection_loss_seen_by_a_read_stays_indefinite_for_an_append() -> None:
    async with MockServer() as server:
        client = _client(server, retry=Retry(max_attempts=1))
        stream = client.basin("my-basin-1").stream("s")
        tail = asyncio.create_task(stream.check_tail())
        read_request = await server.next_request()
        append = asyncio.create_task(stream.append(AppendInput([AppendRecord(b"x")])))
        append_request = await server.next_request()
        assert append_request.conn is read_request.conn
        read_request.conn.abort()

        with pytest.raises(ConnectionLostError) as read_error:
            await asyncio.wait_for(tail, 2)
        assert read_error.value.has_no_side_effects
        with pytest.raises(ConnectionLostError) as append_error:
            await asyncio.wait_for(append, 2)
        assert not append_error.value.has_no_side_effects
        await client.close()


async def test_close_cancelled_midway_still_closes_connections() -> None:
    async with MockServer() as server:
        client = _client(server)
        tail = asyncio.create_task(client.basin("my-basin-1").stream("s").check_tail())
        (await server.next_request()).respond(200, _TAIL)
        await asyncio.wait_for(tail, 2)
        (pooled,) = (pc for pcs in client._pool._hosts.values() for pc in pcs)
        transport = pooled._conn._writer.transport  # type: ignore[union-attr]

        closing = asyncio.create_task(client.close())
        await asyncio.sleep(0)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert transport.is_closing()


async def test_idle_connection_ended_by_the_peer_is_closed() -> None:
    async with MockServer() as server:
        client = _client(server)
        tail = asyncio.create_task(client.basin("my-basin-1").stream("s").check_tail())
        request = await server.next_request()
        request.respond(200, _TAIL)
        await asyncio.wait_for(tail, 2)
        (pooled,) = (pc for pcs in client._pool._hosts.values() for pc in pcs)
        transport = pooled._conn._writer.transport  # type: ignore[union-attr]

        assert request.conn.transport is not None
        request.conn.transport.write_eof()
        async with asyncio.timeout(2):
            while any(client._pool._hosts.values()):
                await asyncio.sleep(0.01)
        assert transport.is_closing()
        await client.close()


async def test_response_complete_before_the_peer_ends_the_connection_is_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ack_data = client_module.Connection.ack_data

    async def ack_after_the_peer_ended(
        conn: client_module.Connection, stream_id: int, nbytes: int
    ) -> None:
        while not conn._recv_dead:
            await asyncio.sleep(0.01)
        await ack_data(conn, stream_id, nbytes)

    monkeypatch.setattr(client_module.Connection, "ack_data", ack_after_the_peer_ended)
    async with MockServer() as server:
        client = _client(server)
        tail = asyncio.create_task(client.basin("my-basin-1").stream("s").check_tail())
        request = await server.next_request()
        # Large enough that the client acknowledges flow-control bytes as it reads.
        body = _TAIL + b" " * (3 * client_module._ACK_THRESHOLD)
        request.respond(200)
        for start in range(0, len(body), 8192):
            chunk = body[start : start + 8192]
            request.send(chunk, end=start + 8192 >= len(body))
        assert request.conn.transport is not None
        request.conn.transport.write_eof()

        assert (await asyncio.wait_for(tail, 2)).seq_num == 0
        await client.close()


async def test_close_closes_all_connections_for_same_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "DEFAULT_MAX_STREAMS_PER_CONN", 1)
    async with MockServer() as server:
        client = _client(server)
        stream = client.basin("my-basin-1").stream("s")

        # Two concurrent requests on a 1-stream server open two connections to
        # the same origin.
        first = asyncio.create_task(stream.check_tail())
        req1 = await server.next_request()
        second = asyncio.create_task(stream.check_tail())
        req2 = await server.next_request()
        assert req1.conn is not req2.conn
        req1.respond(200, _TAIL)
        req2.respond(200, _TAIL)
        await asyncio.wait_for(asyncio.gather(first, second), 2)

        (conns,) = client._pool._hosts.values()
        assert len(conns) == 2
        transports = [
            pc._conn._writer.transport  # type: ignore[union-attr]
            for pc in conns
        ]
        recv_tasks = [pc._conn._recv_task for pc in conns]

        await client.close()
        assert all(t.is_closing() for t in transports)
        assert all(t is not None and t.done() for t in recv_tasks)


async def test_cancelled_dial_is_not_joined_by_next_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with MockServer() as server:
        client = _client(server)
        origin = f"http://127.0.0.1:{server.port}"
        pool = client._pool
        real_connect = client_module.Connection.connect
        first_connecting = asyncio.Event()
        release_first = asyncio.Event()
        calls = 0

        async def slow_first_connect(conn: client_module.Connection) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                first_connecting.set()
                await release_first.wait()
            await real_connect(conn)

        monkeypatch.setattr(client_module.Connection, "connect", slow_first_connect)

        first = asyncio.create_task(pool.checkout(origin))
        await asyncio.wait_for(first_connecting.wait(), 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        # Immediately join before _dial_done() runs for the cancelled dial.
        second = asyncio.create_task(pool.checkout(origin))
        pc, state = await asyncio.wait_for(second, 2)
        pc._conn.release_stream(None, state)
        assert calls == 2
        await client.close()


async def test_cancelled_uploads_reset_h2_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling during send_headers/send_headers_with_body flush must reset
    the HTTP/2 stream so h2 does not leak open streams until TooManyStreamsError."""
    async with MockServer() as server:
        client = _client(server, retry=Retry(max_attempts=1))
        stream = client.basin("my-basin-1").stream("s")

        # Establish one pooled connection first.
        warm = asyncio.create_task(stream.check_tail())
        (await server.next_request()).respond(200, _TAIL)
        await asyncio.wait_for(warm, 2)
        (pooled,) = (pc for pcs in client._pool._hosts.values() for pc in pcs)
        conn = pooled._conn
        assert conn._h2 is not None

        drain_started = asyncio.Event()
        real_drain = asyncio.StreamWriter.drain
        block_drain = True

        async def maybe_block_drain(self: asyncio.StreamWriter) -> None:
            if block_drain:
                drain_started.set()
                await asyncio.Future()
            await real_drain(self)

        monkeypatch.setattr(asyncio.StreamWriter, "drain", maybe_block_drain)

        payload = AppendInput([AppendRecord(b"x" * 1024)])
        for _ in range(10):
            drain_started.clear()
            call = asyncio.create_task(stream.append(payload))
            await asyncio.wait_for(drain_started.wait(), 2)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            assert conn._h2.open_outbound_streams == 0

        # The same connection remains usable for subsequent requests.
        block_drain = False
        tail = asyncio.create_task(stream.check_tail())
        while True:
            req = await server.next_request()
            if req.headers[":method"] == "GET":
                break
        req.respond(200, _TAIL)
        assert (await asyncio.wait_for(tail, 2)).seq_num == 0
        await client.close()


@pytest.mark.rule("E2")
async def test_early_error_response_to_large_upload_is_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the server answers a large upload with 404/429 before granting
    window updates (or before the upload finishes), the caller gets the server
    error instead of TimeoutError or ConnectionLostError."""
    monkeypatch.setattr(
        h2.connection.H2Connection,
        "acknowledge_received_data",
        lambda self, size, stream_id: None,
    )
    async with MockServer() as server:
        client = _client(
            server,
            timeout=Timeout(request=timedelta(seconds=1.0)),
            retry=Retry(max_attempts=1),
        )
        stream = client.basin("my-basin-1").stream("s")
        big_input = AppendInput([AppendRecord(b"x" * 200_000)])

        call = asyncio.create_task(stream.append(big_input))
        req = await server.next_request()
        req.respond(404, b'{"code":"stream_not_found","message":"no such stream"}')
        with pytest.raises(ServerError) as err:
            await asyncio.wait_for(call, 2)
        assert err.value.status == 404
        assert err.value.code == "stream_not_found"
        assert err.value.has_no_side_effects is True
        await client.close()


async def test_cancelled_connection_close_aborts_socket_and_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with MockServer() as server:
        client = _client(server)
        tail = asyncio.create_task(client.basin("my-basin-1").stream("s").check_tail())
        (await server.next_request()).respond(200, _TAIL)
        await asyncio.wait_for(tail, 2)
        (pooled,) = (pc for pcs in client._pool._hosts.values() for pc in pcs)
        conn = pooled._conn
        assert conn._writer is not None
        transport = conn._writer.transport
        tasks = [t for t in (conn._keepalive_task, conn._recv_task) if t is not None]

        drain_started = asyncio.Event()

        async def stalled_drain(self: asyncio.StreamWriter) -> None:
            drain_started.set()
            await asyncio.Future()

        monkeypatch.setattr(asyncio.StreamWriter, "drain", stalled_drain)

        closing = asyncio.create_task(conn.close())
        await asyncio.wait_for(drain_started.wait(), 2)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing

        await asyncio.sleep(0)
        assert transport.is_closing()
        assert all(t.done() for t in tasks)
        await client.close()


@pytest.mark.rule("T8")
async def test_cancelling_unary_call_on_stalled_socket_returns_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with MockServer() as server:
        client = _client(server)
        stream = client.basin("my-basin-1").stream("s")
        call = asyncio.create_task(stream.check_tail())
        await server.next_request()

        async def never_drains(self: asyncio.StreamWriter) -> None:
            await asyncio.Future()

        monkeypatch.setattr(asyncio.StreamWriter, "drain", never_drains)
        loop = asyncio.get_running_loop()
        started = loop.time()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert loop.time() - started < 0.5
        await client.close()


@pytest.mark.rule("C13b")
async def test_keepalive_wakes_immediately_after_idle_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "KEEPALIVE_INTERVAL", 0.15)
    monkeypatch.setattr(client_module, "KEEPALIVE_TIMEOUT", 0.08)
    async with MockServer() as server:
        client = _client(server, retry=Retry(max_attempts=1))
        stream = client.basin("my-basin-1").stream("s")

        # Use the connection once, then let it sit idle past KEEPALIVE_INTERVAL.
        tail = asyncio.create_task(stream.check_tail())
        req1 = await server.next_request()
        req1.respond(200, _TAIL)
        await asyncio.wait_for(tail, 2)

        await asyncio.sleep(0.22)
        # Pause the server transport so keep-alive PINGs go unacknowledged.
        transport = req1.conn.transport
        assert transport is not None
        transport.pause_reading()

        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(ConnectionLostError, match="PING"):
            await asyncio.wait_for(stream.check_tail(), 2)
        # Must probe promptly on reuse (around KEEPALIVE_TIMEOUT), not wait a
        # full extra KEEPALIVE_INTERVAL before sending the first PING.
        assert loop.time() - started < 0.2
        await client.close()


async def test_retire_gives_each_pending_stream_its_own_error() -> None:
    conn = client_module.Connection("127.0.0.1", 1, None, 1.0)
    s1 = conn.reserve_stream()
    s2 = conn.reserve_stream()
    conn.retire()
    assert isinstance(s1.error, ConnectionLostError)
    assert isinstance(s2.error, ConnectionLostError)
    assert s1.error is not s2.error


@pytest.mark.rule("C12")
async def test_tls_close_closes_socket_without_waiting_for_peer_close_notify(
    tmp_path: pathlib.Path,
) -> None:
    srv_ctx, cli_ctx = make_localhost_tls_contexts(tmp_path)
    async with MockServer(ssl_context=srv_ctx) as server:
        client = S2(
            "test-token",
            endpoints=Endpoints.single(f"https://127.0.0.1:{server.port}"),
            retry=Retry(max_attempts=1),
        )
        client._pool._ssl_context = cli_ctx

        call = asyncio.create_task(client.list_basins())
        req = await server.next_request()
        req.respond(
            200,
            b'{"basins":[],"has_more":false}',
            headers={"content-type": "application/json"},
        )
        page = await asyncio.wait_for(call, 2)
        assert page.items == []

        conns = [pc._conn for clist in client._pool._hosts.values() for pc in clist]
        assert len(conns) == 1
        writer = conns[0]._writer
        assert writer is not None
        transport = writer.transport
        raw_sock = writer.get_extra_info("socket")
        assert raw_sock is not None

        # Pause the server so it never replies with TLS close_notify.
        assert req.conn.transport is not None
        req.conn.transport.pause_reading()

        loop = asyncio.get_running_loop()
        started = loop.time()
        await client.close()
        assert loop.time() - started < 0.5

        await asyncio.sleep(0)
        assert transport.is_closing()
        assert raw_sock.fileno() == -1


@pytest.mark.rule("C12")
def test_tls_close_emits_no_resource_warnings_on_loop_exit(
    tmp_path: pathlib.Path,
) -> None:
    srv_ctx, cli_ctx = make_localhost_tls_contexts(tmp_path)

    async def run() -> None:
        async with MockServer(ssl_context=srv_ctx) as server:
            client = S2(
                "test-token",
                endpoints=Endpoints.single(f"https://127.0.0.1:{server.port}"),
                retry=Retry(max_attempts=1),
            )
            client._pool._ssl_context = cli_ctx

            call = asyncio.create_task(client.list_basins())
            req = await server.next_request()
            req.respond(
                200,
                b'{"basins":[],"has_more":false}',
                headers={"content-type": "application/json"},
            )
            await asyncio.wait_for(call, 2)
            assert req.conn.transport is not None
            req.conn.transport.pause_reading()
            await client.close()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        asyncio.run(run())
        gc.collect()

    resource_warnings = [
        str(w.message) for w in caught if issubclass(w.category, ResourceWarning)
    ]
    assert resource_warnings == []


async def test_tls_alpn_failure_closes_socket(tmp_path: pathlib.Path) -> None:
    srv_ctx, cli_ctx = make_localhost_tls_contexts(tmp_path, server_alpn=["http/1.1"])
    async with MockServer(ssl_context=srv_ctx) as server:
        conn = client_module.Connection("127.0.0.1", server.port, cli_ctx, 2.0)
        with pytest.raises(ConnectError, match="ALPN"):
            await conn.connect()
        assert conn._writer is not None
        raw_sock = conn._writer.get_extra_info("socket")
        await asyncio.sleep(0)
        assert conn._writer.transport.is_closing()
        if raw_sock is not None:
            assert raw_sock.fileno() == -1
