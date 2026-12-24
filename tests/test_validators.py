import pytest

from s2_sdk import AppendInput, AppendRecord, CommandRecord, ValidationError
from s2_sdk._types import metered_bytes
from s2_sdk._validators import (
    validate_access_token,
    validate_access_token_id,
    validate_append_input,
    validate_basin,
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


def test_str_validators_snapshot_subclasses():
    class _WeirdStr(str):
        def __str__(self) -> str:
            return "mutated"

        def strip(self, chars: str | None = None) -> str:
            return "mutated"

    for validator, value in (
        (validate_basin, "my-basin-1"),
        (validate_stream, "my-stream"),
        (validate_access_token, "my-token"),
    ):
        result = validator(_WeirdStr(value))
        assert type(result) is str and result == value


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


async def test_wrong_typed_client_and_handle_options_raise_validation_error(
    monkeypatch: pytest.MonkeyPatch,
):
    from datetime import timedelta

    from s2_sdk import (
        S2,
        BasinConfig,
        BatchAccumulator,
        Batcher,
        Endpoints,
        Retry,
        Timeout,
    )

    monkeypatch.setenv("S2_ACCESS_TOKEN", "token")
    monkeypatch.delenv("S2_ACCOUNT_ENDPOINT", raising=False)
    monkeypatch.delenv("S2_BASIN_ENDPOINT", raising=False)

    bad_ctors = [
        lambda: S2("token", endpoints="https://a.s2.dev"),  # type: ignore[arg-type]
        lambda: S2("token", endpoints=Timeout()),  # type: ignore[arg-type]
        lambda: S2("token", timeout=timedelta(seconds=5)),  # type: ignore[arg-type]
        lambda: S2("token", timeout=Retry()),  # type: ignore[arg-type]
        lambda: S2("token", retry=timedelta(seconds=1)),  # type: ignore[arg-type]
        lambda: S2("token", retry=Timeout()),  # type: ignore[arg-type]
        lambda: S2("token", compression="zstd"),  # type: ignore[arg-type]
        lambda: S2.from_env(timeout=timedelta(seconds=5)),  # type: ignore[arg-type]
        lambda: S2.from_env(retry=timedelta(seconds=1)),  # type: ignore[arg-type]
        lambda: Endpoints(account=123, basin="https://{basin}.b.s2.dev"),  # type: ignore[arg-type]
        lambda: Endpoints.single(123),  # type: ignore[arg-type]
        lambda: BatchAccumulator(batching="bad"),  # type: ignore[arg-type]
        lambda: BatchAccumulator(batching=Retry()),  # type: ignore[arg-type]
        lambda: BatchAccumulator().push("not-a-record"),  # type: ignore[arg-type]
        lambda: Batcher(123),  # type: ignore[arg-type]
    ]
    for fn in bad_ctors:
        with pytest.raises(ValidationError) as exc:
            fn()
        assert exc.value.has_no_side_effects is True

    async with S2("token") as s2:
        basin = s2.basin("my-basin-1")
        stream = basin.stream("my-stream")

        bad_derived = [
            lambda: s2.with_access_token(123),  # type: ignore[arg-type]
            lambda: s2.basin("my-basin-1", access_token=123),  # type: ignore[arg-type]
            lambda: s2.with_retry(max_attempts="3"),  # type: ignore[arg-type]
            lambda: s2.with_retry(min_base_delay=1),  # type: ignore[arg-type]
            lambda: s2.with_retry(append_retry_policy="all"),  # type: ignore[arg-type]
            lambda: basin.with_access_token(123),  # type: ignore[arg-type]
            lambda: basin.with_retry(max_attempts="3"),  # type: ignore[arg-type]
            lambda: basin.stream("my-stream", access_token=123),  # type: ignore[arg-type]
            lambda: basin.stream("my-stream", stream_config=BasinConfig()),  # type: ignore[arg-type]
            lambda: basin.stream("my-stream", encryption_key=123),  # type: ignore[arg-type]
            lambda: stream.with_access_token(123),  # type: ignore[arg-type]
            lambda: stream.with_retry(max_attempts="3"),  # type: ignore[arg-type]
            lambda: stream.with_stream_config(BasinConfig()),  # type: ignore[arg-type]
            lambda: stream.with_encryption_key(123),  # type: ignore[arg-type]
            lambda: stream.producer(batching="bad"),  # type: ignore[arg-type]
            lambda: stream.producer(batching=Retry()),  # type: ignore[arg-type]
        ]
        for fn in bad_derived:
            with pytest.raises(ValidationError) as exc:
                fn()
            assert exc.value.has_no_side_effects is True


@pytest.mark.parametrize("endpoint", ["[::1", "[::1:8080", "https://[::a", "["])
def test_endpoints_reject_ipv6_without_closing_bracket(endpoint: str):
    from s2_sdk import Endpoints

    with pytest.raises(ValidationError):
        Endpoints(account=endpoint, basin=endpoint)
    with pytest.raises(ValidationError):
        Endpoints.single(endpoint)


def test_endpoints_rejects_path_query_fragment_and_credentials_with_clear_error():
    from s2_sdk import Endpoints

    for raw in (
        "http://localhost:8080/v1",
        "http://localhost:8080//",
        "http://localhost:8080?x=1",
        "http://localhost:8080#frag",
    ):
        with pytest.raises(ValidationError, match="path, query, or fragment"):
            Endpoints.single(raw)

    with pytest.raises(ValidationError, match="credentials"):
        Endpoints.single("http://user:pass@localhost:8080")


async def test_endpoints_and_client_handle_repr_and_equality():
    from s2_sdk import S2, Endpoints

    default = Endpoints.default()
    assert default == Endpoints(account="a.s2.dev", basin="{basin}.b.s2.dev")
    assert default != Endpoints.single("http://localhost:8080")
    assert default != "https://a.s2.dev"
    assert repr(default) == (
        "Endpoints(account='https://a.s2.dev', basin='https://{basin}.b.s2.dev')"
    )
    single = Endpoints.single("http://localhost:8080")
    assert single == Endpoints(
        account="http://localhost:8080", basin="http://localhost:8080"
    )
    assert repr(single) == (
        "Endpoints(account='http://localhost:8080', basin='http://localhost:8080')"
    )

    secret = "super-secret-token-value"
    async with S2(secret, endpoints=single) as s2:
        assert secret not in repr(s2)
        assert repr(s2) == f"S2(endpoints={single!r})"
        basin = s2.basin("my-basin-1")
        assert repr(basin) == "S2Basin(name='my-basin-1')"
        stream = basin.stream("my-stream")
        assert repr(stream) == "S2Stream(name='my-stream')"
