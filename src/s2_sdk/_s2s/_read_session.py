import asyncio
import builtins
import logging
import math
import time
from collections.abc import AsyncGenerator
from typing import Any

import s2_sdk._generated.s2.v1.s2_pb2 as pb
from s2_sdk._client import HttpClient
from s2_sdk._exceptions import ProtocolError, TimeoutError, server_error
from s2_sdk._mappers import (
    read_batch_from_proto,
    read_limit_params,
    read_start_params,
    stream_config_header,
)
from s2_sdk._read_session import (
    _ReadSessionBatch,
    _ReadSessionEvent,
    _ReadSessionHeartbeat,
    _ReadSessionRetrying,
)
from s2_sdk._retrier import (
    AdvisedReconnectLimiter,
    Attempt,
    compute_backoff,
    http_retry_on,
    requires_reconnect,
)
from s2_sdk._s2s import _stream_records_path
from s2_sdk._s2s._protocol import read_messages
from s2_sdk._types import (
    _S2_ENCRYPTION_KEY_HEADER,
    _S2_STREAM_CONFIG_HEADER,
    ReadLimit,
    Retry,
    SeqNum,
    StreamConfig,
    TailOffset,
    Timestamp,
    metered_bytes,
)

logger = logging.getLogger(__name__)

_HEARTBEAT_TIMEOUT = 20.0  # seconds


async def run_read_session(
    client: HttpClient,
    stream_name: str,
    start: SeqNum | Timestamp | TailOffset,
    limit: ReadLimit | None,
    until_timestamp: int | None,
    clamp_to_tail: bool,
    wait: int | None,
    retry: Retry,
    encryption_key: str | None = None,
    stream_config: StreamConfig | None = None,
) -> AsyncGenerator[_ReadSessionEvent, None]:
    params = _build_read_params(start, limit, until_timestamp, clamp_to_tail, wait)
    max_retries = retry._max_retries()
    min_base_delay = retry.min_base_delay.total_seconds()
    max_base_delay = retry.max_base_delay.total_seconds()
    attempt = Attempt(0)
    reconnect_limiter = AdvisedReconnectLimiter()

    remaining_count = limit.count if limit and limit.count is not None else None
    remaining_bytes = limit.bytes if limit and limit.bytes is not None else None

    last_tail_at: float | None = None

    headers = {"content-type": "s2s/proto"}
    if encryption_key is not None:
        headers[_S2_ENCRYPTION_KEY_HEADER] = encryption_key
    if stream_config is not None:
        headers[_S2_STREAM_CONFIG_HEADER] = stream_config_header(stream_config)

    while True:
        if wait is not None:
            params["wait"] = _remaining_wait(wait, last_tail_at)

        reconnect = False
        try:
            async with client.streaming_request(
                "GET",
                _stream_records_path(stream_name),
                params=params,
                headers=headers,
            ) as response:
                if response.status_code != 200:
                    body = await response.aread()
                    raise server_error(response.status_code, body)

                messages = read_messages(response.aiter_bytes())
                reconnect_advice_seen = False
                while True:
                    try:
                        message = await asyncio.wait_for(
                            messages.__anext__(), timeout=_HEARTBEAT_TIMEOUT
                        )
                    except StopAsyncIteration:
                        break
                    except builtins.TimeoutError:
                        raise TimeoutError("Read session heartbeat timeout")

                    if attempt.value > 0:
                        attempt.value = 0

                    reconnect_after_delivery = False
                    if message.reconnect_advised and not reconnect_advice_seen:
                        reconnect_advice_seen = True
                        response.retire_connection()
                        reconnect_after_delivery = (
                            reconnect_limiter.try_acquire_advised_reconnect()
                        )

                    proto_batch = pb.ReadBatch()
                    proto_batch.ParseFromString(message.body)
                    batch = read_batch_from_proto(proto_batch)

                    if batch.tail is not None:
                        last_tail_at = time.monotonic()

                    if batch.records:
                        last_record = batch.records[-1]
                        params["seq_num"] = last_record.seq_num + 1
                        params.pop("timestamp", None)
                        params.pop("tail_offset", None)

                        if remaining_count is not None:
                            remaining_count = max(
                                remaining_count - len(batch.records), 0
                            )
                            params["count"] = remaining_count
                        if remaining_bytes is not None:
                            remaining_bytes = max(
                                remaining_bytes - metered_bytes(batch.records), 0
                            )
                            params["bytes"] = remaining_bytes
                    elif batch.tail is not None:
                        params["seq_num"] = batch.tail.seq_num
                        params.pop("timestamp", None)
                        params.pop("tail_offset", None)

                    if batch.records:
                        yield _ReadSessionBatch(batch)
                    elif batch.tail is not None:
                        yield _ReadSessionHeartbeat(batch.tail)
                    else:
                        raise ProtocolError(
                            "Read session received an empty batch without a tail"
                        )

                    if reconnect_after_delivery:
                        if remaining_count == 0 or remaining_bytes == 0:
                            return
                        logger.debug("reconnecting read session on server advice")
                        yield _ReadSessionRetrying()
                        reconnect = True
                        break

            if reconnect:
                continue
            return
        except Exception as e:
            reconnect_required = requires_reconnect(e)
            if reconnect_required and (remaining_count == 0 or remaining_bytes == 0):
                return
            if http_retry_on(e) and (reconnect_required or attempt.value < max_retries):
                yield _ReadSessionRetrying()
                if reconnect_required:
                    reconnect_limiter.record_reconnect()
                    backoff = 0.0
                    logger.debug("reconnecting read session while server drains")
                else:
                    backoff = compute_backoff(
                        attempt.value,
                        min_base_delay=min_base_delay,
                        max_base_delay=max_base_delay,
                    )
                    logger.debug(
                        "retrying read session: error=%s backoff=%.3fs retries_remaining=%d",
                        e,
                        backoff,
                        max_retries - attempt.value - 1,
                    )
                await asyncio.sleep(backoff)
                if not reconnect_required:
                    attempt.value += 1
            else:
                logger.debug(
                    "not retrying read session: error=%s is_retryable=%s retries_exhausted=%s",
                    e,
                    http_retry_on(e),
                    attempt.value >= max_retries,
                )
                raise e


def _build_read_params(
    start: SeqNum | Timestamp | TailOffset,
    limit: ReadLimit | None,
    until_timestamp: int | None,
    clamp_to_tail: bool,
    wait: int | None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    params.update(read_start_params(start))
    params.update(read_limit_params(limit))
    if until_timestamp is not None:
        params["until"] = until_timestamp
    if clamp_to_tail:
        params["clamp"] = "true"
    if wait is not None:
        params["wait"] = wait
    return params


def _remaining_wait(baseline: int, last_tail_at: float | None) -> int:
    if last_tail_at is None:
        return baseline
    elapsed = math.ceil(time.monotonic() - last_tail_at)
    return max(0, baseline - elapsed)
