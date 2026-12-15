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


def _unzstd(data: bytes, max_size: int | None) -> bytes:
    """Decompress one or more zstd frames, rejecting truncation and enforcing ``max_size``."""
    dctx = _get_zstd_decompressor()
    try:
        params = zstandard.get_frame_parameters(data)
    except zstandard.ZstdError as e:
        raise ValueError(f"invalid zstd data: {e}") from e
    if params.window_size > _MAX_ZSTD_WINDOW_SIZE:
        raise ValueError(
            f"invalid zstd data: window size {params.window_size} exceeds {_MAX_ZSTD_WINDOW_SIZE}"
        )
    fcs = params.content_size
    has_size = (
        fcs != zstandard.CONTENTSIZE_UNKNOWN and fcs != zstandard.CONTENTSIZE_ERROR
    )
    if max_size is not None and has_size and fcs > max_size:
        raise ValueError(f"decompressed size exceeds {max_size} bytes")

    # Fast single-frame path (handles both known and streaming content sizes
    # while rejecting truncated frames and enforcing max_size without OOM).
    if has_size:
        try:
            return dctx.decompress(data, allow_extra_data=False)
        except zstandard.ZstdError:
            pass
    elif max_size is not None:
        try:
            out = dctx.decompress(
                data,
                max_output_size=max(max_size, 1),
                allow_extra_data=False,
            )
        except zstandard.ZstdError:
            pass
        else:
            if len(out) > max_size:
                raise ValueError(f"decompressed size exceeds {max_size} bytes")
            return out

    # Multi-frame (or unknown-size without max_size, or corrupt/truncated):
    # first cap total output with stream_reader so a zip-bomb cannot OOM.
    if max_size is not None:
        try:
            with dctx.stream_reader(data, read_across_frames=True) as reader:
                probe = reader.read(max_size + 1)
        except zstandard.ZstdError as e:
            raise ValueError(f"invalid zstd data: {e}") from e
        if len(probe) > max_size:
            raise ValueError(f"decompressed size exceeds {max_size} bytes")

    # Decode frame-by-frame with decompressobj so every frame's EOF is verified
    # and truncated frames or trailing garbage fail loudly.
    out_buf = bytearray()
    rem = data
    while rem:
        dobj = dctx.decompressobj()
        try:
            chunk = dobj.decompress(rem)
        except zstandard.ZstdError as e:
            raise ValueError(f"invalid zstd data: {e}") from e
        if not dobj.eof:
            raise ValueError("invalid zstd data: truncated frame")
        out_buf.extend(chunk)
        if max_size is not None and len(out_buf) > max_size:
            raise ValueError(f"decompressed size exceeds {max_size} bytes")
        rem = dobj.unused_data
    return bytes(out_buf)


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
            out = _unzstd(data, max_size)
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
