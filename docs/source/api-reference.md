# API Reference

```{eval-rst}
.. module:: s2_sdk

.. autoclass:: S2
    :members:


.. autoclass:: S2Basin()
    :members:


.. autoclass:: S2Stream()
    :members:


.. autoclass:: AppendSession()
    :members:

.. autoclass:: AppendSessionState()
    :members:

.. autoclass:: BatchSubmitTicket()
    :members:

.. autoclass:: ReadSession()
    :members:
    :inherited-members:

.. autoclass:: ReadBatchSession()
    :members:
    :inherited-members:

.. autoclass:: Producer()
    :members:

.. autoclass:: ProducerState()
    :members:

.. autoclass:: RecordSubmitTicket()
    :members:

.. autoclass:: Endpoints
    :members:


.. autoclass:: Timeout(request: timedelta = timedelta(seconds=5), connection: timedelta = timedelta(seconds=3))
    :members:

.. autoclass:: Retry(max_attempts: int = 3, min_base_delay: timedelta = timedelta(milliseconds=100), max_base_delay: timedelta = timedelta(seconds=1), append_retry_policy: AppendRetryPolicy = AppendRetryPolicy.ALL, on_retry: Callable[[RetryEvent], object] | None = None)
    :members:

.. autoclass:: Timing(on_append: Callable[[AppendTimingEvent], object] | None = None, on_read: Callable[[ReadTimingEvent], object] | None = None)
    :members:

.. autoclass:: Batching(max_batch_records: int = 1000, max_batch_bytes: int = 1048576, linger: timedelta = timedelta(milliseconds=5))
    :members:

.. autoclass:: AppendRecord(body: bytes, headers: list[tuple[bytes, bytes]] = [], timestamp: int | None = None)
    :members:

.. autoclass:: AppendInput
    :members:

.. autoclass:: AppendAck()
    :members:

.. autoclass:: RecordAck()
    :members:

.. autoclass:: StreamPosition()
    :members:

.. autoclass:: ReadBatch()
    :members:

.. autoclass:: SequencedRecord()
    :members:

.. autoclass:: RecordEvent()
    :members:

.. autoclass:: BatchEvent()
    :members:

.. autoclass:: HeartbeatEvent()
    :members:

.. autodata:: ReadEvent

.. autodata:: ReadBatchEvent

.. autoclass:: RetryEvent()
    :members:

.. autoclass:: AppendTimingEvent()
    :members:

.. autoclass:: RecordTiming()
    :members:

.. autoclass:: ReadTimingEvent()
    :members:

.. autoclass:: SeqNum
    :members:

.. autoclass:: Timestamp
    :members:

.. autoclass:: TailOffset
    :members:

.. autoclass:: Page()
    :members:

.. autoclass:: CommandRecord()
    :members:


.. autofunction:: metered_bytes

.. autodata:: MIN_RECORD_BYTES

.. autodata:: MAX_RECORD_BYTES

.. autodata:: MAX_BATCH_RECORDS

.. autodata:: MAX_BATCH_BYTES

.. autodata:: MAX_FENCING_TOKEN_BYTES

.. autoclass:: Batcher
    :members:

.. autoclass:: BatchAccumulator
    :members:

.. autofunction:: batch_records

.. autoenum:: Compression

.. autoenum:: AppendRetryPolicy

.. autoenum:: ReadRetryPolicy

.. autoenum:: Encryption

.. autoenum:: TimestampingMode

.. autoclass:: Timestamping
    :members:

.. autoclass:: TimestampingReconfiguration
    :members:

.. autoclass:: StreamConfig
    :members:

.. autoclass:: StreamReconfiguration
    :members:

.. autoclass:: BasinConfig
    :members:

.. autoclass:: BasinReconfiguration
    :members:

.. autodata:: UNSET
    :no-value:

.. autoclass:: LocationInfo()
    :members:

.. autoclass:: AwsPrivateNet()
    :members:

.. autoclass:: BasinInfo()
    :members:

.. autoclass:: StreamInfo()
    :members:

.. autoclass:: EnsuredBasinInfo()
    :members:

.. autoclass:: EnsuredStreamInfo()
    :members:

.. autoenum:: EnsureStatus

.. autoclass:: ExactMatch
    :members:

.. autoclass:: PrefixMatch
    :members:

.. autoenum:: Permission

.. autoenum:: Operation

.. autoclass:: OperationGroupPermissions
    :members:

.. autoclass:: AccessTokenScope(basins: ExactMatch | PrefixMatch | Unknown | None = None, streams: ExactMatch | PrefixMatch | Unknown | None = None, access_tokens: ExactMatch | PrefixMatch | Unknown | None = None, op_groups: OperationGroupPermissions | None = None, ops: list[Operation] = [])
    :members:

.. autoclass:: AccessTokenInfo()
    :members:

.. autoclass:: PublicNetCidrs
    :members:

.. autoclass:: AwsPrivateNetPolicy
    :members:

.. autoclass:: NetworkPolicy(public_net: PublicNetCidrs | Unknown | None = None, private_net: AwsPrivateNetPolicy | Unknown | None = None)
    :members:

.. autoclass:: NetworkPolicyInfo()
    :members:

.. autoenum:: MetricUnit

.. autoenum:: TimeseriesInterval

.. autoenum:: AccountMetricSet

.. autoenum:: BasinMetricSet

.. autoenum:: StreamMetricSet

.. autoclass:: Scalar()
    :members:

.. autoclass:: Accumulation()
    :members:

.. autoclass:: Gauge()
    :members:

.. autoclass:: Label()
    :members:

.. autoclass:: RecordMetric()
    :members:

.. autoclass:: Unknown()
    :members:

.. autoclass:: S2Error()
    :members:

.. autoclass:: ValidationError()
    :members:
    :show-inheritance:

.. autoclass:: ConnectError()
    :members:
    :show-inheritance:

.. autoclass:: ConnectionLostError()
    :members:
    :show-inheritance:

.. autoclass:: TimeoutError()
    :members:
    :show-inheritance:

.. autoclass:: ProtocolError()
    :members:
    :show-inheritance:

.. autoclass:: ClientClosedError()
    :members:
    :show-inheritance:

.. autoclass:: SessionClosedError()
    :members:
    :show-inheritance:

.. autoclass:: AbortedError()
    :members:
    :show-inheritance:

.. autoclass:: ServerError()
    :members:
    :show-inheritance:

.. autoclass:: SeqNumMismatchError()
    :members:
    :show-inheritance:

.. autoclass:: FencingTokenMismatchError()
    :members:
    :show-inheritance:

.. autoclass:: ReadUnwrittenError()
    :members:
    :show-inheritance:

.. autoclass:: IndefiniteAppendError()
    :members:
    :show-inheritance:
```
