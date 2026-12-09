import asyncio
import json
from datetime import timedelta

import pytest

import s2_sdk._client as client_module
import s2_sdk._generated.s2.v1.s2_pb2 as pb
import s2_sdk._read_session as read_session_module
from s2_sdk import (
    S2,
    AppendInput,
    AppendRecord,
    Compression,
    ConnectionLostError,
    Endpoints,
    Retry,
    SeqNum,
    Timeout,
)
from s2_sdk._s2s._protocol import Message, frame_message
from tests.conformance._mock_server import MockServer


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
