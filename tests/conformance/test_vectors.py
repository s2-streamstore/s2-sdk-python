"""Runs the shared conformance vectors in ``s2-specs/sdk/vectors``."""

import asyncio
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

import s2_sdk
import s2_sdk._generated.s2.v1.s2_pb2 as pb
from s2_sdk import (
    S2,
    AccessTokenScope,
    AccountMetricSet,
    AppendAck,
    AppendInput,
    AppendRecord,
    AppendRetryPolicy,
    AppendSession,
    Batcher,
    Batching,
    CommandRecord,
    Compression,
    Endpoints,
    Producer,
    Retry,
    S2Error,
    SeqNum,
    SequencedRecord,
    StreamConfig,
    StreamPosition,
    TailOffset,
    Timeout,
    Timestamp,
    metered_bytes,
)
from s2_sdk import _client as client_module
from s2_sdk._client import HttpClient, Response
from s2_sdk._mappers import validated_append_ack
from s2_sdk._s2s._protocol import Message, frame_message, read_messages
from tests.conformance._mock_server import (
    STEP_TIMEOUT,
    MockRequest,
    MockServer,
    error_body,
)
from tests.conformance._vectors import (
    LOADED_VECTOR_FILES,
    VECTORS_DIR,
    expected,
    number,
    vector_params,
)


def test_all_vector_files_are_run() -> None:
    on_disk = {p.stem for p in VECTORS_DIR.glob("*.json")}
    assert on_disk == LOADED_VECTOR_FILES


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


def _records(count: int, body_len: int = 0) -> list[AppendRecord]:
    return [AppendRecord(body=bytes(body_len)) for _ in range(count)]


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
            client = S2.from_env()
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
                lambda: _append(AppendInput([AppendRecord(b"", timestamp=value)]))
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
            return await _async_validity(lambda: stream.read(start=start, count=value))
        case "read.stop.bytes":
            return await _async_validity(lambda: stream.read(start=start, bytes=value))
        case "read.stop.until":
            return await _async_validity(lambda: stream.read(start=start, until=value))
        case "read.stop.wait":
            return await _async_validity(lambda: stream.read(start=start, wait=value))
        case "read_session.stop.count" | "read_session.stop.bytes":
            limit = {field.rsplit(".", 1)[1]: value}

            async def read_session() -> None:
                session = stream.read_session(start=start, **limit)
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
                stream, batching=Batching(max_batch_records=value)
            )
        case "batching.max_batch_bytes":
            return await _batching_validity(
                stream, batching=Batching(max_batch_bytes=value)
            )
        case "batching.match_seq_num":
            return await _batching_validity(stream, match_seq_num=value)
        case _:
            pytest.fail(f"no runner for numbers.json field {field}")
    basin = _client().basin("my-basin-1")
    outcomes = {
        await _async_validity(lambda: basin.create_stream("s", config=config)),
        _validity(lambda: basin.stream("s", stream_config=config)),
    }
    return outcomes.pop() if len(outcomes) == 1 else f"inconsistent: {outcomes}"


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

    async def empty() -> AsyncIterator[AppendRecord]:
        return
        yield

    async def batcher() -> None:
        async for _ in Batcher(empty(), **kwargs):
            pass

    outcomes = {
        await _opens_producer(stream, **kwargs),
        await _async_validity(batcher),
        _validity(lambda: list(s2_sdk.batch_records([], **kwargs))),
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
        instant = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
            seconds=secs, milliseconds=case.get("subsec_millis", 0)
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


def _encoded(record: AppendRecord) -> dict[str, Any]:
    return {
        "headers": [[n.hex(), v.hex()] for n, v in record.headers],
        "body_hex": record.body.hex(),
    } | ({} if record.timestamp is None else {"timestamp": str(record.timestamp)})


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
        record = AppendRecord(body=body, headers=_headers(spec.get("headers", [])))
        if isinstance(expect, dict):
            actual = {"metered_bytes": metered_bytes(record)}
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
            spec = case.get("fence") or case["trim"]
            timestamp = spec.get("timestamp")
            timestamp = None if timestamp is None else int(timestamp)
            if "fence" in case:
                record = CommandRecord.fence(spec["token"], timestamp)
            else:
                record = CommandRecord.trim(int(spec["seq_num"]), timestamp)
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
        batching.max_batch_records = options.pop("max_batch_records")
    if "max_batch_bytes" in options:
        batching.max_batch_bytes = options.pop("max_batch_bytes")
    if "match_seq_num" in options:
        options["match_seq_num"] = int(options["match_seq_num"])

    fed: list[AppendRecord] = []

    def feed():
        for spec in case["records"]:
            timestamp = spec.get("timestamp")
            record = AppendRecord(
                bytes(spec["body_len"]),
                timestamp=None if timestamp is None else int(timestamp),
            )
            fed.append(record)
            yield record
        if case["input_end"] != "clean":
            raise _Upstream()

    async def async_feed() -> AsyncIterator[AppendRecord]:
        for record in feed():
            yield record

    batches: list[dict[str, Any]] = []

    def collect(inp: AppendInput) -> None:
        # Batches hold snapshots (C10), in the order the records were fed.
        first = sum(len(b["records"]) for b in batches)
        indices = list(range(first, first + len(inp.records)))
        assert inp.records == [fed[i] for i in indices]
        batch: dict[str, Any] = {"records": indices}
        if inp.match_seq_num is not None:
            batch["match_seq_num"] = str(inp.match_seq_num)
        if inp.fencing_token is not None:
            batch["fencing_token"] = inp.fencing_token
        batches.append(batch)

    end = "clean"
    try:
        if variant == "Batcher":
            async for inp in Batcher(async_feed(), batching=batching, **options):
                collect(inp)
        else:
            for inp in s2_sdk.batch_records(feed(), batching=batching, **options):
                collect(inp)
    except _Upstream:
        end = "upstream"
    except Exception as e:
        end = _outcome_of(e)
    assert {"batches": batches, "end": end} == expected(case)


@pytest.mark.parametrize("case", vector_params("batcher_state"))
async def test_batcher_state(case: dict[str, Any]) -> None:
    queue: asyncio.Queue[bytes] = asyncio.Queue()
    receives = 0

    # Cancelling a pending receive ends this async generator, so expect_source
    # uses otherwise_one_of. The caller retains the underlying FIFO after stop.
    async def records() -> AsyncIterator[AppendRecord]:
        nonlocal receives
        while True:
            receives += 1
            yield AppendRecord(await queue.get())

    batching = Batching(linger=timedelta(milliseconds=case["options"]["linger_ms"]))
    receives_at_pause: int | None = None
    async with asyncio.timeout(STEP_TIMEOUT):
        async with aclosing(Batcher(records(), batching=batching)) as batcher:
            for step in case["steps"]:
                op = step["op"]
                if op == "offer":
                    before = queue.qsize()
                    queue.put_nowait(bytes.fromhex(step["body_hex"]))
                    # Give an already pending receive a chance to take the offer.
                    ready = asyncio.Event()
                    asyncio.get_running_loop().call_soon(ready.set)
                    await ready.wait()
                    if "expect" in step:
                        assert step["expect"] == "unconsumed"
                        assert queue.qsize() == before + 1
                elif op == "expect_batch":
                    batch = await anext(batcher)
                    receives_at_pause = receives
                    assert [r.body.hex() for r in batch.records] == step["bodies_hex"]
                elif op == "stop":
                    await batcher.aclose()
                elif op == "expect_source":
                    remaining = [queue.get_nowait().hex() for _ in range(queue.qsize())]
                    assert remaining in step["otherwise_one_of"]
                else:
                    pytest.fail(f"unknown batcher step {op}")
                if receives_at_pause is not None:
                    assert receives == receives_at_pause, "new receive while paused"
        assert await anext(batcher, None) is None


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
                await stream.append(AppendInput([AppendRecord(b"")]))
            case "read":
                await stream.read(start=SeqNum(0))
            case call:
                pytest.fail(f"runner does not know call {call!r}")
    assert _error_fields(raised.value, expect) == expect


@pytest.mark.parametrize("case", vector_params("retry_after"))
def test_retry_after(case: dict[str, Any]) -> None:
    headers = [("retry-after-ms", value) for value in case["values"]]
    delay = client_module._parse_retry_after_ms(headers)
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


def _position(position: dict[str, str]) -> StreamPosition:
    return StreamPosition(int(position["seq_num"]), int(position["timestamp"]))


def _ack(ack: dict[str, Any]) -> AppendAck:
    return AppendAck(*(_position(ack[field]) for field in ("start", "end", "tail")))


def _ack_proto(ack: dict[str, Any]) -> pb.AppendAck:
    proto = pb.AppendAck()
    for field in ("start", "end", "tail"):
        if ack.get(field) is not None:
            position = getattr(proto, field)
            position.seq_num = int(ack[field]["seq_num"])
            position.timestamp = int(ack[field]["timestamp"])
    return proto


@pytest.mark.parametrize("case", vector_params("acks"))
async def test_acks(case: dict[str, Any]) -> None:
    if not case.get("has_in_flight", True):
        # No function validates this: the session checks it before the ack's
        # contents, which the append_state vectors cover.
        pytest.skip("covered by append_state")
    match_seq_num = case.get("match_seq_num")
    prev = case.get("prev_ack")

    try:
        validated_append_ack(
            _ack_proto(case["ack"]),
            case["record_count"],
            None if match_seq_num is None else int(match_seq_num),
            None if prev is None else _ack(prev),
        )
        outcome = "valid"
    except S2Error as e:
        outcome = _type_name(e)
    assert outcome == expected(case)


def _state_fields(
    session: AppendSession | Producer, expect: dict[str, Any]
) -> dict[str, Any]:
    state = session.state()
    actual = {field: getattr(state, field) for field in expect}
    if state.last_ack is not None and expect.get("last_ack") is not None:
        actual["last_ack"] = _ack_fields(state.last_ack, expect["last_ack"])
    if state.failure is not None and expect.get("failure") is not None:
        actual["failure"] = _chain_fields(state.failure, expect["failure"])
    return actual


def _position_fields(position: StreamPosition) -> dict[str, str]:
    return {"seq_num": str(position.seq_num), "timestamp": str(position.timestamp)}


def _ack_fields(ack: AppendAck, expect: dict[str, Any]) -> dict[str, Any]:
    return {field: _position_fields(getattr(ack, field)) for field in expect}


def _chain_fields(e: BaseException, expect: dict[str, Any]) -> dict[str, Any]:
    """Like ``_error_fields``, following wrapped errors."""
    actual = _error_fields(
        e,
        {
            k: v
            for k, v in expect.items()
            if k not in ("root_cause", "failure", "final_attempt_error")
        },
    )
    assert isinstance(e, S2Error)
    if "root_cause" in expect:
        actual["root_cause"] = _type_name(e.root_cause())
    for field in ("failure", "final_attempt_error"):
        if field in expect:
            inner = getattr(e, field, f"<no {field}>")
            if isinstance(inner, BaseException) and expect[field] is not None:
                inner = _chain_fields(inner, expect[field])
            actual[field] = inner
    return actual


class _AppendStateRunner:
    """Runs one append_state case against a session connected to a mock server."""

    def __init__(self, case: dict[str, Any], server: MockServer, client: S2) -> None:
        self.server = server
        self.client = client
        self.producer = case["mode"] == "producer"
        stream = client.basin("my-basin-1").stream("my-stream")
        options: dict[str, Any] = {}
        if "max_unacked_bytes" in case:
            options["max_unacked_bytes"] = case["max_unacked_bytes"]
        self.session: Any
        if self.producer:
            if "match_seq_num" in case:
                options["match_seq_num"] = int(case["match_seq_num"])
            batching = Batching(linger=timedelta(seconds=60))
            if "max_batch_records" in case:
                batching.max_batch_records = case["max_batch_records"]
            if "max_batch_bytes" in case:
                batching.max_batch_bytes = case["max_batch_bytes"]
            self.session = stream.producer(batching=batching, **options)
        else:
            self.session = stream.append_session(**options)
        self.request: MockRequest | None = None
        self.last_conn: Any = None
        # Requests whose inputs the case asserts on, so must have no others.
        self.checked: list[MockRequest] = []
        self.tasks: dict[str, asyncio.Task[Any]] = {}
        self.tickets: dict[str, Any] = {}

    async def _settled(self, task: asyncio.Task[Any]) -> None:
        await asyncio.wait((task,), timeout=STEP_TIMEOUT)
        assert task.done(), "timed out"

    def _check_outcome(self, task: asyncio.Task[Any], expect: Any) -> None:
        error = task.exception()
        if expect == "ok" or expect == "accepted":
            assert error is None, repr(error)
        elif "error" in expect:
            assert error is not None, f"expected an error, got {task.result()!r}"
            assert _chain_fields(error, expect["error"]) == expect["error"]
        elif "ack" in expect:
            assert error is None, repr(error)
            assert _ack_fields(task.result(), expect["ack"]) == expect["ack"]
        else:
            assert error is None, repr(error)
            record_ack = task.result()
            want = expect["record_ack"]
            actual: dict[str, Any] = {"seq_num": str(record_ack.seq_num)}
            if "batch" in want:
                actual["batch"] = _ack_fields(record_ack.batch, want["batch"])
            assert actual == want

    def _check_state(self, step: dict[str, Any]) -> None:
        if "state" in step:
            assert _state_fields(self.session, step["state"]) == step["state"]

    def _current(self) -> MockRequest:
        assert self.request is not None, "no current attempt"
        return self.request

    async def _call(self, step: dict[str, Any], call: Any) -> None:
        task = asyncio.ensure_future(call)
        if step.get("pending") or step.get("expect") == "pending":
            await _spin()
            assert not task.done(), "expected the call to be waiting"
            self.tasks[step["id"]] = task
            return
        await self._settled(task)
        self._check_outcome(task, step["expect"])
        self._check_state(step)
        if step["op"] == "submit" and task.exception() is None:
            self.tickets[step["id"]] = task.result()

    async def run(self, step: dict[str, Any]) -> None:
        op = step["op"]
        if op == "check":
            assert _state_fields(self.session, step["expect"]) == step["expect"]
        elif op == "submit":
            if self.producer:
                payload: Any = AppendRecord(body=bytes(step["body_len"]))
            else:
                payload = AppendInput(
                    [AppendRecord(body=bytes(r["body_len"])) for r in step["records"]],
                    match_seq_num=(
                        int(step["match_seq_num"]) if "match_seq_num" in step else None
                    ),
                    fencing_token=step.get("fencing_token"),
                )
            await self._call(step, self.session.submit(payload))
        elif op == "flush":
            await self._call(step, self.session.flush())
        elif op == "close":
            await self._call(step, self.session.close())
        elif op == "await":
            task = self.tasks.pop(step["id"], None)
            if task is None:
                ticket = self.tickets[step["id"]]

                async def outcome() -> Any:
                    return await ticket

                task = asyncio.ensure_future(outcome())
            await self._settled(task)
            self._check_outcome(task, step["expect"])
            self._check_state(step)
            if step["expect"] == "accepted":
                self.tickets[step["id"]] = task.result()
        elif op == "cancel_submit":
            task = self.tasks.pop(step["id"])
            task.cancel()
            await asyncio.wait((task,))
            assert task.cancelled()
        elif op == "abort":
            self.session.abort()
        elif op == "client_close":
            await asyncio.wait_for(self.client.close(), STEP_TIMEOUT)
        elif op == "expect_request":
            request = await self.server.next_request()
            assert request.headers["s2-attempt"] == str(step["attempt"])
            if step.get("new_connection"):
                assert request.conn is not self.last_conn
            self.last_conn = request.conn
            if "response" in step:
                request.respond(
                    step["response"]["status"], error_body(step["response"])
                )
            else:
                request.respond(200)
                self.request = request
        elif op == "expect_send":
            request = self._current()
            if request not in self.checked:
                self.checked.append(request)
            inp = await asyncio.wait_for(request.inputs.get(), STEP_TIMEOUT)
            assert len(inp.records) == step["record_count"]
            for field in ("match_seq_num", "fencing_token"):
                sent = getattr(inp, field) if inp.HasField(field) else None
                assert (None if sent is None else str(sent)) == step.get(field)
        elif op == "send_ack":
            self._current().send_ack(step)
        elif op == "send_error":
            self._current().send_error(step)
        elif op == "send_clean_end":
            self._current().send(b"", end=True)
        elif op == "send_truncated_end":
            self._current().send(b"\x00\x00", end=True)
        elif op == "send_malformed_frame":
            self._current().send(
                frame_message(
                    Message(b"\xff", terminal=False, compression=Compression.NONE)
                )
            )
        elif op == "disconnect":
            self._current().conn.abort()
        elif op == "expect_attempt_closed":
            await asyncio.wait_for(self._current().closed.wait(), STEP_TIMEOUT)
        else:
            pytest.fail(f"unknown step {op}")

    async def finish(self) -> None:
        await _spin()
        assert self.server.requests.empty(), "unexpected extra request"
        for request in self.checked:
            assert request.inputs.empty(), "unexpected extra AppendInput"


async def _spin() -> None:
    """Let everything that can run without the server's next step do so."""
    await asyncio.sleep(0.05)


@pytest.mark.parametrize("case", vector_params("append_state"))
async def test_append_state(case: dict[str, Any]) -> None:
    steps = case["steps"]
    if isinstance(steps, dict):
        steps = steps["if_representable"]
    async with MockServer() as server:
        if case.get("connect_error"):
            await server.refuse_connections()
        endpoint = f"http://127.0.0.1:{server.port}"
        client = S2(
            "token",
            endpoints=Endpoints(account=endpoint, basin=endpoint),
            retry=Retry(
                max_attempts=case.get("max_attempts", 3),
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
                append_retry_policy=AppendRetryPolicy(
                    case.get("append_retry_policy", "all").replace("_", "-")
                ),
            ),
        )
        try:
            runner = _AppendStateRunner(case, server, client)
            for i, step in enumerate(steps):
                try:
                    await runner.run(step)
                except (AssertionError, asyncio.TimeoutError) as e:
                    raise AssertionError(f"step {i} {step}: {e!r}") from e
            await runner.finish()
        finally:
            runner.session.abort()
            await client.close()


class _ReadStateRunner:
    """Runs one read_state case against a session connected to a mock server."""

    def __init__(self, case: dict[str, Any], server: MockServer, client: S2) -> None:
        self.server = server
        self.client = client
        start = case["start"]
        stop = case.get("stop", {})
        options: dict[str, Any] = {"clamp": start.get("clamp", False)}
        for key, cls in (
            ("seq_num", SeqNum),
            ("timestamp", Timestamp),
            ("tail_offset", TailOffset),
        ):
            if key in start:
                options["start"] = cls(int(start[key]))
        for key in ("count", "bytes"):
            if key in stop:
                options[key] = int(stop[key])
        if "until" in stop:
            options["until"] = int(stop["until"])
        if "wait" in stop:
            options["wait"] = int(stop["wait"])
        options.setdefault("start", TailOffset(0))
        self.session = client.basin("my-basin-1").stream("s").read_session(**options)
        self.request: MockRequest | None = None
        # Server events not sent yet, for want of a request to send them on.
        self.events: list[Callable[[MockRequest], None]] = []
        self.requests = 0
        self.expected_requests = 1
        self.arrivals: asyncio.Queue[MockRequest] = asyncio.Queue()
        self.acceptor = asyncio.create_task(self._accept())
        self.pull: asyncio.Task[Any] | None = None
        self.pull_until_caught_up = False
        self.view: Any = None

    async def _accept(self) -> None:
        while True:
            request = await self.server.requests.get()
            self.requests += 1
            if self.requests == 1:
                self._attach(request)
            else:
                self.arrivals.put_nowait(request)

    def _attach(self, request: MockRequest) -> None:
        request.respond(200)
        self.request = request
        for event in self.events:
            event(request)
        self.events.clear()

    def _send(self, event: Callable[[MockRequest], None]) -> None:
        if self.request is None:
            self.events.append(event)
        else:
            event(self.request)

    def _state(self, expect: dict[str, Any]) -> dict[str, Any]:
        session = self.session
        tail = session.last_observed_tail
        state = {
            "next_seq_num": (
                None if session.next_seq_num is None else str(session.next_seq_num)
            ),
            "last_observed_tail": None
            if tail is None
            else {"seq_num": str(tail.seq_num), "timestamp": str(tail.timestamp)},
            "is_caught_up": session.is_caught_up,
            "is_open": session.is_open,
        }
        return {k: v for k, v in state.items() if k in expect}

    async def _pull_one(self, until_caught_up: bool) -> Any:
        if until_caught_up:
            if self.view is None:
                self.view = self.session.until_caught_up()
            source = self.view
        else:
            self.view = None
            source = self.session
        try:
            record = await source.__anext__()
        except StopAsyncIteration:
            return "clean"
        except S2Error as e:
            return {"error": _type_name(e)}
        return {"record": str(record.seq_num)}

    def _start_pull(self, until_caught_up: bool) -> asyncio.Task[Any]:
        if self.pull is None:
            self.pull = asyncio.create_task(self._pull_one(until_caught_up))
            self.pull_until_caught_up = until_caught_up
        assert self.pull_until_caught_up == until_caught_up
        return self.pull

    async def run(self, step: dict[str, Any]) -> None:
        op = step["op"]
        expect: Any = step.get("expect")
        if expect is not None and "if_representable" in expect:
            expect = expect["if_representable"]
        if op == "check":
            assert self._state(expect) == expect
        elif op in ("pull", "pull_until_caught_up"):
            task = self._start_pull(op == "pull_until_caught_up")
            await asyncio.wait((task,), timeout=STEP_TIMEOUT)
            assert task.done(), "timed out"
            self.pull = None
            actual = {"iteration": task.result(), **self._state(expect)}
            assert actual == expect
        elif op == "next_request":
            self.expected_requests += 1
            self._start_pull(step.get("until_caught_up", False))
            request = await asyncio.wait_for(self.arrivals.get(), STEP_TIMEOUT)
            query = parse_qs(urlsplit(request.headers[":path"]).query)
            for key, want in step.get("expect_request", {}).items():
                got: Any = query.get(key, [None])[0]
                if key == "clamp" and got is not None:
                    got = got == "true"
                assert got == want, f"{key}: {got!r} != {want!r}"
            self.events.clear()
            self._attach(request)
        elif op == "receive_batch" or op == "receive_heartbeat":
            batch = pb.ReadBatch()
            for record in step.get("records", ()):
                batch.records.add(
                    seq_num=int(record["seq_num"]),
                    timestamp=int(record["timestamp"]),
                    body=bytes(record.get("body_len", 0)),
                )
            if step.get("tail") is not None:
                batch.tail.seq_num = int(step["tail"]["seq_num"])
                batch.tail.timestamp = int(step["tail"]["timestamp"])
            frame = frame_message(
                Message(
                    batch.SerializeToString(),
                    terminal=False,
                    compression=Compression.NONE,
                    reconnect_advised=step.get("reconnect_advised", False),
                )
            )
            self._send(lambda request: request.send(frame))
        elif op == "receive_clean_end":
            self._send(lambda request: request.send(b"", end=True))
        elif op == "receive_error":
            self._send(lambda request: request.send_error(step))
        elif op == "disconnect":
            self._send(lambda request: request.conn.abort())
        elif op == "close":
            await self.session.close()
            assert self._state(expect) == expect
        elif op == "abort":
            await self.client.close()
            assert self._state(expect) == expect
        else:
            raise AssertionError(f"unknown op {op}")

    async def finish(self) -> None:
        if self.pull is not None:
            self.pull.cancel()
        await asyncio.sleep(0.01)
        self.acceptor.cancel()
        assert self.requests <= self.expected_requests, "unexpected extra request"


@pytest.mark.parametrize("case", vector_params("read_state"))
async def test_read_state(case: dict[str, Any]) -> None:
    async with MockServer() as server:
        endpoint = f"http://127.0.0.1:{server.port}"
        client = S2(
            "token",
            endpoints=Endpoints(account=endpoint, basin=endpoint),
            retry=Retry(
                max_attempts=3,
                min_base_delay=timedelta(0),
                max_base_delay=timedelta(0),
            ),
        )
        runner = _ReadStateRunner(case, server, client)
        try:
            for i, step in enumerate(case["steps"]):
                try:
                    await runner.run(step)
                except (AssertionError, asyncio.TimeoutError) as e:
                    raise AssertionError(f"step {i} {step}: {e!r}") from e
            await runner.finish()
        finally:
            runner.acceptor.cancel()
            await client.close()
