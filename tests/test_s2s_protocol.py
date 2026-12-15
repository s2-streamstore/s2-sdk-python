import os

import pytest

from s2_sdk import ProtocolError, ServerError
from s2_sdk._s2s._protocol import (
    MAX_MESSAGE_LEN,
    Message,
    MessageDecoder,
    deframe_message,
    frame_message,
    maybe_compress,
)
from s2_sdk._types import Compression


class TestMessageFraming:
    def test_frame_and_deframe_no_compression(self):
        body = b"hello world"
        data = frame_message(
            Message(body, terminal=False, compression=Compression.NONE)
        )
        msg = deframe_message(data)

        assert msg.body == body
        assert msg.terminal is False
        assert msg.compression == Compression.NONE

    def test_frame_and_deframe_with_zstd(self):
        body = b"hello world" * 100
        compressed, comp = maybe_compress(body, Compression.ZSTD)
        data = frame_message(Message(compressed, terminal=False, compression=comp))
        msg = deframe_message(data)

        # deframe_message returns the raw (still-compressed) body
        assert msg.compression == Compression.ZSTD
        assert msg.terminal is False
        from s2_sdk._compression import decompress

        assert decompress(msg.body, msg.compression) == body

    def test_terminal_message(self):
        body = b"\x00\x00some error"
        data = frame_message(Message(body, terminal=True, compression=Compression.NONE))
        msg = deframe_message(data)

        assert msg.terminal is True
        # Terminal messages are not decompressed
        assert msg.body == body

    def test_reconnect_advice(self):
        data = frame_message(
            Message(
                b"hello",
                terminal=False,
                compression=Compression.NONE,
                reconnect_advised=True,
            )
        )
        msg = deframe_message(data)

        assert msg.reconnect_advised is True

    def test_message_length_encoding(self):
        # Verify 3-byte length prefix covers flag + body
        body = b"x" * 256
        data = frame_message(
            Message(body, terminal=False, compression=Compression.NONE)
        )

        # First 3 bytes are length (big-endian), includes 1 byte flag + body
        length = int.from_bytes(data[0:3], "big")
        assert length == 257  # 1 (flag) + 256 (body)

    def test_empty_body(self):
        data = frame_message(Message(b"", terminal=False, compression=Compression.NONE))
        msg = deframe_message(data)

        assert msg.body == b""
        assert msg.terminal is False

    def test_message_too_short(self):
        with pytest.raises(ProtocolError):
            deframe_message(b"\x00\x00")


class TestMaybeCompress:
    def test_below_threshold(self):
        body = b"small"
        compressed, comp_code = maybe_compress(body, Compression.ZSTD)
        assert compressed == body
        assert comp_code == Compression.NONE

    def test_above_threshold(self):
        body = b"x" * 2048
        compressed, comp_code = maybe_compress(body, Compression.ZSTD)
        assert comp_code == Compression.ZSTD
        assert len(compressed) < len(body)

    @pytest.mark.rule("C6")
    @pytest.mark.parametrize("compression", [Compression.ZSTD, Compression.GZIP])
    def test_incompressible_payload_is_sent_uncompressed(self, compression):
        body = os.urandom(4096)
        assert maybe_compress(body, compression) == (body, Compression.NONE)

    def test_no_compression_requested(self):
        body = b"x" * 2048
        compressed, comp_code = maybe_compress(body, compression=Compression.NONE)
        assert compressed == body
        assert comp_code == Compression.NONE


class TestMessageDecoder:
    def test_single_chunk_single_message(self):
        dec = MessageDecoder(Compression.NONE)
        frame = frame_message(Message(b"hello", False, Compression.NONE))
        dec.feed(b"")
        assert not dec.has_partial and dec.buffered_bytes == 0

        dec.feed(frame)
        assert dec.has_partial and dec.has_message
        assert dec.buffered_bytes == len(frame)
        msg = dec.next()
        assert msg == Message(b"hello", False, Compression.NONE, False)
        assert not dec.has_partial and not dec.has_message
        assert dec.buffered_bytes == 0
        assert dec.next() is None

    def test_single_chunk_multiple_messages_and_trailing_partial(self):
        dec = MessageDecoder(Compression.NONE)
        f1 = frame_message(Message(b"one", False, Compression.NONE))
        f2 = frame_message(Message(b"two", False, Compression.NONE, True))
        f3 = frame_message(Message(b"three", False, Compression.NONE))

        dec.feed(f1 + f2 + f3[:5])
        assert dec.has_message
        assert dec.next() == Message(b"one", False, Compression.NONE, False)
        assert dec.has_message
        assert dec.next() == Message(b"two", False, Compression.NONE, True)
        assert dec.has_partial and not dec.has_message
        assert dec.buffered_bytes == 5
        assert dec.next() is None

        # Empty feed preserves partial state; remaining bytes transition cleanly.
        dec.feed(b"")
        assert dec.buffered_bytes == 5
        dec.feed(f3[5:])
        assert dec.has_message
        assert dec.next() == Message(b"three", False, Compression.NONE, False)
        assert not dec.has_partial and dec.buffered_bytes == 0

    def test_bytearray_chunk_produces_bytes_body(self):
        dec = MessageDecoder(Compression.NONE)
        frame = bytearray(frame_message(Message(b"payload", False, Compression.NONE)))
        dec.feed(frame)  # type: ignore[arg-type]
        msg = dec.next()
        assert msg is not None
        assert type(msg.body) is bytes
        assert msg.body == b"payload"

    def test_compressed_and_terminal_on_fast_path(self):
        body = b"compressible " * 200
        compressed, comp = maybe_compress(body, Compression.ZSTD)
        assert comp == Compression.ZSTD
        dec = MessageDecoder(Compression.ZSTD)
        dec.feed(frame_message(Message(compressed, False, comp)))
        msg = dec.next()
        assert msg == Message(body, False, Compression.NONE, False)

        err_body = (503).to_bytes(2, "big") + b'{"code":"unavailable","message":"busy"}'
        dec.feed(frame_message(Message(err_body, True, Compression.NONE)))
        with pytest.raises(ServerError) as exc:
            dec.next()
        assert exc.value.status == 503

    @pytest.mark.parametrize("bad_len", [0, MAX_MESSAGE_LEN + 1])
    def test_invalid_length_reported_by_has_message_and_next(self, bad_len: int):
        header = bad_len.to_bytes(3, "big")
        # Single-chunk path
        dec1 = MessageDecoder(Compression.NONE)
        dec1.feed(header)
        assert dec1.has_message
        with pytest.raises(ProtocolError):
            dec1.next()

        # Multi-chunk (_buf) path
        dec2 = MessageDecoder(Compression.NONE)
        dec2.feed(header[:1])
        assert not dec2.has_message
        dec2.feed(header[1:])
        assert dec2.has_message
        with pytest.raises(ProtocolError):
            dec2.next()
