"""A scripted HTTP/2 server for driving sessions through the shared state vectors."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import pathlib
import secrets
import ssl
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
    def __init__(
        self,
        server: MockServer,
        *,
        initial_window_size: int | None = None,
        auto_ack_flow: bool = True,
    ) -> None:
        self.server = server
        self._initial_window_size = initial_window_size
        self._auto_ack_flow = auto_ack_flow
        self.h2 = h2.connection.H2Connection(
            h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        )
        self.requests: dict[int, MockRequest] = {}
        self.transport: asyncio.Transport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast(asyncio.Transport, transport)
        self.server.connections.append(self)
        self.h2.initiate_connection()
        if self._initial_window_size is not None:
            self.h2.update_settings(
                {
                    h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: self._initial_window_size
                }
            )
        self.flush()

    def open_window(self, increment: int, stream_id: int | None = None) -> None:
        self.h2.increment_flow_control_window(increment, stream_id=stream_id)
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
                if self._auto_ack_flow:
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
    def __init__(
        self,
        *,
        ssl_context: ssl.SSLContext | None = None,
        initial_window_size: int | None = None,
        auto_ack_flow: bool = True,
    ) -> None:
        self.requests: asyncio.Queue[MockRequest] = asyncio.Queue()
        self.connections: list[_Connection] = []
        self._ssl_context = ssl_context
        self._initial_window_size = initial_window_size
        self._auto_ack_flow = auto_ack_flow
        self._server: asyncio.Server | None = None
        self.port = 0

    async def __aenter__(self) -> MockServer:
        self._server = await asyncio.get_running_loop().create_server(
            lambda: _Connection(
                self,
                initial_window_size=self._initial_window_size,
                auto_ack_flow=self._auto_ack_flow,
            ),
            "127.0.0.1",
            0,
            ssl=self._ssl_context,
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


# Minimal P-256 (secp256r1) self-signed localhost TLS cert/key generator
# using only the Python standard library so TLS tests run on every platform.
_P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_P256_A = _P256_P - 3
_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_P256_G = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)


def _ec_add(
    p1: tuple[int, int] | None, p2: tuple[int, int] | None
) -> tuple[int, int] | None:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % _P256_P == 0:
            return None
        lam = (3 * x1 * x1 + _P256_A) * pow(2 * y1, -1, _P256_P) % _P256_P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, _P256_P) % _P256_P
    x3 = (lam * lam - x1 - x2) % _P256_P
    return (x3, (lam * (x1 - x3) - y1) % _P256_P)


def _ec_mul(k: int, pt: tuple[int, int] = _P256_G) -> tuple[int, int]:
    result: tuple[int, int] | None = None
    addend: tuple[int, int] | None = pt
    while k:
        if k & 1:
            result = _ec_add(result, addend)
        addend = _ec_add(addend, addend)
        k >>= 1
    assert result is not None
    return result


def _der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _der_tlv(tag: int, val: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(val)) + val


def _der_int(v: int) -> bytes:
    b = v.to_bytes((v.bit_length() + 8) // 8, "big") if v else b"\x00"
    return _der_tlv(0x02, b)


def _der_seq(*items: bytes) -> bytes:
    return _der_tlv(0x30, b"".join(items))


def _der_oid(*arcs: int) -> bytes:
    out = bytearray([40 * arcs[0] + arcs[1]])
    for arc in arcs[2:]:
        chunks = [arc & 0x7F]
        arc >>= 7
        while arc:
            chunks.append(0x80 | (arc & 0x7F))
            arc >>= 7
        out.extend(reversed(chunks))
    return _der_tlv(0x06, bytes(out))


def make_localhost_tls_contexts(
    tmp_dir: pathlib.Path,
    *,
    server_alpn: list[str] | None = None,
) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """Build matched ``(server_ctx, client_ctx)`` for ``https://127.0.0.1``."""
    d = secrets.randbelow(_P256_N - 1) + 1
    qx, qy = _ec_mul(d)
    pub = b"\x04" + qx.to_bytes(32, "big") + qy.to_bytes(32, "big")
    oid_ec_pub = _der_oid(1, 2, 840, 10045, 2, 1)
    oid_p256 = _der_oid(1, 2, 840, 10045, 3, 1, 7)
    alg_sig = _der_seq(_der_oid(1, 2, 840, 10045, 4, 3, 2))
    name = _der_seq(
        _der_tlv(0x31, _der_seq(_der_oid(2, 5, 4, 3), _der_tlv(0x0C, b"127.0.0.1")))
    )
    validity = _der_seq(
        _der_tlv(0x17, b"200101000000Z"), _der_tlv(0x17, b"491231235959Z")
    )
    spki = _der_seq(_der_seq(oid_ec_pub, oid_p256), _der_tlv(0x03, b"\x00" + pub))
    san = _der_seq(_der_tlv(0x87, bytes([127, 0, 0, 1])), _der_tlv(0x82, b"localhost"))
    exts = _der_tlv(
        0xA3, _der_seq(_der_seq(_der_oid(2, 5, 29, 17), _der_tlv(0x04, san)))
    )
    tbs = _der_seq(
        _der_tlv(0xA0, _der_int(2)),
        _der_int(secrets.randbits(63) | 1),
        alg_sig,
        name,
        validity,
        name,
        spki,
        exts,
    )
    z = int.from_bytes(hashlib.sha256(tbs).digest(), "big")
    while True:
        k = secrets.randbelow(_P256_N - 1) + 1
        r = _ec_mul(k)[0] % _P256_N
        if r == 0:
            continue
        s = pow(k, -1, _P256_N) * (z + r * d) % _P256_N
        if s != 0:
            break
    cert_der = _der_seq(
        tbs, alg_sig, _der_tlv(0x03, b"\x00" + _der_seq(_der_int(r), _der_int(s)))
    )
    ec_priv = _der_seq(
        _der_int(1),
        _der_tlv(0x04, d.to_bytes(32, "big")),
        _der_tlv(0xA1, _der_tlv(0x03, b"\x00" + pub)),
    )
    key_der = _der_seq(
        _der_int(0), _der_seq(oid_ec_pub, oid_p256), _der_tlv(0x04, ec_priv)
    )

    def _pem(label: str, der: bytes) -> str:
        return (
            f"-----BEGIN {label}-----\n"
            f"{base64.encodebytes(der).decode('ascii')}"
            f"-----END {label}-----\n"
        )

    cert_path = tmp_dir / "localhost.crt"
    key_path = tmp_dir / "localhost.key"
    cert_path.write_text(_pem("CERTIFICATE", cert_der), encoding="ascii")
    key_path.write_text(_pem("PRIVATE KEY", key_der), encoding="ascii")

    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(str(cert_path), str(key_path))
    srv_ctx.set_alpn_protocols(["h2"] if server_alpn is None else server_alpn)

    cli_ctx = ssl.create_default_context(cafile=str(cert_path))
    cli_ctx.set_alpn_protocols(["h2"])
    return srv_ctx, cli_ctx
