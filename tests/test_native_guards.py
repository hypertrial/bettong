"""Admission guards run before exposing results or spending verifier work."""

from types import SimpleNamespace

import pytest
from test_native_history import attempt as attempt  # noqa: F401

from bettong import pipeline
from bettong.errors import BettongError
from bettong.ledger import RunState
from bettong.policy import Policy, Usage


@pytest.mark.parametrize("damage", ["missing_parquet", "stale_comparison"])
def test_begin_results_refuses_before_marker_append(
    attempt, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    store, contract, inputs, comparison, marker = attempt
    if damage == "missing_parquet":
        digest = store.get_asset(inputs["native_columns"])["files"]["rows.parquet"]
        store._object("assets", digest + ".zip").unlink()
    else:
        comparison["outputs"]["native_columns"] = "f" * 64
    monkeypatch.setattr(pipeline, "_events_of", lambda *a: [comparison])
    monkeypatch.setattr(pipeline.native, "binding", lambda *a: SimpleNamespace(sha256=marker["engine"]))
    monkeypatch.setattr(pipeline, "_append", lambda *a, **k: pytest.fail("marker appended before validation"))
    run = SimpleNamespace(
        ledger=None,
        contract=contract,
        state=SimpleNamespace(digests=inputs, contract_content_sha256=marker["inputs"]["contract"]),
        store=store,
        actor=None,
        _action="check",
    )
    with pytest.raises(BettongError):
        pipeline._begin_results(run)


def setup_attestation(tmp_path, monkeypatch, cap):
    frame = [["a", "u1"], ["a", "u2"]]
    columns = {"frame": frame, "files": {}}
    results = []
    summary = {"digest": "summary"}
    loaded = {
        "native_columns": columns,
        "native_results": results,
        "sources": [],
        "evidence": {"packs": []},
        "audit": {"native": summary},
    }
    monkeypatch.setattr(pipeline, "_load", lambda run, name: loaded[name])
    monkeypatch.setattr(pipeline, "_read_native", lambda run: columns)
    monkeypatch.setattr(pipeline.native, "compute", lambda *a: results)
    monkeypatch.setattr(pipeline.native, "input_set", lambda *a: ({"checker": "/synthetic"}, {}))
    monkeypatch.setattr(pipeline.native, "check_truth", lambda *a, **k: "truth")
    monkeypatch.setattr(pipeline.native, "roots", lambda *a: summary)
    monkeypatch.setattr(pipeline.native, "sample", lambda *a, **k: {})
    monkeypatch.setattr(pipeline.native, "sample_valid", lambda *a: None)
    monkeypatch.setattr(pipeline.native, "binding", lambda *a: SimpleNamespace(sha256="b" * 64))
    monkeypatch.setattr(pipeline.native, "verifier_salt", lambda: "a" * 64)
    monkeypatch.setattr(pipeline, "_native_records", lambda *a: iter(()))
    contract = {
        "claims": [{"id": "a", "readings": [{}, {}]}],
        "extensions": {"x_native": {"proof": "p", "checker": "c"}},
    }
    policy = Policy((), 100, 100, 100, cap, False, False, ())
    state = RunState("synthetic", "a" * 64)
    return SimpleNamespace(
        contract=contract,
        folder=tmp_path,
        store=SimpleNamespace(),
        usage=Usage(),
        policy=policy,
        state=state,
        state_path=tmp_path / "state.json",
    )


def test_insufficient_budget_blocks_verifier_before_work(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = setup_attestation(tmp_path, monkeypatch, 15)
    monkeypatch.setattr(pipeline.native, "verify_records", lambda *a, **k: pytest.fail("verifier ran"))
    with pytest.raises(BettongError) as error:
        pipeline._native_attest(run)
    assert error.value.code == "budget_exceeded"
    assert run.usage.solver_calls == 0
    assert not run.state_path.exists()


def test_success_reserves_before_work_and_settles_actual_usage(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = setup_attestation(tmp_path, monkeypatch, 16)

    def verify(*args, spent, **kwargs):
        assert run.usage.solver_calls == 16
        assert RunState.load(run.state_path).counters["solver_calls"] == 16
        spent.extend([2, 3])
        return 5

    monkeypatch.setattr(pipeline.native, "verify_records", verify)
    pipeline._native_attest(run)
    assert run.usage.solver_calls == 5


def test_failed_verification_retains_reserved_budget(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bettong.errors import ValidationError

    run = setup_attestation(tmp_path, monkeypatch, 16)

    def fail(*args, **kwargs):
        raise ValidationError("failed", code="native_mismatch")

    monkeypatch.setattr(pipeline.native, "verify_records", fail)
    with pytest.raises(ValidationError):
        pipeline._native_attest(run)
    assert run.usage.solver_calls == 16
    assert RunState.load(run.state_path).counters["solver_calls"] == 16
