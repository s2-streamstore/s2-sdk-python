from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import (
    Callable,
    Final,
    Generic,
    Iterable,
    Literal,
    NamedTuple,
    TypeAlias,
    TypeVar,
)

from s2_sdk._exceptions import S2Error, ValidationError, fallible

T = TypeVar("T")

ONE_MIB = 1024 * 1024

MIN_RECORD_BYTES = 8
"""Metered bytes of the smallest record: one with no headers and an empty body."""

MAX_RECORD_BYTES = ONE_MIB
"""Maximum metered bytes of a record."""

MAX_BATCH_RECORDS = 1000
"""Maximum number of records in a batch."""

MAX_BATCH_BYTES = ONE_MIB
"""Maximum metered bytes of a batch."""

MAX_FENCING_TOKEN_BYTES = 36
"""Maximum length of a fencing token, in UTF-8 bytes."""
_S2_ENCRYPTION_KEY_HEADER = "s2-encryption-key"
_S2_STREAM_CONFIG_HEADER = "s2-stream-config"


_U64_MAX = 2**64 - 1
_U32_MAX = 2**32 - 1


def _check_int(name: str, value: object, lo: int = 0, hi: int = _U64_MAX) -> None:
    """Fail unless ``value`` is an ``int`` in ``lo..hi``; it is never coerced."""
    if type(value) is int and lo <= value <= hi:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{name} must be an integer, got {value!r}")
    if not lo <= value <= hi:
        raise ValidationError(f"{name} must be between {lo} and {hi}, got {value}")


def _check_duration(name: str, value: object, *, positive: bool = False) -> None:
    if not isinstance(value, timedelta):
        raise ValidationError(f"{name} must be a timedelta, got {value!r}")
    if value < timedelta(0) or (positive and value == timedelta(0)):
        bound = "greater than 0" if positive else "at least 0"
        raise ValidationError(f"{name} must be {bound}, got {value}")


_DNS_LABEL = re.compile(r"[A-Za-z0-9_]([A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?")
_BASIN_PLACEHOLDER = "{basin}."


class _Endpoint(NamedTuple):
    scheme: str
    host: str
    port: int | None
    placeholder: bool

    def url(self, basin: str | None = None) -> str:
        host = f"{basin}.{self.host}" if self.placeholder else self.host
        port = "" if self.port is None else f":{self.port}"
        return f"{self.scheme}://{host}{port}"


def _is_ipv4(host: str) -> bool:
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        return False
    return True


def _is_dns_name(host: str) -> bool:
    name = host[:-1] if host.endswith(".") else host
    labels = name.split(".")
    # An all-numeric last label can only be an IPv4 address.
    return (
        0 < len(name) <= 253
        and all(_DNS_LABEL.fullmatch(label) for label in labels)
        and not labels[-1].isdigit()
    )


def _parse_endpoint(kind: str, value: object, *, basin: bool = False) -> _Endpoint:
    def invalid(why: str) -> ValidationError:
        return ValidationError(f"Invalid {kind} endpoint {value!r}: {why}")

    if not isinstance(value, str) or not value:
        raise invalid("must be a non-empty string")
    scheme, sep, rest = value.partition("://")
    if not sep:
        scheme, rest = "https", value
    scheme = scheme.lower()
    if scheme not in ("http", "https"):
        raise invalid("scheme must be http or https")
    if rest.endswith("/"):
        rest = rest[:-1]
    if any(ch in rest for ch in ("/", "?", "#")):
        raise invalid("must not include a path, query, or fragment")
    if "@" in rest:
        raise invalid("must not include credentials")
    placeholder = basin and rest.startswith(_BASIN_PLACEHOLDER)
    if placeholder:
        rest = rest[len(_BASIN_PLACEHOLDER) :]
    port: int | None = None
    if rest.startswith("["):
        host, sep, port_text = rest.partition("]")
        if not sep:
            raise invalid("malformed IPv6 address")
        host += sep
        if port_text:
            if not port_text.startswith(":"):
                raise invalid("unexpected characters after the IPv6 address")
            port_text = port_text[1:]
            has_port = True
        else:
            has_port = False
        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            raise invalid("malformed IPv6 address") from None
        is_ip = True
    else:
        host, sep, port_text = rest.partition(":")
        has_port = bool(sep)
        is_ip = _is_ipv4(host)
        if not is_ip and not _is_dns_name(host):
            raise invalid("host must be a DNS name or an IP address")
    if has_port:
        if not (port_text.isascii() and port_text.isdigit() and len(port_text) <= 5):
            raise invalid("port must be a number from 1 to 65535")
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise invalid("port must be a number from 1 to 65535")
    if placeholder and is_ip:
        raise invalid("{basin}. must be followed by a DNS name")
    return _Endpoint(scheme, host, port, placeholder)


class _DocEnum(Enum):
    def __new__(cls, value, doc=None):
        self = object.__new__(cls)
        self._value_ = value
        if doc is not None:
            self.__doc__ = doc
        return self

    def __repr__(self) -> str:
        return f"{type(self).__name__}.{self.name}"


class _OpenEnum(_DocEnum):
    # Values returned by the service can gain new members. An unrecognized one is
    # kept as a member whose name and value are the wire string, so a newer
    # service does not fail parsing and the value can be sent back unchanged.
    @classmethod
    def _missing_(cls, value):
        if not isinstance(value, str):
            return None
        member = object.__new__(cls)
        member._name_ = value
        member._value_ = value
        return cls._value2member_map_.setdefault(value, member)


class _UnsetType(Enum):
    UNSET = "UNSET"

    def __repr__(self) -> str:
        return "UNSET"


UNSET: Final = _UnsetType.UNSET
"""Sentinel indicating a reconfiguration or override field is left unchanged."""


@dataclass(slots=True)
class Unknown:
    """A kind of value returned by the service that this SDK version does not recognize.

    Only the kind is kept, so it cannot be sent back to the service.
    """

    kind: str
    """Name of the kind, as returned by the service."""


class Compression(_DocEnum):
    """Compression algorithm for requests and responses."""

    NONE = "none"
    ZSTD = "zstd"
    GZIP = "gzip"


class AppendRetryPolicy(_DocEnum):
    """Policy controlling when append operations are retried."""

    ALL = "all", "Retry all retryable errors."
    NO_SIDE_EFFECTS = (
        "no-side-effects",
        "Retry only when no server-side mutation could have occurred.",
    )


class ReadRetryPolicy(_DocEnum):
    """Policy controlling how long a read keeps retrying."""

    BUDGETED = "budgeted", "Give up after ``max_attempts`` consecutive failed attempts."
    UNBOUNDED = (
        "unbounded",
        "Ignore ``max_attempts`` and retry every retryable error.",
    )


class Encryption(_OpenEnum):
    """Encryption algorithm."""

    AEGIS_256 = "aegis-256", "AEGIS-256."
    AES_256_GCM = "aes-256-gcm", "AES-256-GCM."


class Endpoints:
    """S2 service endpoints. See `endpoints <https://s2.dev/docs/api/endpoints>`_."""

    __slots__ = ("_account", "_basin", "_direct")

    @fallible
    def __init__(self, account: str | None = None, basin: str | None = None):
        if account is None or basin is None:
            raise ValidationError(
                "Account and basin endpoints must be provided together"
            )
        self._account = _parse_endpoint("account", account)
        self._basin = _parse_endpoint("basin", basin, basin=True)
        if self._account.scheme != self._basin.scheme:
            raise ValidationError(
                "Account and basin endpoints must have the same scheme"
            )
        self._direct = not self._basin.placeholder

    @classmethod
    def default(cls) -> Endpoints:
        """Construct default S2 cloud endpoints."""
        return cls(
            account="https://a.s2.dev",
            basin="https://{basin}.b.s2.dev",
        )

    @classmethod
    @fallible
    def single(cls, endpoint: str) -> Endpoints:
        """Construct endpoints where one direct endpoint serves both account and
        basin requests.

        Args:
            endpoint: Direct endpoint URL (without ``{basin}.``).
        """
        return cls(account=endpoint, basin=endpoint)

    @classmethod
    @fallible
    def from_env(cls) -> Endpoints:
        """Construct endpoints from ``S2_ACCOUNT_ENDPOINT`` and ``S2_BASIN_ENDPOINT`` environment variables."""
        endpoints = cls._from_env()
        if endpoints is None:
            raise ValidationError(
                "Both S2_ACCOUNT_ENDPOINT and S2_BASIN_ENDPOINT must be set"
            )
        return endpoints

    @classmethod
    def _from_env(cls) -> Endpoints | None:
        """Endpoints from the environment, or ``None`` when neither variable is set.

        An empty variable counts as unset.
        """
        account = os.getenv("S2_ACCOUNT_ENDPOINT") or None
        basin = os.getenv("S2_BASIN_ENDPOINT") or None
        if account is None and basin is None:
            return None
        if account is None or basin is None:
            raise ValidationError(
                "S2_ACCOUNT_ENDPOINT and S2_BASIN_ENDPOINT must be set together"
            )
        return cls(account=account, basin=basin)

    def _account_url(self) -> str:
        return self._account.url()

    def _basin_url(self, basin_name: str) -> str:
        return self._basin.url(basin_name)

    def _is_direct_basin(self) -> bool:
        return self._direct

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Endpoints):
            return NotImplemented
        return self._account == other._account and self._basin == other._basin

    def __repr__(self) -> str:
        return (
            f"Endpoints(account={self._account.url()!r}, "
            f"basin={self._basin.url('{basin}')!r})"
        )


@dataclass(slots=True)
class Timeout:
    """Timeout configuration."""

    request: timedelta = field(default_factory=lambda: timedelta(seconds=5))
    """Timeout for read, write, and pool operations. Default is 5 seconds."""

    connection: timedelta = field(default_factory=lambda: timedelta(seconds=3))
    """Timeout for establishing connections. Default is 3 seconds."""


@dataclass(frozen=True, slots=True)
class RetryEvent:
    """A failed attempt that is about to be retried. Passed to :attr:`Retry.on_retry`."""

    error: S2Error
    """Why the attempt failed."""

    attempt: int
    """Number of the attempt that failed, starting at 1. A session starts over
    at 1 once an attempt makes progress."""

    max_attempts: int | None
    """:attr:`Retry.max_attempts`, or ``None`` for a read session that retries
    without limit."""

    delay: timedelta
    """How long the SDK waits before the next attempt."""

    operation: str
    """What is being retried, such as ``S2Stream.append`` or ``ReadSession``."""

    basin: str | None = None
    """Name of the basin involved, if any."""

    stream: str | None = None
    """Name of the stream involved, if any."""


@dataclass(frozen=True, slots=True)
class RecordEvent:
    """A record, from :meth:`ReadSession.next_event`."""

    record: SequencedRecord


@dataclass(frozen=True, slots=True)
class BatchEvent:
    """A batch of records, from :meth:`ReadBatchSession.next_event`."""

    batch: ReadBatch


@dataclass(frozen=True, slots=True)
class HeartbeatEvent:
    """A heartbeat, from :meth:`ReadSession.next_event` or
    :meth:`ReadBatchSession.next_event`.

    The service sends one when a session that follows the tail has no records
    to deliver."""

    tail: StreamPosition
    """Tail of the stream when the heartbeat was sent."""


ReadEvent: TypeAlias = RecordEvent | HeartbeatEvent
"""What :meth:`ReadSession.next_event` returns."""

ReadBatchEvent: TypeAlias = BatchEvent | HeartbeatEvent
"""What :meth:`ReadBatchSession.next_event` returns."""


@dataclass(slots=True)
class Retry:
    """Retry configuration."""

    max_attempts: int = 3
    """Maximum number of attempts, including the initial try. Must be at least 1. Default is 3."""

    min_base_delay: timedelta = field(
        default_factory=lambda: timedelta(milliseconds=100)
    )
    """Minimum base delay between retries, before jitter. Default is 100 ms."""

    max_base_delay: timedelta = field(default_factory=lambda: timedelta(seconds=1))
    """Maximum base delay between retries, before jitter. Default is 1 second."""

    append_retry_policy: AppendRetryPolicy = AppendRetryPolicy.ALL
    """Policy controlling when append operations are retried. Default is ``ALL``."""

    on_retry: Callable[[RetryEvent], object] | None = None
    """Called each time a failed attempt is about to be retried, before the
    backoff delay. Use it to count retries or report that a long-lived session
    is struggling.

    It is a plain function, not a coroutine function, and runs inline on the
    event loop, so it must not block. Its return value is ignored and an
    exception it raises is logged at debug level and otherwise ignored. It is not
    called for the final error of a call or session, which is raised as usual."""

    def _max_retries(self) -> int:
        return max(self.max_attempts - 1, 0)


AppendTimingOperation: TypeAlias = Literal[
    "S2Stream.append", "AppendSession", "Producer"
]
ReadTimingOperation: TypeAlias = Literal[
    "S2Stream.read", "ReadSession", "ReadBatchSession"
]


@dataclass(frozen=True, slots=True)
class RecordTiming:
    """Monotonic timestamps for a single record in a :class:`Producer` batch.

    Instants are seconds from :func:`time.perf_counter`, shared process-wide
    with :class:`AppendTimingEvent` and :class:`ReadTimingEvent`.
    """

    seq_num: int
    """Sequence number assigned to this record."""

    submitted_at: float
    """Monotonic instant when :meth:`Producer.submit` took effect, before
    waiting for backpressure capacity."""

    accepted_at: float
    """Monotonic instant when the record was accepted after capacity was
    granted. May be later than ``submitted_at`` when waiting on
    ``max_unacked_bytes`` or an event-loop turn."""


@dataclass(frozen=True, slots=True, kw_only=True)
class AppendTimingEvent:
    """Monotonic lifecycle timing for an acknowledged batch.

    Passed to :attr:`Timing.on_append`. Instants are seconds from
    :func:`time.perf_counter` and satisfy
    ``submitted_at <= accepted_at <= first_sent_at <= sent_at <= acked_at``.
    """

    operation: AppendTimingOperation
    """Operation that appended the batch: ``"S2Stream.append"``,
    ``"AppendSession"``, or ``"Producer"``."""

    basin: str
    """Name of the basin."""

    stream: str
    """Name of the stream."""

    ack: AppendAck
    """Validated acknowledgement for the batch."""

    metered_bytes: int
    """Total metered bytes of the batch."""

    num_records: int
    """Number of records in the batch."""

    submitted_at: float
    """Monotonic instant when the batch was submitted: when
    :meth:`S2Stream.append` or :meth:`AppendSession.submit` took effect, or
    when a :class:`Producer` sealed the batch and handed it to its append
    session."""

    accepted_at: float
    """Monotonic instant when the batch was accepted after capacity was
    granted. Equal to ``submitted_at`` for :meth:`S2Stream.append`,
    :class:`Producer` batches, and uncontended :meth:`AppendSession.submit`
    calls."""

    first_sent_at: float
    """Monotonic instant immediately before the batch's bytes were first
    handed to the transport on any attempt."""

    sent_at: float
    """Monotonic instant immediately before the batch's bytes were handed to
    the transport on the winning attempt whose acknowledgement settled it."""

    acked_at: float
    """Monotonic instant when the valid acknowledgement was received and
    validated."""

    send_attempts: int
    """Number of attempts on which the batch was handed to the transport
    (at least 1)."""

    records: tuple[RecordTiming, ...] | None = None
    """Per-record timings in batch order for :class:`Producer` batches, or
    ``None`` for :meth:`S2Stream.append` and :class:`AppendSession`."""


@dataclass(frozen=True, slots=True, kw_only=True)
class ReadTimingEvent:
    """Monotonic delivery timing for a decoded non-empty read batch.

    Passed to :attr:`Timing.on_read`. ``received_at`` is in seconds from
    :func:`time.perf_counter`, shared process-wide with
    :class:`AppendTimingEvent`.
    """

    operation: ReadTimingOperation
    """Operation that delivered the batch: ``"S2Stream.read"``,
    ``"ReadSession"``, or ``"ReadBatchSession"``."""

    basin: str
    """Name of the basin."""

    stream: str
    """Name of the stream."""

    seq_num_ranges: tuple[range, ...]
    """Ordered, maximal contiguous half-open ``range(start, stop)`` intervals
    covering the batch's delivered sequence numbers (normally a single range)."""

    num_records: int
    """Number of records in the batch (at least 1)."""

    metered_bytes: int
    """Total metered bytes of the batch."""

    attempt: int
    """1-based attempt number that delivered the batch, captured before a
    session resets its retry budget."""

    received_at: float
    """Monotonic instant when the batch finished decoding (and passed session
    validation)."""


@dataclass(slots=True)
class Timing:
    """Timing callback configuration."""

    on_append: Callable[[AppendTimingEvent], object] | None = None
    """Called inline each time a logical batch is durably acknowledged by
    :meth:`S2Stream.append`, :class:`AppendSession`, or :class:`Producer`.

    Within a session, callbacks run serially in acknowledgement order after
    session state is updated and before affected tickets, ``flush()``, or
    ``close()`` settle. On :class:`Producer`, the callback runs once per
    logical batch (never a second time for the owned append session).

    It is a plain function, not a coroutine function, and runs inline on the
    event loop, so it must not block. Its return value is ignored and an
    exception it raises is logged at debug level and otherwise ignored."""

    on_read: Callable[[ReadTimingEvent], object] | None = None
    """Called inline each time a non-empty batch is decoded by
    :meth:`S2Stream.read`, :class:`ReadSession`, or :class:`ReadBatchSession`.

    On a session, the callback runs once per batch after the session's state is
    updated for that batch (or its first record) and before the item is
    delivered to iteration. Heartbeats do not invoke it.

    It is a plain function, not a coroutine function, and runs inline on the
    event loop, so it must not block. Its return value is ignored and an
    exception it raises is logged at debug level and otherwise ignored."""


@dataclass(slots=True)
class AppendRecord:
    """A record to append."""

    body: bytes | bytearray
    """Body of the record."""

    headers: list[tuple[bytes, bytes]] = field(default_factory=list)
    """Headers for the record."""

    timestamp: int | None = None
    """Timestamp for the record. Precise semantics depend on the stream's timestamping
    configuration."""


@dataclass(slots=True)
class AppendInput:
    """Input for :meth:`~S2Stream.append` and :meth:`AppendSession.submit`."""

    records: list[AppendRecord]
    """Batch of records to append atomically. Must contain 1--1000 records totalling at most
    1 MiB in metered bytes."""

    match_seq_num: int | None = None
    """Expected sequence number for the first record in the batch. If unset, no matching is
    performed. If set and mismatched, the append fails."""

    fencing_token: str | None = None
    """Fencing token to match against the stream's current fencing token. If unset, no matching
    is performed. If set and mismatched, the append fails."""


@dataclass(slots=True)
class StreamPosition:
    """Position of a record in a stream."""

    seq_num: int
    """Sequence number of the record."""

    timestamp: int
    """Timestamp of the record."""


@dataclass(slots=True)
class AppendAck:
    """Acknowledgement for an :class:`AppendInput`."""

    start: StreamPosition
    """Sequence number and timestamp of the first appended record."""

    end: StreamPosition
    """Sequence number of the last appended record + 1, and timestamp of the last appended
    record. ``end.seq_num - start.seq_num`` is the number of records appended."""

    tail: StreamPosition
    """Next sequence number to be assigned on the stream, and timestamp of the last record
    on the stream. Can be greater than ``end`` in case of concurrent appends."""

    def _copy(self) -> AppendAck:
        s, e, t = self.start, self.end, self.tail
        return AppendAck(
            StreamPosition(s.seq_num, s.timestamp),
            StreamPosition(e.seq_num, e.timestamp),
            StreamPosition(t.seq_num, t.timestamp),
        )


_AppendStatus = Literal["open", "closing", "closed", "failed"]


@dataclass(frozen=True, slots=True)
class AppendSessionState:
    """Point-in-time snapshot returned by :meth:`AppendSession.state`."""

    status: _AppendStatus
    """``open`` accepts batches, ``closing`` drains them, and ``closed`` or
    ``failed`` is terminal."""
    failure: S2Error | None
    """The error raised by :meth:`AppendSession.close` if ``failed``, otherwise ``None``."""
    unacked_bytes: int
    """Metered bytes of accepted batches without an outcome."""
    unacked_batches: int
    """Number of accepted batches without an outcome."""
    acked_batches: int
    """Number of durably acknowledged batches, including after close."""
    last_ack: AppendAck | None
    """The most recent batch acknowledgement, or ``None`` before the first ack."""


@dataclass(frozen=True, slots=True)
class ProducerState:
    """Point-in-time snapshot returned by :meth:`Producer.state`."""

    status: _AppendStatus
    """``open`` accepts records, ``closing`` drains them, and ``closed`` or
    ``failed`` is terminal."""
    failure: S2Error | None
    """The error raised by :meth:`Producer.close` if ``failed``, otherwise ``None``."""
    unacked_bytes: int
    """Metered bytes of accepted records without an outcome, including lingering records."""
    unacked_records: int
    """Number of accepted records without an outcome, including lingering records."""
    acked_records: int
    """Number of durably acknowledged records, including after close."""
    last_ack: AppendAck | None
    """The most recent batch acknowledgement, or ``None`` before the first ack."""


@dataclass(slots=True)
class RecordAck:
    """Acknowledgement for an appended record."""

    seq_num: int
    """Sequence number assigned to the record."""

    batch: AppendAck
    """Acknowledgement for the containing batch."""


@dataclass(slots=True)
class Batching:
    """Configuration for auto-batching records."""

    max_batch_records: int = 1000
    """Maximum number of records per batch. Must be between 1 and 1000. Default is 1000."""

    max_batch_bytes: int = ONE_MIB
    """Maximum metered bytes per batch. Must be between 8 and 1 MiB. Default is 1 MiB."""

    linger: timedelta = field(default_factory=lambda: timedelta(milliseconds=5))
    """Maximum time to wait for more records after a batch's first record,
    before the batch is complete. Default is 5 ms. Not used by
    :class:`BatchAccumulator` and :func:`batch_records`."""


@dataclass(slots=True)
class SequencedRecord:
    """Record read from a stream."""

    seq_num: int
    """Sequence number assigned to this record."""

    body: bytes
    """Body of this record."""

    headers: list[tuple[bytes, bytes]]
    """Series of name-value pairs for this record."""

    timestamp: int
    """Timestamp for this record."""

    def is_command_record(self) -> bool:
        """Check if this is a command record."""
        return len(self.headers) == 1 and self.headers[0][0] == b""


@dataclass(slots=True)
class ReadBatch:
    """Batch of records from a read."""

    records: list[SequencedRecord]
    """Records that are durably sequenced on the stream."""

    tail: StreamPosition | None = None
    """Tail position of the stream, present when reading recent records."""


class CommandRecord:
    """Factory class for creating command records."""

    FENCE = b"fence"
    TRIM = b"trim"

    @staticmethod
    @fallible
    def fence(token: str, timestamp: int | None = None) -> AppendRecord:
        """Create a fence command record.

        The fencing token must not exceed 36 bytes when UTF-8 encoded. An empty
        token clears the stream's fencing token.
        """
        encoded_token = token.encode()
        if len(encoded_token) > MAX_FENCING_TOKEN_BYTES:
            raise ValidationError("UTF-8 byte count of fencing token exceeds 36 bytes")
        if timestamp is not None:
            _check_int("timestamp", timestamp)
        return AppendRecord(
            body=encoded_token,
            headers=[(bytes(), CommandRecord.FENCE)],
            timestamp=timestamp,
        )

    @staticmethod
    @fallible
    def trim(seq_num: int, timestamp: int | None = None) -> AppendRecord:
        """Create a trim command record.

        Has no effect if the sequence number is smaller than the first existing record.
        """
        _check_int("seq_num", seq_num)
        if timestamp is not None:
            _check_int("timestamp", timestamp)
        return AppendRecord(
            body=seq_num.to_bytes(8, "big"),
            headers=[(bytes(), CommandRecord.TRIM)],
            timestamp=timestamp,
        )


def _snapshot_record(record: AppendRecord) -> AppendRecord:
    """A copy of ``record`` that later changes by the caller cannot reach."""
    headers = record.headers
    return AppendRecord(
        bytes(record.body),
        [(bytes(name), bytes(value)) for name, value in headers] if headers else [],
        record.timestamp,
    )


def _record_metered_bytes(record: AppendRecord | SequencedRecord) -> int:
    headers = record.headers
    if not headers:
        return 8 + len(record.body)
    total = 8 + 2 * len(headers) + len(record.body)
    for name, value in headers:
        total += len(name) + len(value)
    return total


def metered_bytes(
    records: AppendRecord
    | SequencedRecord
    | AppendInput
    | Iterable[AppendRecord | SequencedRecord],
) -> int:
    """Metered bytes of a record, or of a batch as the sum over its records.

    Each record is metered using the following formula:

    .. code-block:: python

        8 + 2 * len(headers)
        + sum((len(name) + len(value)) for (name, value) in headers)
        + len(body)

    """
    if isinstance(records, (AppendRecord, SequencedRecord)):
        return _record_metered_bytes(records)
    if isinstance(records, AppendInput):
        records = records.records
    total = 0
    for record in records:
        headers = record.headers
        if not headers:
            total += 8 + len(record.body)
        else:
            hbytes = 8 + 2 * len(headers) + len(record.body)
            for name, value in headers:
                hbytes += len(name) + len(value)
            total += hbytes
    return total


@dataclass(slots=True)
class SeqNum:
    """Read starting from this sequence number."""

    value: int


@dataclass(slots=True)
class Timestamp:
    """Read starting from this timestamp."""

    value: int


@dataclass(slots=True)
class TailOffset:
    """Read starting from this many records before the tail."""

    value: int


@dataclass(slots=True)
class Page(Generic[T]):
    """A page of values."""

    items: list[T]
    """Items in this page."""

    has_more: bool
    """Whether there are more pages."""


@dataclass(slots=True)
class AwsPrivateNet:
    """AWS PrivateLink details for reaching a location over a private network."""

    service_name: str
    """Endpoint service name, for creating a VPC endpoint."""

    private_dns_name: str | None = None
    """Private DNS name of the endpoint service. With private DNS enabled on the VPC
    endpoint, it resolves to the endpoint, and can be used as the account endpoint so
    that account requests also go over PrivateLink."""


@dataclass(slots=True)
class LocationInfo:
    """Logical location of a basin.

    A basin's location is fixed for the lifetime of the basin. Public locations
    represent multi-tenant S2 deployments within public cloud regions, for
    example ``"aws:us-east-1"``. Private locations represent single-tenant S2
    deployments, restricted to accounts with access.

    See `basin locations <https://s2.dev/docs/concepts/basins#location>`_ for
    more.
    """

    name: str
    """Location name."""

    is_private: bool
    """Whether this location is an account-private placement."""

    storage_classes: list[str] | None = None
    """Storage classes available to the account in this location."""

    default_storage_class: str | None = None
    """Default storage class for this location."""

    private_net: AwsPrivateNet | Unknown | None = None
    """`Private networking <https://s2.dev/docs/platform/private-networking>`_
    details for the account in this location, which can differ between accounts.

    ``None`` until the account has a basin in this location, and when the
    location cannot be reached over a private network.
    """


class TimestampingMode(_OpenEnum):
    """Timestamping mode for appends. Timestamps are milliseconds since Unix epoch."""

    CLIENT_PREFER = (
        "client-prefer",
        "Prefer client-specified timestamp if present, otherwise use arrival time.",
    )
    CLIENT_REQUIRE = (
        "client-require",
        "Require a client-specified timestamp and reject if absent.",
    )
    ARRIVAL = (
        "arrival",
        "Use the arrival time and ignore any client-specified timestamp.",
    )


class Operation(_OpenEnum):
    """Granular operation for access token scoping."""

    LIST_BASINS = "list-basins"
    CREATE_BASIN = "create-basin"
    DELETE_BASIN = "delete-basin"
    RECONFIGURE_BASIN = "reconfigure-basin"
    GET_BASIN_CONFIG = "get-basin-config"
    ISSUE_ACCESS_TOKEN = "issue-access-token"
    REVOKE_ACCESS_TOKEN = "revoke-access-token"
    LIST_ACCESS_TOKENS = "list-access-tokens"
    LIST_STREAMS = "list-streams"
    CREATE_STREAM = "create-stream"
    DELETE_STREAM = "delete-stream"
    GET_STREAM_CONFIG = "get-stream-config"
    RECONFIGURE_STREAM = "reconfigure-stream"
    CHECK_TAIL = "check-tail"
    APPEND = "append"
    READ = "read"
    TRIM = "trim"
    FENCE = "fence"
    ACCOUNT_METRICS = "account-metrics"
    BASIN_METRICS = "basin-metrics"
    STREAM_METRICS = "stream-metrics"
    LIST_LOCATIONS = "list-locations"
    GET_DEFAULT_LOCATION = "get-default-location"
    SET_DEFAULT_LOCATION = "set-default-location"
    LIST_NETWORK_POLICIES = "list-network-policies"
    CREATE_NETWORK_POLICY = "create-network-policy"
    GET_NETWORK_POLICY = "get-network-policy"
    DELETE_NETWORK_POLICY = "delete-network-policy"


class Permission(_DocEnum):
    """Permission level for operation groups."""

    READ = "read"
    WRITE = "write"
    READ_WRITE = "read-write"


class MetricUnit(_OpenEnum):
    """Unit of a metric value."""

    BYTES = "bytes"
    OPERATIONS = "operations"
    USD = "usd"


class TimeseriesInterval(_OpenEnum):
    """Bucket interval for timeseries metrics."""

    MINUTE = "minute"
    HOUR = "hour"
    DAY = "day"


class AccountMetricSet(_DocEnum):
    """Available account-level metric sets."""

    ACTIVE_BASINS = "active-basins"
    ACCOUNT_OPS = "account-ops"
    ESTIMATED_BILLABLE_USAGE = "estimated-billable-usage"
    TOKEN_ACTIVITY = "token-activity"


class BasinMetricSet(_DocEnum):
    """Available basin-level metric sets."""

    STORAGE = "storage"
    APPEND_OPS = "append-ops"
    READ_OPS = "read-ops"
    READ_THROUGHPUT = "read-throughput"
    APPEND_THROUGHPUT = "append-throughput"
    BASIN_OPS = "basin-ops"


class StreamMetricSet(_DocEnum):
    """Available stream-level metric sets."""

    STORAGE = "storage"


@dataclass(slots=True)
class Timestamping:
    """Timestamping behavior for appends."""

    mode: TimestampingMode | None = None
    """Timestamping mode. Defaults to ``CLIENT_PREFER``."""

    uncapped: bool | None = None
    """Allow client-specified timestamps to exceed the arrival time."""


@dataclass(slots=True)
class StreamConfig:
    """Stream configuration."""

    storage_class: str | None = None
    """Storage class for recent appends. See :meth:`S2.list_locations`."""

    retention_policy: int | Literal["infinite"] | Unknown | None = None
    """Retention duration in seconds, or ``"infinite"``. Default is 7 days."""

    timestamping: Timestamping | None = None
    """Timestamping behavior for appends."""

    delete_on_empty_min_age: int | None = None
    """Minimum age in seconds before this stream can be automatically deleted if empty."""


@dataclass(slots=True)
class BasinConfig:
    """Basin configuration."""

    default_stream_config: StreamConfig | None = None
    """Default configuration for streams in this basin."""

    stream_cipher: Encryption | None = None
    """Encryption algorithm to apply to newly created streams in the basin."""

    create_stream_on_append: bool | None = None
    """Create stream on append if it doesn't exist."""

    create_stream_on_read: bool | None = None
    """Create stream on read if it doesn't exist."""


@dataclass(slots=True)
class TimestampingReconfiguration:
    """Partial update for :class:`Timestamping`.

    Omitted fields (``UNSET``) are left unchanged; ``None`` resets a field to
    the server's default.
    """

    mode: TimestampingMode | None | Literal[_UnsetType.UNSET] = UNSET
    """New timestamping mode, ``None`` to reset to default, or ``UNSET`` to leave unchanged."""

    uncapped: bool | None | Literal[_UnsetType.UNSET] = UNSET
    """New uncapped setting, ``None`` to reset to default, or ``UNSET`` to leave unchanged."""


@dataclass(slots=True)
class StreamReconfiguration:
    """Partial update for :class:`StreamConfig`.

    Omitted fields (``UNSET``) are left unchanged; ``None`` resets a field to
    the server's default.
    """

    storage_class: str | None | Literal[_UnsetType.UNSET] = UNSET
    """New storage class, ``None`` to reset to default, or ``UNSET`` to leave unchanged."""

    retention_policy: (
        int | Literal["infinite"] | Unknown | None | Literal[_UnsetType.UNSET]
    ) = UNSET
    """New retention policy (seconds or ``"infinite"``), ``None`` to reset to default, or ``UNSET`` to leave unchanged."""

    timestamping: TimestampingReconfiguration | None | Literal[_UnsetType.UNSET] = UNSET
    """Timestamping reconfiguration, ``None`` to reset to default, or ``UNSET`` to leave unchanged."""

    delete_on_empty_min_age: int | None | Literal[_UnsetType.UNSET] = UNSET
    """New minimum age in seconds before an empty stream can be deleted, ``None`` to reset to default, or ``UNSET`` to leave unchanged."""


@dataclass(slots=True)
class BasinReconfiguration:
    """Partial update for :class:`BasinConfig`.

    Omitted fields (``UNSET``) are left unchanged; ``None`` resets a field to
    the server's default.
    """

    default_stream_config: StreamReconfiguration | None | Literal[_UnsetType.UNSET] = (
        UNSET
    )
    """Default stream reconfiguration, ``None`` to reset to default, or ``UNSET`` to leave unchanged."""

    stream_cipher: Encryption | None | Literal[_UnsetType.UNSET] = UNSET
    """New encryption algorithm for newly created streams, ``None`` to reset to default, or ``UNSET`` to leave unchanged."""

    create_stream_on_append: bool | None | Literal[_UnsetType.UNSET] = UNSET
    """New create-on-append setting, ``None`` to reset to default, or ``UNSET`` to leave unchanged."""

    create_stream_on_read: bool | None | Literal[_UnsetType.UNSET] = UNSET
    """New create-on-read setting, ``None`` to reset to default, or ``UNSET`` to leave unchanged."""


@dataclass(slots=True)
class BasinInfo:
    """Basin information."""

    name: str
    """Basin name."""

    location: str | None
    """Logical location of the basin, if returned by the service.

    A basin's location is fixed for the lifetime of the basin. See
    `basin locations <https://s2.dev/docs/concepts/basins#location>`_ for more.
    """

    created_at: datetime
    """Creation time."""

    deleted_at: datetime | None
    """Deletion time if the basin is being deleted."""


@dataclass(slots=True)
class StreamInfo:
    """Stream information."""

    name: str
    """Stream name."""

    created_at: datetime
    """Creation time."""

    deleted_at: datetime | None
    """Deletion time if the stream is being deleted."""

    cipher: Encryption | None = None
    """Encryption algorithm for this stream, if encryption is enabled."""


class EnsureStatus(_DocEnum):
    """Outcome of an ensure operation."""

    CREATED = "created", "Resource created."
    UPDATED = (
        "updated",
        "Resource already existed, and its config was updated.",
    )
    NOOP = (
        "noop",
        "Resource already existed, and its config is unchanged.",
    )


@dataclass(slots=True)
class EnsuredBasinInfo:
    """Basin information with ensure operation outcome."""

    basin: BasinInfo
    """Basin information."""

    status: EnsureStatus
    """Outcome of the ensure operation."""


@dataclass(slots=True)
class EnsuredStreamInfo:
    """Stream information with ensure operation outcome."""

    stream: StreamInfo
    """Stream information."""

    status: EnsureStatus
    """Outcome of the ensure operation."""


@dataclass(slots=True)
class ExactMatch:
    """Match only the resource with this exact name."""

    value: str


@dataclass(slots=True)
class PrefixMatch:
    """Match all resources that start with this prefix."""

    value: str


@dataclass(slots=True)
class OperationGroupPermissions:
    """Permissions at the operation group level."""

    account: Permission | None = None
    """Permission for account operations."""

    basin: Permission | None = None
    """Permission for basin operations."""

    stream: Permission | None = None
    """Permission for stream operations."""


@dataclass(slots=True)
class AccessTokenScope:
    """Scope of an access token."""

    basins: ExactMatch | PrefixMatch | Unknown | None = None
    """Permitted basins."""

    streams: ExactMatch | PrefixMatch | Unknown | None = None
    """Permitted streams."""

    access_tokens: ExactMatch | PrefixMatch | Unknown | None = None
    """Permitted access tokens."""

    op_groups: OperationGroupPermissions | None = None
    """Permissions at operation group level."""

    ops: list[Operation] = field(default_factory=list)
    """Permitted operations."""


@dataclass(slots=True)
class AccessTokenInfo:
    """Access token information."""

    id: str
    """Access token ID."""

    scope: AccessTokenScope
    """Scope of the access token."""

    expires_at: datetime | None
    """Expiration time."""

    auto_prefix_streams: bool
    """Whether to automatically prefix stream names during creation and strip the prefix during listing."""

    network_policy: str | None = None
    """Full reference, ``<slug>.<nonce>``, of the network policy the token is restricted by, if any."""


@dataclass(slots=True)
class PublicNetCidrs:
    """Source addresses a token may be used from over the public path."""

    cidrs: list[str]
    """IP networks in CIDR notation, e.g. ``203.0.113.0/24``. Between 1 and 32."""


@dataclass(slots=True)
class AwsPrivateNetPolicy:
    """AWS VPC endpoints a token may be used through."""

    vpce_ids: list[str]
    """VPC endpoint IDs. Between 1 and 32."""


@dataclass(slots=True)
class NetworkPolicy:
    """Restriction a network policy applies to the access tokens bound to it.

    At least one of ``public_net`` and ``private_net`` must be set. A path without
    one is closed.
    """

    public_net: PublicNetCidrs | Unknown | None = None
    """Governs requests arriving over the public path."""

    private_net: AwsPrivateNetPolicy | Unknown | None = None
    """Governs requests arriving through a private network."""


@dataclass(slots=True)
class NetworkPolicyInfo:
    """Network policy information."""

    id: str
    """Full reference, ``<slug>.<nonce>``, which access tokens are bound to."""

    slug: str
    """Slug chosen at creation."""

    created_at: datetime
    """Creation time."""

    policy: NetworkPolicy
    """The restriction."""


@dataclass(slots=True)
class Scalar:
    """Single named metric value."""

    name: str
    unit: MetricUnit
    value: float


@dataclass(slots=True)
class Accumulation:
    """Timeseries of accumulated values over buckets."""

    name: str
    unit: MetricUnit
    interval: TimeseriesInterval | None
    values: list[tuple[datetime, float]]


@dataclass(slots=True)
class Gauge:
    """Timeseries of instantaneous values."""

    name: str
    unit: MetricUnit
    values: list[tuple[datetime, float]]


@dataclass(slots=True)
class Label:
    """Set of string labels."""

    name: str
    values: list[str]


@dataclass(slots=True)
class RecordMetric:
    """Named set of string attributes observed at a point in time."""

    name: str
    timestamp: datetime
    fields: dict[str, str]
