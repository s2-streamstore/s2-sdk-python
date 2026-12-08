"""Runs the shared conformance vectors in ``s2-specs/sdk/vectors``."""

import asyncio
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

import s2_sdk
from s2_sdk import (
    S2,
    AccessTokenScope,
    AccountMetricSet,
    AppendInput,
    Batching,
    CommandRecord,
    Endpoints,
    ReadLimit,
    Record,
    Retry,
    SeqNum,
    SequencedRecord,
    StreamConfig,
    TailOffset,
    Timeout,
    Timestamp,
    append_inputs,
    metered_bytes,
)
from s2_sdk import _client as client_module
from s2_sdk._client import HttpClient, Response
from s2_sdk._s2s._protocol import read_messages
from tests.conformance._vectors import expected, number, vector_params

_ENV_VARS = ("S2_ACCESS_TOKEN", "S2_ACCOUNT_ENDPOINT", "S2_BASIN_ENDPOINT")


class _RequestSent(Exception):
    """Raised in place of sending a request: the SDK accepted the caller's input."""

    def __init__(self, params: dict[str, Any] | None, json: Any) -> None:
        super().__init__("request sent")
        self.params = params or {}
        self.json = json


class _Upstream(Exception):
    pass


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unary_request(self, method, path, *, params=None, json=None, **kwargs):
        raise _RequestSent(params, json)

    @asynccontextmanager
    async def streaming_request(self, method, path, *, params=None, **kwargs):
        raise _RequestSent(params, None)
        yield

    monkeypatch.setattr(HttpClient, "unary_request", unary_request)
    monkeypatch.setattr(HttpClient, "streaming_request", streaming_request)


def _chain(e: BaseException | None) -> list[BaseException]:
    chain: list[BaseException] = []
    while e is not None and e not in chain:
        chain.append(e)
        e = e.__cause__ or e.__context__
    return chain


def _sent(e: BaseException) -> _RequestSent | None:
    return next((x for x in _chain(e) if isinstance(x, _RequestSent)), None)


def _type_name(e: BaseException) -> str:
    return type(e).__name__


def _is_a(e: BaseException, name: str) -> bool:
    return any(cls.__name__ == name for cls in type(e).__mro__)


def _outcome_of(e: BaseException) -> str:
    if _sent(e) is not None:
        return "valid"
    if _is_a(e, "ValidationError"):
        return "ValidationError"
    return f"unexpected {_type_name(e)}: {e}"


def _validity(fn: Callable[[], Any]) -> str:
    """Whether the SDK accepts an input: ``valid`` or ``ValidationError``."""
    try:
        fn()
    except Exception as e:
        return _outcome_of(e)
    return "valid"


async def _async_validity(fn: Callable[[], Awaitable[Any]]) -> str:
    try:
        await asyncio.wait_for(fn(), timeout=5)
    except Exception as e:
        return _outcome_of(e)
    return "valid"


def _client(**kwargs: Any) -> S2:
    return S2("token", **kwargs)


def _stream(**kwargs: Any) -> s2_sdk.S2Stream:
    return _client().basin("my-basin-1").stream("my-stream", **kwargs)


def _records(count: int, body_len: int = 0) -> list[Record]:
    return [Record(body=bytes(body_len)) for _ in range(count)]


def _duration(millis: str) -> timedelta:
    try:
        return timedelta(milliseconds=number(millis))
    except (ValueError, OverflowError):
        pytest.skip(f"timedelta cannot express {millis} ms")


def _whole_seconds(millis: str) -> int | float:
    value = number(millis) / 1000
    return int(value) if value == value and value.is_integer() else value


@pytest.mark.parametrize("case", vector_params("names"))
def test_names(case: dict[str, Any]) -> None:
    assert _validity(lambda: _client().basin(case["basin"])) == expected(case)


@pytest.mark.parametrize("case", vector_params("keys"))
def test_keys(case: dict[str, Any]) -> None:
    key = case["text"] if "text" in case else bytes.fromhex(case["bytes_hex"])
    expect = expected(case)
    try:
        headers = _stream(encryption_key=key)._request_headers({})
    except Exception as e:
        assert {"error": _outcome_of(e)} == expect
    else:
        assert {"header": (headers or {}).get("s2-encryption-key")} == expect


@pytest.mark.parametrize("case", vector_params("endpoints"))
def test_endpoints(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    expect = expected(case)
    try:
        if "env" in case:
            for var, value in case["env"].items():
                monkeypatch.setenv(var, value)
            client = S2.from_env()  # type: ignore[attr-defined]
        else:
            endpoints = case.get("endpoints")
            client = S2(
                case.get("access_token", "token"),
                endpoints=None if endpoints is None else Endpoints(**endpoints),
            )
        account = client._account_client
        basin = client.basin(case["basin"])._client
        actual: dict[str, Any] = {
            "account_origin": f"{account._scheme}://{account._authority}",
            "basin_origin": f"{basin._scheme}://{basin._authority}",
            "s2_basin_header": "s2-basin" in (basin._headers or {}),
        }
    except Exception as e:
        actual = {"error": _outcome_of(e)}
    assert actual == expect


async def _append(inp: AppendInput) -> Any:
    return await _stream().append(inp)


async def _number_validity(field: str, value: Any) -> str:
    stream = _stream()
    start = SeqNum(0)
    match field:
        case "record.timestamp":
            return await _async_validity(
                lambda: _append(AppendInput([Record(b"", timestamp=value)]))
            )
        case "append.match_seq_num":
            return await _async_validity(
                lambda: _append(AppendInput(_records(1), match_seq_num=value))
            )
        case "read.start.seq_num":
            return await _async_validity(lambda: stream.read(start=SeqNum(value)))
        case "read.start.timestamp":
            return await _async_validity(lambda: stream.read(start=Timestamp(value)))
        case "read.start.tail_offset":
            return await _async_validity(lambda: stream.read(start=TailOffset(value)))
        case "read.stop.count":
            return await _async_validity(
                lambda: stream.read(start=start, limit=ReadLimit(count=value))
            )
        case "read.stop.bytes":
            return await _async_validity(
                lambda: stream.read(start=start, limit=ReadLimit(bytes=value))
            )
        case "read.stop.until":
            return await _async_validity(
                lambda: stream.read(start=start, until_timestamp=value)
            )
        case "read.stop.wait":
            return await _async_validity(lambda: stream.read(start=start, wait=value))
        case "read_session.stop.count" | "read_session.stop.bytes":
            limit = ReadLimit(**{field.rsplit(".", 1)[1]: value})

            async def read_session() -> None:
                session = stream.read_session(start=start, limit=limit)
                try:
                    await anext(aiter(session))
                finally:
                    await session.close()

            return await _async_validity(read_session)
        case "trim.seq_num":
            return _validity(lambda: CommandRecord.trim(value))
        case "stream_config.retention_age":
            config = StreamConfig(retention_policy=value)
        case "stream_config.delete_on_empty.min_age":
            config = StreamConfig(delete_on_empty_min_age=value)
        case "client.connection_timeout":
            return _validity(lambda: _client(timeout=Timeout(connection=value)))
        case "client.request_timeout":
            return _validity(lambda: _client(timeout=Timeout(request=value)))
        case "client.max_attempts":
            return _validity(lambda: _client(retry=Retry(max_attempts=value)))
        case "client.min_base_delay":
            return _validity(
                lambda: _client(
                    retry=Retry(
                        min_base_delay=value,
                        max_base_delay=max(value, timedelta(seconds=1)),
                    )
                )
            )
        case "client.max_base_delay":
            return _validity(
                lambda: _client(
                    retry=Retry(min_base_delay=timedelta(0), max_base_delay=value)
                )
            )
        case "session.max_unacked_bytes":

            async def append_session() -> None:
                await stream.append_session(max_unacked_bytes=value).close()

            return await _opens(append_session)
        case "producer.max_unacked_bytes":
            return await _opens_producer(stream, max_unacked_bytes=value)
        case "batching.linger":
            return await _batching_validity(stream, batching=Batching(linger=value))
        case "batching.max_batch_records":
            return await _batching_validity(
                stream, batching=Batching(max_records=value)
            )
        case "batching.max_batch_bytes":
            return await _batching_validity(stream, batching=Batching(max_bytes=value))
        case "batching.match_seq_num":
            return await _batching_validity(stream, match_seq_num=value)
        case _:
            pytest.fail(f"no runner for numbers.json field {field}")
    basin = _client().basin("my-basin-1")
    return await _async_validity(lambda: basin.create_stream("s", config=config))


async def _opens(open_and_close: Callable[[], Awaitable[None]]) -> str:
    """Validity of opening a session. Only ``ValidationError`` rejects the options:
    failing to reach a server afterwards does not."""
    outcome = await _async_validity(open_and_close)
    return outcome if outcome == "ValidationError" else "valid"


async def _opens_producer(stream: s2_sdk.S2Stream, **kwargs: Any) -> str:
    async def producer() -> None:
        await stream.producer(**kwargs).close()

    return await _opens(producer)


async def _batching_validity(stream: s2_sdk.S2Stream, **kwargs: Any) -> str:
    """Batching options apply to ``Producer``, ``Batcher`` and sync splitting alike."""

    async def empty() -> AsyncIterator[Record]:
        return
        yield

    async def batcher() -> None:
        async for _ in append_inputs(empty(), **kwargs):
            pass

    outcomes = {
        await _opens_producer(stream, **kwargs),
        await _async_validity(batcher),
        _validity(lambda: list(s2_sdk.batch_records([], **kwargs))),  # type: ignore[attr-defined]
    }
    return outcomes.pop() if len(outcomes) == 1 else f"inconsistent: {outcomes}"


@pytest.mark.parametrize("case", vector_params("numbers"))
async def test_numbers(case: dict[str, Any], no_network: None) -> None:
    field = case["field"]
    value: Any
    if "millis" not in case:
        value = number(case["value"])
    elif field.startswith(("client.", "batching.")):
        value = _duration(case["millis"])
    else:
        value = _whole_seconds(case["millis"])
    assert await _number_validity(field, value) == expected(case)


@pytest.mark.parametrize("case", vector_params("dates"))
async def test_dates(case: dict[str, Any], no_network: None) -> None:
    secs = int(case["epoch_secs"])
    try:
        instant = datetime.fromtimestamp(secs, timezone.utc) + timedelta(
            milliseconds=case.get("subsec_millis", 0)
        )
    except (ValueError, OverflowError):
        pytest.skip(f"datetime cannot express epoch second {secs}")
    client = _client()
    try:
        if case["field"] == "access_token.expires_at":
            await client.issue_access_token(
                "id", scope=AccessTokenScope(), expires_at=instant
            )
        else:
            await client.account_metrics(
                set=AccountMetricSet.ACTIVE_BASINS,
                start=instant,  # type: ignore[arg-type]
            )
    except Exception as e:
        sent = _sent(e)
        if sent is None:
            actual: Any = _outcome_of(e)
        elif case["field"] == "metrics.timestamp":
            actual = {"unix_secs": str(sent.params.get("start"))}
        else:
            actual = "valid"
    assert actual == expected(case)


def _headers(pairs: list[list[str]]) -> list[tuple[bytes, bytes]]:
    return [(bytes.fromhex(name), bytes.fromhex(value)) for name, value in pairs]


def _encoded(record: Record) -> dict[str, Any]:
    return {
        "headers": [[n.hex(), v.hex()] for n, v in record.headers],
        "body_hex": record.body.hex(),
    }


@pytest.mark.parametrize("case", vector_params("records"))
async def test_records(case: dict[str, Any], no_network: None) -> None:
    expect = expected(case)
    actual: Any
    if "record" in case:
        spec = case["record"]
        body = (
            bytes.fromhex(spec["body_hex"])
            if "body_hex" in spec
            else bytes(spec["body_len"])
        )
        record = Record(body=body, headers=_headers(spec.get("headers", [])))
        if isinstance(expect, dict):
            actual = {"metered_bytes": metered_bytes([record])}
        else:
            actual = await _async_validity(lambda: _append(AppendInput([record])))
    elif "batch" in case:
        spec = case["batch"]
        match_seq_num = spec.get("match_seq_num")
        inp = AppendInput(
            _records(spec["count"], spec["body_len"]),
            match_seq_num=None if match_seq_num is None else int(match_seq_num),
        )
        actual = await _async_validity(lambda: _append(inp))
    elif "fencing_token" in case:
        token = case["fencing_token"]
        outcomes = {
            await _async_validity(
                lambda: _append(AppendInput(_records(1), fencing_token=token))
            ),
            _validity(lambda: CommandRecord.fence(token)),
            await _batching_validity(_stream(), fencing_token=token),
        }
        actual = outcomes.pop() if len(outcomes) == 1 else f"inconsistent: {outcomes}"
    elif "fence" in case or "trim" in case:
        try:
            if "fence" in case:
                record = CommandRecord.fence(case["fence"]["token"])
            else:
                record = CommandRecord.trim(int(case["trim"]["seq_num"]))
            actual = _encoded(record)
        except Exception as e:
            actual = _outcome_of(e)
    else:
        headers = _headers(case["is_command_record"]["headers"])
        actual = SequencedRecord(0, b"", headers, 0).is_command_record()
    assert actual == expect


@pytest.mark.parametrize(
    "case,variant", vector_params("batcher", ("Batcher", "batch_records"))
)
async def test_batcher(case: dict[str, Any], variant: str) -> None:
    options = dict(case["options"])
    batching = Batching(linger=timedelta(seconds=60))
    if "max_batch_records" in options:
        batching.max_records = options.pop("max_batch_records")
    if "max_batch_bytes" in options:
        batching.max_bytes = options.pop("max_batch_bytes")
    if "match_seq_num" in options:
        options["match_seq_num"] = int(options["match_seq_num"])

    fed: list[Record] = []

    def feed():
        for spec in case["records"]:
            timestamp = spec.get("timestamp")
            record = Record(
                bytes(spec["body_len"]),
                timestamp=None if timestamp is None else int(timestamp),
            )
            fed.append(record)
            yield record
        if case["input_end"] != "clean":
            raise _Upstream()

    async def async_feed() -> AsyncIterator[Record]:
        for record in feed():
            yield record

    batches: list[dict[str, Any]] = []

    def collect(inp: AppendInput) -> None:
        batch: dict[str, Any] = {
            "records": [
                next(i for i, f in enumerate(fed) if f is r) for r in inp.records
            ]
        }
        if inp.match_seq_num is not None:
            batch["match_seq_num"] = str(inp.match_seq_num)
        if inp.fencing_token is not None:
            batch["fencing_token"] = inp.fencing_token
        batches.append(batch)

    end = "clean"
    try:
        if variant == "Batcher":
            async for inp in append_inputs(async_feed(), batching=batching, **options):
                collect(inp)
        else:
            for inp in s2_sdk.batch_records(feed(), batching=batching, **options):  # type: ignore[attr-defined]
                collect(inp)
    except _Upstream:
        end = "upstream"
    except Exception as e:
        end = _outcome_of(e)
    assert {"batches": batches, "end": end} == expected(case)


def _error_fields(e: BaseException, expect: dict[str, Any]) -> dict[str, Any]:
    """The fields of ``e`` that ``expect`` constrains, in vector encoding."""
    actual: dict[str, Any] = {}
    for field in expect:
        if field == "type":
            actual[field] = _type_name(e)
            continue
        value = getattr(e, field, f"<no {field}>")
        if field == "tail" and not isinstance(value, str):
            value = {
                "seq_num": str(value.seq_num),
                "timestamp": str(value.timestamp),
            }
        elif field == "assignable_seq_num" and isinstance(value, int):
            value = str(value)
        actual[field] = value
    return actual


@pytest.mark.parametrize("case", vector_params("errors"))
async def test_errors(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    expect = expected(case)
    response = Response(case["status"], case["body"].encode(), [])

    async def unary_request(self, *args, **kwargs):
        client_module._raise_response_error(response)

    monkeypatch.setattr(HttpClient, "unary_request", unary_request)
    stream = _client(retry=Retry(max_attempts=1)).basin("my-basin-1").stream("s")
    with pytest.raises(Exception) as raised:
        match case["call"]:
            case "append":
                await stream.append(AppendInput([Record(b"")]))
            case "read":
                await stream.read(start=SeqNum(0))
            case call:
                pytest.fail(f"runner does not know call {call!r}")
    assert _error_fields(raised.value, expect) == expect


@pytest.mark.parametrize("case", vector_params("retry_after"))
def test_retry_after(case: dict[str, Any]) -> None:
    headers = [("retry-after-ms", value) for value in case["values"]]
    delay = client_module._parse_retry_after_ms(
        client_module._header_value(headers, "retry-after-ms")
    )
    assert (None if delay is None else round(delay * 1000)) == expected(case)


@pytest.mark.parametrize("case", vector_params("s2s-frames"))
async def test_s2s_frames(case: dict[str, Any]) -> None:
    body = b"".join(
        bytes.fromhex(part["hex"]) if "hex" in part else bytes(part["zeros"])
        for part in case["bytes"]
    )
    expect = expected(case)

    async def chunks() -> AsyncIterator[bytes]:
        if body:
            yield body

    messages: list[dict[str, Any]] = []
    end: dict[str, Any] = {"type": "clean"}
    try:
        async for message in read_messages(chunks()):
            messages.append(
                {
                    "payload_len": len(message.body),
                    "payload_sha256": hashlib.sha256(message.body).hexdigest(),
                    "payload_hex": message.body.hex(),
                    "reconnect_advised": message.reconnect_advised,
                }
            )
    except Exception as e:
        end = _error_fields(e, expect["end"])
    assert len(messages) == len(expect["messages"])
    for decoded, expect_message in zip(messages, expect["messages"]):
        assert {k: decoded[k] for k in expect_message} == expect_message
    assert end == expect["end"]


_PENDING = "runner not implemented yet: needs {}"


@pytest.mark.parametrize("case", vector_params("acks"))
def test_acks(case: dict[str, Any]) -> None:
    pytest.fail(_PENDING.format("an ack validator shared by unary and session appends"))


@pytest.mark.parametrize("case", vector_params("append_state"))
def test_append_state(case: dict[str, Any]) -> None:
    pytest.fail(_PENDING.format("a scripted mock server and the A9 state accessors"))


@pytest.mark.parametrize("case", vector_params("read_state"))
def test_read_state(case: dict[str, Any]) -> None:
    pytest.fail(_PENDING.format("a scripted mock server and the R7 state accessors"))
