import gzip
import zlib

import zstandard

from s2_sdk._types import Compression

_zstd_compressor = zstandard.ZstdCompressor()
_zstd_dctx = zstandard.ZstdDecompressor()


def compress(data: bytes, compression: Compression) -> bytes:
    match compression:
        case Compression.ZSTD:
            return _zstd_compressor.compress(data)
        case Compression.GZIP:
            return gzip.compress(data)
        case _:
            return data


def _gunzip(data: bytes, read_size: int) -> bytes:
    """Every gzip member of ``data``, stopping once ``read_size`` bytes are out."""
    out = bytearray()
    while data and len(out) < read_size:
        member = zlib.decompressobj(wbits=31)
        out += member.decompress(data, read_size - len(out))
        if len(out) >= read_size:
            break
        if not member.eof:
            raise zlib.error("truncated gzip data")
        data = member.unused_data
    return bytes(out)


def decompress(
    data: bytes, compression: Compression, max_size: int | None = None
) -> bytes:
    """Decompress ``data``, raising ``ValueError`` if it does not decode or would
    decompress to more than ``max_size`` bytes."""
    read_size = -1 if max_size is None else max_size + 1
    match compression:
        case Compression.ZSTD:
            # stream_reader handles frames without content size in header.
            try:
                with _zstd_dctx.stream_reader(data, read_across_frames=True) as reader:
                    out = reader.read(read_size)
            except zstandard.ZstdError as e:
                raise ValueError(f"invalid zstd data: {e}") from e
        case Compression.GZIP:
            try:
                if max_size is None:
                    out = gzip.decompress(data)
                else:
                    out = _gunzip(data, read_size)
            except (OSError, EOFError, zlib.error) as e:
                raise ValueError(f"invalid gzip data: {e}") from e
        case _:
            return data
    if max_size is not None and len(out) > max_size:
        raise ValueError(f"decompressed size exceeds {max_size} bytes")
    return out
