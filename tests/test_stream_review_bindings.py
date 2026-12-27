"""An hourly review must rebuild the exact successfully qualified selection."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from bettong import pipeline
from bettong.canonical import digest_of
from bettong.errors import BettongError


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "operator_session",
        "swapped_result",
        "old_head",
        "changed_entries",
        "prior_selection",
        "new_qualification",
        "changed_ledger",
        "prior_role",
        "prior_input",
        "qualification_failed",
        "earlier_head",
        "rebuilt_failure",
    ],
)
def test_rebuild_checks_before_and_after_every_review(monkeypatch, fault):
    bound = {"seq": 1, "hash": "a" * 64}
    entries = [{"entry": "id", "rows": "r"}]
    receipt = {"head": dict(bound), "review": digest_of(entries), "failures": [], "results": "results"}
    if fault == "qualification_failed":
        receipt["failures"].append({"code": "blocked"})
    if fault == "earlier_head":
        receipt["head"]["hash"] = "b" * 64
    pins = {"review": digest_of(entries), "stream_qualification": digest_of(receipt)}
    inputs = {"contract": "contract", "stream_results": "results"}
    actor = {"role": "operator", "session_id": "operator"}
    proof = {
        "seq": 2,
        "hash": "q",
        "actor": actor,
        "phase": "qualify_investigation",
        "status": "ok",
        "inputs": inputs,
        "outputs": dict(pins),
    }
    reviewer = {"role": "falsifier", "session_id": "reader"}
    previous = {
        "seq": 3,
        "hash": "s",
        "phase": "review_sheets",
        "actor": reviewer,
        "status": "ok",
        "inputs": {**inputs, **pins},
    }
    events = [{**bound, "actor": actor, "phase": "build_audit_report", "status": "ok"}, proof, previous]
    if fault == "new_qualification":
        previous["phase"] = "qualify_investigation"
    if fault == "prior_role":
        previous["actor"] = actor
    if fault == "prior_input":
        previous["inputs"]["stream_results"] = "changed"
    if fault == "prior_selection":
        pins["review"] = "different"
    assets = {digest_of(receipt): receipt, digest_of(entries): entries}
    checks = []
    run = SimpleNamespace(
        ledger=SimpleNamespace(events=lambda: deepcopy(events), head=lambda: {"seq": 3, "hash": "s"}),
        actor=SimpleNamespace(session_id="operator" if fault == "operator_session" else "fresh"),
        state=SimpleNamespace(digests=pins),
        store=SimpleNamespace(
            get_asset=assets.__getitem__, raw_path=lambda key: key, check_asset=checks.append
        ),
        _judged_on=bound if fault == "old_head" else {"seq": 3, "hash": "s"},
        contract={"regression": {"golden_sha256": "golden"}},
        folder="folder",
    )
    monkeypatch.setattr(pipeline, "_proofs", lambda *args: iter([proof]))
    monkeypatch.setattr(pipeline, "_check_sources_on_disk", lambda *args: None)
    monkeypatch.setattr(pipeline, "_check_example_verdicts", lambda *args: None)

    def evaluate(run, golden, *, qualified, verification, request):
        assert request is None
        assert verification is None
        assert golden == "golden" and qualified == bound
        rebuilt = deepcopy(receipt)
        if fault == "swapped_result":
            rebuilt["results"] = "other"
        if fault == "rebuilt_failure":
            rebuilt["failures"] = [{"code": "failure"}]
        if fault == "changed_ledger":
            events.append(proof)
        return rebuilt, ([] if fault == "changed_entries" else entries), [{"rows": "ok"}]

    monkeypatch.setattr(pipeline, "_stream_evaluate", evaluate)
    if fault == "none":
        assert pipeline._stream_selected(run) == (entries, [{"rows": "ok"}])
        assert checks == [pins["review"], pins["stream_qualification"]]
    else:
        with pytest.raises(BettongError) as error:
            pipeline._stream_selected(run)
        assert error.value.code == ("same_session" if fault == "operator_session" else "findings_missing")


@pytest.mark.parametrize("fault", ["none", "partial", "substantive", "successful", "inputs"])
def test_only_a_refused_premature_review_is_ignorable(fault):
    from bettong import stream_audit

    attempt = {
        "phase": "review_sheets",
        "status": "failed",
        "inputs": {"contract": "pin"},
        "outputs": {},
        "error": {"code": "phase_out_of_order"},
    }
    if fault == "partial":
        attempt["outputs"] = {"review": "wrong"}
    if fault == "substantive":
        attempt["error"]["code"] = "findings_missing"
    if fault == "successful":
        attempt["status"] = "ok"
    if fault == "inputs":
        attempt["inputs"]["review"] = "stale"
    history = [{"phase": "check_population"}, {"phase": "build_audit_report", "status": "ok"}, attempt]
    assert stream_audit.qualification_suffix(history, 1) == (fault == "none")
    history.append({"phase": "qualify_investigation", "status": "ok"})
    assert stream_audit.review_suffix(history, 1) == (fault == "none")


@pytest.mark.parametrize("fault", ["nonempty", "write", "interrupt_before", "interrupt_after", "success"])
def test_no_sheet_success_before_complete_private_install(tmp_path, monkeypatch, fault):
    from lab import Lab

    from bettong.canonical import load_json
    from bettong.errors import PreconditionError

    root = tmp_path / "lab"
    root.mkdir()
    lab = Lab(root)
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    entry = {"claim": "a", "unit": None, "entry": "a" * 64}
    if fault == "nonempty":
        (directory / "prior").touch()
    with lab.open("separate", role="falsifier") as run:
        monkeypatch.setattr(pipeline.stream_plan, "active", lambda c: True)
        monkeypatch.setattr(pipeline, "_established", lambda *a: {})
        monkeypatch.setattr(pipeline, "_check_second_identity", lambda *a: None)
        monkeypatch.setattr(pipeline, "_stream_selected", lambda r, request: ([entry], []))
        monkeypatch.setattr(pipeline.review, "sheet", lambda c, e, r: {"entry": e})
        replace = pipeline.os.replace

        def install(old, new):
            if new == directory:
                if fault == "interrupt_before":
                    raise KeyboardInterrupt
                replace(old, new)
                if fault == "interrupt_after":
                    raise KeyboardInterrupt
            else:
                replace(old, new)

        monkeypatch.setattr(pipeline.os, "replace", install)
        if fault == "write":

            def fail(*args):
                raise PreconditionError("unavailable", code="write_failed")

            monkeypatch.setattr(pipeline, "write_atomic", fail)
        if fault == "success":
            pipeline.review_sheets(run, directory)
        elif fault.startswith("interrupt"):
            with pytest.raises(KeyboardInterrupt):
                pipeline.review_sheets(run, directory)
        else:
            with pytest.raises(BettongError) as error:
                pipeline.review_sheets(run, directory)
            assert error.value.code == ("write_failed" if fault == "write" else "restricted_source")
        recorded = [e for e in run.ledger.events() if e["phase"] == "review_sheets"]
        assert len(recorded) == 1 and (recorded[0]["status"] == "ok") == (fault == "success")
        if fault in ("success", "interrupt_after"):
            assert load_json(directory / (entry["entry"] + ".json"))["entry"] == entry
        else:
            assert not list(directory.glob("*.json"))
