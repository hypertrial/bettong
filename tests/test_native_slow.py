"""Synthetic certified joint-equation native path and solverless replay checks."""

import copy

import pytest
from lab import records
from test_declared import ONE, TWO, make

from bettong import native
from bettong.canonical import canonical_json_bytes, digest_of, loads_strict, seal_record
from bettong.contracts import contract_content_sha256
from bettong.errors import BettongError
from bettong.trees import root


@pytest.fixture
def slow(tmp_path, monkeypatch, request):
    claim = copy.deepcopy(TWO)
    for reading in claim["readings"]:
        reading["equations"].append(copy.deepcopy(reading["equations"][0]))
    claims = (claim, dict(ONE, id="fast")) if getattr(request, "param", "") == "mixed" else (claim,)
    lab = make(tmp_path, claims=claims, extensions={"x_slow_pair_limits": {"total": 6}})
    with lab.open() as run:
        lab.advance(run, "check_population")
        evidence = sorted(
            (r for r in records(run) if r["subject"]["grain"]["claim_id"] == "total"),
            key=lambda r: (r["subject"]["grain"]["claim_id"], r["subject"]["ref"]),
        )
        contract = copy.deepcopy(run.contract)
    frame = [[r["subject"]["grain"]["claim_id"], r["subject"]["ref"]] for r in evidence]
    rows = []
    for record in evidence:
        unit = record["subject"]["ref"]
        for table, table_rows in record["rows"].items():
            for item in table_rows:
                rows.append([unit, table, item["source_sha256"], item["ref"], item["values"]])
    columns = {
        "frame": frame,
        "rows": rows,
        "frame_root": root("synthetic-frame/1", map(canonical_json_bytes, frame), units=True),
        "row_root": root("synthetic-rows/1", map(canonical_json_bytes, rows)),
    }
    engine = object()
    monkeypatch.setattr(native, "binding", lambda *args, **kwargs: engine)
    monkeypatch.setattr(
        native, "evaluate", lambda *args, **kwargs: pytest.fail("slow claim called fast engine")
    )
    return contract, columns, evidence


def test_joint_certificates_replay_without_fast_engine_or_solver(slow, monkeypatch):
    contract, columns, evidence = slow
    assert {claim["route"] for claim in native.plan_for(contract)["claims"]} == {"slow"}
    decisions = native.compute(contract, columns, evidence)
    assert len(decisions) == len(evidence)
    for decision, record in zip(decisions, evidence, strict=True):
        assert decision["slow_proof"] == digest_of(loads_strict(record["derivation"]["payload"]))
        assert decision["verdict"] == record["verdict"]
    monkeypatch.setattr(
        native, "decide", lambda *args, **kwargs: pytest.fail("solver called in offline replay")
    )
    with pytest.raises(BettongError) as error:
        native.verify_records(contract, columns, decisions, evidence)
    assert error.value.code == "native_unsupported"
    assert native.compute(contract, columns, evidence, offline=True) == decisions


@pytest.mark.parametrize("fault", ["missing", "extra", "reordered"])
def test_missing_extra_or_reordered_evidence_refused(slow, fault):
    contract, columns, evidence = slow
    altered = list(evidence)
    if fault == "missing":
        altered.pop()
    elif fault == "extra":
        altered.append(evidence[-1])
    else:
        altered.reverse()
    with pytest.raises(BettongError):
        native.compute(contract, columns, altered)


def test_certificate_or_digest_tampering_refused(slow):
    contract, columns, evidence = slow
    decisions = native.compute(contract, columns, evidence)
    broken = copy.deepcopy(decisions)
    broken[0]["slow_proof"] = "0" * 64
    with pytest.raises(BettongError):
        native.verify_records(contract, columns, broken, evidence, _evidence_only=True)
    damaged = copy.deepcopy(evidence)
    payload = loads_strict(damaged[0]["derivation"]["payload"])
    payload["readings"][0]["certificate"] = {"corrupt": True}
    damaged[0]["derivation"]["payload"] = canonical_json_bytes(payload).decode()
    damaged[0] = seal_record(damaged[0])
    with pytest.raises((BettongError, ValueError, KeyError)):
        native.compute(contract, columns, damaged)


def test_slow_limit_plus_one_rejected_before_results(slow):
    contract, columns, evidence = slow
    contract = copy.deepcopy(contract)
    contract["extensions"]["x_slow_pair_limits"]["total"] = len(columns["frame"]) - 1
    contract["content_sha256"] = contract_content_sha256(contract)
    with pytest.raises(BettongError) as error:
        native.compute(contract, columns, evidence)
    assert error.value.code == "slow_limit_exceeded"


@pytest.mark.parametrize("kind", ["ordinary", "wider"])
def test_corrupt_real_ordinary_or_wider_certificate_refused(slow, kind):
    contract, columns, evidence = slow
    damaged = copy.deepcopy(evidence)
    selected = None
    for record in damaged:
        payload = loads_strict(record["derivation"]["payload"])
        for reading in payload["readings"]:
            slot = reading if kind == "ordinary" else reading.get("wider")
            if isinstance(slot, dict) and slot.get("certificate") is not None:
                selected = (record, payload, slot)
                break
        if selected:
            break
    assert selected is not None, f"fixture must include {kind} certificate"
    record, payload, slot = selected
    slot["certificate"] = {"invalid": True}
    record["derivation"]["payload"] = canonical_json_bytes(payload).decode()
    position = damaged.index(record)
    damaged[position] = seal_record(record)
    with pytest.raises((BettongError, ValueError, KeyError)):
        native.compute(contract, columns, damaged, offline=True)


def test_uncertified_decisive_record_is_refused(slow):
    contract, columns, evidence = slow
    damaged = copy.deepcopy(evidence)
    selected = None
    for record in damaged:
        payload = loads_strict(record["derivation"]["payload"])
        for reading in payload["readings"]:
            if reading.get("certificate") is not None:
                selected = (record, payload, reading)
                break
        if selected:
            break
    assert selected is not None
    record, payload, reading = selected
    reading["certificate"] = None
    record["derivation"]["payload"] = canonical_json_bytes(payload).decode()
    position = damaged.index(record)
    damaged[position] = seal_record(record)
    with pytest.raises((BettongError, ValueError)):
        native.compute(contract, columns, damaged, offline=True)


def test_joint_golden_regression_consumes_real_evidence(slow):
    contract, columns, evidence = slow
    expected = {(r["subject"]["grain"]["claim_id"], r["subject"]["ref"]): r["verdict"] for r in evidence}
    decisions = native.compute(contract, columns, evidence)
    assert native.check_regression(contract, columns["rows"], expected, iter(evidence)) == digest_of(
        decisions
    )
    with pytest.raises(BettongError):
        native.check_regression(contract, columns["rows"], expected, iter(evidence[:-1]))
    incorrect = dict(expected)
    first = next(iter(incorrect))
    incorrect[first] = "ERROR"
    with pytest.raises(BettongError) as error:
        native.check_regression(contract, columns["rows"], incorrect, iter(evidence))
    assert error.value.code == "native_regression_mismatch"


def test_multireading_reference_matches_independently_derived_truth(slow, tmp_path):
    import hashlib
    import json

    contract, columns, evidence = slow
    decisions = native.compute(contract, columns, evidence)
    expected = []
    for record in evidence:
        parsed = json.loads(record["derivation"]["payload"])
        readings = []
        for entry in parsed["readings"]:
            wider = entry["wider"]
            readings.append(
                [
                    entry["id"],
                    entry["result"],
                    entry["reason"],
                    None if wider is None else [wider["result"], wider["reason"]],
                ]
            )
        expected.append(
            [
                record["subject"]["ref"],
                record["subject"]["grain"]["claim_id"],
                record["verdict"],
                parsed["reason"],
                "bettong.native.reference/2",
                readings,
                sorted(parsed["review"]),
            ]
        )
    assert native.reference_rows(decisions) == expected
    payload = canonical_json_bytes(expected)
    (tmp_path / "truth.json").write_bytes(payload)
    edition = {"truth": {"file": "truth.json", "sha256": hashlib.sha256(payload).hexdigest()}}
    assert native.check_truth(decisions, tmp_path, edition, salt="a" * 64) == digest_of(expected)
    for fault in ("reason", "wider"):
        changed = copy.deepcopy(decisions)
        if fault == "reason":
            changed[0]["decision"]["reason"] = "wrong"
        else:
            reading = next(r for d in changed for r in d["decision"]["readings"] if r["wider"] is not None)
            reading["wider"]["reason"] = "wrong"
        with pytest.raises(BettongError) as error:
            native.check_truth(changed, tmp_path, edition, salt="a" * 64)
        assert error.value.code == "reference_mismatch"


@pytest.mark.parametrize("slow", ["mixed"], indirect=True)
def test_slow_only_controls_for_mixed_contract_do_not_relax_production_frame(slow):
    contract, columns, evidence = slow
    assert {c["route"] for c in native.plan_for(contract)["claims"]} == {"fast", "slow"}
    with pytest.raises(BettongError) as error:
        native.compute(contract, columns, evidence)
    assert error.value.code == "frame_mismatch"
    goals = {tuple(key): record["verdict"] for key, record in zip(columns["frame"], evidence, strict=True)}
    assert native.check_regression(contract, columns["rows"], goals, evidence)
