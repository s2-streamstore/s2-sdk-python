import gzip
import threading
import zlib

import zstandard

from s2_sdk._types import Compression

# RFC 9659 / Go SDK 8 MiB ceiling for zstd decompression windows.
_MAX_ZSTD_WINDOW_SIZE = 8 * 1024 * 1024

# python-zstandard compressor/decompressor contexts wrap C ZSTD_CCtx/ZSTD_DCtx
# and are not thread-safe; keep one per thread (C11).
_zstd_local = threading.local()


def _get_zstd_compressor() -> zstandard.ZstdCompressor:
    cctx: zstandard.ZstdCompressor | None = getattr(_zstd_local, "cctx", None)
    if cctx is None:
        cctx = zstandard.ZstdCompressor()
        _zstd_local.cctx = cctx
    return cctx


def _get_zstd_decompressor() -> zstandard.ZstdDecompressor:
    dctx: zstandard.ZstdDecompressor | None = getattr(_zstd_local, "dctx", None)
    if dctx is None:
        dctx = zstandard.ZstdDecompressor(max_window_size=_MAX_ZSTD_WINDOW_SIZE)
        _zstd_local.dctx = dctx
    return dctx


def compress(data: bytes, compression: Compression) -> bytes:
    match compression:
        case Compression.ZSTD:
            return _get_zstd_compressor().compress(data)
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
            if not data:
                raise ValueError("invalid zstd data: empty payload")
            # stream_reader handles frames without content size in header.
            try:
                with _get_zstd_decompressor().stream_reader(
                    data, read_across_frames=True
                ) as reader:
                    out = reader.read(read_size)
            except zstandard.ZstdError as e:
                raise ValueError(f"invalid zstd data: {e}") from e
        case Compression.GZIP:
            if not data:
                raise ValueError("invalid gzip data: empty payload")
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
