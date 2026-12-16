# Migration Guide

## Upgrading from v0.14.0

This release makes the SDK follow the shared
[S2 SDK specification](https://github.com/s2-streamstore/s2-specs/blob/main/sdk/spec.md),
so names, errors and session behavior now match the other S2 SDKs.

After installing the new SDK, run your type checker on the application.
With mypy, use `mypy --check-untyped-defs path/to/app` to include the bodies
of unannotated functions. Annotate the stream parameter of application helpers
as `S2Stream`. A stream typed as `Any` can hide removed arguments and the
change to read-session iteration. At runtime, a removed argument raises
`TypeError`. Exercise the [behavior changes](#behavior-changes) with real
records, including a fence or trim command if your application filters them.

### Changes a type checker does not catch

Check these first. Code affected by them still type-checks, or type-checks
again after the obvious fix, and then behaves differently.

- **Cancelling a task drops unsent records.** A `Producer` or `AppendSession`
  whose task is cancelled is now aborted; it used to drain. Records still
  waiting for linger are not appended. This is what happens on Ctrl-C under
  `asyncio.run`, when a `TaskGroup` sibling fails, and in a signal handler
  that calls `task.cancel()`. To shut down without losing records, signal the
  worker to stop and let it leave the context normally:

  ```python
  stop = asyncio.Event()
  loop = asyncio.get_running_loop()
  for sig in (signal.SIGINT, signal.SIGTERM):
      loop.add_signal_handler(sig, stop.set)

  async with stream.producer() as producer:
      while not stop.is_set():
          ...  # submit records; do not block here past a shutdown
  # Leaving the context waited for every accepted record.
  ```

  See [Worker shutdown](#worker-shutdown).
- **`reconfigure_basin()` and `reconfigure_stream()` treat `None` as reset,
  not "leave unchanged".** In v0.14.0, passing `None` on `BasinConfig` or
  `StreamConfig` left a field alone. On `BasinReconfiguration`,
  `StreamReconfiguration`, and `TimestampingReconfiguration`, fields default to
  `UNSET` (leave unchanged) while `None` resets the field to the server's
  default. A wrapper such as
  `def update(retention: int | None = None): return StreamReconfiguration(retention_policy=retention)`
  still type-checks after swapping the class name and silently resets config.
  Default optional wrapper parameters to `UNSET` (or omit unset fields). See
  [Management: ensure, reconfigure and delete](#management-ensure-reconfigure-and-delete).
- **`Batching(linger=timedelta(0))` now flushes immediately.** In v0.14.0,
  `linger=0` held records until `max_records` or `max_bytes` was reached; now
  it schedules an immediate flush, which can degrade batching to single-record
  batches if callers await between submits. Use a non-zero `linger` (such as
  the default `timedelta(milliseconds=5)`) to coalesce records across turns.
  See [Append sessions and producers](#append-sessions-and-producers).
- **Do not just delete `ignore_command_records=True`.** Without it, fence and
  trim records reach your handler, and a read of `count=5` can return fewer
  than five of your own records. Skip them with `record.is_command_record()`.
  See [Reading](#reading).
- **Do not just delete `stream_config=`** from `append()`, `read()` or
  `producer()`. A stream those calls create then gets the basin's default
  configuration. Pass `stream_config` to `basin.stream()` instead. See
  [Stream configuration and encryption key](#stream-configuration-and-encryption-key).
- **`from s2_sdk import *` replaces the builtin `TimeoutError`** in that
  module, and `s2_sdk.TimeoutError` is not a builtin `TimeoutError`. A plain
  `except TimeoutError` there no longer catches `asyncio` timeouts. Import the
  names you use, or catch `asyncio.TimeoutError`.
- **`producer(max_unacked_bytes=ONE_MIB)` now raises `ValidationError`** when
  `producer()` is called. If your writer fences the stream first, it fences
  out the old writer and then fails. Fix the value, and create the producer
  before fencing. See [Append sessions and producers](#append-sessions-and-producers).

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

You can still catch SDK and service errors with `except S2Error`. The
subclasses changed:

- `S2ClientError` is removed. Errors the SDK raises itself have their own
  types: `ValidationError`, `ConnectError`, `ConnectionLostError`,
  `TimeoutError`, `ProtocolError`, `ClientClosedError`, `SessionClosedError`
  and `AbortedError`.
- `S2ServerError` is now `ServerError`. It covers non-2xx responses and
  terminal errors reported by the server on a session. `status_code` is now
  `status`, and `code` is `None` when the response carries no code (it used to
  be `"unknown"`).
  The old constructor took `(code, message, status_code)`. Passing those
  arguments positionally now raises `TypeError`, because `status` must be an
  integer. Use keywords in fixtures, e.g.
  `ServerError(status=404, message="missing", code="stream_not_found")`.
- `AppendConditionError` is removed. Catch `SeqNumMismatchError` and
  `FencingTokenMismatchError`, which are now direct subclasses of `ServerError`.
- `SeqNumMismatchError.expected_seq_num` is now `assignable_seq_num`.
- `FencingTokenMismatchError.expected_fencing_token` is now
  `current_fencing_token`.
- `SeqNumMismatchError`, `FencingTokenMismatchError`, and `ReadUnwrittenError`
  now take `(message, assignable_seq_num)`, `(message, current_fencing_token)`,
  and `(message, tail)` instead of `(code, message, status_code, ...)` (the
  HTTP status is fixed by each subclass).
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
Unary `read()` still returns a `ReadBatch` with a `records` list, and also
accepts `retry_policy=ReadRetryPolicy.UNBOUNDED` to retry retryable errors
without being capped by `Retry.max_attempts`.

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

To keep reading a batch at a time, call `stream.read_batch_session()` in place
of `stream.read_session()`. It takes the same arguments and returns a
`ReadBatchSession`, which yields non-empty `ReadBatch` values and otherwise
behaves as described below, a batch at a time. Heartbeats are still not
yielded as empty batches; see "Detecting a quiet stream".

- `caught_up()` is replaced by `until_caught_up()`, which yields records up
  to the last observed tail. A session bound (`count`, `bytes`, `until` or
  `wait`) can also end iteration normally, even short of the tail. Check
  `session.is_caught_up` before declaring replay complete and `session.is_open`
  to see whether you can keep tailing. A final bounded record can leave the
  session both caught up and closed.
- `is_caught_up` is a property, not a method.
- New properties: `next_seq_num`, `last_observed_tail` and `is_open`.
- Opening a session sends no request. The first request goes out when you
  first wait for a record, and no records are fetched ahead of what you ask for.
- `read_session(retry_policy=ReadRetryPolicy.UNBOUNDED)` keeps reconnecting
  regardless of `Retry.max_attempts`.
- A session with no `count`, `bytes`, `until` or `wait` no longer ends when the
  server closes the response; it reconnects.

#### Before
```python
async with stream.read_session(start=SeqNum(0), ignore_command_records=True) as session:
    async for batch in session:
        for record in batch.records:
            handle(json.loads(record.body))
        if session.is_caught_up():
            break
```

#### After
```python
import json

from s2_sdk import S2Stream, SeqNum

async def replay(stream: S2Stream, count: int | None = None) -> bool:
    async with stream.read_session(start=SeqNum(0), count=count) as session:
        async for record in session.until_caught_up():
            if not record.is_command_record():
                handle(json.loads(record.body))
            save_checkpoint(record.seq_num + 1)
        return session.is_caught_up
```

Save the next sequence number after successfully processing or intentionally
skipping each record. For the tail position formerly returned by
`caught_up()`, read `session.last_observed_tail`. This is the tail reported
by the server and can be ahead of the records your application has processed.

If you previously awaited `session.caught_up()` from a readiness task while
iterating `session` in a background loop, run two loops over the same open
session instead — `until_caught_up()` stops at the tail without closing the
session, and iterating `session` continues tailing live records:

```python
async def replay_then_tail(stream: S2Stream, ready: asyncio.Event) -> None:
    async with stream.read_session(start=SeqNum(0)) as session:
        async for record in session.until_caught_up():
            if not record.is_command_record():
                apply(record)
        ready.set()
        async for record in session:
            if not record.is_command_record():
                apply(record)
```

#### Detecting a quiet stream

Both versions consume S2 heartbeats internally. In v0.14.0, cancelling a
pending read closed the session. Now an application can time out a single
read and continue on the same session without losing a record. For a
server-sent events handler, keep the session context open for the whole
request so that disconnecting also releases the S2 response.

```python
async with stream.read_session(start=SeqNum(resume_from)) as session:
    while True:
        try:
            async with asyncio.timeout(15):
                record = await anext(session)
        except asyncio.TimeoutError:
            await send_keepalive()
            continue
        except StopAsyncIteration:
            break
        await send(record)
```

`asyncio.TimeoutError` here means no record arrived within the handler's
15-second deadline. An SDK failure, including `s2_sdk.TimeoutError`,
propagates out of the handler. Subsequent reads from the failed session raise
the same error.

To see the heartbeats themselves, call `session.next_event()` in place of
`anext(session)`. It returns a `RecordEvent`, a `HeartbeatEvent` carrying the
stream's tail, or `None` once the session has finished. The service sends a
heartbeat when a session that follows the tail has no records to deliver, so
one arriving shows the session is alive while the stream is quiet.

```python
while (event := await session.next_event()) is not None:
    match event:
        case RecordEvent(record):
            await send(record)
        case HeartbeatEvent(tail):
            await send_keepalive()
```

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
    async with Batcher(records, match_seq_num=0) as batches:
        async for batch in batches:
            await session.submit(batch)
```

Use `async with` (or `await batches.aclose()` / `contextlib.aclosing`) whenever
the loop might exit early. A bare `break` leaves the batcher open. When linger
expires, one receive can remain pending while you handle the batch and can take
the next record. On a shared queue, that record can be discarded at close. Items
put into the queue after `aclose()` returns remain available to its other
consumers.

### Append sessions and producers

- `append_session(max_unacked_batches=...)` is removed. Use
  `max_unacked_bytes`.
- `Producer` requires `max_unacked_bytes` to be at least twice
  `Batching.max_batch_bytes`. With the default `Batching()` that minimum is
  2 MiB, so `producer(max_unacked_bytes=ONE_MIB)`, which used to work, is now a
  `ValidationError`. Raise `max_unacked_bytes` or lower `max_batch_bytes`.
- With `linger=0`, a `Producer` schedules an immediate flush. It used to
  hold records until a batch filled. Records accepted before the event loop
  runs the flush can still share a batch.
- `submit()` on a session or producer that is closing or closed fails with
  `SessionClosedError`. Its `failure` attribute holds the error that closed the
  session, if any.
- When a session fails, check each pending ticket:
  - **Oldest batch rejected before writing:** gets that error directly (e.g.
    `SeqNumMismatchError`, with `has_no_side_effects == True`).
  - **Batch that may already have been appended:** if a batch was sent on an
    earlier attempt whose outcome is unknown (for example, the connection
    dropped before an ack arrived) and a retry then fails with an error whose
    `has_no_side_effects` is `True` (such as `ConnectError` or
    `SeqNumMismatchError`), the SDK wraps that final error in
    `IndefiniteAppendError` so `has_no_side_effects` stays `False` (the final
    error is still on `err.final_attempt_error` / `err.root_cause()`). If the
    final error is already uncertain (such as `ConnectionLostError` or
    `TimeoutError`), the ticket gets it directly without wrapping.
  - **Unsent work:** batches queued behind a rejected batch and records still
    waiting for linger get `SessionClosedError` (`has_no_side_effects == True`).
- Both types gain `abort()`, and `AppendSession` gains `flush()`. See
  [Worker shutdown](#worker-shutdown).
- Call `state()` for a frozen `AppendSessionState` or `ProducerState`.
  Each snapshot contains `status` (`"open"`, `"closing"`, `"closed"` or
  `"failed"`), `failure` (set on failure), `unacked_bytes` and `last_ack`.
  The session counts `unacked_batches` and `acked_batches`. The producer
  counts `unacked_records` and `acked_records`.

#### Before
```python
session = stream.append_session(max_unacked_bytes=ONE_MIB, max_unacked_batches=10)
```

#### After
```python
session = stream.append_session(max_unacked_bytes=ONE_MIB)
```

#### Worker shutdown

`await submit(...)` means the SDK accepted the work. Await the returned ticket
before checkpointing the corresponding source item.

```python
async with stream.producer() as producer:
    ticket = await producer.submit(record)
    await ticket
    await checkpoint(source_item)
```

On planned shutdown, stop taking new work and let the producer or append
session exit its context normally. This calls `close()` and waits for accepted
work before you close the shared `S2` client. To drain work submitted so far
while keeping the session open, use `await producer.flush()` or
`await session.flush()`.

An ordinary `Exception` from the context body still runs `close()` before
propagating. In v0.14.0 context exit attempted to drain even on task
cancellation. Now `CancelledError` escaping the context, cancellation during
context exit, or an explicit `abort()` aborts the session. An unsent record
still waiting for linger gets `SessionClosedError`. A sent record may already
have been appended.

### Management: ensure, reconfigure and delete

- `EnsureStatus.CONFIG_UPDATED` and `EnsureStatus.CONFIG_UNCHANGED` are now
  `EnsureStatus.UPDATED` and `EnsureStatus.NOOP`.
- `reconfigure_basin()` and `reconfigure_stream()` now take
  `BasinReconfiguration` and `StreamReconfiguration` (with
  `TimestampingReconfiguration` for nested timestamping updates). Fields default
  to `UNSET` (left unchanged on the server); passing `None` resets a field to
  the server's default.
- `delete_basin()` and `delete_stream()` no longer take `ignore_not_found`.
  They succeed when the resource is already gone, as do `revoke_access_token()`
  and `delete_network_policy()`.

#### Before
```python
await s2.reconfigure_basin(
    "my-basin",
    config=BasinConfig(create_stream_on_append=True),
)
await s2.delete_basin("my-basin", ignore_not_found=True)
```

#### After
```python
await s2.reconfigure_basin(
    "my-basin",
    config=BasinReconfiguration(
        create_stream_on_append=True,
        default_stream_config=StreamReconfiguration(retention_policy=None),
    ),
)
await s2.delete_basin("my-basin")
```

### Metrics

Metric datapoint timestamps are timezone-aware `datetime` values instead of
integers, and `start` / `end` accept a timezone-aware `datetime` (for example
`datetime.now(timezone.utc)`) as well as an `int` — a naive `datetime` raises
`ValidationError`.
`AccountMetricSet.TOKEN_ACTIVITY`, the `token_ids` parameter on
`account_metrics()`, and `RecordMetric` are also available.

### Client

- `S2.from_env()` builds a client from `S2_ACCESS_TOKEN`, and from
  `S2_ACCOUNT_ENDPOINT` and `S2_BASIN_ENDPOINT` when both are set.
- `Endpoints` must give the account and basin endpoints together, or use
  `Endpoints.single(endpoint)` when one direct endpoint serves both. An endpoint
  with a path, query or credentials is a `ValidationError`.
- Derived handles share the parent client's connection pool and `close()`
  lifecycle, inheriting any settings left unset: `S2.with_access_token()`,
  `with_retry()` on `S2`, `S2Basin` and `S2Stream`, and
  `S2Stream.with_stream_config()` / `S2Stream.with_encryption_key()`.
- After `S2.close()`, calls on the client and on its basins and streams fail
  with `ClientClosedError`.
- `Retry.on_retry` is a new optional callback. The SDK calls it with a
  `RetryEvent` (error, attempt, max_attempts, delay, operation, basin and
  stream) each time a failed attempt of a call or session is about to be
  retried. Use it to count retries or to notice a session that keeps
  reconnecting.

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
