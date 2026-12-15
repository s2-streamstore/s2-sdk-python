import pytest

from s2_sdk import AppendInput, AppendRecord, CommandRecord, ValidationError
from s2_sdk._types import metered_bytes
from s2_sdk._validators import (
    validate_access_token_id,
    validate_append_input,
    validate_location,
    validate_stream,
)


def test_append_record_batch_rejects_empty():
    with pytest.raises(ValidationError):
        validate_append_input(AppendInput([]), 0)


def test_append_record_batch_rejects_too_many_records():
    records = [AppendRecord(body=b"a") for _ in range(1001)]
    with pytest.raises(ValidationError):
        validate_append_input(AppendInput(records), metered_bytes(records))


def test_append_record_rejects_too_large():
    record = AppendRecord(body=b"a" * (1024 * 1024 + 1))
    with pytest.raises(ValidationError):
        validate_append_input(AppendInput([record]), metered_bytes([record]))


def test_fencing_token_rejects_too_long():
    with pytest.raises(ValidationError):
        CommandRecord.fence("a" * 37)


def test_location_accepts_name():
    validate_location("aws:us-east-1")


def test_location_rejects_empty():
    with pytest.raises(ValidationError):
        validate_location("")


def test_location_rejects_too_long():
    with pytest.raises(ValidationError):
        validate_location("a" * 65)


def test_stream_accepts_name():
    validate_stream("my/stream\tname \u00e9\U0001f600")


def test_stream_accepts_max_length():
    validate_stream("\u00e9" * 256)


def test_stream_rejects_empty():
    with pytest.raises(ValidationError):
        validate_stream("")


def test_stream_rejects_too_long():
    with pytest.raises(ValidationError):
        validate_stream("\u00e9" * 257)


def test_stream_rejects_nul_byte():
    with pytest.raises(ValidationError):
        validate_stream("a\0b")


def test_access_token_id_accepts_max_length():
    validate_access_token_id("a" * 96)


def test_access_token_id_rejects_empty():
    with pytest.raises(ValidationError):
        validate_access_token_id("")


def test_access_token_id_rejects_too_long():
    with pytest.raises(ValidationError):
        validate_access_token_id("a" * 97)


def test_access_token_id_rejects_nul_byte():
    with pytest.raises(ValidationError):
        validate_access_token_id("a\0b")


@pytest.mark.parametrize("limit", [-1, "5", None, 1.5, True])
async def test_list_rejects_a_limit_that_is_not_a_non_negative_integer(limit):
    from s2_sdk import S2

    async with S2("token") as s2:
        for call in (
            s2.list_basins,
            s2.list_access_tokens,
            s2.basin("my-basin-1").list_streams,
        ):
            with pytest.raises(ValidationError, match="limit"):
                await call(limit=limit)


async def test_wrong_typed_configs_and_inputs_raise_validation_error():
    from s2_sdk import (
        S2,
        AccessTokenScope,
        BasinConfig,
        NetworkPolicy,
        StreamConfig,
        Timestamping,
    )

    async with S2("token") as s2:
        basin = s2.basin("my-basin-1")
        stream = basin.stream("my-stream")

        bad_calls = [
            s2.create_basin(
                "my-basin-1",
                config=BasinConfig(stream_cipher="aegis-256"),  # type: ignore[arg-type]
            ),
            basin.create_stream(
                "my-stream",
                config=StreamConfig(
                    timestamping=Timestamping(mode="client-prefer")  # type: ignore[arg-type]
                ),
            ),
            s2.issue_access_token(
                "tok-1",
                scope=AccessTokenScope(ops=["read"]),  # type: ignore[list-item]
            ),
            s2.create_network_policy(
                "slug",
                policy=NetworkPolicy(public_net="1.2.3.4/32"),  # type: ignore[arg-type]
            ),
            s2.account_metrics(set="active-basins"),  # type: ignore[arg-type]
            s2.basin_metrics("my-basin-1", set="storage"),  # type: ignore[arg-type]
            s2.stream_metrics("my-basin-1", "my-stream", set="storage"),  # type: ignore[arg-type]
            stream.append(AppendInput(records=None)),  # type: ignore[arg-type]
            stream.append_session().submit(AppendInput(records=None)),  # type: ignore[arg-type]
        ]
        for coro in bad_calls:
            with pytest.raises(ValidationError) as exc:
                await coro
            assert exc.value.has_no_side_effects is True
