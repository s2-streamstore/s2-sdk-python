from concurrent.futures import ThreadPoolExecutor

import pytest
import zstandard

from s2_sdk._compression import compress, decompress
from s2_sdk._types import Compression


class TestCompression:
    def test_zstd_roundtrip(self):
        data = b"hello world" * 100
        compressed = compress(data, Compression.ZSTD)
        assert compressed != data
        decompressed = decompress(compressed, Compression.ZSTD)
        assert decompressed == data

    def test_gzip_roundtrip(self):
        data = b"hello world" * 100
        compressed = compress(data, Compression.GZIP)
        assert compressed != data
        decompressed = decompress(compressed, Compression.GZIP)
        assert decompressed == data

    @pytest.mark.parametrize("compression", [Compression.GZIP, Compression.ZSTD])
    def test_bounded_decompress_reads_every_member(self, compression: Compression):
        data = compress(b"hello ", compression) + compress(b"world", compression)
        assert decompress(data, compression, 11) == b"hello world"
        with pytest.raises(ValueError):
            decompress(data, compression, 10)

    def test_bounded_decompress_rejects_truncated_gzip(self):
        data = compress(b"hello world", Compression.GZIP)
        with pytest.raises(ValueError):
            decompress(data[:-8], Compression.GZIP, 100)

    def test_decompress_rejects_truncated_zstd(self):
        import io

        data = compress(b"hello world " * 500, Compression.ZSTD)
        for cut in (1, 2, 5, 10, len(data) - 1):
            with pytest.raises(ValueError):
                decompress(data[:-cut], Compression.ZSTD, 100_000)
            with pytest.raises(ValueError):
                decompress(data[:-cut], Compression.ZSTD)

        # Streaming frame (no content size in header) truncated by 1 byte.
        buf = io.BytesIO()
        with zstandard.ZstdCompressor().stream_writer(buf, closefd=False) as w:
            w.write(b"hello world " * 500)
        stream_frame = buf.getvalue()
        assert (
            decompress(stream_frame, Compression.ZSTD, 100_000) == b"hello world " * 500
        )
        with pytest.raises(ValueError):
            decompress(stream_frame[:-1], Compression.ZSTD, 100_000)

        # Multi-frame payload with truncated second frame or trailing garbage.
        part1 = compress(b"part1", Compression.ZSTD)
        part2 = compress(b"part2", Compression.ZSTD)
        with pytest.raises(ValueError):
            decompress(part1 + part2[:-1], Compression.ZSTD, 100_000)
        with pytest.raises(ValueError):
            decompress(part1 + b"junk", Compression.ZSTD, 100_000)

        # Streaming zip-bomb without content size in header still enforces max_size.
        bomb_buf = io.BytesIO()
        with zstandard.ZstdCompressor().stream_writer(bomb_buf, closefd=False) as w:
            w.write(b"\x00" * (2 * 1024 * 1024))
        with pytest.raises(ValueError):
            decompress(bomb_buf.getvalue(), Compression.ZSTD, 64 * 1024)

    def test_zstd_multiframe_zero_and_unknown_first_frames(self):
        import io

        def stream_compress(payload: bytes) -> bytes:
            buf = io.BytesIO()
            with zstandard.ZstdCompressor().stream_writer(buf, closefd=False) as w:
                w.write(payload)
            return buf.getvalue()

        empty_known = compress(b"", Compression.ZSTD)
        empty_unknown = stream_compress(b"")
        u1 = stream_compress(b"first ")
        u2 = stream_compress(b"second")
        known_second = compress(b"records", Compression.ZSTD)

        # Declared-empty first frame followed by valid second frame or bad trailing bytes.
        assert (
            decompress(empty_known + known_second, Compression.ZSTD, 1024) == b"records"
        )
        assert decompress(empty_known + known_second, Compression.ZSTD) == b"records"
        assert decompress(empty_known + u2, Compression.ZSTD, 1024) == b"second"
        with pytest.raises(ValueError):
            decompress(empty_known + b"junk", Compression.ZSTD, 1024)
        with pytest.raises(ValueError):
            decompress(empty_known + b"junk", Compression.ZSTD)
        with pytest.raises(ValueError):
            decompress(empty_known + known_second[:-1], Compression.ZSTD, 1024)
        with pytest.raises(ValueError):
            decompress(empty_known[:-1], Compression.ZSTD, 1024)
        with pytest.raises(ValueError):
            decompress(empty_known + known_second, Compression.ZSTD, 3)

        # Unknown-size first frame (decoding below max_size) followed by second frame or bad trailing bytes.
        assert decompress(u1 + u2, Compression.ZSTD, 1024) == b"first second"
        assert decompress(u1 + u2, Compression.ZSTD) == b"first second"
        assert decompress(u1 + known_second, Compression.ZSTD, 1024) == b"first records"
        assert decompress(empty_unknown + u2, Compression.ZSTD, 1024) == b"second"
        with pytest.raises(ValueError):
            decompress(u1 + b"junk", Compression.ZSTD, 1024)
        with pytest.raises(ValueError):
            decompress(u1 + b"junk", Compression.ZSTD)
        with pytest.raises(ValueError):
            decompress(u1 + u2[:-1], Compression.ZSTD, 1024)
        with pytest.raises(ValueError):
            decompress(empty_unknown + b"junk", Compression.ZSTD, 1024)
        with pytest.raises(ValueError):
            decompress(u1 + u2, Compression.ZSTD, len(b"first "))

    def test_none_passthrough(self):
        data = b"hello world"
        assert compress(data, Compression.NONE) == data
        assert decompress(data, Compression.NONE) == data

    def test_zstd_compresses(self):
        data = b"aaaa" * 1000
        compressed = compress(data, Compression.ZSTD)
        assert len(compressed) < len(data)

    def test_gzip_compresses(self):
        data = b"aaaa" * 1000
        compressed = compress(data, Compression.GZIP)
        assert len(compressed) < len(data)

    @pytest.mark.parametrize("compression", [Compression.GZIP, Compression.ZSTD])
    def test_decompress_rejects_empty_wire_payload(self, compression: Compression):
        # Empty wire payload is invalid; a valid compressed empty stream succeeds.
        with pytest.raises(ValueError):
            decompress(b"", compression)
        with pytest.raises(ValueError):
            decompress(b"", compression, 1024)
        assert decompress(compress(b"", compression), compression, 1024) == b""

    def test_zstd_rejects_window_larger_than_8_mib(self):
        params = zstandard.ZstdCompressionParameters(window_log=24)  # 16 MiB
        payload = zstandard.ZstdCompressor(compression_params=params).compress(
            b"a" * (9 * 1024 * 1024)
        )
        with pytest.raises(ValueError):
            decompress(payload, Compression.ZSTD)

    def test_zstd_is_thread_safe(self):
        def worker(i: int) -> None:
            data = f"thread-{i}-".encode() * 500
            for _ in range(25):
                compressed = compress(data, Compression.ZSTD)
                assert decompress(compressed, Compression.ZSTD) == data

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(8)))
