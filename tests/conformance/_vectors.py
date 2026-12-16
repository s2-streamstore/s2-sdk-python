"""Loading of the shared SDK conformance vectors from the ``s2-specs`` submodule."""

import json
from pathlib import Path
from typing import Any

import pytest

SPECS_DIR = Path(__file__).resolve().parents[2] / "s2-specs"
SPEC_PATH = SPECS_DIR / "sdk" / "spec.md"
VECTORS_DIR = SPECS_DIR / "sdk" / "vectors"
KNOWN_GAPS_PATH = Path(__file__).with_name("known_gaps.txt")
LOADED_VECTOR_FILES: set[str] = set()


def _label(case: dict[str, Any]) -> str:
    if "name" in case:
        return case["name"]
    if "basin" in case:
        return repr(case["basin"])
    return f"{case['field']}={case.get('value', case.get('millis'))}"


def case_id(file: str, case: dict[str, Any], variant: str | None = None) -> str:
    parts = [file, case["rule"], _label(case)]
    if variant is not None:
        parts.append(variant)
    return "::".join(parts)


def load_cases(file: str) -> list[dict[str, Any]]:
    LOADED_VECTOR_FILES.add(file)
    return json.loads((VECTORS_DIR / f"{file}.json").read_text(encoding="utf-8"))[
        "cases"
    ]


def vector_params(file: str, variants: tuple[str, ...] = ()) -> list[Any]:
    """One pytest param per case (and variant), tagged with the case's rule ID."""
    params = []
    seen: set[str] = set()
    for case in load_cases(file):
        for variant in variants or (None,):
            id = case_id(file, case, variant)
            assert id not in seen, f"duplicate vector case id: {id}"
            seen.add(id)
            values = (case,) if variant is None else (case, variant)
            params.append(
                pytest.param(*values, id=id, marks=pytest.mark.rule(case["rule"]))
            )
    return params


def known_gaps() -> set[str]:
    return {
        line
        for line in KNOWN_GAPS_PATH.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    }


def expected(case: dict[str, Any]) -> Any:
    """The case's expectation. Python's ``int`` holds every integer the vectors
    use, so the ``if_representable`` branch always applies (D4)."""
    expect = case["expect"]
    if isinstance(expect, dict) and "if_representable" in expect:
        return expect["if_representable"]
    if expect == "valid_if_representable":
        return "valid"
    return expect


def number(text: str) -> int | float:
    try:
        return int(text)
    except ValueError:
        return float(text)
