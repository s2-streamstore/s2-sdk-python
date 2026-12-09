import asyncio
import json

import pytest

import s2_sdk._client as client_module
import s2_sdk._generated.s2.v1.s2_pb2 as pb
from s2_sdk import S2, Compression, ConnectionLostError, Endpoints, Retry, SeqNum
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
