"""The private hourly subject separates logical results from physical and session identity."""

import pytest

from bettong import stream_audit, stream_candidate
from bettong.canonical import digest_of
from bettong.errors import ValidationError


def row(key):
    body = {"part": key, "decisions": digest_of(key), "counts": {"SAT": 2}}
    return {
        "marker": "session",
        "result": {**body, "digest": digest_of(body), "artifact": {"sha256": "file"}},
    }


def test_logical_root_is_ordered_and_independent_of_compression():
    rows = [row("a"), row("b")]
    original = stream_candidate._logical_root(rows, 2)
    rows[0]["marker"] = "new"
    rows[0]["result"]["artifact"]["sha256"] = "another"
    assert stream_candidate._logical_root(rows, 2) == original
    assert stream_candidate._logical_root(reversed(rows), 2) != original
    rows[0]["result"]["counts"]["SAT"] = 1
    for records, n in ((rows, 2), (rows[1:], 2), ([], 0)):
        with pytest.raises(ValidationError) as error:
            stream_candidate._logical_root(records, n)
        assert error.value.code == "stream_mismatch"


def subject():
    audit = {
        "contract_content_sha256": "contract",
        "plan": "plan",
        "engine": "engine",
        "edition": "edition",
        "example": {"cases": 26, "no_near_miss": 0, "sha256": "example", "other_session": True},
        "inputs": {
            key: key
            for key in (
                "sources",
                "registry",
                "stream_inventory",
                "stream_frame",
                "stream_truth",
                "stream_results",
            )
        },
        "terminal": {"seq": 9, "hash": "ledger"},
        "counts": {"expected": 4, "processed": 4, "missing": 0, "blocked": 0},
        "restricted": False,
        "failures": [],
        "headline": {"firm": 3},
        "reasons": {"missing_key": 1},
    }
    q = {
        "replay": 4,
        "review": "selection",
        "failures": [],
        "golden": [],
        "controls": [],
        "native_controls": "hash",
        "regression_lean": {"wider": 3},
        "head": "session",
    }
    return audit, q, {"digest": "findings"}, "logical"


@pytest.mark.parametrize(
    "field",
    [
        "contract_content_sha256",
        "plan",
        "engine",
        "edition",
        "headline",
        "reasons",
        "sources",
        "registry",
        "stream_inventory",
        "stream_frame",
        "stream_truth",
        "example",
        "golden",
        "controls",
        "review",
        "regression_lean",
        "reviews",
        "root",
    ],
)
def test_subject_binds_every_semantic_input(field):
    audit, q, reviews, root = subject()
    prior = digest_of(stream_candidate.claim(audit, q, reviews, root))
    audit["terminal"]["hash"] = "other"
    audit["inputs"]["stream_results"] = "recompressed"
    q["head"] = "second-session"
    assert digest_of(stream_candidate.claim(audit, q, reviews, root)) == prior
    if field == "example":
        audit["example"]["sha256"] = "changed"
    elif field in audit:
        audit[field] = "changed"
    elif field in audit["inputs"]:
        audit["inputs"][field] = "changed"
    elif field in q:
        q[field] = "changed"
    elif field == "reviews":
        reviews["digest"] = "changed"
    else:
        root = "changed"
    assert digest_of(stream_candidate.claim(audit, q, reviews, root)) != prior


@pytest.mark.parametrize(
    "fault", ["restricted", "missing", "blocked", "expected", "failures", "qualification", "replay"]
)
def test_unsatisfied_gate_blocks_commitment(fault):
    audit, q, reviews, root = subject()
    if fault == "restricted":
        audit["restricted"] = True
    elif fault in audit["counts"]:
        audit["counts"][fault] = 1
    elif fault == "replay":
        q["replay"] = 3
    else:
        (audit if fault == "failures" else q)["failures"].append("unresolved")
    with pytest.raises(ValidationError) as error:
        stream_candidate.claim(audit, q, reviews, root)
    assert error.value.code == "stream_mismatch"


def test_partial_review_can_resume_but_completed_candidate_cannot_be_silently_replaced():
    prior = [
        {"phase": "build_audit_report", "status": "ok"},
        {"phase": "qualify_investigation", "status": "ok"},
    ]
    blocked = {
        "phase": "build_publication_candidate",
        "status": "blocked",
        "outputs": {},
        "error": {"code": "contradictions_unreviewed"},
    }
    assert stream_audit.review_suffix(prior + [blocked], 0)
    for change in ({"outputs": {"claim": "pin"}}, {"status": "ok"}, {"error": {"code": "unexpected"}}):
        assert not stream_audit.review_suffix(prior + [{**blocked, **change}], 0)


@pytest.mark.parametrize("failure", ["interrupted", "write_failed", "state", "twice", "fsync"])
def test_candidate_recovery_does_not_duplicate_the_success(tmp_path, monkeypatch, failure):
    from lab import Lab

    from bettong import pipeline
    from bettong.errors import PreconditionError
    from bettong.ledger import RunState

    lab = Lab(tmp_path)
    with lab.open() as run:
        monkeypatch.setattr(pipeline.stream_plan, "active", lambda _: True)
        monkeypatch.setattr(pipeline, "_established", lambda *args: {"review": "b" * 64})
        monkeypatch.setattr(pipeline, "_check_second_identity", lambda *a: None)
        original = RunState.save
        calls = 0

        def save(self, path):
            nonlocal calls
            if self.phase == "build_publication_candidate":
                calls += 1
            if (failure == "twice" and calls > 0) or (failure == "state" and calls == 1):
                raise PreconditionError("save failure", code="write_failed")
            return original(self, path)

        monkeypatch.setattr(RunState, "save", save)
        attempts = 0

        def build(run):
            nonlocal attempts
            attempts += 1
            if attempts == 1 and failure == "interrupted":
                raise KeyboardInterrupt
            if attempts == 1 and failure == "write_failed":
                raise PreconditionError("asset failure", code="write_failed")
            return pipeline.PhaseResult(
                "build_publication_candidate", {"stream_candidate": "a" * 64, "claim": "c" * 64}, {}
            )

        monkeypatch.setattr(pipeline, "_stream_candidate", build)
        if failure == "fsync":
            append = pipeline._append

            def interrupt(*args, **kwargs):
                append(*args, **kwargs)
                raise KeyboardInterrupt

            monkeypatch.setattr(pipeline, "_append", interrupt)
        interrupted = failure in ("interrupted", "fsync")
        with pytest.raises(KeyboardInterrupt if interrupted else PreconditionError) as err:
            pipeline.build_publication_candidate(run)
        if failure in ("twice", "fsync"):
            before = run.ledger.events()
            assert before[-1]["status"] == "ok"
            checkpoint = run.state_path.read_bytes()
            with pytest.raises(PreconditionError, match="not been reconciled"):
                pipeline.build_publication_candidate(run)
            assert run.ledger.events() == before and run.state_path.read_bytes() == checkpoint
            assert attempts == 1
            return
        if failure != "interrupted":
            assert err.value.code == "write_failed"
        if failure != "state":
            refused = run.ledger.events()[-1]
            assert stream_audit.retryable_candidate(refused)
            assert refused["outputs"] == {} and refused["inputs"]["review"] == "b" * 64
            pipeline.build_publication_candidate(run)
        events = [e for e in run.ledger.events() if e["phase"] == "build_publication_candidate"]
        assert [e["status"] for e in events] == (["ok"] if failure == "state" else ["failed", "ok"])
        restored = RunState.load(run.state_path, run.ledger)
        assert restored.digests["stream_candidate"] == "a" * 64 and restored.digests["claim"] == "c" * 64
        assert restored.ledger_head == run.ledger.head()


def test_premature_candidate_does_not_lock_out_qualification():
    prior = [{"phase": "build_audit_report", "status": "ok"}]
    early = {
        "phase": "build_publication_candidate",
        "status": "failed",
        "inputs": {"contract": "pin"},
        "outputs": {},
        "error": {"code": "phase_out_of_order"},
    }
    assert stream_audit.qualification_suffix(prior + [early], 0)
    early["outputs"]["claim"] = "wrong"
    assert not stream_audit.qualification_suffix(prior + [early], 0)


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "counter",
        "manifest",
        "wrong_head",
        "selection",
        "later_event",
        "unqualified",
        "input",
        "actor",
    ],
)
def test_recovery_needs_exact_durable_candidate_and_predecessor(tmp_path, fault):
    from contextlib import nullcontext
    from dataclasses import asdict
    from types import SimpleNamespace

    from bettong.ledger import RunState

    pins = {"review": "b" * 64, "stream_audit": "c" * 64, "stream_qualification": "d" * 64}
    prior = {"seq": 2, "hash": "f" * 64}
    saved = RunState("example", "a" * 64, digests=pins, ledger_head=prior)
    path = tmp_path / "checkpoint.json"
    saved.save(path)
    claim = {"contract": saved.contract_content_sha256, "engine": "installed", "selection": pins["review"]}
    manifest = {
        "schema": "bettong.hourly-candidate/1",
        "status": "candidate",
        "claim": claim,
        "claim_digest": digest_of(claim),
        "head": dict(prior),
        "bindings": dict(pins),
    }
    outputs = {
        "stream_candidate": digest_of(manifest),
        "claim": digest_of(claim),
        "stream_checkpoint": digest_of(asdict(saved)),
    }
    proof = {
        "phase": "qualify_investigation",
        "status": "ok",
        "inputs": {"contract": saved.contract_content_sha256},
        "outputs": pins,
    }
    event = {
        "phase": "build_publication_candidate",
        "status": "ok",
        "engine": "installed",
        "seq": 3,
        "hash": "1" * 64,
        "prev_hash": prior["hash"],
        "actor": {"role": "operator"},
        "inputs": {**proof["inputs"], **pins},
        "outputs": outputs,
    }
    events = [proof, {"phase": "review_contradictions"}, event]
    if fault == "counter":
        saved.counters["solver_calls"] += 1
    elif fault == "manifest":
        manifest["claim"]["engine"] = "other"
    elif fault == "wrong_head":
        manifest["head"]["seq"] = 1
    elif fault == "selection":
        manifest["bindings"]["review"] = "another"
    elif fault == "later_event":
        events.append({"phase": "another"})
    elif fault == "unqualified":
        proof["status"] = "failed"
    elif fault == "input":
        event["inputs"]["stream_qualification"] = "different"
    elif fault == "actor":
        event["actor"]["role"] = "falsifier"
    store = SimpleNamespace(get_asset=lambda _: manifest, check_asset=lambda _: None)
    ledger = SimpleNamespace(unchanged=lambda _: nullcontext())
    if fault == "none":
        recovered = stream_candidate.resume(store, ledger, saved, path, events)
        assert recovered == RunState.load(path)
        assert recovered.ledger_head == {"seq": 3, "hash": event["hash"]}
        assert recovered.digests == {**pins, **outputs}
        assert recovered.counters == saved.counters
        assert stream_candidate.resume(store, ledger, recovered, path, events) == recovered
    else:
        with pytest.raises(ValidationError) as error:
            stream_candidate.resume(store, ledger, saved, path, events)
        assert error.value.code == "stream_mismatch"
        assert RunState.load(path).ledger_head == prior


def test_only_an_empty_operator_formatter_preflight_may_retry():
    attempt = {
        "phase": "build_publication_candidate",
        "status": "failed",
        "action": "check hourly formatter",
        "actor": {"role": "operator"},
        "outputs": {},
        "error": {"code": "stream_formatter_unsupported"},
    }
    assert stream_audit.retryable_candidate(attempt)
    for replacement in (
        {"actor": {"role": "verifier"}},
        {"action": "run frozen"},
        {"outputs": {"claim": digest_of("unexpected")}},
        {"error": {"code": "native_unsupported"}},
        {"status": "blocked"},
    ):
        assert not stream_audit.retryable_candidate({**attempt, **replacement})
