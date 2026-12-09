import json
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any, Literal

import s2_sdk._generated.s2.v1.s2_pb2 as pb
from s2_sdk._exceptions import ProtocolError, ValidationError
from s2_sdk._types import (
    _U32_MAX,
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
    ReadLimit,
    Scalar,
    SeqNum,
    SequencedRecord,
    StreamConfig,
    StreamInfo,
    StreamPosition,
    TailOffset,
    TimeseriesInterval,
    Timestamp,
    Timestamping,
    TimestampingMode,
    Unknown,
    _check_int,
)

_ReadStart = SeqNum | Timestamp | TailOffset

_S2_PROVISION_RESULT_HEADER = "s2-provision-result"
_ENSURE_STATUS_FROM_PROVISION_RESULT = {
    "created": EnsureStatus.CREATED,
    "updated": EnsureStatus.CONFIG_UPDATED,
    "noop": EnsureStatus.CONFIG_UNCHANGED,
}


def basin_config_to_json(config: BasinConfig | None) -> dict[str, Any] | None:
    if config is None:
        return None
    result: dict[str, Any] = {}
    if config.default_stream_config is not None:
        result["default_stream_config"] = stream_config_to_json(
            config.default_stream_config
        )
    if config.stream_cipher is not None:
        result["stream_cipher"] = config.stream_cipher.value
    if config.create_stream_on_append is not None:
        result["create_stream_on_append"] = config.create_stream_on_append
    if config.create_stream_on_read is not None:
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


def basin_reconfiguration_to_json(config: BasinConfig) -> dict[str, Any]:
    return basin_config_to_json(config) or {}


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
    result: dict[str, Any] = {}
    if config.storage_class is not None:
        result["storage_class"] = config.storage_class
    if config.retention_policy is not None:
        result["retention_policy"] = _retention_policy_to_json(config.retention_policy)
    if config.timestamping is not None:
        ts: dict[str, Any] = {}
        if config.timestamping.mode is not None:
            ts["mode"] = config.timestamping.mode.value
        if config.timestamping.uncapped is not None:
            ts["uncapped"] = config.timestamping.uncapped
        result["timestamping"] = ts
    if config.delete_on_empty_min_age is not None:
        _check_int("delete_on_empty_min_age", config.delete_on_empty_min_age)
        result["delete_on_empty"] = {"min_age_secs": config.delete_on_empty_min_age}
    return result


def stream_reconfiguration_to_json(config: StreamConfig) -> dict[str, Any]:
    return stream_config_to_json(config) or {}


def stream_config_header(config: StreamConfig) -> str:
    return json.dumps(stream_config_to_json(config) or {}, separators=(",", ":"))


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
    delete_on_empty_min_age = doe.get("min_age_secs") if doe else None

    return StreamConfig(
        storage_class=data.get("storage_class"),
        retention_policy=retention_policy,
        timestamping=timestamping,
        delete_on_empty_min_age=delete_on_empty_min_age,
    )


def _retention_policy_to_json(
    rp: int | Literal["infinite"] | Unknown,
) -> dict[str, Any] | str:
    if rp == "infinite":
        return {"infinite": {}}
    if isinstance(rp, Unknown):
        return rp.kind
    _check_int("retention_policy", rp)
    return {"age": rp}


def _retention_policy_from_json(
    data: dict[str, Any],
) -> int | Literal["infinite"] | Unknown | None:
    if "infinite" in data:
        return "infinite"
    if "age" in data:
        return data["age"]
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
            status = _ENSURE_STATUS_FROM_PROVISION_RESULT.get(v)
            if status is not None:
                return status
    # Missing or unrecognized header: fall back to the response status.
    return EnsureStatus.CREATED if status_code == 201 else EnsureStatus.CONFIG_UPDATED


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
) -> dict[str, str] | str | None:
    if rs is None:
        return None
    if isinstance(rs, Unknown):
        return rs.kind
    if isinstance(rs, ExactMatch):
        return {"exact": rs.value}
    return {"prefix": rs.value}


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
    scope_json: dict[str, Any] = {}
    if scope.basins is not None:
        scope_json["basins"] = _resource_set_to_json(scope.basins)
    if scope.streams is not None:
        scope_json["streams"] = _resource_set_to_json(scope.streams)
    if scope.access_tokens is not None:
        scope_json["access_tokens"] = _resource_set_to_json(scope.access_tokens)
    if scope.op_groups is not None:
        og: dict[str, Any] = {}
        if scope.op_groups.account is not None:
            og["account"] = _rw_perms_to_json(scope.op_groups.account)
        if scope.op_groups.basin is not None:
            og["basin"] = _rw_perms_to_json(scope.op_groups.basin)
        if scope.op_groups.stream is not None:
            og["stream"] = _rw_perms_to_json(scope.op_groups.stream)
        scope_json["op_groups"] = og
    if scope.ops:
        scope_json["ops"] = [op.value for op in scope.ops]

    result: dict[str, Any] = {
        "id": id,
        "scope": scope_json,
        "auto_prefix_streams": auto_prefix_streams,
    }
    if expires_at is not None:
        result["expires_at"] = expires_at.isoformat()
    if network_policy is not None:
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
    result: dict[str, Any] = {}
    match policy.public_net:
        case PublicNetCidrs(cidrs=cidrs):
            result["public_net"] = {"cidrs": cidrs}
        case Unknown(kind=kind):
            result["public_net"] = kind
    match policy.private_net:
        case AwsPrivateNetPolicy(vpce_ids=vpce_ids):
            result["private_net"] = {"aws": {"vpce_ids": vpce_ids}}
        case Unknown(kind=kind):
            result["private_net"] = kind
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


def _datapoints(values: list[Any]) -> list[tuple[datetime, float]]:
    try:
        return [
            (datetime.fromtimestamp(int(v[0]), timezone.utc), float(v[1]))
            for v in values
        ]
    except (OverflowError, OSError, ValueError) as e:
        raise ProtocolError(f"Metric timestamp is out of range: {e}") from e


def metric_set_from_json(
    data: dict[str, Any],
) -> list[Scalar | Accumulation | Gauge | Label | Unknown]:
    result: list[Scalar | Accumulation | Gauge | Label | Unknown] = []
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
        elif (unknown := _unknown_kind(metric)) is not None:
            result.append(unknown)
    return result


def tail_from_json(data: dict[str, Any]) -> StreamPosition:
    tail = data["tail"]
    return StreamPosition(seq_num=tail["seq_num"], timestamp=tail["timestamp"])


def append_record_to_proto(record: AppendRecord) -> pb.AppendRecord:
    headers = [pb.Header(name=name, value=value) for (name, value) in record.headers]
    return pb.AppendRecord(
        timestamp=record.timestamp, headers=headers, body=record.body
    )


def append_input_to_proto(inp: AppendInput) -> pb.AppendInput:
    records = [append_record_to_proto(r) for r in inp.records]
    return pb.AppendInput(
        records=records,
        match_seq_num=inp.match_seq_num,
        fencing_token=inp.fencing_token,
    )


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
    for field in ("start", "end", "tail"):
        if not ack.HasField(field):
            raise ProtocolError(f"Invalid ack: no {field} position")
    start = StreamPosition(ack.start.seq_num, ack.start.timestamp)
    end = StreamPosition(ack.end.seq_num, ack.end.timestamp)
    tail = StreamPosition(ack.tail.seq_num, ack.tail.timestamp)
    if end.seq_num != start.seq_num + num_records:
        raise ProtocolError(
            f"Invalid ack: covers seq nums {start.seq_num} to {end.seq_num} "
            f"for a batch of {num_records} records"
        )
    if match_seq_num is not None and start.seq_num != match_seq_num:
        raise ProtocolError(
            f"Invalid ack: starts at seq num {start.seq_num}, "
            f"but the batch matched {match_seq_num}"
        )
    if start.timestamp > end.timestamp or (
        num_records == 1 and start.timestamp != end.timestamp
    ):
        raise ProtocolError("Invalid ack: inconsistent start and end timestamps")
    if (
        tail.seq_num < end.seq_num
        or tail.timestamp < end.timestamp
        or (tail.seq_num == end.seq_num and tail.timestamp != end.timestamp)
    ):
        raise ProtocolError("Invalid ack: tail is inconsistent with end")
    if prev is not None and (
        start.seq_num < prev.end.seq_num
        or start.timestamp < prev.end.timestamp
        or tail.seq_num < prev.tail.seq_num
        or tail.timestamp < prev.tail.timestamp
    ):
        raise ProtocolError("Invalid ack: goes back from the previous ack")
    return AppendAck(start=start, end=end, tail=tail)


def read_batch_from_proto(batch: pb.ReadBatch) -> ReadBatch:
    records = [sequenced_record_from_proto(sr) for sr in batch.records]
    tail = None
    if batch.HasField("tail"):
        tail = StreamPosition(
            seq_num=batch.tail.seq_num,
            timestamp=batch.tail.timestamp,
        )
    return ReadBatch(records=records, tail=tail)


def sequenced_record_from_proto(sr: pb.SequencedRecord) -> SequencedRecord:
    return SequencedRecord(
        seq_num=sr.seq_num,
        body=sr.body,
        headers=[(h.name, h.value) for h in sr.headers],
        timestamp=sr.timestamp,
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


def read_limit_params(limit: ReadLimit | None) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if limit:
        if limit.count is not None:
            _check_int("limit.count", limit.count, lo=1)
            params["count"] = limit.count
        if limit.bytes is not None:
            _check_int("limit.bytes", limit.bytes, lo=1)
            params["bytes"] = limit.bytes
    return params


def read_params(
    start: _ReadStart | None,
    limit: ReadLimit | None,
    until_timestamp: int | None,
    clamp_to_tail: bool,
    wait: int | None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    params.update(read_start_params(start))
    params.update(read_limit_params(limit))
    if until_timestamp is not None:
        _check_int("until_timestamp", until_timestamp)
        params["until"] = until_timestamp
    if clamp_to_tail:
        params["clamp"] = "true"
    if wait is not None:
        _check_int("wait", wait, hi=_U32_MAX)
        params["wait"] = wait
    return params
