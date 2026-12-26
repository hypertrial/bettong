"""Compact examples expand only explicitly authored values."""

import copy
import hashlib
import json
from pathlib import Path

import pytest

from bettong.errors import ValidationError
from bettong.example import expand_example

PATH = Path(__file__).resolve().parents[1] / "examples" / "synthetic-widgets" / "example" / "example.json"


def compact():
    return json.loads(PATH.read_text(encoding="utf-8"))


def test_preserves_every_full_case_and_answer_without_mutation():
    given = compact()
    original = copy.deepcopy(given)
    full = expand_example(given)
    assert given == original
    assert len(full["cases"]) == 12
    assert expand_example(full) == full
    # Compare the original reading and all original cases with the earlier full example.
    original_reading = copy.deepcopy(full)
    added = original_reading["rule"]["claims"][1]["readings"].pop()
    assert added["id"] == "mean-tolerance"
    del original_reading["rests_on"]["mean"]["mean-tolerance"]
    for case in original_reading["cases"]:
        if case["claim"] == "mean":
            del case["readings"]["mean-tolerance"]
    encoded = json.dumps(original_reading, sort_keys=True, separators=(",", ":")).encode()
    assert (
        hashlib.sha256(encoded).hexdigest()
        == "996c9ac09f0bcec43cb50a64e823cb0549936ecc0142fe2b0930a90f69bd694c"
    )


def test_point_and_explicit_interval():
    given = compact()
    reading = next(r for c in given["cases"] for r in c.get("readings", {}).values() if r["equations"])
    reading["equations"][0] = ["2", ["3", "2", "4"]]
    result = expand_example(given)
    actual = next(r for c in result["cases"] for r in c.get("readings", {}).values() if r["equations"])
    assert actual["equations"][0] == {
        "left": {"value": "2", "low": "2", "high": "2"},
        "right": {"value": "3", "low": "2", "high": "4"},
    }


def bad_equation(e, value):
    reading = next(r for c in e["cases"] for r in c.get("readings", {}).values() if r["equations"])
    reading["equations"][0] = value


@pytest.mark.parametrize(
    "damage",
    [
        lambda e: e.pop("files"),
        lambda e: e.update(cases=e["cases"] * 84),
        lambda e: e["cases"][0].update(files=["cases.csv"] * 101),
        lambda e: e.update(secret_marker="private_marker"),
        lambda e: e["files"].append(e["files"][0] | {"name": "unused.csv", "extra": "private_marker"}),
        lambda e: e["files"].append(copy.deepcopy(e["files"][0])),
        lambda e: e["files"].append(e["files"][0] | {"name": e["files"][0]["name"].upper()}),
        lambda e: e["cases"][0].update(files=["private_marker"]),
        lambda e: e["cases"][0].update(files=[e["cases"][0]["files"][0]] * 2),
        lambda e: e["cases"][0].pop("verdict"),
        lambda e: e["cases"][0]["rows"].update(published=[["private_marker"]]),
        lambda e: e["rule"]["tables"][0]["fields"].append(e["rule"]["tables"][0]["fields"][0]),
        lambda e: bad_equation(e, ["1"]),
        lambda e: bad_equation(e, [["1", "2"], "3"]),
        lambda e: bad_equation(e, ["1", None]),
    ],
)
def test_malformed_examples_fail_without_leaking(damage):
    value = compact()
    damage(value)
    with pytest.raises(ValidationError) as caught:
        expand_example(value)
    assert caught.value.code == "schema_invalid"
    assert "private_marker" not in str(caught.value.to_dict())
