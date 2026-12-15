import json
import math
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import s2_sdk._generated.s2.v1.s2_pb2 as pb
from s2_sdk._exceptions import ProtocolError, ValidationError
from s2_sdk._types import (
    _U32_MAX,
    _U64_MAX,
    UNSET,
    AccessTokenInfo,
    AccessTokenScope,
    Accumulation,
    AppendAck,
    AppendInput,
    AppendRecord,
    AwsPrivateNet,
    AwsPrivateNetPolicy,
    BasinConfig,
    BasinInfo,
    BasinReconfiguration,
    Encryption,
    EnsuredBasinInfo,
    EnsuredStreamInfo,
    EnsureStatus,
    ExactMatch,
    Gauge,
    Label,
    LocationInfo,
    MetricUnit,
    NetworkPolicy,
    NetworkPolicyInfo,
    Operation,
    OperationGroupPermissions,
    Permission,
    PrefixMatch,
    PublicNetCidrs,
    ReadBatch,
    RecordMetric,
    Scalar,
    SeqNum,
    SequencedRecord,
    StreamConfig,
    StreamInfo,
    StreamPosition,
    StreamReconfiguration,
    TailOffset,
    TimeseriesInterval,
    Timestamp,
    Timestamping,
    TimestampingMode,
    TimestampingReconfiguration,
    Unknown,
    _check_int,
)

_ReadStart = SeqNum | Timestamp | TailOffset

_S2_PROVISION_RESULT_HEADER = "s2-provision-result"
_ENSURE_STATUS_FROM_PROVISION_RESULT = {
    "created": EnsureStatus.CREATED,
    "updated": EnsureStatus.UPDATED,
    "noop": EnsureStatus.NOOP,
}


def basin_config_to_json(config: BasinConfig | None) -> dict[str, Any] | None:
    if config is None:
        return None
    if not isinstance(config, BasinConfig):
        raise ValidationError(
            f"config must be a BasinConfig, got {type(config).__name__}"
        )
    result: dict[str, Any] = {}
    if config.default_stream_config is not None:
        result["default_stream_config"] = stream_config_to_json(
            config.default_stream_config
        )
    if config.stream_cipher is not None:
        if not isinstance(config.stream_cipher, Encryption):
            raise ValidationError(
                f"stream_cipher must be an Encryption enum value, got {config.stream_cipher!r}"
            )
        result["stream_cipher"] = config.stream_cipher.value
    if config.create_stream_on_append is not None:
        if not isinstance(config.create_stream_on_append, bool):
            raise ValidationError(
                f"create_stream_on_append must be a bool, got {config.create_stream_on_append!r}"
            )
        result["create_stream_on_append"] = config.create_stream_on_append
    if config.create_stream_on_read is not None:
        if not isinstance(config.create_stream_on_read, bool):
            raise ValidationError(
                f"create_stream_on_read must be a bool, got {config.create_stream_on_read!r}"
            )
        result["create_stream_on_read"] = config.create_stream_on_read
    return result


def basin_config_from_json(data: dict[str, Any]) -> BasinConfig:
    dsc = data.get("default_stream_config")
    stream_cipher = data.get("stream_cipher")
    return BasinConfig(
        default_stream_config=stream_config_from_json(dsc) if dsc else None,
        stream_cipher=Encryption(stream_cipher) if stream_cipher else None,
        create_stream_on_append=data.get("create_stream_on_append"),
        create_stream_on_read=data.get("create_stream_on_read"),
    )


def basin_reconfiguration_to_json(config: BasinReconfiguration) -> dict[str, Any]:
    if not isinstance(config, BasinReconfiguration):
        raise ValidationError(
            f"config must be a BasinReconfiguration, got {type(config).__name__}"
        )
    result: dict[str, Any] = {}
    if config.default_stream_config is not UNSET:
        result["default_stream_config"] = (
            None
            if config.default_stream_config is None
            else stream_reconfiguration_to_json(config.default_stream_config)
        )
    if config.stream_cipher is not UNSET:
        if config.stream_cipher is None:
            result["stream_cipher"] = None
        else:
            if not isinstance(config.stream_cipher, Encryption):
                raise ValidationError(
                    f"stream_cipher must be an Encryption enum value, got {config.stream_cipher!r}"
                )
            result["stream_cipher"] = config.stream_cipher.value
    if config.create_stream_on_append is not UNSET:
        if config.create_stream_on_append is not None and not isinstance(
            config.create_stream_on_append, bool
        ):
            raise ValidationError(
                f"create_stream_on_append must be a bool or None, got {config.create_stream_on_append!r}"
            )
        result["create_stream_on_append"] = config.create_stream_on_append
    if config.create_stream_on_read is not UNSET:
        if config.create_stream_on_read is not None and not isinstance(
            config.create_stream_on_read, bool
        ):
            raise ValidationError(
                f"create_stream_on_read must be a bool or None, got {config.create_stream_on_read!r}"
            )
        result["create_stream_on_read"] = config.create_stream_on_read
    return result


def location_info_from_json(data: dict[str, Any]) -> LocationInfo:
    return LocationInfo(
        name=data["name"],
        is_private=data["is_private"],
        storage_classes=data.get("storage_classes"),
        default_storage_class=data.get("default_storage_class"),
        private_net=_private_net_from_json(data.get("private_net")),
    )


def _private_net_from_json(
    data: dict[str, Any] | None,
) -> AwsPrivateNet | Unknown | None:
    if data is None:
        return None
    if (aws := data.get("aws")) is not None:
        return AwsPrivateNet(
            service_name=aws["service_name"],
            private_dns_name=aws.get("private_dns_name"),
        )
    return _unknown_kind(data)


def stream_config_to_json(config: StreamConfig | None) -> dict[str, Any] | None:
    if config is None:
        return None
    if not isinstance(config, StreamConfig):
        raise ValidationError(
            f"config must be a StreamConfig, got {type(config).__name__}"
        )
    result: dict[str, Any] = {}
    if config.storage_class is not None:
        if not isinstance(config.storage_class, str):
            raise ValidationError(
                f"storage_class must be a str, got {config.storage_class!r}"
            )
        result["storage_class"] = config.storage_class
    if config.retention_policy is not None:
        result["retention_policy"] = _retention_policy_to_json(config.retention_policy)
    if config.timestamping is not None:
        if not isinstance(config.timestamping, Timestamping):
            raise ValidationError(
                f"timestamping must be a Timestamping, got {type(config.timestamping).__name__}"
            )
        ts: dict[str, Any] = {}
        if config.timestamping.mode is not None:
            if not isinstance(config.timestamping.mode, TimestampingMode):
                raise ValidationError(
                    f"timestamping.mode must be a TimestampingMode enum value, got {config.timestamping.mode!r}"
                )
            ts["mode"] = config.timestamping.mode.value
        if config.timestamping.uncapped is not None:
            if not isinstance(config.timestamping.uncapped, bool):
                raise ValidationError(
                    f"timestamping.uncapped must be a bool, got {config.timestamping.uncapped!r}"
                )
            ts["uncapped"] = config.timestamping.uncapped
        result["timestamping"] = ts
    if config.delete_on_empty_min_age is not None:
        _check_int("delete_on_empty_min_age", config.delete_on_empty_min_age)
        result["delete_on_empty"] = {"min_age_secs": config.delete_on_empty_min_age}
    return result


def _timestamping_reconfiguration_to_json(
    ts: TimestampingReconfiguration,
) -> dict[str, Any]:
    if not isinstance(ts, TimestampingReconfiguration):
        raise ValidationError(
            f"timestamping must be a TimestampingReconfiguration, got {type(ts).__name__}"
        )
    result: dict[str, Any] = {}
    if ts.mode is not UNSET:
        if ts.mode is None:
            result["mode"] = None
        else:
            if not isinstance(ts.mode, TimestampingMode):
                raise ValidationError(
                    f"timestamping.mode must be a TimestampingMode enum value, got {ts.mode!r}"
                )
            result["mode"] = ts.mode.value
    if ts.uncapped is not UNSET:
        if ts.uncapped is not None and not isinstance(ts.uncapped, bool):
            raise ValidationError(
                f"timestamping.uncapped must be a bool or None, got {ts.uncapped!r}"
            )
        result["uncapped"] = ts.uncapped
    return result


def stream_reconfiguration_to_json(config: StreamReconfiguration) -> dict[str, Any]:
    if not isinstance(config, StreamReconfiguration):
        raise ValidationError(
            f"config must be a StreamReconfiguration, got {type(config).__name__}"
        )
    result: dict[str, Any] = {}
    if config.storage_class is not UNSET:
        if config.storage_class is not None and not isinstance(
            config.storage_class, str
        ):
            raise ValidationError(
                f"storage_class must be a str or None, got {config.storage_class!r}"
            )
        result["storage_class"] = config.storage_class
    if config.retention_policy is not UNSET:
        result["retention_policy"] = (
            None
            if config.retention_policy is None
            else _retention_policy_to_json(config.retention_policy)
        )
    if config.timestamping is not UNSET:
        result["timestamping"] = (
            None
            if config.timestamping is None
            else _timestamping_reconfiguration_to_json(config.timestamping)
        )
    if config.delete_on_empty_min_age is not UNSET:
        if config.delete_on_empty_min_age is None:
            result["delete_on_empty"] = None
        else:
            _check_int("delete_on_empty_min_age", config.delete_on_empty_min_age)
            result["delete_on_empty"] = {"min_age_secs": config.delete_on_empty_min_age}
    return result


def stream_config_header(config: StreamConfig) -> str:
    return json.dumps(stream_config_to_json(config) or {}, separators=(",", ":"))


def _check_server_int(name: str, value: Any, hi: int = _U64_MAX) -> int:
    if type(value) is not int or not (0 <= value <= hi):
        raise ProtocolError(f"Invalid {name}: {value!r}")
    return value


def stream_config_from_json(data: dict[str, Any]) -> StreamConfig:
    retention_policy: int | Literal["infinite"] | Unknown | None = None
    rp = data.get("retention_policy")
    if rp is not None:
        retention_policy = _retention_policy_from_json(rp)

    timestamping = None
    ts = data.get("timestamping")
    if ts is not None:
        mode_val = ts.get("mode")
        timestamping = Timestamping(
            mode=TimestampingMode(mode_val) if mode_val else None,
            uncapped=ts.get("uncapped"),
        )

    doe = data.get("delete_on_empty")
    delete_on_empty_min_age: int | None = None
    if doe:
        raw_min_age = doe.get("min_age_secs")
        if raw_min_age is not None:
            delete_on_empty_min_age = _check_server_int(
                "delete_on_empty.min_age_secs", raw_min_age
            )

    return StreamConfig(
        storage_class=data.get("storage_class"),
        retention_policy=retention_policy,
        timestamping=timestamping,
        delete_on_empty_min_age=delete_on_empty_min_age,
    )


def _retention_policy_to_json(
    rp: int | Literal["infinite"] | Unknown,
) -> dict[str, Any]:
    if rp == "infinite":
        return {"infinite": {}}
    if isinstance(rp, Unknown):
        raise ValidationError(f"Cannot send unrecognized retention policy {rp.kind!r}")
    _check_int("retention_policy", rp)
    return {"age": rp}


def _retention_policy_from_json(
    data: dict[str, Any],
) -> int | Literal["infinite"] | Unknown | None:
    if "infinite" in data:
        return "infinite"
    if "age" in data:
        return _check_server_int("retention_policy.age", data["age"])
    return _unknown_kind(data)


def _unknown_kind(data: dict[str, Any]) -> Unknown | None:
    # A kind this SDK version does not know arrives as an object keyed by its name.
    kind = next(iter(data), None)
    return Unknown(kind) if kind is not None else None


def basin_info_from_json(data: dict[str, Any]) -> BasinInfo:
    created_at = datetime.fromisoformat(data["created_at"])
    deleted_at_str = data.get("deleted_at")
    deleted_at = datetime.fromisoformat(deleted_at_str) if deleted_at_str else None
    return BasinInfo(
        name=data["name"],
        location=data.get("location"),
        created_at=created_at,
        deleted_at=deleted_at,
    )


def _ensure_status(
    status_code: int, headers: Iterable[tuple[str, str]]
) -> EnsureStatus:
    for k, v in headers:
        if k == _S2_PROVISION_RESULT_HEADER:
            status = _ENSURE_STATUS_FROM_PROVISION_RESULT.get(v.strip(" \t"))
            if status is not None:
                return status
    # Missing or unrecognized header: fall back to the response status.
    return EnsureStatus.CREATED if status_code == 201 else EnsureStatus.UPDATED


def ensured_basin_info_from_json_and_headers(
    data: dict[str, Any], status_code: int, headers: Iterable[tuple[str, str]]
) -> EnsuredBasinInfo:
    return EnsuredBasinInfo(
        basin=basin_info_from_json(data),
        status=_ensure_status(status_code, headers),
    )


def stream_info_from_json(data: dict[str, Any]) -> StreamInfo:
    created_at = datetime.fromisoformat(data["created_at"])
    deleted_at_str = data.get("deleted_at")
    deleted_at = datetime.fromisoformat(deleted_at_str) if deleted_at_str else None
    cipher = data.get("cipher")
    return StreamInfo(
        name=data["name"],
        created_at=created_at,
        deleted_at=deleted_at,
        cipher=Encryption(cipher) if cipher else None,
    )


def ensured_stream_info_from_json_and_headers(
    data: dict[str, Any], status_code: int, headers: Iterable[tuple[str, str]]
) -> EnsuredStreamInfo:
    return EnsuredStreamInfo(
        stream=stream_info_from_json(data),
        status=_ensure_status(status_code, headers),
    )


def _resource_set_to_json(
    rs: ExactMatch | PrefixMatch | Unknown | None,
) -> dict[str, str] | None:
    if rs is None:
        return None
    if isinstance(rs, Unknown):
        raise ValidationError(f"Cannot send unrecognized resource set {rs.kind!r}")
    if isinstance(rs, ExactMatch):
        return {"exact": rs.value}
    if isinstance(rs, PrefixMatch):
        return {"prefix": rs.value}
    raise ValidationError(
        f"Resource set must be ExactMatch or PrefixMatch, got {type(rs).__name__}"
    )


def _resource_set_from_json(
    data: dict[str, Any] | None,
) -> ExactMatch | PrefixMatch | Unknown | None:
    if data is None:
        return None
    if "exact" in data:
        return ExactMatch(data["exact"])
    if "prefix" in data:
        return PrefixMatch(data["prefix"])
    return _unknown_kind(data)


def _rw_perms_to_json(perm: Permission | None) -> dict[str, bool] | None:
    if perm is None:
        return None
    match perm:
        case Permission.READ:
            return {"read": True}
        case Permission.WRITE:
            return {"write": True}
        case Permission.READ_WRITE:
            return {"read": True, "write": True}
        case _:
            raise ValidationError(
                f"permission must be a Permission enum value, got {perm!r}"
            )


def _rw_perms_from_json(data: dict[str, Any] | None) -> Permission | None:
    if data is None:
        return None
    read = data.get("read", False)
    write = data.get("write", False)
    if read and write:
        return Permission.READ_WRITE
    elif read:
        return Permission.READ
    elif write:
        return Permission.WRITE
    return None


def access_token_info_to_json(
    id: str,
    scope: AccessTokenScope,
    auto_prefix_streams: bool,
    expires_at: datetime | None,
    network_policy: str | None = None,
) -> dict[str, Any]:
    if not isinstance(scope, AccessTokenScope):
        raise ValidationError(
            f"scope must be an AccessTokenScope, got {type(scope).__name__}"
        )
    if not isinstance(auto_prefix_streams, bool):
        raise ValidationError(
            f"auto_prefix_streams must be a bool, got {auto_prefix_streams!r}"
        )
    scope_json: dict[str, Any] = {}
    if scope.basins is not None:
        scope_json["basins"] = _resource_set_to_json(scope.basins)
    if scope.streams is not None:
        scope_json["streams"] = _resource_set_to_json(scope.streams)
    if scope.access_tokens is not None:
        scope_json["access_tokens"] = _resource_set_to_json(scope.access_tokens)
    if scope.op_groups is not None:
        if not isinstance(scope.op_groups, OperationGroupPermissions):
            raise ValidationError(
                f"scope.op_groups must be an OperationGroupPermissions, got {type(scope.op_groups).__name__}"
            )
        og: dict[str, Any] = {}
        if scope.op_groups.account is not None:
            og["account"] = _rw_perms_to_json(scope.op_groups.account)
        if scope.op_groups.basin is not None:
            og["basin"] = _rw_perms_to_json(scope.op_groups.basin)
        if scope.op_groups.stream is not None:
            og["stream"] = _rw_perms_to_json(scope.op_groups.stream)
        scope_json["op_groups"] = og
    if scope.ops:
        if not isinstance(scope.ops, Sequence) or isinstance(
            scope.ops, (str, bytes, bytearray)
        ):
            raise ValidationError("scope.ops must be a sequence of Operation values")
        ops_json: list[str] = []
        for op in scope.ops:
            if not isinstance(op, Operation):
                raise ValidationError(
                    f"scope.ops items must be Operation enum values, got {op!r}"
                )
            ops_json.append(op.value)
        scope_json["ops"] = ops_json

    result: dict[str, Any] = {
        "id": id,
        "scope": scope_json,
        "auto_prefix_streams": auto_prefix_streams,
    }
    if expires_at is not None:
        if (
            not isinstance(expires_at, datetime)
            or expires_at.tzinfo is None
            or expires_at.utcoffset() is None
        ):
            raise ValidationError("expires_at must be a timezone-aware datetime")
        result["expires_at"] = expires_at.isoformat()
    if network_policy is not None:
        if not isinstance(network_policy, str):
            raise ValidationError(
                f"network_policy must be a str, got {network_policy!r}"
            )
        result["network_policy"] = network_policy
    return result


def access_token_info_from_json(data: dict[str, Any]) -> AccessTokenInfo:
    scope_data = data["scope"]
    og_data = scope_data.get("op_groups")
    op_groups = None
    if og_data:
        op_groups = OperationGroupPermissions(
            account=_rw_perms_from_json(og_data.get("account")),
            basin=_rw_perms_from_json(og_data.get("basin")),
            stream=_rw_perms_from_json(og_data.get("stream")),
        )

    ops_data = scope_data.get("ops")
    ops = [Operation(op) for op in ops_data] if ops_data else []

    return AccessTokenInfo(
        id=data["id"],
        scope=AccessTokenScope(
            basins=_resource_set_from_json(scope_data.get("basins")),
            streams=_resource_set_from_json(scope_data.get("streams")),
            access_tokens=_resource_set_from_json(scope_data.get("access_tokens")),
            op_groups=op_groups,
            ops=ops,
        ),
        expires_at=datetime.fromisoformat(data["expires_at"])
        if data.get("expires_at")
        else None,
        auto_prefix_streams=data.get("auto_prefix_streams", False),
        network_policy=data.get("network_policy"),
    )


def network_policy_to_json(policy: NetworkPolicy) -> dict[str, Any]:
    if not isinstance(policy, NetworkPolicy):
        raise ValidationError(
            f"policy must be a NetworkPolicy, got {type(policy).__name__}"
        )
    result: dict[str, Any] = {}
    match policy.public_net:
        case None:
            pass
        case PublicNetCidrs(cidrs=cidrs):
            if (
                not isinstance(cidrs, Sequence)
                or isinstance(cidrs, (str, bytes, bytearray))
                or not all(isinstance(c, str) for c in cidrs)
            ):
                raise ValidationError("public_net.cidrs must be a sequence of str")
            result["public_net"] = {"cidrs": list(cidrs)}
        case Unknown(kind=kind):
            raise ValidationError(
                f"Cannot send unrecognized public network policy {kind!r}"
            )
        case other:
            raise ValidationError(
                f"public_net must be PublicNetCidrs or None, got {type(other).__name__}"
            )
    match policy.private_net:
        case None:
            pass
        case AwsPrivateNetPolicy(vpce_ids=vpce_ids):
            if (
                not isinstance(vpce_ids, Sequence)
                or isinstance(vpce_ids, (str, bytes, bytearray))
                or not all(isinstance(v, str) for v in vpce_ids)
            ):
                raise ValidationError("private_net.vpce_ids must be a sequence of str")
            result["private_net"] = {"aws": {"vpce_ids": list(vpce_ids)}}
        case Unknown(kind=kind):
            raise ValidationError(
                f"Cannot send unrecognized private network policy {kind!r}"
            )
        case other:
            raise ValidationError(
                f"private_net must be AwsPrivateNetPolicy or None, got {type(other).__name__}"
            )
    return result


def _public_net_policy_from_json(
    data: dict[str, Any] | None,
) -> PublicNetCidrs | Unknown | None:
    if data is None:
        return None
    if (cidrs := data.get("cidrs")) is not None:
        return PublicNetCidrs(cidrs=cidrs)
    return _unknown_kind(data)


def _private_net_policy_from_json(
    data: dict[str, Any] | None,
) -> AwsPrivateNetPolicy | Unknown | None:
    if data is None:
        return None
    if (aws := data.get("aws")) is not None:
        return AwsPrivateNetPolicy(vpce_ids=aws["vpce_ids"])
    return _unknown_kind(data)


def network_policy_info_from_json(data: dict[str, Any]) -> NetworkPolicyInfo:
    policy = data["policy"]
    return NetworkPolicyInfo(
        id=data["id"],
        slug=data["slug"],
        created_at=datetime.fromisoformat(data["created_at"]),
        policy=NetworkPolicy(
            public_net=_public_net_policy_from_json(policy.get("public_net")),
            private_net=_private_net_policy_from_json(policy.get("private_net")),
        ),
    )


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _datapoints(values: list[Any]) -> list[tuple[datetime, float]]:
    if not isinstance(values, list):
        raise ProtocolError(f"Invalid metric datapoints: {values!r}")
    result: list[tuple[datetime, float]] = []
    for v in values:
        if not isinstance(v, (list, tuple)) or len(v) != 2:
            raise ProtocolError(f"Invalid metric datapoint: {v!r}")
        ts = _check_server_int("metric timestamp", v[0], hi=_U32_MAX)
        val = v[1]
        if (
            isinstance(val, bool)
            or not isinstance(val, (int, float))
            or not math.isfinite(val)
        ):
            raise ProtocolError(f"Invalid metric value: {val!r}")
        result.append((_EPOCH + timedelta(seconds=ts), float(val)))
    return result


def metric_set_from_json(
    data: dict[str, Any],
) -> list[Scalar | Accumulation | Gauge | Label | RecordMetric | Unknown]:
    result: list[Scalar | Accumulation | Gauge | Label | RecordMetric | Unknown] = []
    for metric in data.get("values", []):
        if "scalar" in metric:
            s = metric["scalar"]
            result.append(
                Scalar(
                    name=s["name"],
                    unit=MetricUnit(s["unit"]),
                    value=s["value"],
                )
            )
        elif "accumulation" in metric:
            a = metric["accumulation"]
            bl = a.get("interval")
            result.append(
                Accumulation(
                    name=a["name"],
                    unit=MetricUnit(a["unit"]),
                    interval=TimeseriesInterval(bl) if bl else None,
                    values=_datapoints(a["values"]),
                )
            )
        elif "gauge" in metric:
            g = metric["gauge"]
            result.append(
                Gauge(
                    name=g["name"],
                    unit=MetricUnit(g["unit"]),
                    values=_datapoints(g["values"]),
                )
            )
        elif "label" in metric:
            lb = metric["label"]
            result.append(
                Label(
                    name=lb["name"],
                    values=lb["values"],
                )
            )
        elif "record" in metric:
            rec = metric["record"]
            ts = _check_server_int("metric timestamp", rec["timestamp"], hi=_U32_MAX)
            fields = rec["fields"]
            if not isinstance(fields, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in fields.items()
            ):
                raise ProtocolError(f"Invalid record metric fields: {fields!r}")
            result.append(
                RecordMetric(
                    name=rec["name"],
                    timestamp=_EPOCH + timedelta(seconds=ts),
                    fields=dict(fields),
                )
            )
        elif (unknown := _unknown_kind(metric)) is not None:
            result.append(unknown)
    return result


def tail_from_json(data: dict[str, Any]) -> StreamPosition:
    tail = data["tail"]
    if not isinstance(tail, dict):
        raise ProtocolError(f"Invalid tail response: {tail!r}")
    return StreamPosition(
        seq_num=_check_server_int("tail.seq_num", tail["seq_num"]),
        timestamp=_check_server_int("tail.timestamp", tail["timestamp"]),
    )


def append_record_to_proto(record: AppendRecord) -> pb.AppendRecord:
    body = record.body if type(record.body) is bytes else bytes(record.body)
    if record.headers:
        headers = [
            pb.Header(
                name=name if type(name) is bytes else bytes(name),
                value=value if type(value) is bytes else bytes(value),
            )
            for (name, value) in record.headers
        ]
        return pb.AppendRecord(timestamp=record.timestamp, headers=headers, body=body)
    return pb.AppendRecord(timestamp=record.timestamp, body=body)


def append_input_to_proto(inp: AppendInput) -> pb.AppendInput:
    proto = pb.AppendInput()
    if inp.match_seq_num is not None:
        proto.match_seq_num = inp.match_seq_num
    if inp.fencing_token is not None:
        proto.fencing_token = inp.fencing_token
    add = proto.records.add
    for record in inp.records:
        rec = add()
        body = record.body
        if type(body) is bytes:
            if body:
                rec.body = body
        else:
            rec.body = bytes(body)
        ts = record.timestamp
        if ts is not None:
            rec.timestamp = ts
        headers = record.headers
        if headers:
            hadd = rec.headers.add
            for name, value in headers:
                h = hadd()
                h.name = name if type(name) is bytes else bytes(name)
                h.value = value if type(value) is bytes else bytes(value)
    return proto


def validated_append_ack(
    ack: pb.AppendAck,
    num_records: int,
    match_seq_num: int | None = None,
    prev: AppendAck | None = None,
) -> AppendAck:
    """Convert the ack for a batch of ``num_records`` records, checking that it
    is consistent with the batch and with ``prev``, the session's previous ack.

    Raises:
        ProtocolError: The ack is not one the service can have sent for it.
    """
    has_field = ack.HasField
    if not (has_field("start") and has_field("end") and has_field("tail")):
        for field in ("start", "end", "tail"):
            if not has_field(field):
                raise ProtocolError(f"Invalid ack: no {field} position")
    pb_start = ack.start
    pb_end = ack.end
    pb_tail = ack.tail
    start_seq = pb_start.seq_num
    start_ts = pb_start.timestamp
    end_seq = pb_end.seq_num
    end_ts = pb_end.timestamp
    tail_seq = pb_tail.seq_num
    tail_ts = pb_tail.timestamp
    if end_seq != start_seq + num_records:
        raise ProtocolError(
            f"Invalid ack: covers seq nums {start_seq} to {end_seq} "
            f"for a batch of {num_records} records"
        )
    if match_seq_num is not None and start_seq != match_seq_num:
        raise ProtocolError(
            f"Invalid ack: starts at seq num {start_seq}, "
            f"but the batch matched {match_seq_num}"
        )
    if start_ts > end_ts or (num_records == 1 and start_ts != end_ts):
        raise ProtocolError("Invalid ack: inconsistent start and end timestamps")
    if (
        tail_seq < end_seq
        or tail_ts < end_ts
        or (tail_seq == end_seq and tail_ts != end_ts)
    ):
        raise ProtocolError("Invalid ack: tail is inconsistent with end")
    if prev is not None and (
        start_seq < prev.end.seq_num
        or start_ts < prev.end.timestamp
        or tail_seq < prev.tail.seq_num
        or tail_ts < prev.tail.timestamp
    ):
        raise ProtocolError("Invalid ack: goes back from the previous ack")
    return AppendAck(
        StreamPosition(start_seq, start_ts),
        StreamPosition(end_seq, end_ts),
        StreamPosition(tail_seq, tail_ts),
    )


def read_batch_from_proto(batch: pb.ReadBatch) -> ReadBatch:
    records = [
        SequencedRecord(
            sr.seq_num,
            sr.body,
            [(h.name, h.value) for h in sr.headers] if sr.headers else [],
            sr.timestamp,
        )
        for sr in batch.records
    ]
    if batch.HasField("tail"):
        pb_tail = batch.tail
        tail: StreamPosition | None = StreamPosition(pb_tail.seq_num, pb_tail.timestamp)
    else:
        tail = None
    return ReadBatch(records, tail)


def sequenced_record_from_proto(sr: pb.SequencedRecord) -> SequencedRecord:
    return SequencedRecord(
        sr.seq_num,
        sr.body,
        [(h.name, h.value) for h in sr.headers] if sr.headers else [],
        sr.timestamp,
    )


def read_start_params(start: _ReadStart | None) -> dict[str, Any]:
    if start is None:
        return {}
    if isinstance(start, SeqNum):
        _check_int("start seq_num", start.value)
        return {"seq_num": start.value}
    elif isinstance(start, Timestamp):
        _check_int("start timestamp", start.value)
        return {"timestamp": start.value}
    elif isinstance(start, TailOffset):
        _check_int("start tail_offset", start.value)
        return {"tail_offset": start.value}
    raise ValidationError("start doesn't match any of the expected types")


def read_params(
    start: _ReadStart | None,
    count: int | None,
    bytes: int | None,
    until: int | None,
    clamp: bool,
    wait: int | None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    params.update(read_start_params(start))
    if count is not None:
        _check_int("count", count, lo=1)
        params["count"] = count
    if bytes is not None:
        _check_int("bytes", bytes, lo=1)
        params["bytes"] = bytes
    if until is not None:
        _check_int("until", until)
        params["until"] = until
    if not isinstance(clamp, bool):
        raise ValidationError(f"clamp must be a bool, got {clamp!r}")
    if clamp:
        params["clamp"] = "true"
    if wait is not None:
        _check_int("wait", wait, hi=_U32_MAX)
        params["wait"] = wait
    return params
