# Migration Guide

## Upgrading from v0.14.0

This release makes the SDK follow the shared
[S2 SDK specification](https://github.com/s2-streamstore/s2-specs/blob/main/sdk/spec.md),
so names, errors and session behavior now match the other S2 SDKs.

Most of the changes are renamed or removed names and arguments. Run a type
checker (`mypy`, `pyright`) first: it reports each of them, including arguments
that no longer exist. At runtime, a call with a removed argument raises
`TypeError`. Then read [Behavior changes](#behavior-changes), which a type
checker cannot find.

### Records and acks

- `Record` is now `AppendRecord`.
- `IndexedAppendAck` (what a `Producer` ticket resolves to) is now `RecordAck`.
- `Batching.max_records` and `Batching.max_bytes` are now `max_batch_records`
  and `max_batch_bytes`.
- `CommandRecord.trim(desired_first_seq_num)` now names its argument `seq_num`.

#### Before
```python
from s2_sdk import AppendInput, Batching, Record

await stream.append(AppendInput(records=[Record(body=b"hello")]))

batching = Batching(max_records=100, max_bytes=64 * 1024)
```

#### After
```python
from s2_sdk import AppendInput, AppendRecord, Batching

await stream.append(AppendInput(records=[AppendRecord(body=b"hello")]))

batching = Batching(max_batch_records=100, max_batch_bytes=64 * 1024)
```

### Errors

Every error is still an `S2Error`, so `except S2Error` keeps working. The
classes under it changed:

- `S2ClientError` is removed. Errors the SDK raises itself have their own
  types: `ValidationError`, `ConnectError`, `ConnectionLostError`,
  `TimeoutError`, `ProtocolError`, `ClientClosedError`, `SessionClosedError`
  and `AbortedError`.
- `S2ServerError` is now `ServerError`. It covers only non-2xx responses and a
  session's terminal error. `status_code` is now `status`, and `code` is `None`
  when the response carries no code (it used to be `"unknown"`).
- `AppendConditionError` is removed. Catch `SeqNumMismatchError` and
  `FencingTokenMismatchError`, which are now direct subclasses of `ServerError`.
- `SeqNumMismatchError.expected_seq_num` is now `assignable_seq_num`.
- `FencingTokenMismatchError.expected_fencing_token` is now
  `current_fencing_token`.
- `AppendIndefiniteFailureError` is now `IndefiniteAppendError`.
- Every error has `is_retryable`, `has_no_side_effects` and `root_cause()`.
  Use them instead of matching on codes to decide whether to retry.
- `s2_sdk.TimeoutError` is not a builtin `TimeoutError`. `except TimeoutError`
  catches whichever of the two that name refers to in your module, so import
  `s2_sdk.TimeoutError` to catch the SDK's.
- Messages now name the operation, basin, stream and attempts, such as
  `S2Stream.check_tail basin='b' stream='s': boom (after 3 attempts)`. Don't
  parse them. `ServerError.message` is still the server's message alone.

#### Before
```python
from s2_sdk import AppendConditionError, S2ClientError, S2ServerError

try:
    await stream.append(batch)
except AppendConditionError:
    ...  # match_seq_num or fencing token did not match
except S2ServerError as e:
    if e.status_code == 404:
        ...
except S2ClientError:
    ...  # bad input, or a connection problem
```

#### After
```python
from s2_sdk import (
    FencingTokenMismatchError,
    S2Error,
    SeqNumMismatchError,
    ServerError,
    ValidationError,
)

try:
    await stream.append(batch)
except SeqNumMismatchError as e:
    next_seq_num = e.assignable_seq_num
except FencingTokenMismatchError as e:
    token = e.current_fencing_token
except ServerError as e:
    if e.status == 404:
        ...
except ValidationError:
    ...  # bad input; nothing was sent
except S2Error as e:
    if e.has_no_side_effects:
        ...  # safe to send the same append again
```

### Reading

`read()` and `read_session()` take their limits as plain arguments:

| Before | After |
|---|---|
| `limit=ReadLimit(count=10, bytes=4096)` | `count=10, bytes=4096` |
| `until_timestamp=ts` | `until=ts` |
| `clamp_to_tail=True` | `clamp=True` |
| `ignore_command_records=True` | removed; skip them with `record.is_command_record()` |

`ReadLimit` is removed. `count` and `bytes` must be at least 1.

#### Before
```python
batch = await stream.read(
    start=SeqNum(0),
    limit=ReadLimit(count=100),
    until_timestamp=cutoff_ms,
    clamp_to_tail=True,
)
```

#### After
```python
batch = await stream.read(
    start=SeqNum(0),
    count=100,
    until=cutoff_ms,
    clamp=True,
)
```

### Read sessions

A `ReadSession` now yields one `SequencedRecord` at a time instead of a
`ReadBatch`.

- `caught_up()` is replaced by `until_caught_up()`, an iterator that yields
  records and ends once the session has caught up to the tail. The session
  stays open, so you can keep iterating it afterwards. `caught_up()` resolved
  to the tail position; read `session.last_observed_tail` for it now.
- `is_caught_up` is a property, not a method.
- New properties: `next_seq_num`, `last_observed_tail` and `is_open`.
- Opening a session sends no request. The first request goes out when you
  first wait for a record, and no records are fetched ahead of what you ask for.
- `read_session(retry_policy=ReadRetryPolicy.UNBOUNDED)` keeps reconnecting
  regardless of `Retry.max_attempts`.
- A session with no `count`, `bytes`, `until` or `wait` no longer ends when the
  server closes the response; it reconnects.

- The session no longer yields empty batches when the server sends a
  heartbeat. If you used them as a signal that the stream is quiet, see
  [Detecting a quiet stream](#detecting-a-quiet-stream).

#### Before
```python
async with stream.read_session(start=SeqNum(0)) as session:
    async for batch in session:
        for record in batch.records:
            handle(record)
        if session.is_caught_up():
            break
```

#### After
```python
async with stream.read_session(start=SeqNum(0)) as session:
    async for record in session.until_caught_up():
        handle(record)
    # Caught up. Keep tailing from where it left off:
    async for record in session:
        handle(record)
```

#### Detecting a quiet stream

Code that sent a keepalive (for example on a server-sent events response)
whenever an empty batch arrived can wait for the next record with a timeout
instead. A timeout does not close the session or skip a record.

##### Before
```python
async for batch in session:
    if not batch.records:
        await send_keepalive()
        continue
    for record in batch.records:
        await send(record)
```

##### After
```python
while True:
    try:
        record = await asyncio.wait_for(anext(session), timeout=15)
    except asyncio.TimeoutError:
        await send_keepalive()
        continue
    except StopAsyncIteration:
        break
    await send(record)
```

`asyncio.TimeoutError` is the timeout of `wait_for()` itself: no record arrived
in 15 s and the session is still open. A session that fails raises an
`S2Error`, including `s2_sdk.TimeoutError`, which this loop does not catch.
Once a session has failed, every later `anext(session)` raises that same error.

### Stream configuration and encryption key

`stream_config` (used when an append or read creates the stream) moves from
each call, and from `AppendInput`, to the stream handle.

#### Before
```python
config = StreamConfig(retention_policy=3600)
stream = basin.stream("my-stream")

await stream.append(AppendInput(records=[...], stream_config=config))
await stream.read(start=SeqNum(0), stream_config=config)
async with stream.producer(stream_config=config) as producer:
    ...
```

#### After
```python
stream = basin.stream("my-stream", stream_config=StreamConfig(retention_policy=3600))

await stream.append(AppendInput(records=[...]))
await stream.read(start=SeqNum(0))
async with stream.producer() as producer:
    ...
```

`s2[basin][stream]` has no place for `stream_config`, so code that used it and
needs the configuration switches to `s2[basin].stream(name, stream_config=...)`.

A helper that took `stream_config` next to a stream handle, and passed it on to
each call, can no longer do that. Set `stream_config` where the handle is
created and drop the argument from the helper.

`encryption_key` is still given to `basin.stream()`, as raw bytes or base64
text. An empty key is now a `ValidationError`.

### Batching helpers

`append_record_batches()` and `append_inputs()` are replaced by:

- `Batcher`: an async iterator of `AppendInput` over an async stream of
  records, with `linger`. This is the replacement for `append_inputs()`.
- `batch_records()`: the same for a plain iterable, with no waiting. Both
  yield `AppendInput`. `append_record_batches()` yielded a list of records, so
  code that used it now reads `batch.records`.
- `BatchAccumulator`: `push()`, `take()` and `clear()`, if you drive batching
  yourself.

A record too large for any batch is now a `ValidationError`; it used to be
sent in a batch of its own.

#### Before
```python
from s2_sdk import append_inputs

async with stream.append_session() as session:
    async for batch in append_inputs(records, match_seq_num=0):
        await session.submit(batch)
```

#### After
```python
from s2_sdk import Batcher

async with stream.append_session() as session:
    async for batch in Batcher(records, match_seq_num=0):
        await session.submit(batch)
```

### Append sessions and producers

- `append_session(max_unacked_batches=...)` is removed. Use
  `max_unacked_bytes`.
- `Producer` requires `max_unacked_bytes` to be at least twice
  `Batching.max_batch_bytes`. With the default `Batching()` that minimum is
  2 MiB, so `producer(max_unacked_bytes=ONE_MIB)`, which used to work, is now a
  `ValidationError`. Raise `max_unacked_bytes` or lower `max_batch_bytes`.
- With `linger` of zero a `Producer` sends each batch at once. It used to hold
  records until a batch filled.
- `submit()` on a session or producer that is closing or closed fails with
  `SessionClosedError`. Its `failure` attribute holds the error that closed the
  session, if any.
- When a session fails, each pending ticket gets its own outcome: the oldest
  batch gets the error, batches that may have been appended get
  `IndefiniteAppendError`, and batches never sent get `SessionClosedError`.
- New: `abort()`, `AppendSession.flush()`, and the properties `is_open`,
  `unacked_bytes`, `last_ack`, `unacked_batches` / `acked_batches` on a session
  and `unacked_records` / `acked_records` on a producer.

#### Before
```python
session = stream.append_session(max_unacked_bytes=ONE_MIB, max_unacked_batches=10)
```

#### After
```python
session = stream.append_session(max_unacked_bytes=ONE_MIB)
```

### Deleting

`delete_basin()` and `delete_stream()` no longer take `ignore_not_found`.
They succeed when the resource is already gone, as do `revoke_access_token()`
and `delete_network_policy()`.

#### Before
```python
await s2.delete_basin("my-basin", ignore_not_found=True)
```

#### After
```python
await s2.delete_basin("my-basin")
```

### Metrics

Metric datapoint timestamps are timezone-aware `datetime` values instead of
integers, and `start` / `end` accept a `datetime` as well as an `int`.

### Client

- `S2.from_env()` builds a client from `S2_ACCESS_TOKEN`, and from
  `S2_ACCOUNT_ENDPOINT` and `S2_BASIN_ENDPOINT` when both are set.
- `Endpoints` must give the account and basin endpoints together. An endpoint
  with a path, query or credentials is a `ValidationError`.
- After `S2.close()`, calls on the client and on its basins and streams fail
  with `ClientClosedError`.

### Behavior changes

Code that still type-checks can behave differently in these ways:

- **Input is validated before anything is sent.** Out-of-range numbers,
  `count=0`, an oversized record, a `limit` on a list call that is not a
  non-negative integer, and similar mistakes raise `ValidationError`. Some of
  these used to reach the server and come back as a 422.
- **Retries.** `issue_access_token()` is retried only when the error shows the
  server did nothing, so a token is not issued twice. A 500 is retryable
  whatever its code.
- **`Timeout.request` covers a whole response.** It used to restart with each
  chunk received, so a large unary read over a slow link that used to finish
  can now fail with `TimeoutError`. A `read()` with `wait` gets
  `request + wait`.
- **Closing the client stops work in flight.** `S2.close()` fails calls that
  are running with `AbortedError` and aborts every session opened from the
  client.
- **Acks and read batches are checked.** A response that breaks the protocol's
  guarantees (for example sequence numbers going backwards) fails with
  `ProtocolError` instead of being passed on.
- **Connections.** Each connection carries at most 50 requests (was 100), every
  connection idle for 90 seconds is closed, and a connection with active
  requests that goes quiet is probed with an HTTP/2 PING and dropped if the
  PING is not answered.
- **Compression.** Every request states the encoding it accepts, `identity`
  when `compression` is `Compression.NONE`. A response in any other encoding
  fails with `ProtocolError`; it used to be decompressed whatever the setting.
- **Records are copied when submitted.** Changing a record, `Retry` or
  `Batching` object after passing it to the SDK has no effect.
