"""A scripted HTTP/2 server for driving sessions through the shared state vectors."""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast

import h2.config
import h2.connection
import h2.events

import s2_sdk._generated.s2.v1.s2_pb2 as pb
from s2_sdk._s2s._protocol import Message, deframe_message, frame_message
from s2_sdk._types import Compression

STEP_TIMEOUT = 5.0


class MockRequest:
    def __init__(
        self, conn: _Connection, stream_id: int, headers: dict[str, str]
    ) -> None:
        self.conn = conn
        self.stream_id = stream_id
        self.headers = headers
        self.inputs: asyncio.Queue[pb.AppendInput] = asyncio.Queue()
        self.closed = asyncio.Event()
        self.raw_body = bytearray()
        self._buf = bytearray()
        self._client_ended = False
        self._server_ended = False

    def _data(self, data: bytes) -> None:
        self.raw_body.extend(data)
        if self.headers.get("content-type") != "s2s/proto":
            return
        self._buf.extend(data)
        while len(self._buf) >= 3:
            frame_len = 3 + int.from_bytes(self._buf[:3], "big")
            if len(self._buf) < frame_len:
                return
            message = deframe_message(bytes(self._buf[:frame_len]))
            del self._buf[:frame_len]
            inp = pb.AppendInput()
            inp.ParseFromString(message.body)
            self.inputs.put_nowait(inp)

    def _ended(self, *, client: bool = False, server: bool = False) -> None:
        self._client_ended |= client
        self._server_ended |= server
        if self._client_ended and self._server_ended:
            self.closed.set()

    def respond(
        self,
        status: int,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Send response headers, and with ``body`` the whole response."""
        self.conn.h2.send_headers(
            self.stream_id,
            [
                (":status", str(status)),
                ("content-type", "s2s/proto"),
                *(headers or {}).items(),
            ],
        )
        if body is not None:
            self.send(body, end=True)
        else:
            self.conn.flush()

    def send(self, data: bytes, *, end: bool = False) -> None:
        max_frame = self.conn.h2.max_outbound_frame_size
        if len(data) <= max_frame:
            self.conn.h2.send_data(self.stream_id, data, end_stream=end)
        else:
            for offset in range(0, len(data), max_frame):
                chunk = data[offset : offset + max_frame]
                is_last = offset + max_frame >= len(data)
                self.conn.h2.send_data(
                    self.stream_id, chunk, end_stream=end and is_last
                )
        self.conn.flush()
        if end:
            self._ended(server=True)

    def send_ack(self, step: dict[str, Any]) -> None:
        ack = pb.AppendAck()
        for field in ("start", "end", "tail"):
            position = getattr(ack, field)
            position.seq_num = int(step[field]["seq_num"])
            position.timestamp = int(step[field]["timestamp"])
        message = Message(
            ack.SerializeToString(),
            terminal=False,
            compression=Compression.NONE,
            reconnect_advised=step.get("reconnect_advised", False),
        )
        self.send(frame_message(message))

    def send_error(self, step: dict[str, Any]) -> None:
        body = step["status"].to_bytes(2, "big") + error_body(step)
        self.send(
            frame_message(Message(body, terminal=True, compression=Compression.NONE)),
            end=True,
        )


def error_body(step: dict[str, Any]) -> bytes:
    if "assignable_seq_num" in step:
        body: dict[str, Any] = {"seq_num_mismatch": int(step["assignable_seq_num"])}
    elif "current_fencing_token" in step:
        body = {"fencing_token_mismatch": step["current_fencing_token"]}
    elif step.get("tail") is not None:
        body = {"tail": {k: int(v) for k, v in step["tail"].items()}}
    else:
        body = {k: step[k] for k in ("code", "message") if k in step}
    return json.dumps(body).encode()


class _Connection(asyncio.Protocol):
    def __init__(self, server: MockServer) -> None:
        self.server = server
        self.h2 = h2.connection.H2Connection(
            h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        self.requests: dict[int, MockRequest] = {}
        self.transport: asyncio.Transport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast(asyncio.Transport, transport)
        self.server.connections.append(self)
        self.h2.initiate_connection()
        self.flush()

    def flush(self) -> None:
        if self.transport is not None:
            self.transport.write(self.h2.data_to_send())

    def abort(self) -> None:
        if self.transport is not None:
            self.transport.abort()

    def connection_lost(self, exc: Exception | None) -> None:
        self.transport = None
        for request in self.requests.values():
            request.closed.set()

    def data_received(self, data: bytes) -> None:
        for event in self.h2.receive_data(data):
            if isinstance(event, h2.events.RequestReceived):
                assert event.stream_id is not None and event.headers is not None
                request = MockRequest(
                    self, event.stream_id, {str(k): str(v) for k, v in event.headers}
                )
                self.requests[event.stream_id] = request
                self.server.requests.put_nowait(request)
            elif isinstance(event, h2.events.DataReceived):
                assert event.stream_id is not None and event.data is not None
                self.h2.acknowledge_received_data(
                    event.flow_controlled_length or 0, event.stream_id
                )
                self.requests[event.stream_id]._data(event.data)
            elif isinstance(event, h2.events.StreamEnded):
                assert event.stream_id is not None
                self.requests[event.stream_id]._ended(client=True)
            elif isinstance(event, h2.events.StreamReset):
                assert event.stream_id is not None
                self.requests[event.stream_id].closed.set()
        self.flush()


class MockServer:
    def __init__(self) -> None:
        self.requests: asyncio.Queue[MockRequest] = asyncio.Queue()
        self.connections: list[_Connection] = []
        self._server: asyncio.Server | None = None
        self.port = 0

    async def __aenter__(self) -> MockServer:
        self._server = await asyncio.get_running_loop().create_server(
            lambda: _Connection(self), "127.0.0.1", 0
        )
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.close()
        for conn in self.connections:
            conn.abort()

    async def refuse_connections(self) -> None:
        """Stop listening, so connecting to the port is refused."""
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    async def next_request(self) -> MockRequest:
        return await asyncio.wait_for(self.requests.get(), STEP_TIMEOUT)
