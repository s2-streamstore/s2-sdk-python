import builtins
import json
from typing import Any

import pytest

import s2_sdk
from s2_sdk._client import HttpClient
from s2_sdk._exceptions import _ERROR_CODES
from tests.conformance._vectors import SPECS_DIR


@pytest.mark.rule("E4a")
def test_error_codes_match_specs() -> None:
    codes = json.loads(
        (SPECS_DIR / "s2" / "v1" / "error-codes.json").read_text(encoding="utf-8")
    )
    assert {
        code: (info.status, info.retryable, info.no_side_effects)
        for code, info in _ERROR_CODES.items()
    } == {
        c["code"]: (c["status"], c["retryable"], c["side_effects"] == "none")
        for c in codes["codes"]
    }


_SDK_ERRORS: list[tuple[s2_sdk.S2Error, bool, bool]] = [
    # (error, definite on a call with side effects, retryable), per the E3 table.
    (s2_sdk.ValidationError("x"), True, False),
    (s2_sdk.ConnectError("x"), True, True),
    (s2_sdk.ConnectionLostError("x"), False, True),
    (s2_sdk.ConnectionLostError("x", unprocessed=True), True, True),
    (s2_sdk.TimeoutError("x"), False, True),
    (s2_sdk.ProtocolError("x"), False, False),
    (s2_sdk.ClientClosedError("x"), True, False),
    (s2_sdk.SessionClosedError("x"), True, False),
    (s2_sdk.AbortedError("x"), False, False),
]


@pytest.mark.rule("E1")
def test_every_public_error_is_an_s2_error() -> None:
    errors = [
        obj
        for name in s2_sdk.__all__
        if isinstance(obj := getattr(s2_sdk, name), type)
        and issubclass(obj, BaseException)
    ]
    assert len(errors) == 14
    assert all(issubclass(error, s2_sdk.S2Error) for error in errors)
    # asyncio.wait_for() around an SDK call raises the builtin for its own timeout.
    assert not issubclass(s2_sdk.TimeoutError, builtins.TimeoutError)
    for typed in (
        s2_sdk.SeqNumMismatchError,
        s2_sdk.FencingTokenMismatchError,
        s2_sdk.ReadUnwrittenError,
    ):
        assert issubclass(typed, s2_sdk.ServerError)


@pytest.mark.rule("E3")
@pytest.mark.rule("E4d")
@pytest.mark.parametrize(
    ("error", "definite", "retryable"),
    _SDK_ERRORS,
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else None,
)
def test_sdk_error_predicates(
    error: s2_sdk.S2Error, definite: bool, retryable: bool
) -> None:
    assert error.has_no_side_effects is definite
    assert error.is_retryable is retryable
    assert not hasattr(error, "status") and not hasattr(error, "code")


@pytest.mark.rule("E3")
async def test_errors_of_a_read_are_definite(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unary_request(self, *args, **kwargs):
        raise s2_sdk.TimeoutError("Request timed out")

    monkeypatch.setattr(HttpClient, "unary_request", unary_request)
    stream = (
        s2_sdk.S2("token", retry=s2_sdk.Retry(max_attempts=1))
        .basin("my-basin-1")
        .stream("s")
    )
    with pytest.raises(s2_sdk.TimeoutError) as read:
        await stream.check_tail()
    assert read.value.has_no_side_effects
    with pytest.raises(s2_sdk.TimeoutError) as append:
        await stream.append(s2_sdk.AppendInput([s2_sdk.AppendRecord(b"")]))
    assert not append.value.has_no_side_effects


@pytest.mark.rule("E5")
@pytest.mark.rule("E5a")
@pytest.mark.rule("E5b")
def test_indefinite_append_error_wraps_without_matching() -> None:
    inner = s2_sdk.ServerError(429, "slow down", "rate_limited")
    assert inner.has_no_side_effects
    error = s2_sdk.IndefiniteAppendError(inner)
    assert not isinstance(error, s2_sdk.ServerError)
    assert not hasattr(error, "status") and not hasattr(error, "code")
    assert error.final_attempt_error is inner and error.__cause__ is inner
    assert not error.has_no_side_effects
    assert error.is_retryable
    assert not s2_sdk.IndefiniteAppendError(
        s2_sdk.ServerError(404, "gone", "stream_not_found")
    ).is_retryable


@pytest.mark.rule("E5c")
def test_root_cause() -> None:
    inner = s2_sdk.ServerError(429, "slow down", "rate_limited")
    indefinite = s2_sdk.IndefiniteAppendError(inner)
    closed = s2_sdk.SessionClosedError("session failed", indefinite)
    assert closed.root_cause() is inner
    assert indefinite.root_cause() is inner
    assert inner.root_cause() is inner

    clean = s2_sdk.SessionClosedError("session closed")
    assert clean.root_cause() is clean

    aborted = s2_sdk.AbortedError("aborted")
    aborted.__cause__ = inner
    assert s2_sdk.SessionClosedError("x", aborted).root_cause() is aborted

    # The predicates stay those of the outer error.
    assert closed.has_no_side_effects and not closed.is_retryable


@pytest.mark.rule("E5b")
@pytest.mark.rule("E6")
def test_session_closed_error() -> None:
    failure = s2_sdk.ConnectionLostError("connection reset")
    error = s2_sdk.SessionClosedError("AppendSession is closed", failure)
    assert error.failure is failure and error.__cause__ is failure
    assert "connection reset" in str(error)
    assert not isinstance(error, s2_sdk.ConnectionLostError)
    assert error.has_no_side_effects

    clean = s2_sdk.SessionClosedError("AppendSession is closed")
    assert clean.failure is None and clean.__cause__ is None


async def test_call_with_bad_arguments_raises_type_error() -> None:
    s2: Any = s2_sdk.S2("token")
    try:
        with pytest.raises(TypeError, match="ignore_not_found"):
            await s2.delete_basin("my-basin", ignore_not_found=True)
        with pytest.raises(TypeError, match="nope"):
            s2.basin("my-basin", nope=1)
        with pytest.raises(TypeError, match="nope"):
            async for _ in s2.list_all_basins(nope=1):
                pass
    finally:
        await s2.close()


def test_server_error_rejects_the_old_positional_order() -> None:
    with pytest.raises(TypeError):
        s2_sdk.ServerError("stream_not_found", "missing", 404)  # type: ignore[arg-type]
