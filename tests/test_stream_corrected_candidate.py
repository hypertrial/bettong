"""Corrected candidates retain the logical predecessor and bind physical evidence."""

import time
from copy import deepcopy
from types import SimpleNamespace

import pytest

from bettong import stream_corrected
from bettong.canonical import digest_of
from bettong.errors import BettongError


def h(value):
    return digest_of(value)


@pytest.fixture
def case(monkeypatch, tmp_path):
    names = (
        "stream_audit",
        "stream_qualification",
        "stream_history",
        "stream_transition",
        "stream_selection",
        "stream_results",
        "results_started",
        "stream_inventory",
        "supersedes",
        "build_audit_report_charge",
        "qualify_investigation_charge",
        "check_population_charge",
        "review",
    )
    pins = {name: h(name) for name in names}
    previous = {
        "schema": "bettong.hourly-exposure/1",
        "subject": {"edition": pins["supersedes"], "claim": h("old claim"), "inventory": h("kit inventory")},
        "bindings": {"stream_inventory": h("old source inventory")},
        **{k: h("old " + k) for k in ("results", "golden", "contract", "reviews")},
    }
    changes = {k: {"data_changed": 1, "verdict_changed": 1} for k in ("daily-max", "daily-mean")}
    transition = {
        "schema": "bettong.hourly-transition/1",
        "history": pins["stream_history"],
        "selection": pins["stream_selection"],
        "marker": pins["results_started"],
        "results": pins["stream_results"],
        "changes": changes,
    }
    inputs = {k: h(k) for k in ("sources", "registry", "stream_frame", "stream_truth")}
    pins.update(inputs)
    inputs.update({k: pins[k] for k in ("stream_inventory", "stream_results")})
    audit = {
        "schema": "bettong.hourly-corrected-audit/1",
        "contract_content_sha256": h("contract"),
        "edition": h("edition"),
        "plan": h("plan"),
        "engine": h("engine"),
        "inputs": inputs,
        "transition": transition,
        "counts": {"expected": 200, "processed": 200, "missing": 0, "blocked": 0},
        "failures": [],
        "restricted": False,
        "terminal": {"hash": h("head")},
        "example": {"cases": 1, "no_near_miss": 0, "sha256": h("example")},
    }
    qualification = {
        "schema": "bettong.hourly-corrected-qualification/1",
        "contract": h("contract"),
        "audit": pins["stream_audit"],
        "results": pins["stream_results"],
        "review": pins["review"],
        "replay": 200,
        "failures": [],
        "golden": [],
        "controls": [],
        "native_controls": h("controls"),
        "regression_lean": {},
    }
    opening = {
        "schema": "bettong.hourly-correction-opening/1",
        "contract": h("contract"),
        "predecessor": previous,
        "shared_unit_marks": h("marks"),
    }
    selection = {
        "schema": "bettong.changed-sites/1",
        "original": previous["bindings"]["stream_inventory"],
        "corrected": pins["stream_inventory"],
    }
    assets = {
        pins["stream_audit"]: audit,
        pins["stream_qualification"]: qualification,
        pins["stream_history"]: opening,
        pins["stream_transition"]: transition,
        pins["stream_selection"]: selection,
    }
    checked = []
    store = SimpleNamespace(get_asset=assets.__getitem__, check_asset=checked.append)
    edition = SimpleNamespace(
        digest=lambda: h("edition"), plan=h("plan"), engine=h("engine"), units=100, parts=[1]
    )
    monkeypatch.setattr(stream_corrected.stream_plan, "on_demand", lambda _: True)
    monkeypatch.setattr(stream_corrected, "retained_edition", lambda *a: edition)
    row = {"part": "p", "decisions": h("logical"), "counts": {"SAT": 200}}
    packed = [{"result": {**row, "digest": digest_of(row), "artifact": {"sha256": h("physical")}}}]
    monkeypatch.setattr(stream_corrected.stream_decisions, "_pack", lambda *a: iter(packed))
    csv = {"schema": "csv", "digest": h("csv")}
    monkeypatch.setattr(stream_corrected.stream_csv, "descriptor", lambda *a, **kw: deepcopy(csv))
    contract = {"content_sha256": h("contract")}
    args = (store, contract, pins, {"digest": h("reviews")}, {"seq": 9, "hash": h("head")})

    def build():
        return stream_corrected.build(*args, time.monotonic() + 60, work=tmp_path, reserve=lambda _: None)

    return SimpleNamespace(
        build=build,
        store=store,
        pins=pins,
        previous=previous,
        selection=selection,
        transition=transition,
        audit=audit,
        qualification=qualification,
        packed=packed,
        checked=checked,
        csv=csv,
    )


def test_candidate_uses_predecessor_logical_result_and_on_demand_csv(case):
    result = case.build()
    assert result["claim"]["transition"]["previous_results"] == case.previous["results"]
    assert result["claim"]["transition"]["selection"] == case.pins["stream_selection"]
    assert result["claim"]["csv_delivery"] == "on-demand-v1"
    assert result["claim"]["evidence_csv"] == case.csv
    assert set(case.checked) == {
        case.pins[k]
        for k in (
            "review",
            "build_audit_report_charge",
            "qualify_investigation_charge",
            "check_population_charge",
        )
    }
    assert result["claim_digest"] == digest_of(result["claim"])


def test_logical_digest_ignores_physical_pack_encoding(case):
    first = case.build()
    case.packed[0]["result"]["artifact"]["sha256"] = h("other encoding")
    assert case.build()["claim_digest"] == first["claim_digest"]


@pytest.mark.parametrize(
    "fault",
    [
        "kit_inventory",
        "new_inventory",
        "history",
        "selection",
        "marker",
        "results",
        "review",
        "count",
        "negative",
        "extra_change",
    ],
)
def test_damaged_correction_bindings_are_refused(case, fault):
    if fault == "kit_inventory":
        case.selection["original"] = case.previous["subject"]["inventory"]
    elif fault == "new_inventory":
        case.selection["corrected"] = h("wrong")
    elif fault in ("history", "selection", "marker", "results"):
        case.transition[fault] = h("wrong")
    elif fault == "review":
        case.qualification["review"] = h("wrong")
    elif fault == "count":
        case.transition["changes"]["daily-max"]["data_changed"] = 0
    elif fault == "negative":
        case.transition["changes"]["daily-max"]["verdict_changed"] = -1
    else:
        case.transition["changes"]["daily-max"]["extra"] = 0
    with pytest.raises(BettongError) as error:
        case.build()
    assert error.value.code == "stream_mismatch"


def test_changed_logical_decision_changes_claim_digest(case):
    first = case.build()["claim_digest"]
    result = case.packed[0]["result"]
    result["decisions"] = h("changed decision")
    result["digest"] = digest_of({k: v for k, v in result.items() if k not in ("digest", "artifact")})
    assert case.build()["claim_digest"] != first


@pytest.mark.parametrize(
    "asset",
    ["review", "build_audit_report_charge", "qualify_investigation_charge", "check_population_charge"],
)
def test_missing_charge_or_review_asset_blocks_candidate(case, asset):
    # A store rejection must propagate before any candidate can be returned.
    from bettong.errors import ValidationError

    checked = case.checked

    class RejectingList(list):
        def append(self, value):
            if value == case.pins[asset]:
                raise ValidationError("damaged asset", code="stream_mismatch")
            super().append(value)

    # Replace the bound list method on the synthetic store via the build closure.
    args = next(
        cell.cell_contents for cell in case.build.__closure__ if isinstance(cell.cell_contents, tuple)
    )
    args[0].check_asset = RejectingList(checked).append
    with pytest.raises(BettongError) as error:
        case.build()
    assert error.value.code == "stream_mismatch"


def test_only_charged_corrected_operator_capacity_refusal_allows_retry():
    from bettong.stream_audit import retryable_candidate

    charge = "build_publication_candidate_charge"
    event = {
        "phase": "build_publication_candidate",
        "status": "failed",
        "actor": {"role": "operator"},
        "error": {"code": "store_cap_exceeded"},
        "outputs": {charge: h("charged")},
    }
    assert retryable_candidate(event, corrected=True)
    assert not retryable_candidate(event)
    for change in (
        {"outputs": {}},
        {"outputs": {charge: "invalid"}},
        {"outputs": {charge: h("charged"), "claim": h("claim")}},
        {"actor": {"role": "verifier"}},
        {"status": "blocked"},
        {"phase": "attest_publication"},
        {"error": {"code": "stream_mismatch"}},
        {"error": {"code": "internal"}},
    ):
        assert not retryable_candidate({**event, **change}, corrected=True)
