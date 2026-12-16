import pytest

from s2_sdk import AccessTokenScope, Operation, ProtocolError, Unknown, ValidationError
from s2_sdk._mappers import (
    access_token_info_from_json,
    access_token_info_to_json,
    location_info_from_json,
    metric_set_from_json,
    network_policy_info_from_json,
    stream_config_from_json,
    tail_from_json,
)


def test_unknown_values_survive_parsing():
    # A newer service can return values this SDK version does not know.
    info = access_token_info_from_json(
        {
            "id": "t",
            "scope": {
                "basins": {"some-future-match": "x"},
                "ops": ["read", "some-future-op"],
            },
        }
    )
    assert info.scope.basins == Unknown("some-future-match")
    assert info.scope.ops[0] is Operation.READ
    # An unknown tagged union cannot be sent back; an unknown open enum can.
    with pytest.raises(ValidationError):
        access_token_info_to_json(info.id, info.scope, False, None)
    body = access_token_info_to_json(
        info.id, AccessTokenScope(ops=info.scope.ops), False, None
    )
    assert body["scope"]["ops"] == ["read", "some-future-op"]
    policy = network_policy_info_from_json(
        {
            "id": "p.abc",
            "slug": "p",
            "created_at": "2026-01-01T00:00:00Z",
            "policy": {
                "public_net": {"some-future-kind": {}},
                "private_net": {"aws": {"vpce_ids": ["vpce-0123456789abcdef0"]}},
            },
        }
    ).policy
    assert policy.public_net == Unknown("some-future-kind")
    location = location_info_from_json(
        {
            "name": "gcp:us-east4",
            "is_private": False,
            "private_net": {"some-future-kind": {}},
        }
    )
    assert location.private_net == Unknown("some-future-kind")


@pytest.mark.rule("D4")
def test_server_integer_bounds_raise_protocol_error():
    for bad in (-1, 2**64, True, 1.5, "1"):
        with pytest.raises(ProtocolError):
            tail_from_json({"tail": {"seq_num": bad, "timestamp": 0}})
        with pytest.raises(ProtocolError):
            tail_from_json({"tail": {"seq_num": 0, "timestamp": bad}})
        with pytest.raises(ProtocolError):
            stream_config_from_json({"retention_policy": {"age": bad}})
        with pytest.raises(ProtocolError):
            stream_config_from_json({"delete_on_empty": {"min_age_secs": bad}})

    for bad_ts in (-1, 2**32, True, 1.5, "100"):
        with pytest.raises(ProtocolError):
            metric_set_from_json(
                {
                    "values": [
                        {
                            "gauge": {
                                "name": "storage",
                                "unit": "bytes",
                                "values": [[bad_ts, 1.0]],
                            }
                        }
                    ]
                }
            )
    for bad_val in (True, "1.0", float("nan"), float("inf")):
        with pytest.raises(ProtocolError):
            metric_set_from_json(
                {
                    "values": [
                        {
                            "gauge": {
                                "name": "storage",
                                "unit": "bytes",
                                "values": [[100, bad_val]],
                            }
                        }
                    ]
                }
            )
    for bad_ts in (-1, 2**32, True, "100"):
        with pytest.raises(ProtocolError):
            metric_set_from_json(
                {
                    "values": [
                        {
                            "record": {
                                "name": "token-activity",
                                "timestamp": bad_ts,
                                "fields": {"k": "v"},
                            }
                        }
                    ]
                }
            )
    with pytest.raises(ProtocolError):
        metric_set_from_json(
            {
                "values": [
                    {
                        "record": {
                            "name": "token-activity",
                            "timestamp": 100,
                            "fields": {"k": 123},
                        }
                    }
                ]
            }
        )
