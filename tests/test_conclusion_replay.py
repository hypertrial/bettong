"""Adversarial checks of conclusion retention and disconnected verification."""

import hashlib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_lean_conclusions import request

from bettong import conclusion_replay as replay_module
from bettong.canonical import canonical_json_bytes, digest_of, loads_strict, seal_record, verify_seal
from bettong.errors import BettongError


def wire(value):
    return canonical_json_bytes(value) + b"\n"


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def scenario(monkeypatch):
    question = request("feasible")
    raw = wire(question)
    proof = {
        "checked": True,
        "checker": "c" * 64,
        "joint_theorems": {"semantics": "joint-linear/1", "map_sha256": "d" * 64},
    }
    engine = SimpleNamespace(path=Path("/pinned/bettong-engine"), sha256="e" * 64)
    pins = replay_module.Pins(
        execution_freeze=question["execution_freeze"],
        request_sha256=sha(raw),
        plan_sha256=sha(canonical_json_bytes(question["plan"])),
        claim_digest=digest_of(question["claim"]),
        limits_digest=digest_of(question["limits"]),
        build_digest=digest_of(proof),
        evidence_digests=("1" * 64, "2" * 64),
    )
    state = {"pins": pins, "answer": True, "calls": [], "records": []}

    def authorize():
        state["calls"].append("authorize")
        if state["pins"] is None:
            raise PermissionError("revoked")
        return state["pins"]

    def retain(kind, data):
        state["calls"].append("retain:" + kind)
        state["records"].append((kind, data))
        return True

    def checker(path, checker_sha256, frames, timeout_ms):
        state["calls"].append("checker")
        assert path == str(engine.path.with_name("bettong-check"))
        assert checker_sha256 == proof["checker"]
        assert frames == [raw]
        assert 0 < timeout_ms <= question["limits"]["timeout_ms"]
        accepted = state["answer"]
        return [
            seal_record(
                {
                    "schema": "bettong.conclusion-response/1",
                    "semantics": "joint-linear/1",
                    "request_digest": question["digest"],
                    "claim_digest": digest_of(question["claim"]),
                    "accepted": accepted,
                    "reason": None if accepted else "conclusion_evidence_invalid",
                    "work": 17,
                }
            )
        ]

    monkeypatch.setattr(replay_module, "installed_engine", lambda: engine)
    monkeypatch.setattr(
        replay_module, "installed_proof", lambda current: proof if current is engine else None
    )
    monkeypatch.setattr(replay_module, "_conclusion_frames", checker)
    return SimpleNamespace(
        raw=raw,
        question=question,
        proof=proof,
        engine=engine,
        pins=pins,
        state=state,
        authorize=authorize,
        retain=retain,
    )


def check(s):
    return replay_module.check(s.raw, authorize=s.authorize, retain=s.retain)


def retained(s):
    assert [k for k, _ in s.state["records"]] == ["request", "response", "receipt"]
    return [v for _, v in s.state["records"]]


def test_check_retains_ordered_artifacts_and_seals_all_bindings(scenario):
    s = scenario
    result = check(s)
    original, response, receipt = retained(s)
    assert result == receipt and original == s.raw
    answer = loads_strict(response)
    record = loads_strict(receipt)
    assert wire(answer) == response and verify_seal(answer)
    assert wire(record) == receipt and verify_seal(record)
    assert record == {
        "schema": "bettong.conclusion-receipt/1",
        "execution_freeze": s.pins.execution_freeze,
        "request_digest": s.question["digest"],
        "response_digest": answer["digest"],
        "claim_digest": s.pins.claim_digest,
        "plan_digest": s.question["plan"]["digest"],
        "checker_digest": s.proof["checker"],
        "proof_map_digest": s.proof["joint_theorems"]["map_sha256"],
        "build_receipt_digest": s.pins.build_digest,
        "semantics": "joint-linear/1",
        "evidence_digests": list(s.pins.evidence_digests),
        "disposition": "accepted",
        "digest": record["digest"],
    }
    assert s.state["calls"].index("authorize") < s.state["calls"].index("retain:request")


def test_refusal_is_retained_without_becoming_acceptance(scenario):
    scenario.state["answer"] = False
    receipt = loads_strict(check(scenario))
    _, response, _ = retained(scenario)
    assert receipt["disposition"] == "refused"
    assert loads_strict(response)["reason"] == "conclusion_evidence_invalid"


@pytest.mark.parametrize("position", ["request", "response", "receipt"])
def test_interrupted_retention_never_returns_receipt(scenario, position):
    def interrupted(kind, data):
        scenario.state["records"].append((kind, data))
        return kind != position

    with pytest.raises(BettongError):
        replay_module.check(scenario.raw, authorize=scenario.authorize, retain=interrupted)
    assert scenario.state["records"][-1][0] == position
    assert [kind for kind, _ in scenario.state["records"]] == ["request", "response", "receipt"][
        : ["request", "response", "receipt"].index(position) + 1
    ]


def test_authority_revoked_after_request_storage_prevents_receipt(scenario):
    def revoke(kind, data):
        scenario.state["records"].append((kind, data))
        if kind == "request":
            scenario.state["pins"] = None
        return True

    with pytest.raises((BettongError, PermissionError)):
        replay_module.check(scenario.raw, authorize=scenario.authorize, retain=revoke)
    assert [kind for kind, _ in scenario.state["records"]] == ["request"]


def test_authority_change_after_checker_prevents_receipt(scenario):
    def change(kind, data):
        scenario.state["records"].append((kind, data))
        if kind == "response":
            scenario.state["pins"] = replace(scenario.pins, execution_freeze="f" * 64)
        return True

    with pytest.raises(BettongError):
        replay_module.check(scenario.raw, authorize=scenario.authorize, retain=change)
    assert "receipt" not in [kind for kind, _ in scenario.state["records"]]


@pytest.mark.parametrize(
    "field,value",
    [
        ("execution_freeze", "f" * 64),
        ("request_sha256", "f" * 64),
        ("plan_sha256", "f" * 64),
        ("claim_digest", "f" * 64),
        ("limits_digest", "f" * 64),
        ("build_digest", "f" * 64),
        ("evidence_digests", ()),
        ("evidence_digests", ("2" * 64, "1" * 64)),
        ("evidence_digests", ("1" * 64, "1" * 64)),
    ],
)
def test_unbound_or_noncanonical_pins_fail_before_retention(scenario, field, value):
    scenario.state["pins"] = replace(scenario.pins, **{field: value})
    with pytest.raises(BettongError):
        check(scenario)
    assert scenario.state["records"] == []
    assert "checker" not in scenario.state["calls"]


def test_plan_asset_byte_hash_is_distinct_from_its_self_seal(scenario):
    assert scenario.pins.plan_sha256 != scenario.question["plan"]["digest"]
    scenario.state["pins"] = replace(scenario.pins, plan_sha256=scenario.question["plan"]["digest"])
    with pytest.raises(BettongError):
        check(scenario)
    assert scenario.state["records"] == []


def test_missing_theorem_map_rejects_before_retention(scenario):
    del scenario.proof["joint_theorems"]
    scenario.state["pins"] = replace(scenario.pins, build_digest=digest_of(scenario.proof))
    with pytest.raises(BettongError):
        check(scenario)
    assert scenario.state["records"] == []


def test_replay_requires_external_receipt_pin_and_runs_without_retention(scenario):
    receipt = check(scenario)
    raw, response, _ = retained(scenario)
    scenario.state["records"].clear()
    with pytest.raises(BettongError):
        replay_module.replay(raw, response, receipt, authorize=scenario.authorize)
    scenario.state["pins"] = replace(scenario.pins, receipt_digest=loads_strict(receipt)["digest"])
    result = replay_module.replay(raw, response, receipt, authorize=scenario.authorize)
    assert result == receipt and scenario.state["records"] == []
    assert scenario.state["calls"].count("checker") == 2


@pytest.mark.parametrize("which", ["request", "response", "receipt"])
def test_replay_rejects_tampered_sealed_artifacts(scenario, which):
    receipt = check(scenario)
    raw, response, _ = retained(scenario)
    scenario.state["pins"] = replace(scenario.pins, receipt_digest=loads_strict(receipt)["digest"])
    blobs = {"request": raw, "response": response, "receipt": receipt}
    record = loads_strict(blobs[which])
    if which == "request":
        record["claim"]["display"]["witness"][0] = "8"
    elif which == "response":
        record["work"] += 1
    else:
        record["disposition"] = "refused"
    blobs[which] = wire(seal_record(record))
    with pytest.raises(BettongError):
        replay_module.replay(
            blobs["request"], blobs["response"], blobs["receipt"], authorize=scenario.authorize
        )


def test_replay_rejects_changed_checker_result(scenario):
    receipt = check(scenario)
    raw, response, _ = retained(scenario)
    scenario.state["pins"] = replace(scenario.pins, receipt_digest=loads_strict(receipt)["digest"])
    scenario.state["answer"] = False
    with pytest.raises(BettongError):
        replay_module.replay(raw, response, receipt, authorize=scenario.authorize)


def test_slow_installation_exhausts_deadline_without_dispatch_or_receipt(scenario, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(replay_module.time, "monotonic", lambda: now[0])

    def slow_proof(engine):
        assert engine is scenario.engine
        now[0] += scenario.question["limits"]["timeout_ms"] / 1000 + 1
        return scenario.proof

    monkeypatch.setattr(replay_module, "installed_proof", slow_proof)
    with pytest.raises(BettongError):
        check(scenario)
    assert "checker" not in scenario.state["calls"]
    assert "receipt" not in [kind for kind, _ in scenario.state["records"]]


def test_slow_final_installation_check_cannot_return_receipt(scenario, monkeypatch):
    now = [0.0]
    calls = [0]
    monkeypatch.setattr(replay_module.time, "monotonic", lambda: now[0])

    def slow_second_proof(engine):
        assert engine is scenario.engine
        calls[0] += 1
        if calls[0] == 2:
            now[0] += scenario.question["limits"]["timeout_ms"] / 1000 + 1
        return scenario.proof

    monkeypatch.setattr(replay_module, "installed_proof", slow_second_proof)
    with pytest.raises(BettongError):
        check(scenario)
    assert "checker" in scenario.state["calls"]
    assert "receipt" not in [kind for kind, _ in scenario.state["records"]]


def test_replay_rejects_changed_external_evidence_before_dispatch(scenario):
    receipt = check(scenario)
    raw, response, _ = retained(scenario)
    count = scenario.state["calls"].count("checker")
    scenario.state["pins"] = replace(
        scenario.pins,
        receipt_digest=loads_strict(receipt)["digest"],
        evidence_digests=("3" * 64,),
    )
    with pytest.raises(BettongError):
        replay_module.replay(raw, response, receipt, authorize=scenario.authorize)
    assert scenario.state["calls"].count("checker") == count


def test_replay_rechecks_externally_pinned_but_altered_response(scenario):
    receipt = check(scenario)
    raw, response, _ = retained(scenario)
    changed_answer = loads_strict(response)
    changed_answer["work"] += 1
    changed_response = wire(seal_record(changed_answer))
    changed_receipt = loads_strict(receipt)
    changed_receipt["response_digest"] = loads_strict(changed_response)["digest"]
    changed_receipt = seal_record(changed_receipt)
    scenario.state["pins"] = replace(scenario.pins, receipt_digest=changed_receipt["digest"])
    with pytest.raises(BettongError):
        replay_module.replay(raw, changed_response, wire(changed_receipt), authorize=scenario.authorize)


def test_revocation_after_receipt_retention_withholds_return(scenario):
    def revoke(kind, data):
        scenario.state["records"].append((kind, data))
        if kind == "receipt":
            scenario.state["pins"] = None
        return True

    with pytest.raises(BettongError) as denied:
        replay_module.check(scenario.raw, authorize=scenario.authorize, retain=revoke)
    assert denied.value.code == "host_denied"
    assert [kind for kind, _ in scenario.state["records"]] == ["request", "response", "receipt"]


def test_denial_precedes_any_frame_validation(scenario):
    scenario.state["pins"] = None
    with pytest.raises(BettongError) as denied:
        replay_module.check(b"not a frame", authorize=scenario.authorize, retain=scenario.retain)
    assert denied.value.code == "host_denied"
    assert scenario.state["records"] == []
    assert "checker" not in scenario.state["calls"]
