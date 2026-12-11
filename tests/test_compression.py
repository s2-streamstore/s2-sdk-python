import pytest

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
