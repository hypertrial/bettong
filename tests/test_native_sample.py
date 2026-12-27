"""Independent sample and attestation binding regressions."""

from copy import deepcopy

import pytest

from bettong import native
from bettong.canonical import digest_of
from bettong.errors import ValidationError


@pytest.fixture
def inputs():
    columns = {
        "frame": [["a", "u1"], ["a", "u2"], ["b", "u1"]],
        "frame_root": "1" * 64,
        "row_root": "2" * 64,
        "rows": [],
    }
    decisions = [
        {
            "claim": claim,
            "unit": unit,
            "verdict": "SAT",
            "decision": {
                "reason": "",
                "review": [],
                "readings": [{"result": "fits", "reason": "", "wider": None}],
            },
        }
        for claim, unit in columns["frame"]
    ]
    return columns, decisions


def test_sample_binds_salt_population_selection_and_claim_counts(inputs) -> None:
    columns, decisions = inputs
    receipt = native.sample(columns, 3, "3" * 64, salt="a" * 64)
    assert receipt["units"] == 2 and receipt["pairs"] == 3
    assert receipt["by_claim"] == {
        "a": {"attempted": 2, "completed": 2, "excluded": 0},
        "b": {"attempted": 1, "completed": 1, "excluded": 0},
    }
    native.sample_valid(columns, receipt, decisions)
    for key, value in [
        ("salt", "b" * 64),
        ("selected", "0" * 64),
        ("population", "0" * 64),
        ("exclusions", ["u1"]),
        ("lean", 2),
    ]:
        bad = deepcopy(receipt)
        bad[key] = value
        with pytest.raises(ValidationError):
            native.sample_valid(columns, bad, decisions)
    bad = deepcopy(receipt)
    bad["by_claim"]["a"]["completed"] = 1
    with pytest.raises(ValidationError):
        native.sample_valid(columns, bad, decisions)


def test_attestation_refuses_substituted_engine_proof_or_roots(
    inputs, monkeypatch: pytest.MonkeyPatch
) -> None:
    columns, decisions = inputs
    pin = {"binary": "1" * 64, "proof": "2" * 64, "checker": "3" * 64}
    contract = {"extensions": {"x_native": pin}}
    monkeypatch.setattr(native, "roots", lambda *args: {"bound": "roots"})
    receipt = native.sample(columns, 3, digest_of(native.reference_rows(decisions)), salt="a" * 64)
    attestation = {
        "native": {
            "engine": pin["binary"],
            "proof": pin["proof"],
            "checker": pin["checker"],
            "roots": digest_of({"bound": "roots"}),
            "sample": receipt,
        }
    }
    native.validate_attestation(contract, columns, decisions, attestation)
    for field in ("engine", "proof", "checker", "roots"):
        altered = deepcopy(attestation)
        altered["native"][field] = "f" * 64
        with pytest.raises(ValidationError):
            native.validate_attestation(contract, columns, decisions, altered)


def test_attestation_binds_truth_to_decisions(inputs, monkeypatch: pytest.MonkeyPatch) -> None:
    columns, decisions = inputs
    pin = {"binary": "1" * 64, "proof": "2" * 64, "checker": "3" * 64}
    contract = {"extensions": {"x_native": pin}}
    monkeypatch.setattr(native, "roots", lambda *args: {"bound": "roots"})
    sample = native.sample(columns, 3, digest_of(native.reference_rows(decisions)), salt="a" * 64)
    attestation = {
        "native": {
            "engine": pin["binary"],
            "proof": pin["proof"],
            "checker": pin["checker"],
            "roots": digest_of({"bound": "roots"}),
            "sample": sample,
        }
    }
    sample["truth"] = "0" * 64
    with pytest.raises(ValidationError) as error:
        native.validate_attestation(contract, columns, decisions, attestation)
    assert error.value.code == "native_sample_invalid"
