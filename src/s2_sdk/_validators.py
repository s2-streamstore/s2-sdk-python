import base64
import functools
import re
from collections.abc import Sequence
from inspect import iscoroutinefunction

from s2_sdk._batching import validate_fencing_token, validate_record_shape
from s2_sdk._exceptions import ValidationError
from s2_sdk._types import (
    _U64_MAX,
    ONE_MIB,
    AppendInput,
    AppendRecord,
    AppendRetryPolicy,
    Compression,
    Endpoints,
    ReadRetryPolicy,
    Retry,
    Timeout,
    Timing,
    _check_duration,
    _check_int,
)

_BASIN_NAME_REGEX = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")


def _plain_str(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value if type(value) is str else str.__str__(value)


def validate_basin(name: str) -> str:
    plain = _plain_str(name)
    if (
        plain is not None
        and (8 <= len(plain) <= 48)
        and _BASIN_NAME_REGEX.fullmatch(plain)
    ):
        return plain
    raise ValidationError(f"Invalid basin name: {name}")


def validate_location(name: str) -> None:
    if isinstance(name, str) and 1 <= len(name) <= 64:
        return
    raise ValidationError(f"Invalid location name: {name}")


def validate_stream(name: str) -> str:
    plain = _plain_str(name)
    if plain is not None and 1 <= len(plain.encode()) <= 512 and "\0" not in plain:
        return plain
    raise ValidationError(f"Invalid stream name: {name!r}")


_ACCESS_TOKEN_REGEX = re.compile(
    r"[\x21-\x7e\x80-\xff](?:[\t\x20-\x7e\x80-\xff]*[\x21-\x7e\x80-\xff])?"
)


def validate_access_token(token: str) -> str:
    """Validate and snapshot an access token for use in an HTTP header."""
    plain = _plain_str(token)
    if plain is not None and _ACCESS_TOKEN_REGEX.fullmatch(plain):
        return plain
    # The token itself is a secret, so it is not echoed.
    raise ValidationError(
        "Access token must be non-empty and contain only characters valid in an "
        "HTTP header value"
    )


def validate_access_token_id(id: str) -> None:
    if isinstance(id, str) and 1 <= len(id.encode()) <= 96 and "\0" not in id:
        return
    raise ValidationError(f"Invalid access token ID: {id!r}")


def validate_max_unacked(
    max_bytes: int, lo: int = ONE_MIB, lo_reason: str = ""
) -> None:
    _check_int("max_unacked_bytes", max_bytes)
    if max_bytes < max(lo, ONE_MIB):
        reason = f" ({lo_reason})" if lo_reason and lo > ONE_MIB else ""
        raise ValidationError(
            f"max_unacked_bytes must be at least {max(lo, ONE_MIB)}{reason}, "
            f"got {max_bytes}"
        )


def validate_endpoints(endpoints: Endpoints) -> None:
    if not isinstance(endpoints, Endpoints):
        raise ValidationError(
            f"endpoints must be an Endpoints, got {type(endpoints).__name__}"
        )


def validate_timeout(timeout: Timeout) -> None:
    if not isinstance(timeout, Timeout):
        raise ValidationError(
            f"timeout must be a Timeout, got {type(timeout).__name__}"
        )
    _check_duration("Timeout.request", timeout.request, positive=True)
    _check_duration("Timeout.connection", timeout.connection, positive=True)


def validate_compression(compression: object) -> None:
    if not isinstance(compression, Compression):
        raise ValidationError(
            f"compression must be a Compression enum value, got {compression!r}"
        )


def validate_read_retry_policy(retry_policy: object) -> None:
    if not isinstance(retry_policy, ReadRetryPolicy):
        raise ValidationError(
            f"retry_policy must be a ReadRetryPolicy enum value, got {retry_policy!r}"
        )


def _validate_callback(name: str, callback: object) -> None:
    if callback is None:
        return
    if not callable(callback):
        raise ValidationError(f"{name} must be callable")
    target: object = callback
    while isinstance(target, functools.partial):
        target = target.func
    if iscoroutinefunction(target) or iscoroutinefunction(
        getattr(target, "__call__", None)
    ):
        raise ValidationError(
            f"{name} must be a plain function, not a coroutine function"
        )


def validate_retry(retry: Retry) -> None:
    if not isinstance(retry, Retry):
        raise ValidationError(f"retry must be a Retry, got {type(retry).__name__}")
    _check_int("Retry.max_attempts", retry.max_attempts, lo=1)
    _check_duration("Retry.min_base_delay", retry.min_base_delay)
    _check_duration("Retry.max_base_delay", retry.max_base_delay)
    if retry.min_base_delay > retry.max_base_delay:
        raise ValidationError(
            "Retry.min_base_delay must not exceed Retry.max_base_delay"
        )
    if not isinstance(retry.append_retry_policy, AppendRetryPolicy):
        raise ValidationError(
            "Retry.append_retry_policy must be an AppendRetryPolicy enum value, "
            f"got {retry.append_retry_policy!r}"
        )
    _validate_callback("Retry.on_retry", retry.on_retry)


def validate_timing(timing: Timing) -> None:
    if not isinstance(timing, Timing):
        raise ValidationError(f"timing must be a Timing, got {type(timing).__name__}")
    _validate_callback("Timing.on_append", timing.on_append)
    _validate_callback("Timing.on_read", timing.on_read)


def validate_append_input_and_meter(inp: AppendInput) -> int:
    if type(inp) is not AppendInput and not isinstance(inp, AppendInput):
        raise ValidationError(f"inp must be an AppendInput, got {type(inp).__name__}")
    records = inp.records
    if type(records) is not list and (
        not isinstance(records, Sequence)
        or isinstance(records, (str, bytes, bytearray))
    ):
        raise ValidationError(
            f"AppendInput.records must be a sequence of AppendRecord, got {type(records).__name__}"
        )
    num_records = len(records)
    if not (1 <= num_records <= 1000):
        raise ValidationError(
            f"Invalid append input: num_records={num_records}, metered_bytes=0"
        )
    num_bytes = 0
    for record in records:
        if type(record) is not AppendRecord and not isinstance(record, AppendRecord):
            validate_record_shape(record)
        body = record.body
        if type(body) is not bytes and not isinstance(body, (bytes, bytearray)):
            validate_record_shape(record)
        headers = record.headers
        if not headers:
            if type(headers) is not list:
                validate_record_shape(record)
            num_bytes += 8 + len(body)
        else:
            if type(headers) is not list:
                validate_record_shape(record)
            hbytes = 8 + 2 * len(headers) + len(body)
            for item in headers:
                if (
                    type(item) is not tuple
                    or len(item) != 2
                    or (
                        type(item[0]) is not bytes
                        and not isinstance(item[0], (bytes, bytearray))
                    )
                    or (
                        type(item[1]) is not bytes
                        and not isinstance(item[1], (bytes, bytearray))
                    )
                ):
                    validate_record_shape(record)
                hbytes += len(item[0]) + len(item[1])
            num_bytes += hbytes
        ts = record.timestamp
        if ts is not None and not (type(ts) is int and 0 <= ts <= _U64_MAX):
            _check_int("record timestamp", ts)
    if num_bytes > ONE_MIB:
        raise ValidationError(
            f"Invalid append input: num_records={num_records}, metered_bytes={num_bytes}"
        )
    if inp.fencing_token is not None:
        validate_fencing_token(inp.fencing_token)
    match_seq_num = inp.match_seq_num
    if match_seq_num is not None and not (
        type(match_seq_num) is int and 0 <= match_seq_num <= _U64_MAX - num_records
    ):
        # The last record of the batch must still have a representable seq num.
        _check_int("match_seq_num", match_seq_num, hi=_U64_MAX - num_records)
    return num_bytes


def validate_append_input(inp: AppendInput, num_bytes: int) -> None:
    records = inp.records
    num_records = len(records)
    if not (1 <= num_records <= 1000 and num_bytes <= ONE_MIB):
        raise ValidationError(
            f"Invalid append input: num_records={num_records}, metered_bytes={num_bytes}"
        )
    if inp.fencing_token is not None:
        validate_fencing_token(inp.fencing_token)
    for record in records:
        ts = record.timestamp
        if ts is not None and not (type(ts) is int and 0 <= ts <= _U64_MAX):
            _check_int("record timestamp", ts)
    match_seq_num = inp.match_seq_num
    if match_seq_num is not None and not (
        type(match_seq_num) is int and 0 <= match_seq_num <= _U64_MAX - num_records
    ):
        # The last record of the batch must still have a representable seq num.
        _check_int("match_seq_num", match_seq_num, hi=_U64_MAX - num_records)


def encryption_key_header(key: bytes | str) -> str:
    """The ``s2-encryption-key`` value for a raw key or its standard base64 text."""
    if isinstance(key, str):
        text = key.strip()
        try:
            key = base64.b64decode(text, validate=True)
        except Exception:
            raise ValidationError(
                "encryption_key given as str must be standard base64"
            ) from None
    elif not isinstance(key, (bytes, bytearray)):
        raise ValidationError("encryption_key must be bytes or standard base64 str")
    if len(key) == 0:
        raise ValidationError("encryption_key must not be empty")
    return base64.b64encode(key).decode()
