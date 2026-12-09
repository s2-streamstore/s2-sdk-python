import base64
import re

from s2_sdk._exceptions import ValidationError
from s2_sdk._types import (
    _U64_MAX,
    ONE_MIB,
    AppendInput,
    Retry,
    Timeout,
    _check_duration,
    _check_int,
)

_BASIN_NAME_REGEX = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")


def validate_basin(name: str) -> None:
    if (
        isinstance(name, str)
        and (8 <= len(name) <= 48)
        and _BASIN_NAME_REGEX.match(name)
    ):
        return
    raise ValidationError(f"Invalid basin name: {name}")


def validate_location(name: str) -> None:
    if isinstance(name, str) and 1 <= len(name) <= 64:
        return
    raise ValidationError(f"Invalid location name: {name}")


def validate_stream(name: str) -> None:
    if isinstance(name, str) and 1 <= len(name.encode()) <= 512 and "\0" not in name:
        return
    raise ValidationError(f"Invalid stream name: {name!r}")


_ACCESS_TOKEN_REGEX = re.compile(r"[\t\x20-\x7e\x80-\xff]+")


def validate_access_token(token: str) -> None:
    """The token must be usable as an HTTP header value."""
    if isinstance(token, str) and _ACCESS_TOKEN_REGEX.fullmatch(token):
        return
    # The token itself is a secret, so it is not echoed.
    raise ValidationError(
        "Access token must be non-empty and contain only characters valid in an "
        "HTTP header value"
    )


def validate_access_token_id(id: str) -> None:
    if isinstance(id, str) and 1 <= len(id.encode()) <= 96 and "\0" not in id:
        return
    raise ValidationError(f"Invalid access token ID: {id!r}")


def validate_max_unacked(max_bytes: int, lo: int = ONE_MIB) -> None:
    _check_int("max_unacked_bytes", max_bytes)
    if max_bytes < max(lo, ONE_MIB):
        raise ValidationError(
            f"max_unacked_bytes must be at least {max(lo, ONE_MIB)}, got {max_bytes}"
        )


def validate_fencing_token(token: str | None) -> None:
    if token is not None and len(token.encode()) > 36:
        raise ValidationError("Fencing token must not exceed 36 bytes")


def validate_batching(max_records: int, max_bytes: int) -> None:
    if not (1 <= max_records <= 1000):
        raise ValidationError(
            f"max_records must be between 1 and 1000, got {max_records}"
        )
    if not (8 <= max_bytes <= ONE_MIB):
        raise ValidationError(
            f"max_bytes must be between 8 and {ONE_MIB}, got {max_bytes}"
        )


def validate_timeout(timeout: Timeout) -> None:
    _check_duration("Timeout.request", timeout.request, positive=True)
    _check_duration("Timeout.connection", timeout.connection, positive=True)


def validate_retry(retry: Retry) -> None:
    _check_int("Retry.max_attempts", retry.max_attempts, lo=1)
    _check_duration("Retry.min_base_delay", retry.min_base_delay)
    _check_duration("Retry.max_base_delay", retry.max_base_delay)
    if retry.min_base_delay > retry.max_base_delay:
        raise ValidationError(
            "Retry.min_base_delay must not exceed Retry.max_base_delay"
        )


def validate_append_input(inp: AppendInput, num_bytes: int) -> None:
    num_records = len(inp.records)
    if not (1 <= num_records <= 1000 and num_bytes <= ONE_MIB):
        raise ValidationError(
            f"Invalid append input: num_records={num_records}, metered_bytes={num_bytes}"
        )
    validate_fencing_token(inp.fencing_token)
    for record in inp.records:
        if record.timestamp is not None:
            _check_int("record timestamp", record.timestamp)
    if inp.match_seq_num is not None:
        # The last record of the batch must still have a representable seq num.
        _check_int("match_seq_num", inp.match_seq_num, hi=_U64_MAX - num_records)


def validate_encryption_key(key: str) -> None:
    try:
        base64.b64decode(key, validate=True)
    except Exception:
        raise ValidationError("encryption_key must be a base64 encoded str")
