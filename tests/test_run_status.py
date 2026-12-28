"""Advisory lifecycle status uses real synthetic Run.open sessions."""

from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest
from lab import Lab, publishable

from bettong.errors import BettongError
from bettong.pipeline import RunStatus
from bettong.testing import exploratory_contract


def snapshot(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_initial_exploratory_status_is_immutable_and_read_only(tmp_path):
    lab = Lab(tmp_path, freeze=False)
    with lab.open() as run:
        before = snapshot(tmp_path)
        status = run.status()
        assert isinstance(status, RunStatus)
        assert status.phase in ("", "open")
        assert status.next_step == "register_sources"
        assert status.roles == ("operator",)
        assert status.missing == () and status.ledger_hash is None
        with pytest.raises(FrozenInstanceError):
            status.phase = "changed"
        assert snapshot(tmp_path) == before


def test_frozen_run_starts_with_register_sources_and_ledger_head(tmp_path):
    lab = Lab(tmp_path)
    with lab.open() as run:
        before = snapshot(tmp_path)
        status = run.status()
        assert status.phase == run.state.phase == ""
        assert status.next_step == "register_sources"
        assert status.roles == ("operator",)
        assert status.missing == ()
        assert status.ledger_hash == lab.ledger.head()["hash"]
        assert snapshot(tmp_path) == before


def test_wrong_role_is_reported_without_mutation(tmp_path):
    lab = Lab(tmp_path)
    with lab.open(role="verifier") as run:
        before = snapshot(tmp_path)
        status = run.status()
        assert status.next_step == "register_sources" and status.roles == ("operator",)
        assert "role_not_allowed" in status.missing
        assert snapshot(tmp_path) == before


def test_exhausted_runtime_is_reported_without_mutation(tmp_path):
    lab = Lab(tmp_path)
    with lab.open() as run:
        run.usage.runtime_seconds = run.policy.max_runtime_seconds
        before = snapshot(tmp_path)
        status = run.status()
        assert status.next_step == "register_sources"
        assert "budget_exceeded" in status.missing
        assert snapshot(tmp_path) == before


def test_terminal_exploratory_candidate_has_no_next_step(tmp_path):
    publication = {**exploratory_contract()["publication"], "allow_preliminary": True}
    lab = publishable(tmp_path, freeze=False, publication=publication)
    with lab.open() as run:
        lab.advance(run, "build_publication_candidate")
        before = snapshot(tmp_path)
        status = run.status()
        assert status.phase == "build_publication_candidate"
        assert status.next_step is None and status.roles == ()
        assert status.ledger_hash == lab.ledger.head()["hash"]
        assert snapshot(tmp_path) == before


def test_corrupt_ledger_is_not_a_status(tmp_path):
    lab = Lab(tmp_path)
    with lab.open() as run:
        path = lab.ledger.path
        raw = path.read_bytes()
        path.write_bytes(raw[:-2] + b"x\n")
        with pytest.raises(BettongError):
            run.status()


def test_same_contract_correction_resumes_after_promoted_edition(tmp_path: Path) -> None:
    lab = publishable(tmp_path)
    lab.reach("promote_publication")
    with lab.open() as run:
        assert run.status().next_step is None
        lab.phase(run, "open_correction")
        assert run.status().next_step == "register_sources"
    with lab.open() as run:
        assert run.status().next_step == "register_sources"
        lab.advance(run, "build_publication_candidate")
        assert run.status().next_step == "attest_publication"


def test_contract_drift_is_not_a_status(tmp_path: Path) -> None:
    with publishable(tmp_path).open() as run:
        run.contract["mode"] = "exploratory"
        with pytest.raises(BettongError) as err:
            run.status()
        assert err.value.code == "contract_drift"


@pytest.mark.parametrize("kind", ["undecided", "our-reading"])
def test_open_objections_do_not_advance_the_review(tmp_path: Path, kind: str) -> None:
    from test_review import entries, finding, submit

    lab = publishable(tmp_path)
    lab.reach("qualify_investigation")
    submit(lab, [finding(entry, kind) for entry in entries(lab)])
    with lab.open("another-reviewer", role="falsifier") as run:
        status = run.status()
        assert status.next_step == "review_contradictions"
        assert "contradiction_in_doubt" in status.missing


@pytest.mark.parametrize(
    "phase, step, streaming, delta, actor, roles",
    [
        ("attest_publication", "promote_publication", True, False, "verifier", ("operator",)),
        ("attest_publication", "promote_publication", True, False, "operator", ("operator",)),
        ("validate_population", "compare_readers", True, True, "falsifier", ("operator",)),
        ("build_audit_report", "qualify_investigation", True, True, "falsifier", ("operator",)),
        ("validate_population", "compare_readers", True, True, "operator", ("operator",)),
        ("build_audit_report", "qualify_investigation", True, True, "operator", ("operator",)),
        ("validate_population", "compare_readers", True, False, "falsifier", ("operator", "falsifier")),
        ("build_audit_report", "qualify_investigation", True, False, "falsifier", ("operator", "falsifier")),
        ("validate_population", "compare_readers", False, False, "falsifier", ("operator", "falsifier")),
        ("build_audit_report", "qualify_investigation", False, False, "falsifier", ("operator", "falsifier")),
        ("attest_publication", "promote_publication", False, False, "verifier", ("operator", "verifier")),
    ],
)
def test_status_roles_match_streaming_phase_restrictions(
    tmp_path, monkeypatch, phase, step, streaming, delta, actor, roles
):
    from bettong import pipeline

    lab = publishable(tmp_path)
    with lab.open("status-session", role=actor) as run:
        run.state = replace(run.state, phase=phase)
        monkeypatch.setattr(pipeline.stream_plan, "active", lambda contract: streaming)
        monkeypatch.setattr(pipeline.stream_plan, "delta_mode", lambda contract: delta)
        monkeypatch.setattr(pipeline, "_has_example", lambda contract: False)
        monkeypatch.setattr(pipeline, "_established", lambda *args: None)
        status = run.status()
        assert status.next_step == step
        assert status.roles == roles
        assert ("role_not_allowed" in status.missing) == (actor not in roles)


@pytest.mark.parametrize(
    "checkpoint, pointer, expected",
    [
        ("attested", "current", "resume_delivery"),
        ("attested", "absent", "resume_delivery"),
        ("attested", "unrelated", "state_mismatch"),
        ("wrong_head", "current", "state_mismatch"),
        ("wrong_inputs", "current", "state_mismatch"),
        ("wrong_claim", "current", "state_mismatch"),
        ("promoted", "absent", "state_mismatch"),
        ("promoted", "current", None),
    ],
)
def test_stream_status_requires_promotion_checkpoint_even_when_pointer_is_set(
    tmp_path, monkeypatch, checkpoint, pointer, expected
):
    from bettong import pipeline

    lab = publishable(tmp_path)
    lab.reach("attest_publication")
    with lab.open() as run:
        previous = run.state
    lab.reach("promote_publication")
    with lab.open() as run:
        edition = run.state.digests["edition"]
        if checkpoint == "attested":
            run.state = previous
        elif checkpoint == "wrong_head":
            run.state = replace(run.state, ledger_head=previous.ledger_head)
        elif checkpoint == "wrong_inputs":
            run.state = replace(previous, digests={})
        elif checkpoint == "wrong_claim":
            run.state = replace(run.state, digests={**run.state.digests, "claim": "b" * 64})
        monkeypatch.setattr(pipeline.stream_plan, "active", lambda contract: True)
        value = {"current": edition, "absent": None, "unrelated": "a" * 64}[pointer]
        monkeypatch.setattr(run.store, "get_pointer", lambda name: value)
        if expected == "state_mismatch":
            with pytest.raises(BettongError) as err:
                run.status()
            assert err.value.code == expected
            return
        status = run.status()
        assert status.next_step == expected
        assert status.roles == (("operator",) if expected else ())
        assert ("edition_committed" in status.missing) == (expected is not None)
