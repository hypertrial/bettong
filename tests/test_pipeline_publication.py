"""The pipeline from compare_readers to promote_publication, replays and corrections.

The lab is publishable() in lab.py: one SAT, one
UNSAT and one UNAVAILABLE unit at a minimum coverage of 2/3. forge() plays a dishonest or broken session that
writes the ledger and the state by hand; it uses only public calls.
"""

import copy
import errno
import json
import os
import shutil
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import replace
from itertools import count
from pathlib import Path
from typing import Any

import pytest
from lab import (
    CASES,
    CONTROLS,
    DECIDED,
    FEED_URL,
    GOLDEN,
    NO_SECOND,
    OTHER_CLAIM,
    VERDICTS,
    VERIFIER,
    Checker,
    Clock,
    Formatter,
    Killed,
    Lab,
    Reader,
    Scripted,
    UnitLean,
    amiss,
    answer,
    asset,
    budgets,
    claiming,
    control,
    evidence,
    fake_solver,
    golden_regression,
    independent,
    kill_at,
    lean_lab,
    pairs,
    patched,
    publishable,
    raising,
    records,
    refused,
    remembered_events,
    saved,
    second_reader,
    sourced,
    two_claims,
    write_json,
    write_redecider,
)

from bettong import pipeline, review, second
from bettong.canonical import canonical_json_bytes, digest_of, seal_record, sha256_hex
from bettong.contracts import load_contract
from bettong.errors import (
    NOT_JUDGED,
    BettongError,
    BlockedError,
    PolicyDeniedError,
    PreconditionError,
    ValidationError,
)
from bettong.exact import format_rational, parse_rational
from bettong.leanbridge import LeanBridge
from bettong.ledger import ROLES, STATEMENTS, Actor, Ledger, build_attestation
from bettong.pipeline import PHASES, SIDE_PATHS, Run
from bettong.publication import build_manifest, lab_result, validate_manifest
from bettong.replaykit import verify_replay_kit
from bettong.solver import SolverResult, Verdict, run_solver
from bettong.testing import FEASIBLE, claim_result, exploratory_contract, observations

HERE = list(PHASES)[list(PHASES).index("compare_readers") :]
CANDIDATE, ATTEST, PROMOTE = "build_publication_candidate", "attest_publication", "promote_publication"
QUALIFY = "qualify_investigation"
Changes = dict[str, Any]


@pytest.fixture(scope="module", autouse=True)
def quick_ledger() -> Iterator[None]:
    with remembered_events():
        yield


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return publishable(tmp_path)


At = Callable[[str], Lab]


@pytest.fixture(scope="module")
def stages(tmp_path_factory: pytest.TempPathFactory) -> At:
    """Gives the lab after a phase, each made once. Only copies of these labs may be used."""
    made: dict[str, Lab] = {}

    def stage(last: str) -> Lab:
        if last not in made:
            root = tmp_path_factory.mktemp("stage")
            second = {"units": list(CASES), "more": str(root / "amiss.json")}  # amiss() writes it
            made[last] = publishable(root, second=second)
            made[last].reach(last)
        return made[last]

    return stage


@pytest.fixture
def at(stages: At, tmp_path: Path) -> At:
    """Gives a fresh lab in which every phase up to the named one has run."""
    return lambda last: stages(last).copy(tmp_path / "lab")


@pytest.fixture
def ready(at: At) -> Lab:
    return at(ATTEST)


def published(lab: Lab) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in lab.publication_dir.iterdir() if path.name[0] != "."}


def promotion(**changes: Any) -> Changes:
    return {"promotion": {**exploratory_contract()["promotion"], **changes}}


def names(run: Run) -> dict[str, str]:
    """The published names that the candidate in the state will have, by ending."""
    start = f"synthetic-widgets-{run.state.digests['claim'][:16]}"
    return {end: start + end for end in (".json", "-evidence.csv", "-figure.svg")}


def promotions(lab: Lab) -> list[dict[str, Any]]:
    """The outputs of every recorded promotion."""
    ok = (PROMOTE, "ok")
    return [e["outputs"] for e in lab.ledger.events() if (e["phase"], e["status"]) == ok]


def check_complete(lab: Lab) -> None:
    """The last recorded edition is current and whole, every other one is whole and retired, nothing else is out."""
    files, expected = published(lab), {}
    with lab.open("session-check") as run:
        digests = list(dict.fromkeys(outputs["edition"] for outputs in promotions(lab)))
        editions = [run.store.get_asset(digest) for digest in digests]
        assert run.store.get_pointer("latest") == digests[-1]
    for edition, newer in zip(editions, [*editions[1:], None], strict=True):
        stem = f"synthetic-widgets-{edition['claim_digest'][:16]}"
        expected[f"{stem}.json"] = digest_of(edition)
        expected |= {f"{stem}-{name}": digest for name, digest in edition["files"].items()}
        if newer:
            assert newer["supersedes"] == edition["claim_digest"]
            expected[f"{stem}-retired.json"] = digest_of({**edition, "status": "retired"})
    assert {name: sha256_hex(data) for name, data in files.items()} == expected


def forge(run: Run, phase: str, **outputs: str) -> dict[str, Any]:
    """Write an ok event of phase by the run's actor, and a state that fits it. Returns the event."""
    kept = {name: digest for name, digest in run.state.digests.items() if name not in outputs}
    event = run.ledger.append(
        {
            "investigation": run.contract["investigation"],
            "phase": phase,
            "actor": run.actor.to_dict(),
            "action": "run frozen",
            "status": "ok",
            "inputs": {"contract": run.state.contract_content_sha256, **kept},
            "outputs": outputs,
        }
    )
    head = {"seq": event["seq"], "hash": event["hash"]}
    run.state = replace(run.state, phase=phase, digests={**kept, **outputs}, ledger_head=head)
    run.state.save(run.state_path)
    return event


# Clean runs


def test_clean_run_to_a_promoted_edition(at: At) -> None:
    lab = at(PROMOTE)
    events = lab.ledger.events()
    expected = list(PHASES)
    expected.insert(expected.index("check_population"), "results_started")
    assert [(event["phase"], event["status"]) for event in events] == [(name, "ok") for name in expected]
    by_phase = {event["phase"]: event for event in events}
    assert by_phase[ATTEST]["actor"]["session_id"] == VERIFIER["session"]
    assert {event["actor"]["session_id"] for event in events if event["phase"] != ATTEST} == {
        "session-freeze",
        "session-1",
        "session-review",
    }
    with lab.open("session-2") as run:
        manifest, audit = asset(run, "edition"), asset(run, "audit")
        attestation = asset(run, "attestation")
        attested = {**asset(run, "manifest"), "status": "attested", "attestation": digest_of(attestation)}
        assert asset(run, "attested") == attested
        assert manifest == {**attested, "status": "promoted"}
        assert run.store.get_pointer("latest") == run.state.digests["edition"]
        assert run.store.get_pointer("candidate") == run.state.digests["manifest"]
        compared = asset(run, "second")
        assert compared["differences"] == {what: {"counts": {}, "first": []} for what in ("rows", "pairs")}
        endings = names(run)
    lab.ledger.verify(saved(run)["ledger_head"])

    assert audit["frame"] == {"kind": "confirmation", "expected": {"mean": 3}, "window": "synthetic window"}
    assert audit["claims"] == {"mean": audit["counts"] | {"check": "lab"}}
    counted = {name: number for name, number in audit["counts"].items() if number}
    assert counted == {"expected": 3, "processed": 3, "compatible": 1, "contradictory": 1, "unavailable": 1}
    assert attestation["statements"] == list(STATEMENTS)
    assert audit["second_reader"] == {
        "program_sha256": compared["program_sha256"],
        "rows": compared["rows"],
        "pairs": {"mean": 3},
        "verdicts": {"mean": {"agreed": 2, "second_decides": 0, "first_decides": 0}},
    }
    assert attestation["subject_digest"] == manifest["claim_digest"]
    assert attestation["ledger_ref"] == by_phase[CANDIDATE]["hash"]
    assert attestation["actor"] == by_phase[ATTEST]["actor"]
    assert by_phase[CANDIDATE]["outputs"]["claim"] == manifest["claim_digest"]
    assert by_phase[CANDIDATE]["outputs"]["audit"] == digest_of(audit)

    files = published(lab)
    assert files.keys() == set(endings.values())
    assert json.loads(files[endings[".json"]]) == manifest
    assert files[endings["-evidence.csv"]] == (
        b"claim_id,unit_ref,verdict\nmean,widget-1,SAT\nmean,widget-2,UNSAT\nmean,widget-3,UNAVAILABLE\n"
    )
    assert b"widget-2 UNSAT" in files[endings["-figure.svg"]]
    assert manifest["files"] == {
        name: sha256_hex(files[endings[f"-{name}"]]) for name in ("evidence.csv", "figure.svg")
    }
    assert (manifest["status"], manifest["supersedes"]) == ("promoted", None)
    assert manifest["attestation"] == digest_of(attestation)
    rows = sum(compared["rows"].values())
    assert manifest["headline"] == audit["headline"]
    assert manifest["result"] == (
        f"Bettong headline: {canonical_json_bytes(audit['headline']).decode()}. Bettong knows only the runs in this ledger. "
        f"1 of 3 published means disagree The worked example covers 1 case. The ledger records 0 refused freezes. A second reader read the raw files again and agreed on {rows} rows, 3 "
        "pairs and 2 verdicts."
    )
    assert {source["url"] for source in manifest["sources"]} == {FEED_URL, "local:archive"}

    kit = lab.root / "kit"
    with lab.open("session-kit") as run:
        pipeline.export_kit(run, kit)
    result = verify_replay_kit(kit, solver=run_solver)
    assert (result.verified, result.inconclusive, result.fully_replayed) == (2, 1, True)


@pytest.mark.parametrize(
    ("options", "code"),
    [
        ({"skip": ["widget-2"]}, "readers_disagree"),
        ({"verdicts": {"mean": {"widget-2": "SAT"}}}, "verdicts_disagree"),
        ({"verdicts": {"mean": {"widget-1": "UNKNOWN"}}}, "audit_mismatch"),
    ],
    ids=["rows", "verdict", "decides less"],
)
def test_the_second_reader_runs_again_at_attestation(at: At, options: Changes, code: str) -> None:
    lab = at(CANDIDATE)
    with amiss(lab, **options), lab.open(**VERIFIER) as run:
        refused(code, lab.phase, run, ATTEST)
        assert "attestation" not in run.state.digests
        outputs = lab.ledger.events()[-1]["outputs"]
        assert ("reread" in outputs) is (code == "readers_disagree")
    lab.reach(PROMOTE)
    assert len(published(lab)) == 3


def test_rows_of_two_readers_that_differ_stop_the_run_before_a_verdict(at: At) -> None:
    lab = at("validate_population")
    with amiss(lab, skip=["widget-2"]), lab.open() as run:
        error = refused("readers_disagree", lab.phase, run, "compare_readers")
        kept = run.store.get_asset(lab.ledger.events()[-1]["outputs"]["second"])
        refused("phase_out_of_order", lab.phase, run, "check_population")
    assert "widget-" not in error.message and "widget-" not in lab.ledger.path.read_text(encoding="utf-8")
    differences = kept["differences"]["rows"]
    assert all(sides["only_ours"] and not sides["only_theirs"] for sides in differences["counts"].values())
    assert differences["first"]


def test_opposite_verdicts_stop_the_audit_and_are_kept_as_an_asset(at: At) -> None:
    lab = at("check_population")
    with amiss(lab, verdicts={"mean": {"widget-2": "SAT", "widget-1": "SAT"}}):
        with lab.open() as run:
            lab.phase(run, "compare_readers")  # keeps the verdicts, and does not look at them
            lab.phase(run, "check_population")
            error = refused("verdicts_disagree", lab.phase, run, "build_audit_report")
            kept = run.store.get_asset(lab.ledger.events()[-1]["outputs"]["disagreement"])
    assert "widget" not in error.message
    assert kept["counts"] == {"mean": {"only_ours": 1, "only_theirs": 1}}


@pytest.mark.parametrize(("limit", "code"), [(1, "second_reader_timeout"), (60, "budget_exceeded")])
def test_a_second_reader_that_is_too_slow_is_named_by_what_cut_it(
    tmp_path: Path, limit: int, code: str
) -> None:
    lab = publishable(tmp_path, second={"units": list(CASES), "timeout": limit, "sleep": 30})
    with lab.open() as run:
        lab.advance(run, "validate_population")
        if limit > 1:
            run.usage.runtime_seconds = run.policy.max_runtime_seconds - 2
        refused(code, lab.phase, run, "compare_readers")


@pytest.mark.parametrize("gone", [False, True])
def test_freeze_checks_the_files_of_the_second_reader(tmp_path: Path, gone: bool) -> None:
    lab = publishable(tmp_path, freeze=False)
    path = lab.root / "second.py"
    if gone:
        path.unlink()
    else:
        damage(path)
    refused("second_reader_changed", lab.freeze)


@pytest.mark.parametrize("phase", [QUALIFY, "build_audit_report"])
def test_a_changed_re_decider_is_refused_before_it_is_used(tmp_path: Path, phase: str) -> None:
    lab = lean_lab(tmp_path)
    lab.reach(list(PHASES)[list(PHASES).index(phase) - 1])
    program = Path(load_contract(lab.contract_path)["solver"]["independent"]["command"][0])
    program.write_bytes(program.read_bytes() + b"\n# changed\n")
    with lab.open() as run:
        refused("command_changed", lab.phase, run, "check_population" if phase != QUALIFY else phase)


def test_an_exploratory_contract_may_say_why_it_has_no_second_reader(tmp_path: Path) -> None:
    reason = "No other format of this data is known."
    publication = {**exploratory_contract()["publication"], "allow_preliminary": True}
    lab = publishable(tmp_path, freeze=False, second_reader={"none_because": reason}, publication=publication)
    with lab.open() as run:
        lab.advance(run, "build_audit_report")
        refused("not_qualified", lab.phase, run, QUALIFY)
        lab.phase(run, CANDIDATE)
        audit, manifest = asset(run, "audit"), asset(run, "manifest")
        assert asset(run, "second") == {"none_because": reason}
    assert audit["second_reader"] == {"none_because": reason}
    assert manifest["result"].endswith(f"No second reader: {reason}")


def test_order_and_roles(lab: Lab) -> None:
    assert SIDE_PATHS == {
        "replay_evidence_record": ROLES,
        "replay_evidence_records": ROLES,
        "review_sheets": ("falsifier",),
        "record_finding": ("falsifier",),
        "export_summary": ("operator", "verifier"),
        "open_correction": ("operator",),
    }
    with lab.open() as run:
        lab.advance(run, "validate_population")
        operator = run.actor
        for done, name in enumerate(HERE):
            for later in HERE[done + 1 :]:
                run.actor = Actor(PHASES[later][0], "agent-other", "session-other")
                expected = (
                    "contradictions_unreviewed"
                    if name == "review_contradictions" and later == CANDIDATE
                    else "phase_out_of_order"
                )
                refused(expected, lab.phase, run, later)
            for role in set(ROLES) - set(PHASES[name]):
                run.actor = Actor(role, "agent-other", "session-other")
                assert isinstance(refused("role_not_allowed", lab.phase, run, name), PolicyDeniedError)
            # The last role that is allowed: a falsifier replicates and qualifies, the verifier promotes.
            role = PHASES[name][-1]
            run.actor = operator if role == "operator" else Actor(role, f"agent-{role}", f"session-{role}")
            assert published(lab) == {}
            lab.phase(run, name)
        done = published(lab)
        lab.phase(run, PROMOTE)  # by the verifier again: its own promotion does not spoil the attestation
    assert published(lab) == done and len(done) == 3


# Gates


def solver_with(verdict: Verdict, unit: str) -> Scripted:
    """A correct solver, except that it answers verdict for one unit."""
    script = dict(fake_solver().script)  # type: ignore[call-overload]
    return Scripted(script | {claim_result(*CASES[unit])["derivation"]["payload"]: verdict})


def deciding(verdict: str) -> Changes:
    """A checker that gives verdict for widget-2."""
    return {
        "checker": claiming(lambda result: {"verdict": verdict} if result["unit_ref"] == "widget-2" else {})
    }


WRONG_CONTROL = (*CONTROLS, control("wrong", FEASIBLE, Verdict.UNSAT))
NOT_PUBLIC = {"policy": {**exploratory_contract()["policy"], "publish": False}}
# The second reader leaves widget-2 open, as a checker may.
LEFT_OPEN = {"second": {"units": list(CASES), "verdicts": {"mean": {"widget-2": "UNKNOWN"}}}}
# Name: contract changes, adapter changes, failed gates. Each run passes every phase before qualification.
GATES: dict[str, tuple[Changes, Changes, set[str]]] = {
    "coverage": (promotion(min_coverage="5/7"), {}, {"claim_coverage_below_minimum"}),
    "missing": (
        {**promotion(min_coverage="1/2"), "second": {}},  # the second reader expects widget-4 too
        {"reader": Reader()},
        {"missing_units"},
    ),
    "alone": (LEFT_OPEN, {}, {"second_reader_undecided"}),
    "inconclusive": (
        {**promotion(min_coverage="1/3"), **LEFT_OPEN},
        deciding("UNKNOWN"),
        {"inconclusive_overrun"},
    ),
    "blocked": ({**promotion(min_coverage="1/3"), **LEFT_OPEN}, deciding("ERROR"), {"blocked_units"}),
    "control": ({}, {"controls": WRONG_CONTROL}, {"negative_control_failed"}),
    "publish": (NOT_PUBLIC, {}, {"publish_disabled"}),
    "several": (
        {**promotion(min_coverage="1"), **NOT_PUBLIC, **LEFT_OPEN},
        {"controls": WRONG_CONTROL, **deciding("TIMEOUT")},
        {
            "claim_coverage_below_minimum",
            "publish_disabled",
            "negative_control_failed",
            "inconclusive_overrun",
        },
    ),
}


def gated(root: Path, gate: str) -> tuple[Lab, set[str]]:
    contract, changes, codes = GATES[gate]
    lab = publishable(root, **contract)
    lab.adapters |= changes
    lab.reach("build_audit_report")
    return lab, codes


def kept_results(lab: Lab, run: Run, error: BettongError, name: str, codes: set[str]) -> str:
    """Check the blocked event of a failed gate, and return the digest of the results it kept."""
    event = lab.ledger.events()[-1]
    assert isinstance(error, BlockedError)
    assert (event["status"], event["error"]) == ("blocked", error.to_dict())
    assert all(code in error.message for code in codes)
    digest = event["outputs"][name]
    assert {failure["code"] for failure in run.store.get_asset(digest)["failures"]} == codes
    assert name not in run.state.digests
    return digest


@pytest.mark.parametrize("gate", GATES)
def test_each_gate_stops_qualify_attest_and_promote(tmp_path: Path, gate: str) -> None:
    lab, codes = gated(tmp_path, gate)
    with lab.open() as run:
        error = refused("not_qualified", lab.phase, run, QUALIFY)
        results = kept_results(lab, run, error, "qualification", codes)
        refused("phase_out_of_order", lab.phase, run, CANDIDATE)
        clean = {**run.store.get_asset(results), "failures": []}
        requested = review.select_entries(run.contract, records(run))
        forge(run, QUALIFY, qualification=run.store.put_asset(clean), review=run.store.put_asset(requested))
        lab.advance(run, CANDIDATE)
    with lab.open(**VERIFIER) as run:
        error = refused("not_qualified", lab.phase, run, ATTEST)
        kept_results(lab, run, error, "verification", codes)
        sign(run, run.store.put_asset(clean))
    with lab.open() as run:
        error = refused("not_promotable", lab.phase, run, PROMOTE)
        assert isinstance(error, BlockedError)
        assert all(code in error.message for code in codes)
    assert published(lab) == {}


def sign(
    run: Run,
    verification: str,
    event_actor: Actor | None = None,
    other_manifest: bool = False,
    **changes: Any,
) -> None:
    """Attest by hand, without checking anything. changes replace fields of the attestation."""
    candidate = next(event for event in reversed(run.ledger.events()) if event["phase"] == CANDIDATE)
    attestation = build_attestation(
        subject_digest=run.state.digests["claim"],
        actor=run.actor,
        statements=STATEMENTS,
        ledger_ref=candidate["hash"],
        finding_counts=asset(run, "manifest")["reviews"]["counts"],
    )
    attestation |= changes
    attested = {**asset(run, "manifest"), "status": "attested", "attestation": digest_of(attestation)}
    outputs = {"attestation": run.store.put_asset(attestation), "attested": run.store.put_asset(attested)}
    if other_manifest:
        outputs["attested"] = run.store.put_asset({**attested, "result": "0 of 3 published means disagree"})
    run.actor = event_actor or run.actor
    forge(run, ATTEST, verification=verification, **outputs)


def test_gates_at_their_limits_pass(tmp_path: Path) -> None:
    lab = publishable(tmp_path, **promotion(min_coverage="1/3", max_inconclusive=1), **LEFT_OPEN)
    lab.reach(PROMOTE, **deciding("UNKNOWN"))
    assert len(published(lab)) == 3


def change_golden(lab: Lab) -> None:
    lab.golden_path.write_bytes(lab.golden_path.read_bytes() + b" ")


def change_second(lab: Lab) -> None:
    damage(lab.root / "second.py")


def lose_second(lab: Lab) -> None:
    (lab.root / "second.py").unlink()


OTHER_TEXT = patched(Formatter, derive_fields=lambda self, rows: {"result": "0 of 3 disagree"})
OTHER_FIGURE = patched(Formatter, regenerate_figure=lambda self, path, rows: path.write_text("<svg/>"))
# Name: what happens to the lab, then to the adapters, after the audit or the candidate, and the refusal.
LATER: dict[str, tuple[Callable[[Lab], None] | None, Changes, str]] = {
    "golden file": (change_golden, {}, "golden_drift"),
    "expected units": (None, {"reader": Reader()}, "frame_mismatch"),
    "opposite replay": (None, {"solver": solver_with(Verdict.SAT, "widget-2")}, "verdict_mismatch"),
    "no controls": (None, {"controls": ()}, "no_negative_controls"),
}
LATER_CANDIDATE: dict[str, tuple[Callable[[Lab], None] | None, Changes, str]] = {
    **LATER,
    "second changed": (change_second, {}, "second_reader_changed"),
    "second gone": (lose_second, {}, "second_reader_missing"),
    "text": (None, {"formatter": OTHER_TEXT}, "derivation_mismatch"),
    "figure": (None, {"formatter": OTHER_FIGURE}, "figure_mismatch"),
}


@pytest.mark.parametrize(
    ("last", "phase", "change"),
    [
        *(("build_audit_report", QUALIFY, name) for name in LATER),
        *((CANDIDATE, ATTEST, name) for name in LATER_CANDIDATE),
        *((ATTEST, PROMOTE, name) for name in ("expected units", "text", "figure")),
    ],
)
def test_what_changed_since_is_caught(at: At, last: str, phase: str, change: str) -> None:
    alter, changes, code = LATER_CANDIDATE[change]
    lab = at(last)
    if alter:
        alter(lab)
    with lab.open(**(VERIFIER if phase == ATTEST else {}), **changes) as run:
        before = run.state.digests
        refused(code, lab.phase, run, phase)
        assert run.state.digests == before
    assert published(lab) == {}


@pytest.mark.parametrize(("last", "phase"), [("build_audit_report", QUALIFY), (CANDIDATE, ATTEST)])
def test_an_inconclusive_replay_stops_the_gate(at: At, last: str, phase: str) -> None:
    lab = at(last)
    solver = solver_with(Verdict.UNKNOWN, "widget-2")
    with lab.open(**(VERIFIER if phase == ATTEST else {}), solver=solver) as run:
        error = refused("not_qualified", lab.phase, run, phase)
        name = "verification" if phase == ATTEST else "qualification"
        kept_results(lab, run, error, name, {"replay_inconclusive"})


def test_another_golden_outcome_stops_the_gate(tmp_path: Path) -> None:
    lab = publishable(tmp_path, regression=golden_regression("SAT"))
    lab.reach("build_audit_report")
    with lab.open() as run:
        error = refused("not_qualified", lab.phase, run, QUALIFY)
        kept_results(lab, run, error, "qualification", {"golden_regression"})


# Separation of duties and the attestation


@pytest.mark.parametrize(
    ("session", "earlier", "allowed"),
    [
        ("session-1", None, False),
        ("session-freeze", None, False),
        ("session-x", ("falsifier", QUALIFY), False),
        ("session-x", ("falsifier", "replay_evidence_record"), False),
        ("session-x", ("verifier", "register_sources"), False),  # only tried: the role is not allowed
        ("session-x", ("verifier", "replay_evidence_record"), True),
        ("session-x", None, True),
    ],
    ids=["operator", "freezer", "falsifier", "falsifier replay", "attempt", "own replay", "fresh"],
)
def test_the_verifier_needs_a_session_of_its_own(
    at: At, session: str, earlier: tuple[str, str] | None, allowed: bool
) -> None:
    lab = at("build_audit_report")
    if earlier:
        role, phase = earlier
        with lab.open(session, role=role) as run:
            if phase == "register_sources":
                refused("role_not_allowed", lab.phase, run, phase)
            elif phase == QUALIFY:
                lab.phase(run, phase)
            else:
                lab.phase(run, phase, digest=records(run)[0]["digest"])
    lab.reach(CANDIDATE)
    with lab.open(session, role="verifier") as run:
        if allowed:
            lab.phase(run, ATTEST)
        else:
            assert isinstance(refused("same_session", lab.phase, run, ATTEST), PolicyDeniedError)
            assert "attestation" not in run.state.digests


def test_the_attesting_session_may_not_promote_as_operator(ready: Lab) -> None:
    with ready.open(VERIFIER["session"]) as run:
        refused("same_session", ready.phase, run, PROMOTE)
    with ready.open() as run:  # by taking part in another role, the session spoiled its attestation for good
        refused("same_session", ready.phase, run, PROMOTE)
    assert published(ready) == {}
    attest_again(ready)
    ready.reach(PROMOTE)
    check_complete(ready)


def attest_again(lab: Lab, session: str = "session-verifier-2") -> None:
    with lab.open(session, role="verifier") as run:
        lab.phase(run, ATTEST)


OPERATOR = Actor("operator", "agent-operator", "session-1")


@pytest.mark.parametrize(
    ("session", "event_actor", "changes", "code"),
    [
        (VERIFIER["session"], None, {"statements": ["evidence_replayed"]}, "attestation_incomplete"),
        (VERIFIER["session"], None, {"subject_digest": "a" * 64}, "attestation_subject_mismatch"),
        (VERIFIER["session"], None, {"ledger_ref": "a" * 64}, "attestation_not_recorded"),
        (VERIFIER["session"], OPERATOR, {}, "attestation_not_recorded"),
        (VERIFIER["session"], None, {"other_manifest": True}, "attestation_not_recorded"),
        (VERIFIER["session"], OPERATOR, {"actor": OPERATOR.to_dict()}, "not_verifier"),
        ("session-1", None, {}, "same_session"),
    ],
    ids=[
        "incomplete",
        "subject",
        "candidate",
        "event actor",
        "attested manifest",
        "operator",
        "same session",
    ],
)
def test_a_bad_attestation_does_not_promote(
    at: At, session: str, event_actor: Actor | None, changes: Changes, code: str
) -> None:
    lab = at(CANDIDATE)
    with lab.open(session, role="verifier") as run:
        sign(run, run.state.digests["qualification"], event_actor, **changes)
    with lab.open() as run:
        refused(code, lab.phase, run, PROMOTE)
    assert published(lab) == {}


def test_an_attestation_outside_the_ledger_does_not_promote(ready: Lab) -> None:
    with ready.open() as run:
        state = saved(run)
        state["digests"]["attestation"] = run.store.put_asset(
            {**asset(run, "attestation"), "statements": list(reversed(STATEMENTS))}
        )
    write_json(run.state_path, state)
    with ready.open() as run:
        refused("phase_out_of_order", ready.phase, run, PROMOTE)
    assert published(ready) == {}


@pytest.mark.parametrize("change", ["text", "sources", "supersedes", "claim"])
def test_a_forged_candidate_is_not_attested(at: At, change: str) -> None:
    lab = at(CANDIDATE)
    with lab.open() as run:
        manifest = asset(run, "manifest")
        parts = {name: manifest[name] for name in ("sources", "files", "supersedes", "reviews")}
        written = lab_result(manifest["result"], asset(run, "audit"))
        text = {"result": written, "figure_alt": manifest["figure_alt"]}
        if change == "text":
            text["result"] = "0 of 3 published means disagree"
        elif change == "sources":
            parts["sources"] = parts["sources"][:1]
        elif change == "supersedes":
            parts["supersedes"] = "a" * 64
        parts["audit"] = asset(run, "audit")
        forged = build_manifest(contract=run.contract, status="candidate", fields=text, **parts)
        claim = "a" * 64 if change == "claim" else forged["claim_digest"]
        outputs = {"manifest": run.store.put_asset(forged), "claim": claim}
        forge(run, CANDIDATE, **outputs, audit=run.state.digests["audit"])
    with lab.open(**VERIFIER) as run:
        code = "derivation_mismatch" if change == "text" else "candidate_mismatch"
        refused(code, lab.phase, run, ATTEST)


@pytest.mark.parametrize("phase", [ATTEST, PROMOTE])
@pytest.mark.parametrize("name", ["audit", "manifest", "evidence", "csv"])
def test_a_damaged_asset_is_refused(at: At, phase: str, name: str) -> None:
    lab = at(CANDIDATE if phase == ATTEST else ATTEST)
    with lab.open(**(VERIFIER if phase == ATTEST else {})) as run:
        digest = asset(run, "manifest")["files"]["evidence.csv"] if name == "csv" else run.state.digests[name]
        (path,) = (lab.data_root / "assets").glob(f"{digest}*")
        path.chmod(0o600)
        path.write_bytes(path.read_bytes().replace(b"widget", b"gadget") + b" ")
        refused("object_corrupt", lab.phase, run, phase)
    assert published(lab) == {}


@pytest.mark.parametrize(
    ("changes", "phase"),
    [
        ({"checker": patched(Reader, check=raising(RuntimeError("hunter2")))}, QUALIFY),
        ({"formatter": patched(Formatter, derive_fields=raising(RuntimeError("hunter2")))}, CANDIDATE),
        ({"formatter": patched(Formatter, regenerate_figure=raising(RuntimeError("hunter2")))}, CANDIDATE),
    ],
    ids=["golden", "text", "figure"],
)
def test_a_lab_exception_is_recorded_without_its_text(at: At, changes: Changes, phase: str) -> None:
    lab = at(list(PHASES)[list(PHASES).index(phase) - 1])
    with lab.open(**changes) as run:
        error = refused("adapter_failed", lab.phase, run, phase)
    assert error.__context__ is None and "hunter2" not in str(vars(error))
    assert lab.ledger.events()[-1]["error"] == error.to_dict()
    assert not any(b"hunter2" in path.read_bytes() for path in lab.root.rglob("*") if path.is_file())


# Exploratory runs


@pytest.mark.parametrize("allowed", [False, True])
def test_an_exploratory_run_is_preliminary_at_most(tmp_path: Path, allowed: bool) -> None:
    publication = {**exploratory_contract()["publication"], "allow_preliminary": allowed}
    lab = publishable(tmp_path, freeze=False, publication=publication)
    with lab.open() as run:
        lab.advance(run, "build_audit_report")
        assert asset(run, "audit")["frame"]["kind"] == "discovery"
        error = refused("not_qualified", lab.phase, run, QUALIFY)
        kept_results(lab, run, error, "qualification", {"exploratory_not_promotable"})
        if not allowed:
            refused("preliminary_not_allowed", lab.phase, run, CANDIDATE)
        else:
            lab.phase(run, CANDIDATE)
            manifest = asset(run, "manifest")
            assert manifest["status"] == "preliminary"
            assert run.store.get_pointer("latest") is None
            run.actor = Actor("verifier", "agent-verifier", "session-verifier")
            refused("exploratory_not_promotable", lab.phase, run, ATTEST)
            pipeline.export_kit(run, lab.root / "kit")
            assert verify_replay_kit(lab.root / "kit", solver=run.adapters.solver).fully_replayed
            run.actor = OPERATOR
        refused("phase_out_of_order", lab.phase, run, PROMOTE)
    assert published(lab) == {}


def test_a_prospective_contract_is_promoted(lab: Lab) -> None:
    new_version(lab, mode="prospective")
    lab.reach(PROMOTE)
    check_complete(lab)
    with lab.open() as run:
        assert run.contract["mode"] == "prospective"
        assert asset(run, "audit")["frame"]["kind"] == "prospective"


# Adapters that are absent, or not what the contract names


@pytest.mark.parametrize("phase", [ATTEST, PROMOTE])
@pytest.mark.parametrize(
    ("formatter", "blocks"),
    [
        (Formatter(), True),
        (patched(Formatter, derive_fields=lambda self, rows: {}), True),
        (patched(Formatter, regenerate_figure=None), True),
        (None, False),
    ],
    ids=["text and figure", "figure", "text", "neither"],
)
def test_text_and_figures_need_their_formatter(lab: Lab, phase: str, formatter: Any, blocks: bool) -> None:
    if formatter and formatter.regenerate_figure is None:
        formatter.figure_name = None
    lab.adapters["formatter"] = formatter
    lab.reach(CANDIDATE if phase == ATTEST else ATTEST)
    with lab.open(**(VERIFIER if phase == ATTEST else {}), formatter=None) as run:
        if blocks:
            assert isinstance(refused("formatter_missing", lab.phase, run, phase), BlockedError)
        else:
            lab.phase(run, phase)
    lab.reach(PROMOTE)
    check_complete(lab)


@pytest.mark.parametrize(
    ("last", "phase", "cases"),
    [
        ("compare_readers", "check_population", CASES),
        ("build_audit_report", QUALIFY, GOLDEN),
        ("build_audit_report", QUALIFY, CASES),
        (CANDIDATE, ATTEST, GOLDEN),
        (CANDIDATE, ATTEST, CASES),
        (CANDIDATE, "replay_evidence_record", CASES),
    ],
    ids=["check", "golden", "qualify replay", "attest golden", "attest replay", "replay"],
)
def test_a_solver_that_is_not_the_contracts_engine_is_refused(
    at: At, last: str, phase: str, cases: Changes
) -> None:
    payloads = {claim_result(*case)["derivation"]["payload"] for case in cases.values()}

    def solver(payload: str, timeout: float) -> SolverResult:
        found = fake_solver()(payload, timeout)
        return replace(found, engine="fake") if payload in payloads else found

    lab = at(last)
    with lab.open(**(VERIFIER if phase == ATTEST else {}), solver=solver) as run:
        before = run.state.digests
        options = {}
        if phase == "replay_evidence_record":
            options = {"digest": records(run)[0]["digest"]}
        refused("engine_mismatch", lab.phase, run, phase, **options)
        assert run.state.digests == before


# Budgets, crashes and what is already published


def test_every_solver_call_is_paid_for(tmp_path: Path) -> None:
    (tmp_path / "enough").mkdir()
    lab, solver = publishable(tmp_path / "enough"), fake_solver()
    lab.reach(ATTEST, solver=solver)
    with lab.open() as run:
        total = run.usage.solver_calls
    assert total == len(solver.calls)
    lab, solver = publishable(tmp_path, budgets=budgets(max_solver_calls=total - 1)), fake_solver()
    lab.reach(CANDIDATE, solver=solver)
    with lab.open(**VERIFIER, solver=solver) as run:
        refused("budget_exceeded", lab.phase, run, ATTEST)
        assert "attestation" not in run.state.digests
    assert len(solver.calls) == total - 1


def test_promote_out_of_time_publishes_nothing_but_records_what_is_out(
    ready: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    monkeypatch.setattr(time, "monotonic", clock)
    late = exploratory_contract()["budgets"]["max_runtime_seconds"] + 100
    before = saved_state(ready)
    slow = patched(Formatter, derive_fields=clock.slow(late, Formatter.derive_fields))
    with ready.open(formatter=slow) as run:
        refused("budget_exceeded", ready.phase, run, PROMOTE)
    assert published(ready) == {}

    write_json(
        run.state_path, {**before, "ledger_head": ready.ledger.head()}
    )  # as if that time was not spent
    original = os.replace

    def slow_replace(source: Any, target: Any) -> None:
        clock.now += late if Path(target).parent == ready.publication_dir else 0
        original(source, target)

    monkeypatch.setattr(os, "replace", slow_replace)
    with ready.open() as run:
        ready.phase(run, PROMOTE)
    assert len(published(ready)) == 3
    assert ready.ledger.events()[-1]["status"] == "ok"


def saved_state(lab: Lab) -> dict[str, Any]:
    with lab.open() as run:
        return saved(run)


SECOND = patched(Formatter, derive_fields=lambda self, rows: {"result": "corrected text"})


@pytest.mark.parametrize(("owner", "name"), [(os, "replace"), (Ledger, "append")])
def test_a_crash_in_promote_leaves_no_partial_edition(
    ready: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: Any, name: str
) -> None:
    corrected(ready)
    first = published(ready)
    crashes = 0
    for after in count():
        lab = ready.copy(tmp_path / str(after))
        with lab.open() as run, monkeypatch.context() as patch:
            kill_at(patch, owner, name, after)
            try:
                lab.phase(run, PROMOTE)
            except Killed:
                crashes += 1
            else:
                break
        visible = published(lab)
        assert first.items() <= visible.items()
        assert visible == first or len(promotions(lab)) == 2  # the ledger comes first
        for file, data in visible.items():  # a manifest shows up only after its files
            if file.endswith(".json") and not file.endswith("-retired.json"):
                stem, manifest = file.removesuffix(".json"), json.loads(data)
                assert {f"{stem}-{part}": digest for part, digest in manifest["files"].items()} == {
                    other: sha256_hex(visible[other])
                    for other in visible
                    if other.startswith(f"{stem}-") and not other.endswith("-retired.json")
                }
        with lab.open("session-2") as run:
            lab.phase(run, PROMOTE)
            done = published(lab)
            assert visible.items() <= done.items() and len(done) == 7
            assert run.store.get_pointer("latest") == run.state.digests["edition"]
            lab.phase(run, PROMOTE)
        assert published(lab) == done
        check_complete(lab)
    assert crashes >= (5 if owner is os else 1)  # four files, then at least the state


@pytest.mark.parametrize("ending", [".json", "-evidence.csv", "-figure.svg"])
@pytest.mark.parametrize("kind", ["file", "symlink"])
def test_a_published_file_is_never_overwritten(ready: Lab, ending: str, kind: str) -> None:
    elsewhere = ready.root / "elsewhere"
    with ready.open() as run:
        path, data = ready.publication_dir / names(run)[ending], b"other bytes"
        if kind == "file":
            path.write_bytes(data)
        else:
            if ending != ".json":  # even the right bytes, which someone could change later
                data = run.store.get_asset_bytes(asset(run, "manifest")["files"][ending[1:]])
            elsewhere.write_bytes(data)
            path.symlink_to(elsewhere)
        refused("publication_conflict", ready.phase, run, PROMOTE)
        assert path.read_bytes() == data
        assert path.is_symlink() == (kind == "symlink")
        assert published(ready).keys() == {path.name}  # found before anything was written
        assert promotions(ready) == []
        assert run.store.get_pointer("latest") is None
        assert "edition" not in run.state.digests


def test_a_file_that_appears_while_publishing_is_kept(ready: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    original = os.replace
    with ready.open() as run, monkeypatch.context() as patch:
        path = ready.publication_dir / names(run)[".json"]

        def replace_and_intrude(source: Any, target: Any) -> None:
            original(source, target)
            if Path(target).name == names(run)["-evidence.csv"]:
                path.write_bytes(b"other bytes")

        patch.setattr(os, "replace", replace_and_intrude)
        refused("publication_conflict", ready.phase, run, PROMOTE)
        assert path.read_bytes() == b"other bytes"
        assert run.store.get_pointer("latest") is None
    path.unlink()
    ready.reach(PROMOTE)
    check_complete(ready)


def test_promote_needs_an_existing_directory(ready: Lab) -> None:
    ready.publication_dir.rmdir()
    with ready.open() as run:
        refused("write_failed", ready.phase, run, PROMOTE)
    assert not ready.publication_dir.exists()


# A promotion that was cut short


def change_data(lab: Lab) -> None:
    write_json(lab.archive_path, {"widget-3": GOLDEN["golden-2"]})


def new_version(lab: Lab, version: int = 2, *, freeze: bool = True, **changes: Any) -> None:
    second = json.loads(lab.contract_path.read_text(encoding="utf-8"))["second_reader"]
    changes = {"regression": golden_regression(), "second_reader": second, **changes}
    contract = sourced(lab.root, exploratory_contract(version=version, **changes))
    write_json(lab.contract_path, contract)
    if freeze:
        lab.freeze()


def run_again(lab: Lab) -> None:
    """Every phase from register_sources, whatever the state holds, in new sessions."""
    order = list(PHASES)
    with lab.open("session-2") as run:
        for name in order[1 : order.index(ATTEST)]:
            if name == "review_contradictions":
                # Reuse earlier approvals for unchanged entries, just as a real retry would.
                approved = {
                    item["entry"]
                    for event in run.ledger.events()
                    if event["phase"] == name and event["status"] == "ok"
                    for item in run.store.get_asset(event["outputs"]["findings"])
                    if item["finding"] == "rule-holds"
                }
                if any(item["entry"] not in approved for item in asset(run, "review")):
                    lab.advance(run, name)
            else:
                lab.phase(run, name)
    attest_again(lab)
    with lab.open("session-2") as run:
        lab.phase(run, PROMOTE)


def correct(lab: Lab, recorded: bool) -> None:
    with lab.open("session-2") as run:
        if recorded:
            lab.phase(run, "open_correction")
        else:
            refused("no_promoted_edition", lab.phase, run, "open_correction")


def resume_promote(lab: Lab, recorded: bool) -> None:
    lab.reach(PROMOTE)


def resume_attest(lab: Lab, recorded: bool) -> None:
    attest_again(lab)
    lab.reach(PROMOTE)


def resume_same_data(lab: Lab, recorded: bool) -> None:
    run_again(lab)


def resume_changed_data(lab: Lab, recorded: bool) -> None:
    change_data(lab)
    if recorded:
        refused("correction_not_opened", run_again, lab)
        correct(lab, recorded)
    run_again(lab)


def resume_correction(lab: Lab, recorded: bool) -> None:
    correct(lab, recorded)
    change_data(lab)
    run_again(lab)


def resume_new_version(lab: Lab, recorded: bool) -> None:
    new_version(lab)
    correct(lab, recorded)
    run_again(lab)


RESUMES = [
    (resume_promote, 1),
    (resume_attest, 1),
    (resume_same_data, 1),
    (resume_changed_data, 2),
    (resume_correction, 2),
    (resume_new_version, 2),
]


@pytest.mark.parametrize(
    ("kind", "resume", "editions"),
    [
        *(("killed", *item) for item in RESUMES),
        ("disk full", resume_promote, 1),
    ],
    ids=lambda value: getattr(value, "__name__", str(value)),
)
def test_a_promotion_cut_short_at_any_write_can_be_finished(
    stages: At,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    resume: Callable[[Lab, bool], None],
    editions: int,
) -> None:
    recorded = []
    for after in count():
        lab = stages(ATTEST).copy(tmp_path / str(after))
        with lab.open() as run, monkeypatch.context() as patch:
            if kind == "killed":
                kill_at(patch, os, "replace", after)
            else:
                fail_once(patch, after)
            try:
                lab.phase(run, PROMOTE)
            except (Killed, BettongError):
                pass
            else:
                break
        recorded.append(len(promotions(lab)) == 1)
        assert recorded[-1] or published(lab) == {}
        visible = published(lab)
        resume(lab, recorded[-1])
        check_complete(lab)
        assert visible.items() <= published(lab).items()
        assert len({outputs["claim"] for outputs in promotions(lab)}) == (editions if recorded[-1] else 1)
    # The edition asset, then the event, then two files, the manifest, the pointer and the state.
    assert recorded == [False, True, True, True, True, True]


@pytest.mark.parametrize("since", [QUALIFY, "open_correction"])
def test_a_recorded_edition_is_finished_whatever_ran_since(
    ready: Lab, monkeypatch: pytest.MonkeyPatch, since: str
) -> None:
    with ready.open() as run, monkeypatch.context() as patch:
        kill_at(patch, os, "replace", 1)  # the edition asset is stored, and nothing is out
        with pytest.raises(Killed):
            ready.phase(run, PROMOTE)
    assert len(promotions(ready)) == 1
    contract = ready.contract_path.read_bytes()
    new_version(ready)
    with ready.open("session-2") as run:
        refused("phase_out_of_order", ready.phase, run, PROMOTE)  # it was made under the first version
    assert published(ready) == {}
    ready.contract_path.write_bytes(contract)
    with ready.open("session-2") as run:
        ready.phase(run, since)
        before = run.state
        assert "attestation" not in before.digests
        ready.phase(run, PROMOTE)
        assert (run.state.phase, run.state.digests) == (before.phase, before.digests)
    check_complete(ready)
    if since == "open_correction":  # which is still open
        ready.adapters["formatter"] = SECOND
        ready.reach(PROMOTE)
        check_complete(ready)
    assert len({outputs["edition"] for outputs in promotions(ready)}) == 1 + (since == "open_correction")


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("unknown edition", "edition_elsewhere"),
        ("another claim", "correction_not_opened"),
        ("another attestation", "attestation_not_recorded"),
        ("another text", "correction_not_opened"),
    ],
)
def test_a_promotion_event_alone_publishes_nothing(at: At, case: str, code: str) -> None:
    lab = at(ATTEST)
    with lab.open() as run:
        untouched, manifest = run.state_path.read_bytes(), asset(run, "manifest")
        if case == "another text":  # with digests that fit it
            parts = {name: manifest[name] for name in ("sources", "files", "supersedes", "reviews")}
            text = {"result": "0 of 3 published means disagree", "figure_alt": manifest["figure_alt"]}
            parts["audit"] = asset(run, "audit")
            manifest = build_manifest(contract=run.contract, status="candidate", fields=text, **parts)
        signed = "a" * 64 if case == "another attestation" else run.state.digests["attestation"]
        edition = run.store.put_asset({**manifest, "status": "promoted", "attestation": signed})
        claim = "a" * 64 if case == "another claim" else manifest["claim_digest"]
        forge(run, PROMOTE, edition="a" * 64 if case == "unknown edition" else edition, claim=claim)
        run.state_path.write_bytes(untouched)
    unattested = "edition_elsewhere" if case == "unknown edition" else "attestation_not_recorded"
    with lab.open() as run:
        refused(code, lab.phase, run, PROMOTE)
        refused(unattested, lab.phase, run, "open_correction")
        lab.phase(run, QUALIFY)  # the state has no attestation now, so promote would finish the edition
        refused(unattested, lab.phase, run, PROMOTE)
        if case == "another text":  # as the edition that a real one supersedes
            run.state = replace(run.state, digests={})
            forge(run, "open_correction", supersedes=edition)
    if case == "another text":
        refused(unattested, lab.reach, PROMOTE)
        assert lab.ledger.events()[-1]["phase"] == PROMOTE
    assert published(lab) == {}


def test_a_complete_edition_is_not_published_in_another_folder(at: At) -> None:
    lab = at(PROMOTE)
    other = lab.root / "other-publication"
    other.mkdir()
    with lab.open() as run:
        manifest = lab.publication_dir / names(run)[".json"]
        error = refused("edition_missing", lab.phase, run, PROMOTE, publication_dir=other)
        assert list(other.iterdir()) == []
        kept = manifest.read_bytes()
        manifest.unlink()
        before = published(lab)
        assert str(refused("edition_missing", lab.phase, run, PROMOTE)) == str(error)
        assert published(lab) == before
        manifest.write_bytes(kept)
        lab.phase(run, PROMOTE)
    check_complete(lab)


def fail_once(patch: pytest.MonkeyPatch, after: int) -> None:
    """One replacement fails like a full disk, the others work."""
    original, calls = os.replace, count()

    def replace_or_fail(source: Any, target: Any) -> None:
        if next(calls) == after:
            raise OSError(errno.ENOSPC, "no space")
        original(source, target)

    patch.setattr(os, "replace", replace_or_fail)


def elsewhere(lab: Lab, name: str) -> Lab:
    """The same lab, ledger and publication folder with another data root, copied from the first."""
    twin = copy.copy(lab)
    twin.data_root = lab.root / name
    shutil.copytree(lab.data_root, twin.data_root)
    return twin


def test_two_data_roots_promote_once(ready: Lab) -> None:
    other, idle = elsewhere(ready, "other-data"), elsewhere(ready, "idle-data")

    def overtaken(self: Any, rows: Any) -> dict[str, str]:  # runs while the gates are judged
        if not promotions(ready):
            with other.open("session-other") as winner:
                other.phase(winner, PROMOTE)
        return Formatter.derive_fields(self, rows)

    with ready.open(formatter=patched(Formatter, derive_fields=overtaken)) as run:
        assert refused("ledger_moved", ready.phase, run, PROMOTE).retryable
    assert len(promotions(ready)) == 1
    check_complete(other)
    with idle.open() as run:  # it never held the edition that the ledger records
        refused("edition_elsewhere", idle.phase, run, PROMOTE)
        refused("edition_elsewhere", idle.phase, run, "open_correction")
    ready.reach(PROMOTE)  # the same edition, so trying again only confirms it
    check_complete(ready)
    assert len({outputs["edition"] for outputs in promotions(ready)}) == 1


def corrected(lab: Lab) -> None:
    """Promote, then take a corrected edition up to its attestation."""
    lab.reach(PROMOTE)
    correct(lab, True)
    lab.adapters["formatter"] = SECOND
    lab.reach(CANDIDATE)
    attest_again(lab)


@pytest.mark.parametrize(
    ("ending", "data", "code"),
    [
        ("-retired.json", b"other", "publication_conflict"),
        (".json", b"other", "publication_conflict"),
        (".json", None, "superseded_edition_missing"),
    ],
    ids=["retired notice", "old manifest", "old manifest missing"],
)
def test_the_old_edition_is_checked_before_the_event(
    ready: Lab, ending: str, data: bytes | None, code: str
) -> None:
    corrected(ready)
    path = ready.publication_dir / f"synthetic-widgets-{promotions(ready)[0]['claim'][:16]}{ending}"
    good = path.read_bytes() if path.exists() else None
    path.unlink(missing_ok=True)
    if data is not None:
        path.write_bytes(data)
    before = published(ready)
    with ready.open() as run:
        refused(code, ready.phase, run, PROMOTE)
        assert published(ready) == before
        assert len(promotions(ready)) == 1
        path.unlink(missing_ok=True)
        if good is not None:
            path.write_bytes(good)
        ready.phase(run, PROMOTE)
    check_complete(ready)


# Doubts after the attestation


def fails_later(lab: Lab, case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Something that happens between a valid attestation and its promotion."""
    falsifier = {"session": "session-falsifier", "role": "falsifier"}
    second = {"session": "session-verifier-x", "role": "verifier"}
    wrong = {"solver": solver_with(Verdict.SAT, "widget-2")}
    if case == "failed qualify":
        with lab.open(**falsifier, controls=WRONG_CONTROL) as run:
            refused("not_qualified", lab.phase, run, QUALIFY)
    elif case == "readers":
        with amiss(lab, skip=["widget-2"]), lab.open() as run:
            refused("readers_disagree", lab.phase, run, "compare_readers")
    elif case == "second verifier":
        with lab.open(**second, controls=WRONG_CONTROL) as run:
            refused("not_qualified", lab.phase, run, ATTEST)
    elif case == "replay":
        with lab.open(**falsifier, **wrong) as run:
            digest = records(run)[1]["digest"]
            refused("verdict_mismatch", lab.phase, run, "replay_evidence_record", digest=digest)
    elif case == "ran again":
        with lab.open(**falsifier) as run:
            before = run.state_path.read_bytes()
            lab.phase(run, QUALIFY)
            refused("role_not_allowed", lab.phase, run, PROMOTE)
        run.state_path.write_bytes(before)  # otherwise the state has lost the attestation, and that stops it
    elif case == "role_not_allowed":
        with lab.open(**falsifier) as run:
            refused(case, lab.phase, run, CANDIDATE)
    elif case == "same_session":
        with lab.open(role="verifier") as run:
            refused(case, lab.phase, run, ATTEST)
    elif case == "phase_out_of_order":
        fresh = copy.copy(lab)
        fresh.data_root = lab.root / "fresh-data"
        with fresh.open() as run:
            refused(case, lab.phase, run, "decode_population")
    elif case == "budget_exceeded":
        fresh, ticks = copy.copy(lab), count(step=1000)
        fresh.data_root = lab.root / "fresh-data"
        with fresh.open() as run, monkeypatch.context() as patch:
            patch.setattr(time, "monotonic", lambda: next(ticks))
            refused(case, lab.phase, run, "register_sources")
    elif case == "interrupted":
        with lab.open(**falsifier, checker=patched(Reader, check=raising(KeyboardInterrupt()))) as run:
            with pytest.raises(KeyboardInterrupt):
                lab.phase(run, QUALIFY)
        assert lab.ledger.events()[-1]["error"]["code"] == case


@pytest.mark.parametrize("case", ["failed qualify", "readers", "second verifier", "replay", "ran again"])
def test_a_doubt_after_the_attestation_stops_promote(
    ready: Lab, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    fails_later(ready, case, monkeypatch)
    with ready.open() as run:
        assert isinstance(refused("attestation_outdated", ready.phase, run, PROMOTE), BlockedError)
    assert published(ready) == {} and promotions(ready) == []
    attest_again(ready)
    ready.reach(PROMOTE)
    check_complete(ready)


@pytest.mark.parametrize(
    "case", ["role_not_allowed", "same_session", "phase_out_of_order", "budget_exceeded", "interrupted"]
)
def test_a_refusal_that_judged_nothing_does_not(
    ready: Lab, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    fails_later(ready, case, monkeypatch)
    assert ready.ledger.events()[-1]["error"]["code"] == case
    ready.reach(PROMOTE)
    check_complete(ready)


@pytest.mark.parametrize("error", [*sorted(NOT_JUDGED), "SystemExit"])
def test_a_lab_error_cannot_pass_for_a_refusal(ready: Lab, error: str) -> None:
    raised = SystemExit(0) if error == "SystemExit" else BlockedError("hunter2", code=error)
    checker = patched(Reader, check=raising(raised))
    with ready.open("session-falsifier", role="falsifier", checker=checker) as run:
        refused("adapter_failed", ready.phase, run, QUALIFY)
    with ready.open() as run:
        refused("attestation_outdated", ready.phase, run, PROMOTE)
    assert published(ready) == {} and promotions(ready) == []


@pytest.mark.parametrize("replayed", [True, False])
def test_only_a_replay_casts_doubt_under_another_contract(ready: Lab, replayed: bool) -> None:
    contract = ready.contract_path.read_bytes()
    with ready.open() as run:
        record = records(run)[1]["digest"]
    new_version(ready)
    broken = patched(Reader, decode=raising(RuntimeError()))
    with ready.open("session-2", reader=broken, solver=solver_with(Verdict.SAT, "widget-2")) as run:
        if replayed:
            refused("verdict_mismatch", ready.phase, run, "replay_evidence_record", digest=record)
            doubt = ready.ledger.events()[-1]
            assert doubt["outputs"] == {"replayed": record}
        else:
            refused("adapter_failed", ready.advance, run, "decode_population")
    ready.contract_path.write_bytes(contract)
    if replayed:
        with ready.open() as run:
            error = refused("attestation_outdated", ready.phase, run, PROMOTE)
            assert f"event {doubt['seq']} " in error.message
        assert published(ready) == {}
    else:
        ready.reach(PROMOTE)
        check_complete(ready)


def test_a_replay_that_finds_no_fault_does_not(ready: Lab) -> None:
    with ready.open("session-falsifier", role="falsifier") as run:
        digest = records(run)[0]["digest"]
        ready.phase(run, "replay_evidence_record", digest=digest)
        refused("object_missing", ready.phase, run, "replay_evidence_record", digest="a" * 64)
    ready.reach(PROMOTE)
    check_complete(ready)


def damage(path: Path) -> None:
    path.chmod(0o600)
    path.write_bytes(path.read_bytes() + b" ")


def test_a_damaged_raw_file_is_not_attested(at: At) -> None:
    lab = at(CANDIDATE)
    damage(next((lab.data_root / "raw").glob(sha256_hex(lab.archive_path.read_bytes()))))
    with lab.open(**VERIFIER) as run:
        refused("object_corrupt", lab.phase, run, ATTEST)
        assert "attestation" not in run.state.digests


def test_the_candidate_pointer_moves_only_with_its_event(at: At, monkeypatch: pytest.MonkeyPatch) -> None:
    lab = at(CANDIDATE)
    clock = Clock()
    monkeypatch.setattr(time, "monotonic", clock)
    late = clock.slow(10_000, lambda self, rows: {"result": "corrected text"})
    with lab.open(formatter=patched(Formatter, derive_fields=late)) as run:
        before = run.store.get_pointer("candidate")
        assert before == run.state.digests["manifest"]
        refused("budget_exceeded", lab.phase, run, CANDIDATE)
        assert run.store.get_pointer("candidate") == before


# A replay cut short by the budget keeps the failures found before the cut, and names the cut as well.
KNOWN_FAILURES: dict[str, tuple[Changes, str]] = {
    "negative control": ({"controls": WRONG_CONTROL}, "negative_control_failed"),
    "golden case": (
        {"checker": claiming(lambda result: {"verdict": "SAT"} if result["unit_ref"] == "golden-2" else {})},
        "golden_regression",
    ),
}


@pytest.mark.parametrize("spare", [2, 3], ids=["before the first replay", "after one replay"])
@pytest.mark.parametrize("known", KNOWN_FAILURES)
def test_a_known_failure_and_a_cut_short_replay_are_both_named(
    tmp_path: Path, known: str, spare: int
) -> None:
    changes, code = KNOWN_FAILURES[known]
    lab = publishable(tmp_path)
    lab.adapters |= changes
    lab.reach("build_audit_report")
    with lab.open() as run:
        run.usage.solver_calls = run.policy.max_solver_calls - spare
        error = refused("not_qualified", lab.phase, run, QUALIFY)
        kept = kept_results(lab, run, error, "qualification", {code, "budget_exceeded"})
        assert run.store.get_asset(kept)["replay"] < 2  # the replay stopped before every decisive record


@pytest.mark.parametrize("spare", [2, 3], ids=["before the first replay", "after one replay"])
def test_a_replay_cut_short_with_no_known_failure_stays_budget_exceeded(tmp_path: Path, spare: int) -> None:
    lab = publishable(tmp_path)
    lab.reach("build_audit_report")
    with lab.open() as run:
        run.usage.solver_calls = run.policy.max_solver_calls - spare
        refused("budget_exceeded", lab.phase, run, QUALIFY)
        assert "qualification" not in run.state.digests


# Corrections and replays


def test_a_newer_edition_is_not_corrected_under_an_older_contract(lab: Lab) -> None:
    older = lab.contract_path.read_bytes()
    new_version(lab)
    lab.reach(PROMOTE)
    lab.contract_path.write_bytes(older)
    with lab.open("session-2") as run:
        status = run.status()
        assert status.next_step == "restore_contract"
        assert status.missing == ("contract_version_older",)
        refused("contract_version_older", lab.phase, run, "open_correction")
        refused("correction_not_opened", lab.phase, run, "register_sources")
    check_complete(lab)


@pytest.mark.parametrize("correction", [False, True])
def test_only_the_recorded_edition_can_finish_after_the_reader_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, correction: bool
) -> None:
    wrapper = tmp_path / "interpreter"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    reader = second_reader(tmp_path, units=list(CASES))
    reader["command"][0] = str(wrapper)
    lab = publishable(tmp_path, second_reader=reader)
    lab.reach(ATTEST)
    with lab.open() as run, monkeypatch.context() as patch:
        kill_at(patch, os, "replace", 1)
        with pytest.raises(Killed):
            lab.phase(run, PROMOTE)
    assert len(promotions(lab)) == 1 and published(lab) == {}
    if correction:
        with lab.open("session-correction") as run:
            lab.phase(run, "open_correction", reason="the figure was mislabelled")
        lab.adapters["formatter"] = SECOND
        lab.reach(ATTEST)
    wrapper.write_text(wrapper.read_text() + "# changed\n", encoding="utf-8")
    with lab.open() as run:
        if correction:
            refused("command_changed", lab.phase, run, PROMOTE)
            assert len(promotions(lab)) == 1 and published(lab) == {}
        else:
            lab.phase(run, PROMOTE)
    if not correction:
        check_complete(lab)


def test_a_new_version_needs_a_correction_from_its_first_phase(ready: Lab) -> None:
    ready.reach(PROMOTE)
    with ready.open("session-2") as run:
        ready.phase(run, "register_sources")  # under the edition's own contract, to run it again
    new_version(ready, freeze=False)
    with ready.open("session-2") as run:
        ready.phase(run, "register_sources")  # exploring publishes nothing
    ready.freeze()
    with ready.open("session-2") as run:
        refused("correction_not_opened", ready.phase, run, "register_sources")
        ready.phase(run, "open_correction")
        ready.phase(run, "register_sources")


@pytest.mark.parametrize("version", [1, 2], ids=["same contract", "new version"])
def test_a_correction_supersedes_the_edition(at: At, version: int) -> None:
    lab = at(PROMOTE)
    first, spent = published(lab), saved_state(lab)["counters"]
    if version == 2:
        new_version(lab)
    with lab.open("session-correction") as run:
        lab.phase(run, "open_correction", reason="the figure was mislabelled")
        assert run.state.digests.keys() == {"supersedes"}
        assert "the figure was mislabelled" in lab.ledger.events()[-1]["action"]
        old = asset(run, "supersedes")
        after = saved(run)["counters"]
        if version == 1:
            assert all(after[name] >= spent[name] for name in spent)
        else:
            assert after["solver_calls"] == after["objects"] == 0
        refused("phase_out_of_order", lab.phase, run, PROMOTE)
    assert published(lab) == first

    lab.adapters["formatter"] = SECOND
    lab.reach(PROMOTE)  # in other sessions, from the ledger and the state
    with lab.open() as run:
        new = asset(run, "edition")
        assert run.store.get_pointer("latest") == run.state.digests["edition"]
        written = lab_result(new["result"], asset(run, "audit"))
        assert (new["supersedes"], written) == (old["claim_digest"], "corrected text")
        added = {name: data for name, data in published(lab).items() if name not in first}
        assert first.items() <= published(lab).items()
        retired_name = f"synthetic-widgets-{old['claim_digest'][:16]}-retired.json"
        assert added.keys() == {*names(run).values(), retired_name}
    retired = json.loads(added[retired_name])
    validate_manifest(retired)
    assert retired == {**old, "status": "retired"}


def test_another_edition_needs_a_correction(at: At) -> None:
    lab = at(PROMOTE)
    first = published(lab)
    with lab.open("session-x", role="falsifier") as run:
        refused("role_not_allowed", lab.phase, run, PROMOTE)  # a failed promotion changes nothing
    with lab.open(formatter=SECOND) as run:
        refused("correction_not_opened", lab.phase, run, CANDIDATE)
    assert published(lab) == first


def test_an_attested_edition_cannot_replace_one_promoted_since(ready: Lab) -> None:
    contract = ready.contract_path.read_bytes()
    new_version(ready)
    ready.reach(PROMOTE)
    first = published(ready)
    ready.contract_path.write_bytes(contract)
    with ready.open() as run:
        refused("correction_not_opened", ready.phase, run, PROMOTE)
    assert published(ready) == first


def test_a_correction_needs_an_edition_a_reason_and_an_operator(ready: Lab) -> None:
    with ready.open() as run:
        before = run.state.digests
        refused("no_promoted_edition", ready.phase, run, "open_correction")
        ready.phase(run, PROMOTE)
        for reason in ("", " ", None):
            refused("reason_missing", ready.phase, run, "open_correction", reason=reason)
        for role in set(ROLES) - {"operator"}:
            run.actor = Actor(role, "agent-other", "session-other")
            refused("role_not_allowed", ready.phase, run, "open_correction")
        assert before.items() <= run.state.digests.items()


@pytest.mark.parametrize("role", ROLES)
def test_any_role_replays_a_record_at_any_time(at: At, role: str) -> None:
    lab = at("check_population")
    with lab.open("session-x", role=role) as run:
        before = run.state
        for record in records(run):
            expected = VERDICTS[record["subject"]["ref"]]
            status = "inconclusive" if expected == "UNAVAILABLE" else "verified"
            result = lab.phase(run, "replay_evidence_record", digest=record["digest"])
            assert (result.data["status"], result.data["verdict"]) == (status, expected)
        assert lab.ledger.events()[-1]["outputs"] == {"replayed": record["digest"]}
        assert (run.state.phase, run.state.digests) == (before.phase, before.digests)
    lab.reach(CANDIDATE)


def test_a_replay_that_disagrees_or_finds_no_record_fails(at: At) -> None:
    lab = at("check_population")
    with lab.open(solver=lambda payload, timeout: SolverResult(Verdict.UNSAT, engine="z3")) as run:
        sat, unsat, _ = records(run)
        refused("verdict_mismatch", lab.phase, run, "replay_evidence_record", digest=sat["digest"])
        assert lab.ledger.events()[-1]["status"] == "failed"
        lab.phase(run, "replay_evidence_record", digest=unsat["digest"])
        refused("object_missing", lab.phase, run, "replay_evidence_record", digest="a" * 64)
        for other in (run.state.digests["units"], asset(run, "evidence")["packs"][0]["sha256"]):
            refused("object_missing", lab.phase, run, "replay_evidence_record", digest=other)
        for junk in ('"', "A" * 64, "a" * 63):
            refused("invalid_digest", lab.phase, run, "replay_evidence_record", digest=junk)


@pytest.mark.parametrize("role", ROLES)
def test_all_records_are_replayed_in_one_event(
    at: At, role: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "PACK_UNITS", 1)
    lab = at("check_population")
    with lab.open("session-x", role=role) as run:
        before, count_before = run.state, len(lab.ledger.events())
        result = lab.phase(run, "replay_evidence_records")
        (event,) = lab.ledger.events()[count_before:]
        assert (event["phase"], event["status"], event["action"]) == (
            "replay_evidence_records",
            "ok",
            "replay verified",
        )
        assert event["outputs"] == result.outputs
        assert result.outputs["replayed"] == before.digests["evidence"]
        assert run.store.get_asset(result.outputs["replay"]) == result.data
        assert (result.data["verified"], result.data["inconclusive"], result.data["failed"]) == (2, 1, 0)
        assert [item["unit_ref"] for item in result.data["unverified"]] == ["widget-3"]
        assert result.data["blocking"] is None and result.data["stopped"] is None
        assert (run.state.phase, run.state.digests) == (before.phase, before.digests)


def engineless(payload: str, timeout: float) -> SolverResult:
    """A solver that is not the contract's for widget-1, and says SAT of everything."""
    named = payload == claim_result(*CASES["widget-1"])["derivation"]["payload"]
    return SolverResult(Verdict.SAT, engine="fake" if named else "z3")


def test_a_failed_record_does_not_stop_the_batch(at: At) -> None:
    lab = at("check_population")
    right = fake_solver()

    def solver(payload: str, timeout: float) -> SolverResult:
        found = engineless(payload, timeout)
        return found if found.engine == "fake" else right(payload, timeout)

    with lab.open(solver=solver) as run:
        refused("engine_mismatch", lab.phase, run, "replay_evidence_records")
        report = run.store.get_asset(lab.ledger.events()[-1]["outputs"]["replay"])
        assert (report["verified"], report["inconclusive"], report["failed"]) == (1, 1, 1)
        assert report["stopped"] is None
        assert report["blocking"] == report["unverified"][0]


def test_the_batch_ends_at_the_first_contradiction_which_is_its_error(at: At) -> None:
    """At once: a process that dies later would take with it what only the end of the batch writes."""
    lab = at("check_population")
    asked: list[str] = []

    def solver(payload: str, timeout: float) -> SolverResult:
        asked.append(payload)
        return engineless(payload, timeout)  # widget-2, the second, is recorded UNSAT

    with lab.open(solver=solver) as run:
        refused("verdict_mismatch", lab.phase, run, "replay_evidence_records")
        event = lab.ledger.events()[-1]
        assert (event["status"], event["error"]["code"]) == ("failed", "verdict_mismatch")
        report = run.store.get_asset(event["outputs"]["replay"])
        assert (report["verified"], report["inconclusive"], report["failed"]) == (0, 0, 2)
        assert [(item["unit_ref"], item["detail"]) for item in report["unverified"]] == [
            ("widget-1", "engine_mismatch"),
            ("widget-2", "verdict_mismatch"),
        ]
        assert report["stopped"] == "verdict_mismatch" and len(asked) == 2


def test_a_contradiction_stops_the_batch_before_the_next_record(at: At) -> None:
    lab = at("check_population")
    asked: list[str] = []

    def solver(payload: str, timeout: float) -> SolverResult:
        asked.append(payload)
        return SolverResult(Verdict.UNSAT, engine="z3")  # widget-1 is recorded SAT

    with lab.open(solver=solver) as run:
        refused("verdict_mismatch", lab.phase, run, "replay_evidence_records")
    assert len(asked) == 1


def test_the_batch_reads_checked_packs(at: At) -> None:
    lab = at("check_population")
    with lab.open() as run:
        index = asset(run, "evidence")
        found = run.store.get_pack(index["packs"][0]["sha256"])
        found[0]["assumptions"] = ["added, and not sealed again"]
        index["packs"][0]["sha256"] = run.store.put_pack(map(canonical_json_bytes, found))
        forge(run, "check_population", evidence=run.store.put_asset(index))
        refused("seal_mismatch", lab.phase, run, "replay_evidence_records")


def test_a_batch_without_evidence_is_refused(at: At) -> None:
    lab = at("validate_population")
    with lab.open() as run:
        refused("evidence_missing", lab.phase, run, "replay_evidence_records")


def test_the_batch_lists_the_first_20_records_that_it_did_not_verify(tmp_path: Path) -> None:
    units = [f"unit-{n:02}" for n in range(21)]
    reader = patched(
        Reader,
        expected_units=lambda self, contract: pairs(units),
        decode=lambda self, path, contract: [
            row for unit in units for row in observations(*CASES["widget-3"], unit_ref=unit)
        ],
    )
    lab = publishable(tmp_path, freeze=False, second_reader=NO_SECOND)  # the reader invents the units
    lab.adapters["reader"] = reader
    lab.reach("check_population")
    with lab.open() as run:
        report = lab.phase(run, "replay_evidence_records").data
    assert report["inconclusive"] == 21
    assert [item["unit_ref"] for item in report["unverified"]] == units[:20]


@pytest.mark.parametrize(
    ("error", "stopped"),
    [
        (KeyboardInterrupt(), "interrupted"),
        (RuntimeError(), "internal"),
        (ValidationError("synthetic", code="object_corrupt"), "object_corrupt"),
        (PolicyDeniedError("synthetic", code="budget_exceeded"), "budget_exceeded"),
    ],
    ids=["interrupted", "internal", "corrupt", "budget"],
)
def test_a_batch_that_is_cut_short_says_what_stopped_it(
    at: At, monkeypatch: pytest.MonkeyPatch, error: BaseException, stopped: str
) -> None:
    lab = at("check_population")
    with lab.open() as run:
        monkeypatch.setattr(run.store, "get_pack_bytes", raising(error))
        with pytest.raises((BettongError, KeyboardInterrupt)):
            lab.phase(run, "replay_evidence_records")
        event = lab.ledger.events()[-1]
        assert event["error"]["code"] == stopped
        assert run.store.get_asset(event["outputs"]["replay"])["stopped"] == stopped


def test_check_reads_the_units_of_a_claim_only_where_it_has_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "PACK_UNITS", 1)
    lab = two_claims(tmp_path)  # each pack of one pair: read once for the frame and once for its claim
    lab.reach("compare_readers")
    with lab.open() as run:
        packs = run.store.get_asset(run.state.digests["units"])["packs"]
        read: list[str] = []
        get_pack = run.store.get_pack
        monkeypatch.setattr(run.store, "get_pack", lambda digest: read.append(digest) or get_pack(digest))
        lab.phase(run, "check_population")
    assert len(packs) == 3 and Counter(digest for digest in read if digest in packs) == dict.fromkeys(
        packs, 2
    )


@pytest.mark.parametrize("stored", [True, False], ids=["report stored", "report unwritable"])
def test_a_contradiction_that_the_batch_finds_stops_promote(
    ready: Lab, monkeypatch: pytest.MonkeyPatch, stored: bool
) -> None:
    with ready.open(solver=solver_with(Verdict.SAT, "widget-2")) as run:
        if not stored:
            unwritable = PreconditionError("synthetic", code="write_failed")
            monkeypatch.setattr(run.store, "put_asset", raising(unwritable))
        refused("verdict_mismatch", ready.phase, run, "replay_evidence_records")
        assert ready.ledger.events()[-1]["error"]["code"] == "verdict_mismatch"
    with ready.open() as run:
        refused("attestation_outdated", ready.phase, run, PROMOTE)
    assert published(ready) == {}


def test_records_of_an_earlier_edition_can_be_replayed(at: At) -> None:
    lab = at(PROMOTE)
    with lab.open() as run:
        address = records(run)[0]["digest"]
        lab.phase(run, "open_correction")
        assert lab.phase(run, "replay_evidence_record", digest=address).data["status"] == "verified"
        assert run.state.phase == "open_correction"
    lab.adapters["formatter"] = SECOND
    lab.reach(PROMOTE)


# Every claim is examined: a claim with no evidence record stops qualify, attest and promote, and publishes nothing.


def _gate_codes(error: BettongError) -> set[str]:
    """The codes that a gate refusal lists in its message, as "gates failed: a, b"."""
    return set(error.message.removeprefix("gates failed: ").split(", "))


def test_a_claim_the_reader_never_yields_stops_qualify_and_publishes_nothing(tmp_path: Path) -> None:
    lab = two_claims(tmp_path, examined=False)
    error = refused("not_qualified", lab.reach, "qualify_investigation")
    assert _gate_codes(error) == {"claim_coverage_below_minimum", "missing_units"}
    assert list(lab.publication_dir.iterdir()) == []


def test_a_claim_whose_only_record_is_unavailable_is_not_covered(tmp_path: Path) -> None:
    lab = two_claims(tmp_path, other_unit="widget-3")
    error = refused("not_qualified", lab.reach, "qualify_investigation")
    assert _gate_codes(error) == {"claim_coverage_below_minimum"}
    assert list(lab.publication_dir.iterdir()) == []


def test_another_maker_written_into_the_audit_is_refused(at: At) -> None:
    """made_by names the session of the evidence, and the claim digest leaves it out: the rebuild holds it."""
    lab = at(CANDIDATE)
    with lab.open() as run:
        audit = asset(run, "audit")
        actor = {**audit["made_by"]["actor"], "session_id": "session-other"}
        forged = {**audit, "made_by": {**audit["made_by"], "actor": actor}}
        forge(run, CANDIDATE, audit=run.store.put_asset(forged))
    with lab.open(**VERIFIER) as run:
        refused("audit_mismatch", lab.phase, run, ATTEST)


@pytest.mark.parametrize("after, phase", [("check_population", "build_audit_report"), (QUALIFY, CANDIDATE)])
def test_a_resealed_record_of_a_source_the_run_did_not_acquire_is_refused(
    at: At, after: str, phase: str
) -> None:
    lab = at(after)
    with lab.open() as run:
        index = asset(run, "evidence")
        found = run.store.get_pack(index["packs"][0]["sha256"])
        source = {**found[0]["source"], "sha256": "0" * 64}
        found[0] = seal_record({**{k: v for k, v in found[0].items() if k != "digest"}, "source": source})
        sha256 = run.store.put_pack(canonical_json_bytes(record) for record in found)
        packs = [{**index["packs"][0], "sha256": sha256}, *index["packs"][1:]]
        forged = {"evidence": run.store.put_asset({**index, "packs": packs})}
        if after == QUALIFY:  # an audit that lists the same packs, so only the source can tell
            forged["audit"] = run.store.put_asset({**asset(run, "audit"), "packs": packs})
        forge(run, after, **forged)
        error = refused("evidence_mismatch", lab.phase, run, phase)
        assert "did not acquire" in error.message


def test_two_covered_claims_promote(tmp_path: Path) -> None:
    lab = two_claims(tmp_path)
    lab.reach("promote_publication")
    assert len(list(lab.publication_dir.iterdir())) == 3  # the edition's json, evidence.csv and figure.svg


@pytest.mark.parametrize(
    ("stage", "target"),
    [
        pytest.param("build_publication_candidate", "attest_publication", id="attest"),
        pytest.param("attest_publication", "promote_publication", id="promote"),
    ],
)
def test_attest_and_promote_refuse_a_claim_whose_record_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, target: str
) -> None:
    """Attest and promote build the audit again from the evidence the state holds. With the record of the second
    claim dropped from that evidence, the rebuild counts its pair as missing and differs from the stored audit.
    """
    lab = two_claims(tmp_path)
    lab.reach(stage)
    load = pipeline._index

    def without_the_claim(run: Run, digest: str | None = None) -> Any:
        found = load(run, digest)
        return {**found, "packs": [pack for pack in found["packs"] if pack["claim_id"] != OTHER_CLAIM]}

    monkeypatch.setattr(pipeline, "_index", without_the_claim)
    refused("audit_mismatch", lab.reach, target)
    assert list(lab.publication_dir.iterdir()) == []


# The re-decider of engine lean or both also decides every replay (acceptance finding D1). The fake re-decider answers
# from a file that a test rewrites between phases; DECIDED is what it answers at first.

KINDS = ["smtlib", "exact", "lean-input"]
UNDECIDED = [
    "ERROR",
    "UNKNOWN",
    "TIMEOUT",
    "HANG",
]  # HANG sleeps past the timeout, so the bridge reports TIMEOUT


def derived_by(lab: Lab, kind: str) -> Lab:
    """Derive every claim by kind, and make the replay adapter answer for exact and lean-input payloads."""
    lab.adapters["checker"] = claiming(
        lambda result: {"derivation": {"kind": kind, "payload": result["derivation"]["payload"]}}
    )
    lab.adapters["replay"] = lambda record: Verdict(VERDICTS[record["subject"]["ref"]])
    return lab


def decisive_records(run: Run) -> dict[str, str]:
    """The digest of each decisive evidence record, by unit."""
    found = evidence(run)
    return {unit: found[unit]["digest"] for unit in ("widget-1", "widget-2")}


def replay_status(lab: Lab, run: Run, digest: str) -> dict[str, Any]:
    return lab.phase(run, "replay_evidence_record", digest=digest).data


@pytest.mark.parametrize("kind", KINDS)
def test_a_replay_also_runs_the_re_decider_and_each_failure_is_refused_or_inconclusive(
    tmp_path: Path, kind: str
) -> None:
    lab = derived_by(lean_lab(tmp_path, timeout=2), kind)
    lab.reach("check_population")
    with lab.open() as run:
        sat = decisive_records(run)["widget-1"]
        assert replay_status(lab, run, sat)["status"] == "verified"
    for verdict in UNDECIDED:
        answer(tmp_path, {**DECIDED, "widget-1": verdict})
        with lab.open() as run:
            assert replay_status(lab, run, sat)["status"] == "inconclusive", verdict
    answer(tmp_path, {**DECIDED, "widget-1": "UNSAT"})
    with lab.open() as run:
        refused("verdict_mismatch", lab.phase, run, "replay_evidence_record", digest=sat)
    answer(tmp_path, DECIDED)
    lean = lab.adapters["lean"]
    lab.adapters["lean"] = None
    with lab.open() as run:
        refused("second_method_missing", lab.phase, run, "replay_evidence_record", digest=sat)
    lab.adapters["lean"] = lean
    Path(lean.command[0]).unlink()
    with lab.open() as run:
        refused("redecider_missing", lab.phase, run, "replay_evidence_record", digest=sat)


def test_a_lean_input_record_under_engine_none_is_re_decided_at_replay(tmp_path: Path) -> None:
    command = write_redecider(tmp_path)
    solver = independent(command, engine="none", required=False)
    lab = derived_by(publishable(tmp_path, solver=solver), "lean-input")
    lab.adapters["lean"] = LeanBridge(command, 10, UnitLean())
    lab.reach("check_population")
    with lab.open() as run:
        sat = decisive_records(run)["widget-1"]
        assert replay_status(lab, run, sat)["status"] == "verified"
    answer(tmp_path, {**DECIDED, "widget-1": "UNSAT"})
    with lab.open() as run:
        refused("verdict_mismatch", lab.phase, run, "replay_evidence_record", digest=sat)


def test_a_record_made_under_the_lean_engine_is_re_decided_when_replayed_under_engine_none(
    tmp_path: Path,
) -> None:
    """A record of an earlier version, with a method:lean subclaim, still needs the re-decider once the contract's
    engine is none."""
    command = write_redecider(tmp_path)
    lab = publishable(tmp_path, freeze=False, solver=independent(command))
    lab.adapters["lean"] = LeanBridge(command, 10, UnitLean())
    lab.reach("check_population")
    with lab.open() as run:
        address = decisive_records(run)["widget-1"]
    contract = json.loads(lab.contract_path.read_text(encoding="utf-8"))
    contract["solver"] = independent(command, engine="none", required=False)
    lab.contract_path.write_text(json.dumps(contract), encoding="utf-8")
    lean = lab.adapters["lean"]
    lab.adapters["lean"] = None
    with lab.open() as run:
        refused("second_method_missing", lab.phase, run, "replay_evidence_record", digest=address)
    lab.adapters["lean"] = lean
    with lab.open() as run:
        assert replay_status(lab, run, address)["status"] == "verified"
    answer(tmp_path, {**DECIDED, "widget-1": "UNSAT"})
    with lab.open() as run:
        refused("verdict_mismatch", lab.phase, run, "replay_evidence_record", digest=address)


CAUSES = {
    "different-verdict": (lambda root: answer(root, {**DECIDED, "widget-1": "UNSAT"}), "verdict_mismatch"),
    "error": (lambda root: answer(root, {**DECIDED, "widget-1": "ERROR"}), "not_qualified"),
    "unknown": (lambda root: answer(root, {**DECIDED, "widget-1": "UNKNOWN"}), "not_qualified"),
    "timeout": (lambda root: answer(root, {**DECIDED, "widget-1": "TIMEOUT"}), "not_qualified"),
    "hang": (lambda root: answer(root, {**DECIDED, "widget-1": "HANG"}), "not_qualified"),
    "binary-missing": (lambda root: (root / "redecider").unlink(), "redecider_missing"),
    "no-re-decider": (lambda root: None, "second_method_missing"),
}


@pytest.mark.parametrize("stage", ["qualify_investigation", "attest_publication"])
@pytest.mark.parametrize("cause", list(CAUSES))
def test_a_failed_re_decision_stops_qualify_and_attest_and_publishes_nothing(
    tmp_path: Path, stage: str, cause: str
) -> None:
    change, code = CAUSES[cause]
    lab = lean_lab(tmp_path, timeout=2)
    lab.reach("check_population" if stage == "qualify_investigation" else "qualify_investigation")
    change(tmp_path)
    if cause == "no-re-decider":
        lab.adapters["lean"] = None
    error = refused(code, lab.reach, stage)
    if code == "not_qualified":
        assert "replay_inconclusive" in error.message
    assert list(lab.publication_dir.iterdir()) == []


def _claims_seen_by(lab: Lab) -> list[dict[str, Any]]:
    return lab.adapters["lean"].adapter.claims


def test_the_re_decider_gets_the_same_claim_at_the_audit_and_at_every_replay(tmp_path: Path) -> None:
    lab = lean_lab(tmp_path)
    checked: list[dict[str, Any]] = []

    def check(self: Any, claim_id: str, unit_ref: str, rows: Any, contract: dict[str, Any]) -> dict[str, Any]:
        result = Checker.check(self, claim_id, unit_ref, rows, contract)
        checked.append(result)
        return result

    lab.adapters["checker"] = patched(Checker, check=check)
    lab.reach("check_population")
    audit = {claim["unit_ref"]: claim for claim in _claims_seen_by(lab)}
    assert set(audit) == {"widget-1", "widget-2"}
    for unit, claim in audit.items():
        result = next(item for item in checked if item["unit_ref"] == unit)
        # The published value is the one Bettong read from the source, not one the checker states.
        said = {"reported": {"published.mean": format_rational(parse_rational(CASES[unit][0]))}}
        assert claim == {key: value for key, value in result.items() if key != "population"} | said
    replayed = len(_claims_seen_by(lab))
    with lab.open() as run:
        for digest in decisive_records(run).values():
            assert replay_status(lab, run, digest)["status"] == "verified"
    seen = _claims_seen_by(lab)[replayed:]
    assert [claim["unit_ref"] for claim in seen] == ["widget-1", "widget-2"]
    for claim in seen:
        assert claim == audit[claim["unit_ref"]]


def _calls(lab: Lab) -> int:
    with lab.open() as run:
        return run.usage.solver_calls


@pytest.mark.parametrize(("engine", "times"), [("none", 1), ("lean", 2)])
def test_solver_calls_double_with_lean_and_are_plain_otherwise(
    tmp_path: Path, engine: str, times: int
) -> None:
    """The plain numbers for two decidable units and two golden units are audit 2, qualify 4, attest 4 and each
    replay 2. Lean spends twice each."""
    lab = lean_lab(tmp_path) if engine == "lean" else publishable(tmp_path)

    def spent(stage: str) -> int:
        before = _calls(lab)
        lab.reach(stage)
        return _calls(lab) - before

    audit = spent("build_audit_report")
    qualify = spent("qualify_investigation")
    lab.reach("build_publication_candidate")
    attest = spent("attest_publication")
    with lab.open() as run:
        decisive = list(decisive_records(run).values())
        before = run.usage.solver_calls
        for digest in decisive:
            replay_status(lab, run, digest)
        replay = run.usage.solver_calls - before
    assert (audit, qualify, attest, replay) == (2 * times, 4 * times, 4 * times, 2 * times)
    assert audit + qualify + attest == 10 * times  # the guide's full pass, 3·D + 2·G
    assert spent("promote_publication") == 0
    with lab.open() as run:
        assert run.state.phase == "promote_publication"


# Guards of the packs: each of these passes unnoticed without the check it names


@pytest.mark.parametrize(
    ("last", "phase"),
    [
        ("validate_population", "compare_readers"),
        ("compare_readers", "check_population"),
        ("check_population", "build_audit_report"),
        (CANDIDATE, ATTEST),
        (ATTEST, PROMOTE),
    ],
)
@pytest.mark.parametrize("how", ["changed", "gone"])
def test_a_frame_that_is_damaged_or_gone_is_refused(at: At, last: str, phase: str, how: str) -> None:
    """The frame's file is what names the missing units: the state's digest alone names nothing."""
    lab = at(last)
    with lab.open(**(VERIFIER if phase == ATTEST else {})) as run:
        path = lab.data_root / "assets" / f"{run.state.digests['frame']}.json"
        damage(path) if how == "changed" else path.unlink()
        refused("object_corrupt" if how == "changed" else "object_missing", lab.phase, run, phase)


@pytest.mark.parametrize(
    "change",
    [
        {"subclaims": [{"id": "x", "verdict": "MAYBE", "detail": ""}]},
        {"subclaims": [{"id": "x", "detail": ""}]},
        {"subclaims": [{"id": "", "verdict": "SAT", "detail": ""}]},
    ],
    ids=["unknown verdict", "no verdict", "empty id"],
)
def test_a_malformed_claim_reaches_no_second_method(at: At, change: Changes) -> None:
    lab = at("compare_readers")
    solver = fake_solver()
    with lab.open(solver=solver, checker=claiming(lambda result: change)) as run:
        refused("schema_invalid", lab.phase, run, "check_population")
        assert (solver.calls, run.usage.solver_calls) == ([], 0)


@pytest.mark.parametrize(
    ("found", "expected"),
    [
        ("nothing", set()),
        ("golden", {"golden_regression"}),
        ("unit", {"missing_units", "claim_coverage_below_minimum"}),
        ("coverage", {"claim_coverage_below_minimum"}),
    ],
)
def test_a_budget_that_runs_out_while_the_gate_counts_hides_no_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: str, expected: set[str]
) -> None:
    changes = {
        "golden": {"regression": golden_regression("SAT")},
        "coverage": promotion(min_coverage="1"),  # widget-3 has no mean
        "unit": {"second": {"units": [*CASES, "widget-9"]}},
    }.get(found, {})
    lab = publishable(tmp_path, **changes)
    if found == "unit":
        lab.adapters["reader"] = patched(
            Reader, expected_units=lambda self, contract: pairs([*CASES, "widget-9"])
        )
    lab.reach("build_audit_report")
    clock, controls = Clock(), pipeline.run_negative_controls
    monkeypatch.setattr(time, "monotonic", clock)
    monkeypatch.setattr(pipeline, "run_negative_controls", clock.slow(10**6, controls))
    with lab.open() as run:
        if expected:  # what needs no pack to be judged stays a finding
            refused("not_qualified", lab.phase, run, QUALIFY)
            results = run.store.get_asset(lab.ledger.events()[-1]["outputs"]["qualification"])
            assert {failure["code"] for failure in results["failures"]} == expected | {"budget_exceeded"}
        else:
            error = refused("budget_exceeded", lab.phase, run, QUALIFY)
            assert isinstance(error, PolicyDeniedError)


@pytest.mark.parametrize("how", ["changed", "gone"])
def test_a_pack_damaged_between_the_audit_and_the_gate_is_no_gate_failure(
    at: At, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    lab = at("build_audit_report")
    controls = pipeline.run_negative_controls
    with lab.open() as run:
        sha256 = asset(run, "evidence")["packs"][0]["sha256"]
        path = lab.data_root / "assets" / f"{sha256}.jsonl"

        def damaging(*args: Any, **options: Any) -> Any:
            damage(path) if how == "changed" else path.unlink()
            return controls(*args, **options)

        monkeypatch.setattr(pipeline, "run_negative_controls", damaging)
        code = "object_corrupt" if how == "changed" else "object_missing"
        refused(code, lab.phase, run, QUALIFY)
        assert "qualification" not in lab.ledger.events()[-1]["outputs"]


@pytest.mark.parametrize("when", ["before", "inside"])
@pytest.mark.parametrize("expected", ["budget_exceeded", "evidence_mismatch", "verdict_mismatch"])
def test_completed_pack_failure_survives_expiry_before_first_replay(
    at: At, monkeypatch: pytest.MonkeyPatch, expected: str, when: str
) -> None:
    lab = at("build_audit_report")
    real = pipeline.checked_packs

    def finished(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("need") != "replay":
            yield from real(*args, **kwargs)
            return
        failure = ValidationError("already checked", code="evidence_mismatch")
        first = {"subject": {"ref": "sample"}, "digest": "0" * 64, "verdict": "SAT", "with_late": "SAT"}
        items: list[Any] = [first]
        if expected != "budget_exceeded":
            items.append(("later", "1" * 64, "SAT", failure))
        if expected == "verdict_mismatch":
            mismatch = ValidationError("contradiction", code="verdict_mismatch")
            items.append(("last", "2" * 64, "SAT", mismatch))
        if when == "before":
            monkeypatch.setattr(pipeline, "_time_left", lambda _: exhausted())
        yield {"claim_id": "mean"}, items

    def exhausted() -> None:
        raise PolicyDeniedError("expired", code="budget_exceeded")

    monkeypatch.setattr(pipeline, "checked_packs", finished)

    def deferred(*args: Any, **kwargs: Any) -> None:
        if when == "before":
            pytest.fail("replay started after expiry")
        exhausted()

    monkeypatch.setattr(pipeline, "_replay", deferred)
    with lab.open() as run:
        refused(expected, lab.phase, run, QUALIFY)
        assert lab.ledger.events()[-1]["error"]["code"] == expected


def test_a_replay_found_inconclusive_before_the_budget_runs_out_stays_a_finding(
    at: At, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = at("build_audit_report")
    clock, controls, right = Clock(), pipeline.run_negative_controls, fake_solver()
    judged: list[bool] = []  # the controls have run, so what follows is the gate and its replays

    def solver(payload: str, timeout: float) -> SolverResult:
        if not judged:
            return right(payload, timeout)
        clock.now += 10**6
        return SolverResult(Verdict.UNKNOWN, engine="z3")

    monkeypatch.setattr(time, "monotonic", clock)
    monkeypatch.setattr(
        pipeline,
        "run_negative_controls",
        lambda *args, **options: judged.append(True) or controls(*args, **options),
    )
    with lab.open(solver=solver) as run:
        refused("not_qualified", lab.phase, run, QUALIFY)
        results = run.store.get_asset(lab.ledger.events()[-1]["outputs"]["qualification"])
        codes = {failure["code"] for failure in results["failures"]}
        assert codes == {"replay_inconclusive", "budget_exceeded"}


def test_an_attestation_by_the_session_that_made_the_evidence_does_not_promote(
    at: At, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = at("check_population")
    with lab.open() as run:
        index = asset(run, "evidence")
        index["made_by"]["actor"]["session_id"] = VERIFIER["session"]  # no event has it in another role
        forge(run, "check_population", evidence=run.store.put_asset(index))
    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "_maker_session", lambda run: "nobody")  # as if attest had let it
        lab.reach(ATTEST)
    with lab.open() as run:
        refused("same_session", lab.phase, run, PROMOTE)
    assert published(lab) == {}


def test_a_candidate_is_built_from_the_packs_of_the_audit(at: At) -> None:
    lab = at(QUALIFY)
    with lab.open() as run:
        audit = asset(run, "audit")
        audit["packs"][0]["sha256"] = "0" * 64
        forge(run, QUALIFY, audit=run.store.put_asset(audit))
        refused("evidence_mismatch", lab.phase, run, CANDIDATE)


@pytest.mark.parametrize(
    ("name", "change"),
    [
        ("units", lambda packs: packs[1:]),
        ("observations", lambda packs: packs[1:]),
        ("observations", lambda packs: [packs[0], *packs[2:]]),
        ("observations", lambda packs: [packs[0], *packs]),
    ],
    ids=["units pack lost", "first rows lost", "middle rows lost", "rows twice"],
)
def test_check_refuses_an_index_that_does_not_give_every_unit_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, change: Callable[[list[Any]], list[Any]]
) -> None:
    monkeypatch.setattr(pipeline, "PACK_UNITS", 1)
    lab = publishable(tmp_path)
    lab.reach("compare_readers")
    with lab.open() as run:
        judged = dict(run.state.digests)
        index = asset(run, name)
        index["packs"] = change(index["packs"])
        if name == "units":
            forge(run, "compare_readers", units=run.store.put_asset(index))
        else:  # units and frame stay as they were judged from all the rows
            forge(run, "decode_population", observations=run.store.put_asset(index))
            forge(run, "validate_population", units=judged["units"], frame=judged["frame"])
            forge(run, "compare_readers", second=judged["second"])
        refused("frame_mismatch", lab.phase, run, "check_population")


def test_an_index_of_units_that_names_no_claim_leaves_nothing_unchecked(at: At) -> None:
    lab = at("compare_readers")
    with lab.open() as run:
        units = asset(run, "units")
        forge(run, "compare_readers", units=run.store.put_asset({**units, "expected": {}}))
        data = lab.phase(run, "check_population").data
        assert sum(data["verdicts"].values()) == len(records(run)) == 3


def test_replay_by_digest_looks_past_an_index_that_cannot_be_read(at: At) -> None:
    lab = at("check_population")
    with lab.open() as run:
        address = records(run)[0]["digest"]
    changed = claiming(lambda result: {"assumptions": ["checked again"]})
    with lab.open(checker=changed) as run:
        lab.phase(run, "check_population")
        path = lab.data_root / "assets" / f"{run.state.digests['evidence']}.json"
        damage(path)  # the newest index, which is searched first
        assert lab.phase(run, "replay_evidence_record", digest=address).data["status"] == "verified"
        refused("object_corrupt", lab.phase, run, "replay_evidence_record", digest="a" * 64)


@pytest.mark.parametrize("how", ["changed", "gone"])
def test_replay_by_digest_looks_past_a_pack_that_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.setattr(pipeline, "PACK_UNITS", 1)
    lab = publishable(tmp_path)
    lab.reach("check_population")
    with lab.open() as run:
        first, second, _ = [record["digest"] for record in records(run)]
        sha256 = asset(run, "evidence")["packs"][0]["sha256"]
        path = lab.data_root / "assets" / f"{sha256}.jsonl"
        damage(path) if how == "changed" else path.unlink()
        assert lab.phase(run, "replay_evidence_record", digest=second).data["status"] == "verified"
        code = "object_corrupt" if how == "changed" else "object_missing"
        refused(code, lab.phase, run, "replay_evidence_record", digest=first)
        # Not "no evidence holds it": what could not be read may.
        error = refused(code, lab.phase, run, "replay_evidence_record", digest="a" * 64)
        assert sha256 in error.message


def test_an_evidence_asset_that_is_no_object_is_named(at: At) -> None:
    lab = at("check_population")
    with lab.open() as run:
        forge(run, "check_population", evidence=run.store.put_asset(["not an object"]))
        refused("evidence_mismatch", lab.phase, run, "replay_evidence_record", digest="a" * 64)


@pytest.mark.parametrize(
    "change",
    [
        lambda index: index.pop("made_by"),
        lambda index: index.pop("observations"),
        lambda index: index.update(packs=None),
        lambda index: index["packs"][0].pop("sha256"),
    ],
    ids=["no made_by", "no observations", "packs null", "no sha256"],
)
def test_an_evidence_asset_that_is_no_index_is_named(at: At, change: Callable[[Any], Any]) -> None:
    lab = at("check_population")
    with lab.open() as run:
        index = asset(run, "evidence")
        change(index)
        forge(run, "check_population", evidence=run.store.put_asset(index))
        refused("evidence_mismatch", lab.phase, run, "build_audit_report")
        refused("evidence_mismatch", lab.phase, run, "replay_evidence_record", digest="a" * 64)


MEAN_AS_ROWS = {
    "id": "mean",
    "description": "Published mean is the mean of the readings.",
    "population_id": "widgets",
    "check": "linear",
    "expect": {"readings": {"unstated": "synthetic"}},
    "readings": [
        {
            "id": "plain",
            "description": "plain",
            "uses": {
                "published.mean": {"radius": {"constant": "0"}},
                "readings.reading": {"radius": {"constant": "0"}},
            },
            "unknowns": {},
            "equations": [
                {"left": [{"field": "published.mean"}], "is": "=", "right": [{"mean": "readings.reading"}]}
            ],
        }
    ],
}


@pytest.mark.parametrize("changes", [{}, {"claims": [MEAN_AS_ROWS]}], ids=["lab", "linear"])
def test_qualification_compares_the_rows_with_the_packs_of_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]
) -> None:
    """A record built from other rows than the run read, consistent in itself, is refused."""
    claim_rows = pipeline._claim_rows

    def shortened(*args: Any) -> Any:
        found = claim_rows(*args)
        found["readings"] = found["readings"][:-1]  # and everything after it derived from what is left
        return found

    # The second reader leaves every unit open, so that qualification is what meets the other rows.
    said = {"mean": dict.fromkeys(CASES, "UNKNOWN")}
    lab = publishable(tmp_path, second={"units": list(CASES), "verdicts": said}, **changes)
    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "_claim_rows", shortened)
        lab.reach("build_audit_report")
    refused("evidence_mismatch", lab.reach, "qualify_investigation")


def test_a_verdict_that_was_not_confirmed_word_for_word_is_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a replay kit counts them: the records that rest on a solver's word, whatever deciding again found."""
    replayed = pipeline._replayed

    def timed_out_again(*args: Any, **options: Any) -> Any:
        for *item, replay in replayed(*args, **options):
            yield (*item, lambda replay=replay: replace(replay(), unproven=True))

    monkeypatch.setattr(pipeline, "_replayed", timed_out_again)
    lab = publishable(tmp_path, claims=[MEAN_AS_ROWS])
    lab.reach("qualify_investigation")
    with lab.open() as run:
        assert asset(run, "qualification")["unproven"] == {"mean": 3}


def test_a_falsifier_may_compare_again_and_a_disagreement_then_blocks_promotion(at: At) -> None:
    lab = at(ATTEST)
    with amiss(lab, skip=["widget-2"]), lab.open("session-3", role="falsifier") as run:
        refused("readers_disagree", lab.phase, run, "compare_readers")
    with lab.open() as run:
        refused("attestation_outdated", lab.phase, run, PROMOTE)
    assert published(lab) == {}


@pytest.mark.parametrize(("last", "phase"), [("validate_population", "compare_readers"), (CANDIDATE, ATTEST)])
def test_a_second_reader_that_changes_a_raw_file_is_refused(at: At, last: str, phase: str) -> None:
    lab = at(last)
    with lab.open(**(VERIFIER if phase == ATTEST else {})) as run:
        raw = run.store.raw_path(asset(run, "sources")[0]["sha256"])
        with amiss(lab, damage=str(raw)):
            refused("object_corrupt", lab.phase, run, phase)


@pytest.mark.parametrize(("module", "name"), [(second, "_sorted_output"), (pipeline, "compare_rows")])
def test_the_budget_may_run_out_while_the_second_reader_is_read(
    at: At, monkeypatch: pytest.MonkeyPatch, module: Any, name: str
) -> None:
    lab = at("validate_population")
    real = getattr(module, name)
    with lab.open() as run:

        def late(*args: Any) -> Any:
            run.usage.runtime_seconds = run.policy.max_runtime_seconds
            return real(*args)

        monkeypatch.setattr(module, name, late)
        error = refused("budget_exceeded", lab.phase, run, "compare_readers")
    assert "second reader" in error.message


@pytest.mark.parametrize("change", ["rewritten", "another on PATH"])
def test_the_second_readers_program_must_be_the_one_that_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    tools, shadow, started = tmp_path / "tools", tmp_path / "shadow", tmp_path / "started"
    root = tmp_path / "lab"
    for folder in (tools, shadow, root):
        folder.mkdir()
    wrapper = f'#!/bin/sh\nexec "{sys.executable}" "$@"\n'
    (tools / "interpret").write_text(wrapper, encoding="utf-8")
    (tools / "interpret").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shadow}{os.pathsep}{tools}{os.pathsep}{os.environ['PATH']}")
    program = second_reader(root, units=list(CASES))
    program["command"][0] = "interpret"
    lab = publishable(root, second_reader=program)
    lab.reach(CANDIDATE)
    assert saved_state(lab)["digests"]["second_reader_program"] == sha256_hex(wrapper.encode())

    target = (tools if change == "rewritten" else shadow) / "interpret"
    target.write_text(f'#!/bin/sh\necho >> "{started}"\n' + wrapper, encoding="utf-8")
    target.chmod(0o755)
    with lab.open(**VERIFIER) as run:
        refused("command_changed", lab.phase, run, ATTEST)
        assert "attestation" not in run.state.digests
    assert not started.exists()
