import json

import pytest

from s2_sdk._exceptions import _ERROR_CODES
from tests.conformance._vectors import SPECS_DIR


@pytest.mark.rule("E4a")
def test_error_codes_match_specs() -> None:
    codes = json.loads((SPECS_DIR / "s2" / "v1" / "error-codes.json").read_text())
    assert {
        code: (info.status, info.retryable, info.no_side_effects)
        for code, info in _ERROR_CODES.items()
    } == {
        c["code"]: (c["status"], c["retryable"], c["side_effects"] == "none")
        for c in codes["codes"]
    }
