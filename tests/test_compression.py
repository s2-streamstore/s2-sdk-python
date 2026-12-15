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
