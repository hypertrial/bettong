"""Independent truth must bind the frozen inventory and every decision byte."""

import copy

import pytest

from bettong import stream_plan
from bettong.canonical import digest_of
from bettong.errors import ValidationError


@pytest.fixture
def bound():
    inventory = {
        "schema": "bettong.hourly-inventory/1",
        "units": 3,
        "rows": 72,
        "parts": [
            {
                "part": "p001",
                "first": "u1",
                "last": "u2",
                "units": 2,
                "rows": 48,
                "frame": "1" * 64,
                "daily": {"id": "d1", "sha256": "2" * 64},
                "hourly": {"id": "h1", "sha256": "3" * 64},
            },
            {
                "part": "p002",
                "first": "u3",
                "last": "u3",
                "units": 1,
                "rows": 24,
                "frame": "4" * 64,
                "daily": {"id": "d2", "sha256": "5" * 64},
                "hourly": {"id": "h2", "sha256": "6" * 64},
            },
        ],
    }
    truth = {
        "schema": "bettong.scale-truth/1",
        "inventory": digest_of(inventory),
        "unknown": 1,
        "parts": [
            {"part": "p001", "decision_sha256": "7" * 64, "unknown": 1},
            {"part": "p002", "decision_sha256": "8" * 64, "unknown": 0},
        ],
    }
    contract = {
        "extensions": {"x_stream_inventory": digest_of(inventory), "x_stream_truth": digest_of(truth)},
        "budgets": {"max_objects": 4},
        "promotion": {"max_inconclusive": 1},
    }
    return contract, inventory, truth


def test_truth_accepts_exact_frozen_binding(bound):
    contract, inventory, truth = bound
    assert stream_plan.validate_truth(contract, inventory, truth) is None


@pytest.mark.parametrize(
    "damage",
    [
        "extra",
        "missing",
        "schema",
        "inventory_digest",
        "truth_pin",
        "inventory_pin",
        "reverse",
        "missing_part",
        "extra_part",
        "wrong_part",
        "bad_digest",
        "uppercase_digest",
        "extra_field",
        "missing_field",
        "total",
        "negative",
        "bool",
        "float",
        "part_bool",
        "part_float",
        "too_many_unknown",
        "budget",
        "budget_bool",
        "promotion",
        "promotion_bool",
    ],
)
def test_truth_rejects_invalid_bindings(bound, damage):
    contract, inventory, truth = copy.deepcopy(bound)
    if damage == "extra":
        truth["extra"] = 1
    elif damage == "missing":
        del truth["unknown"]
    elif damage == "schema":
        truth["schema"] = "other"
    elif damage == "inventory_digest":
        truth["inventory"] = "0" * 64
    elif damage == "inventory_pin":
        contract["extensions"]["x_stream_inventory"] = "0" * 64
    elif damage == "reverse":
        truth["parts"].reverse()
    elif damage == "missing_part":
        truth["parts"].pop()
    elif damage == "extra_part":
        truth["parts"].append(copy.deepcopy(truth["parts"][-1]))
    elif damage == "wrong_part":
        truth["parts"][0]["part"] = "other"
    elif damage == "bad_digest":
        truth["parts"][0]["decision_sha256"] = "bad"
    elif damage == "uppercase_digest":
        truth["parts"][0]["decision_sha256"] = "A" * 64
    elif damage == "extra_field":
        truth["parts"][0]["extra"] = 1
    elif damage == "missing_field":
        del truth["parts"][0]["unknown"]
    elif damage == "total":
        truth["unknown"] = 2
    elif damage == "negative":
        truth["parts"][1]["unknown"] = -1
    elif damage == "bool":
        truth["unknown"] = True
    elif damage == "float":
        truth["unknown"] = 1.0
    elif damage == "part_bool":
        truth["parts"][0]["unknown"] = True
    elif damage == "part_float":
        truth["parts"][0]["unknown"] = 1.0
    elif damage == "too_many_unknown":
        truth["parts"][1]["unknown"] = 3
        truth["unknown"] = 4
        contract["promotion"]["max_inconclusive"] = 4
    elif damage == "budget":
        contract["budgets"]["max_objects"] = 3
    elif damage == "budget_bool":
        contract["budgets"]["max_objects"] = True
    elif damage == "promotion":
        contract["promotion"]["max_inconclusive"] = 0
    elif damage == "promotion_bool":
        contract["promotion"]["max_inconclusive"] = True
    if damage != "truth_pin":
        contract["extensions"]["x_stream_truth"] = digest_of(truth)
    else:
        contract["extensions"]["x_stream_truth"] = "0" * 64
    with pytest.raises(ValidationError) as error:
        stream_plan.validate_truth(contract, inventory, truth)
    assert error.value.code == "native_binding_invalid"


def test_check_truth_accepts_matching_result(bound):
    expected = bound[2]["parts"][0]
    result = {
        "part": "p001",
        "decision_sha256": "7" * 64,
        "counts": {"daily-mean/SAT/": 1, "daily-mean/UNKNOWN/missing_value": 1, "daily-max/SAT/": 2},
    }
    assert stream_plan.check_truth(expected, result) is None


@pytest.mark.parametrize("damage", ["digest", "part", "unknown_count", "missing_counts"])
def test_check_truth_rejects_result_mismatch(bound, damage):
    expected = bound[2]["parts"][0]
    result = {
        "part": "p001",
        "decision_sha256": "7" * 64,
        "counts": {"daily-mean/SAT/": 1, "daily-mean/UNKNOWN/missing_value": 1, "daily-max/SAT/": 2},
    }
    if damage == "digest":
        result["decision_sha256"] = "9" * 64
    elif damage == "part":
        result["part"] = "p002"
    elif damage == "unknown_count":
        result["counts"] = {"daily-mean/SAT/": 2, "daily-max/SAT/": 2}
    else:
        del result["counts"]
    with pytest.raises(ValidationError) as error:
        stream_plan.check_truth(expected, result)
    assert error.value.code in ("native_binding_invalid", "native_mismatch")
