import asyncio
import json

import pytest

import s2_sdk._client as client_module
from s2_sdk import S2, ConnectionLostError, Endpoints, Retry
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
