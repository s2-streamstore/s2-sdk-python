"""S2S message framing protocol.

Message layout: [3 bytes: length] [1 byte: flag] [N bytes: body]
  The 3-byte length covers flag + body (i.e. everything after the length prefix).
Flag byte: [T][CC][A][RRRR]
  T  = terminal (1 = last message)
  CC = compression (00=none, 01=zstd, 10=gzip)
  A  = reconnect advised
  R  = reserved
Terminal body: [2 bytes: status code big-endian] [JSON error]
"""

from collections.abc import AsyncIterator
from typing import NamedTuple, Never

from s2_sdk._compression import compress, decompress
from s2_sdk._exceptions import ConnectionLostError, ProtocolError, server_error
from s2_sdk._types import Compression


class Message(NamedTuple):
    body: bytes
    terminal: bool
    compression: Compression
    reconnect_advised: bool = False


# Compression threshold (1 KiB)
COMPRESSION_THRESHOLD = 1024

# Flag byte: [T][CC][A][RRRR]
_TERMINAL_BIT = 0b1000_0000
_COMPRESSION_MASK = 0b0110_0000
_COMPRESSION_SHIFT = 5
_RECONNECT_ADVISED_BIT = 0b0001_0000

# Length of the flag field in bytes
_FLAG_LEN = 1

# Largest message length (flag + body): 2.5 MiB
MAX_MESSAGE_LEN = 5 * 1024 * 1024 // 2
# Largest decompressed body
_MAX_BODY_LEN = MAX_MESSAGE_LEN - _FLAG_LEN

# Wire codes for compression in the flag byte
_COMPRESSION_CODE = {
    Compression.NONE: 0,
    Compression.ZSTD: 1,
    Compression.GZIP: 2,
}

_COMPRESSION_FROM_CODE = {v: k for k, v in _COMPRESSION_CODE.items()}


def frame_message(msg: Message) -> bytes:
    msg_len = _FLAG_LEN + len(msg.body)
    flag = 0
    if msg.terminal:
        flag |= _TERMINAL_BIT
    flag |= (_COMPRESSION_CODE[msg.compression] & 0x3) << _COMPRESSION_SHIFT
    if msg.reconnect_advised:
        flag |= _RECONNECT_ADVISED_BIT

    return (((msg_len & 0xFFFFFF) << 8) | flag).to_bytes(4, "big") + msg.body


def _parse_flag(flag: int) -> tuple[bool, Compression, bool]:
    """A message's flag byte as (terminal, compression, reconnect advised)."""
    terminal = bool(flag & _TERMINAL_BIT)
    code = (flag & _COMPRESSION_MASK) >> _COMPRESSION_SHIFT
    # The other flag bits mean nothing on a terminal message.
    compression = Compression.NONE if terminal else _COMPRESSION_FROM_CODE.get(code)
    if compression is None:
        raise ProtocolError(f"Session message has unknown compression {code}")
    return terminal, compression, not terminal and bool(flag & _RECONNECT_ADVISED_BIT)


def deframe_message(data: bytes) -> Message:
    if len(data) < 4:
        raise ProtocolError("Session message is shorter than its header")

    msg_len = int.from_bytes(data[0:3], "big")  # flag + body
    if not _FLAG_LEN <= msg_len <= MAX_MESSAGE_LEN:
        raise ProtocolError(f"Session message has invalid length {msg_len}")
    terminal, compression, reconnect_advised = _parse_flag(data[3])

    body_len = msg_len - _FLAG_LEN
    body = data[4 : 4 + body_len]
    if len(body) < body_len:
        raise ProtocolError("Session message is shorter than its length prefix")

    return Message(body, terminal, compression, reconnect_advised)


class MessageDecoder:
    """Incrementally decodes a session response body into messages."""

    __slots__ = ("_accept", "_buf", "_chunk", "_pos")

    def __init__(self, accept: Compression | None = None) -> None:
        self._buf = bytearray()
        # Fast path when buffered unread bytes all belong to a single bytes chunk:
        # invariant: either _chunk is None, or _buf is empty and _pos < len(_chunk).
        self._chunk: bytes | None = None
        self._pos = 0
        # The compression the session asked for; None accepts any.
        self._accept = accept

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self._chunk is None and not self._buf and type(chunk) is bytes:
            self._chunk = chunk
            self._pos = 0
            return
        if self._chunk is not None:
            self._buf.extend(memoryview(self._chunk)[self._pos :])
            self._chunk = None
            self._pos = 0
        self._buf.extend(chunk)

    @property
    def buffered_bytes(self) -> int:
        """Number of unread bytes currently buffered."""
        if self._chunk is not None:
            return len(self._chunk) - self._pos
        return len(self._buf)

    @property
    def has_partial(self) -> bool:
        """Whether bytes of an incomplete message are buffered."""
        return self._chunk is not None or bool(self._buf)

    @property
    def has_message(self) -> bool:
        """Whether :meth:`next` would return a message or raise."""
        chunk = self._chunk
        if chunk is not None:
            pos = self._pos
            avail = len(chunk) - pos
            if avail < 3:
                return False
            msg_len = (chunk[pos] << 16) | (chunk[pos + 1] << 8) | chunk[pos + 2]
            return (
                msg_len < _FLAG_LEN or msg_len > MAX_MESSAGE_LEN or avail >= 3 + msg_len
            )
        buf = self._buf
        if len(buf) < 3:
            return False
        msg_len = (buf[0] << 16) | (buf[1] << 8) | buf[2]
        return (
            msg_len < _FLAG_LEN or msg_len > MAX_MESSAGE_LEN or len(buf) >= 3 + msg_len
        )

    def next(self) -> Message | None:
        """The next complete message, decompressed, or ``None`` if more bytes
        are needed. Raises the ``ServerError`` carried by a terminal message."""
        chunk = self._chunk
        if chunk is not None:
            pos = self._pos
            avail = len(chunk) - pos
            if avail < 3:
                return None
            msg_len = (chunk[pos] << 16) | (chunk[pos + 1] << 8) | chunk[pos + 2]
            if not _FLAG_LEN <= msg_len <= MAX_MESSAGE_LEN:
                raise ProtocolError(f"Session message has invalid length {msg_len}")
            frame_len = 3 + msg_len
            if avail < frame_len:
                return None
            flag = chunk[pos + 3]
            end = pos + frame_len
            body = chunk[pos + 4 : end]
            if end == len(chunk):
                self._chunk = None
                self._pos = 0
            else:
                self._pos = end
        else:
            buf = self._buf
            buf_len = len(buf)
            if buf_len < 3:
                return None
            msg_len = (buf[0] << 16) | (buf[1] << 8) | buf[2]
            if not _FLAG_LEN <= msg_len <= MAX_MESSAGE_LEN:
                raise ProtocolError(f"Session message has invalid length {msg_len}")
            frame_len = 3 + msg_len
            if buf_len < frame_len:
                return None
            flag = buf[3]
            # One copy of the body, however large the message is.
            with memoryview(buf) as view:
                body = bytes(view[4:frame_len])
            if buf_len == frame_len:
                # Usually nothing follows the message, and a new buffer costs less
                # than moving the old one's contents.
                self._buf = bytearray()
            else:
                del buf[:frame_len]

        if flag == 0:
            return Message(body, False, Compression.NONE, False)

        terminal, compression, reconnect_advised = _parse_flag(flag)
        if terminal:
            _handle_terminal(body)

        if compression != Compression.NONE:
            if self._accept is not None and compression != self._accept:
                raise ProtocolError(
                    f"Session message has unexpected compression {compression.value}"
                )
            try:
                body = decompress(body, compression, _MAX_BODY_LEN)
            except ValueError as e:
                raise ProtocolError(f"Session message: {e}") from e

        return Message(
            body,
            terminal=False,
            compression=Compression.NONE,
            reconnect_advised=reconnect_advised,
        )


async def read_messages(
    byte_stream: AsyncIterator[bytes],
    accept: Compression | None = None,
) -> AsyncIterator[Message]:
    """Yield a session's messages, decompressed.

    Ends when the byte stream ends between messages. Raises the ``ServerError``
    carried by a terminal message.
    """
    decoder = MessageDecoder(accept)
    while True:
        try:
            chunk = await byte_stream.__anext__()
        except StopAsyncIteration:
            if decoder.has_partial:
                raise ConnectionLostError("Session ended inside a message")
            return

        decoder.feed(chunk)
        while (message := decoder.next()) is not None:
            yield message


def maybe_compress(body: bytes, compression: Compression) -> tuple[bytes, Compression]:
    if len(body) >= COMPRESSION_THRESHOLD and compression != Compression.NONE:
        compressed = compress(body, compression)
        # Compressing must never push a message past the wire limit, and is
        # pointless when it does not shrink the payload.
        if len(compressed) < len(body):
            return compressed, compression
    return body, Compression.NONE


def _handle_terminal(body: bytes) -> Never:
    """Raise the error carried by a terminal message: a status and an error body."""
    if len(body) < 2:
        raise ProtocolError("Session terminal message has no status")
    status = int.from_bytes(body[0:2], "big")
    if not 300 <= status <= 599:
        raise ProtocolError(f"Session terminal message has invalid status {status}")
    raise server_error(status, body[2:])
