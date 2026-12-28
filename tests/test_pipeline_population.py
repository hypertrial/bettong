"""The pipeline from freeze_contract to check_population.

The lab is in lab.py. Only the clean run uses the
real Z3, and it must fail, not skip, when Z3 is missing.
"""

import json
import os
import time
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from lab import (
    CASES,
    FEED_URL,
    NO_SECOND,
    SOURCES,
    UNITS,
    VERDICTS,
    Checker,
    Clock,
    Killed,
    Lab,
    Reader,
    Rows,
    Scripted,
    asset,
    budgets,
    claiming,
    evidence,
    fake_solver,
    independent,
    kill_at,
    missing_pairs,
    pairs,
    patched,
    raising,
    reading,
    refused,
    registry,
    remembered_events,
    saved,
    sealed,
    second_reader,
    source_bytes,
    sourced,
    stored_rows,
    write_json,
)

from bettong import pipeline
from bettong.canonical import sha256_hex
from bettong.contracts import contract_content_sha256, load_contract
from bettong.errors import BettongError, BlockedError, PolicyDeniedError, PreconditionError, ValidationError
from bettong.evidence import check_evidence
from bettong.leanbridge import LeanBridge
from bettong.ledger import ROLES, Actor, Ledger, RunState
from bettong.pipeline import PHASES, Run
from bettong.solver import SolverResult, Verdict, run_solver
from bettong.store import Store
from bettong.testing import (
    StubResponse,
    StubTransport,
    claim_result,
    exploratory_contract,
    frozen_contract,
)

HERE = [
    "register_sources",
    "acquire_sources",
    "decode_population",
    "validate_population",
    "compare_readers",
    "check_population",
]
# The digest that each phase adds to the state.
OUTPUT = dict(zip(HERE, ["registry", "sources", "observations", "units", "second", "evidence"], strict=True))
SECRET = "hunter2 is the token"


@pytest.fixture(scope="module", autouse=True)
def quick_ledger() -> Iterator[None]:
    with remembered_events():
        yield


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def verdicts(run: Run) -> dict[str, str]:
    return {unit: record["verdict"] for unit, record in evidence(run).items()}


def methods(record: dict[str, Any]) -> dict[str, str]:
    """The verdict of each method that decided a record."""
    return {
        item["id"].removeprefix("method:"): item["verdict"]
        for item in record["subclaims"]
        if item["id"].startswith("method:")
    }


def checked(lab: Lab, **changes: Any) -> dict[str, str]:
    """The verdicts of a whole run with some adapters replaced."""
    with lab.open(**changes) as run:
        lab.advance(run, "check_population")
        return verdicts(run)


# Clean run


def test_phases_and_roles_are_those_of_the_spec() -> None:
    operator = ("operator",)
    assert list(PHASES.items()) == [
        ("freeze_contract", operator),
        *((name, ("operator", "falsifier") if name == "compare_readers" else operator) for name in HERE),
        ("build_audit_report", operator),
        ("qualify_investigation", ("operator", "falsifier")),
        ("review_contradictions", ("falsifier",)),
        ("build_publication_candidate", operator),
        ("attest_publication", ("verifier",)),
        ("promote_publication", ("operator", "verifier")),
    ]


def test_clean_run_with_the_real_solver(lab: Lab) -> None:
    with lab.open(solver=run_solver) as run:
        results = [lab.phase(run, name) for name in HERE]
        events = lab.ledger.events()
        records = evidence(run)
        assert verdicts(run) == VERDICTS
        assert asset(run, "units")["expected"] == {"mean": len(UNITS)}
        assert missing_pairs(run) == [["mean", "widget-4"]]
        assert asset(run, "frame") == [["mean", unit] for unit in UNITS]
        assert [(s["id"], s["url"]) for s in asset(run, "sources")] == [
            ("archive", "local:archive"),
            ("feed", FEED_URL),
        ]
        sources = {source["id"]: source["sha256"] for source in asset(run, "sources")}
        sizes = [run.store.raw_path(sources[name]).stat().st_size for name in SOURCES]
        assert run.usage.to_dict() == {
            "total_bytes": sum(sizes),
            "objects": 2,
            "solver_calls": 2,
            "runtime_seconds": run.usage.runtime_seconds,
        }
        assert run.usage.runtime_seconds >= 1
        state = saved(run)

    assert [(event["phase"], event["status"], event["error"]) for event in events] == [
        (name, "ok", None) for name in ["freeze_contract", *HERE[:-1], "results_started", HERE[-1]]
    ]
    sha256 = contract_content_sha256(load_contract(lab.contract_path))
    known = {"contract": sha256}
    marker = events[-2]
    assert marker["inputs"] == known
    for result, event in zip(results, [*events[1:-2], events[-1]], strict=True):
        if result.phase == "check_population":
            known["results_started"] = marker["hash"]
        assert result.phase == event["phase"]
        also = {"validate_population": ["frame"], "compare_readers": ["second_reader_program"]}.get(
            result.phase, []
        )
        assert result.outputs == event["outputs"]
        assert list(result.outputs) == [OUTPUT[result.phase], *also]
        assert event["inputs"] == known  # each phase names everything it builds on
        known |= result.outputs
    assert state["digests"] == {name: digest for name, digest in known.items() if name != "contract"}
    assert (state["phase"], state["contract_content_sha256"]) == ("check_population", sha256)
    assert state["ledger_head"] == lab.ledger.head()
    lab.ledger.verify(state["ledger_head"])

    for unit, record in records.items():
        check_evidence(record)
        assert record["contract"]["content_sha256"] == sha256
        assert record["source"]["sha256"] == sources["archive" if unit == "widget-3" else "feed"]
    made_by = asset(run, "evidence")["made_by"]
    assert (made_by["git_revision"], made_by["actor"]["session_id"]) == ("synthetic-revision", "session-1")
    assert methods(records["widget-1"]) == {"checker": "SAT", "solver": "SAT"}
    assert methods(records["widget-2"]) == {"checker": "UNSAT", "solver": "UNSAT"}
    assert records["widget-3"]["reported"] == {"published.mean": None}  # unavailable, never zero


def test_exploratory_run_needs_no_freeze_and_is_tagged(tmp_path: Path) -> None:
    lab = Lab(tmp_path, freeze=False)
    assert checked(lab) == VERDICTS
    events = lab.ledger.events()
    assert [event["phase"] for event in events] == [*HERE[:-1], "results_started", HERE[-1]]
    assert all("exploratory" in event["action"] for event in events)


# Freeze


def test_freeze_stamps_in_place_once(tmp_path: Path) -> None:
    lab = Lab(tmp_path, freeze=False)
    draft = json.loads(lab.contract_path.read_text())
    result = lab.freeze()
    contract = load_contract(lab.contract_path)
    sha256 = contract_content_sha256(contract)
    assert contract == {**draft, "mode": "frozen", "content_sha256": sha256}
    assert result.outputs == {"contract": sha256}
    before = lab.contract_path.read_bytes(), lab.ledger.path.read_bytes()
    assert lab.freeze().outputs == result.outputs
    assert (lab.contract_path.read_bytes(), lab.ledger.path.read_bytes()) == before
    (event,) = lab.ledger.events()
    assert (event["phase"], event["status"]) == ("freeze_contract", "ok")
    assert event["outputs"] == {"contract": sha256}


@pytest.mark.parametrize("empty", [True, False], ids=["empty ledger", "ledger with an event"])
def test_a_freeze_that_another_event_overtakes_is_refused_and_freezes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty: bool
) -> None:
    lab, actor = Lab(tmp_path, freeze=False), Actor("operator", "agent-operator", "session-freeze")
    if not empty:
        earlier = {"investigation": "synthetic-widgets", "phase": "init", "action": "init", "status": "ok"}
        lab.ledger.append({**earlier, "actor": Actor("operator", "agent-other", "session-other").to_dict()})
    before = lab.contract_path.read_bytes()
    raced: list[bool] = []
    real_append = pipeline._append

    def overtaken(ledger: Ledger, *args: Any, **options: Any) -> Any:
        if not raced:  # another session freezes a different content of the same version, first
            raced.append(True)
            rival = lab.contract_path.with_name("rival.json")
            rival.write_bytes(before.replace(b"?", b"??", 1))
            pipeline.freeze_contract(rival, ledger=ledger, actor=actor)
        return real_append(ledger, *args, **options)

    monkeypatch.setattr(pipeline, "_append", overtaken)
    error = refused(
        "ledger_moved", pipeline.freeze_contract, lab.contract_path, ledger=lab.ledger, actor=actor
    )
    assert error.retryable
    assert lab.contract_path.read_bytes() == before
    assert [e["status"] for e in lab.ledger.events() if e["phase"] == "freeze_contract"] == ["ok", "failed"]
    refused("contract_version_frozen", lab.freeze)


def _claims_with_a_second() -> list[dict[str, Any]]:
    (mean,) = exploratory_contract()["claims"]
    return [mean, {**mean, "id": "other", "description": "The unit without readings."}]


@pytest.mark.parametrize("mode", ["exploratory", "prospective"])
def test_freeze_refuses_a_draft_that_leaves_a_claim_out_of_regression_and_touches_nothing(
    tmp_path: Path, mode: str
) -> None:
    lab = Lab(tmp_path, freeze=False, claims=_claims_with_a_second(), mode=mode)
    before = [path.read_bytes() if path.exists() else None for path in (lab.contract_path, lab.ledger.path)]
    refused("contract_invalid", lab.freeze)
    assert [
        path.read_bytes() if path.exists() else None for path in (lab.contract_path, lab.ledger.path)
    ] == before
    assert not lab.ledger.path.exists()


def test_freeze_of_a_file_sealed_by_hand_adds_only_the_event(tmp_path: Path) -> None:
    lab = Lab(tmp_path, freeze=False)
    write_json(lab.contract_path, sealed(tmp_path, second_reader=second_reader(tmp_path)))
    before = lab.contract_path.read_bytes()
    with lab.open() as run:
        refused("phase_out_of_order", lab.phase, run, "register_sources")
    lab.freeze()
    assert lab.contract_path.read_bytes() == before
    assert checked(lab) == VERDICTS


EDITED = {"question": "An edited question?"}


def test_status_distinguishes_a_new_stamp_from_an_unfrozen_version(lab: Lab) -> None:
    write_json(lab.contract_path, sealed(lab.root, second_reader=second_reader(lab.root), **EDITED))
    with lab.open() as run:
        status = run.status()
        assert status.next_step == "restore_contract"
        assert status.missing == ("contract_version_frozen",)


@pytest.mark.parametrize(
    ("edited", "code"),
    [
        (lambda root, program: {**sealed(root, second_reader=program), **EDITED}, "contract_drift"),
        (lambda root, program: sealed(root, second_reader=program, **EDITED), "contract_version_frozen"),
        (
            lambda root, program: sealed(root, mode="exploratory", second_reader=program, **EDITED),
            "contract_version_frozen",
        ),
    ],
    ids=["old stamp", "new stamp", "exploratory again"],
)
def test_edited_frozen_contract_is_refused(
    lab: Lab, edited: Callable[[Path, dict[str, Any]], dict[str, Any]], code: str
) -> None:
    write_json(lab.contract_path, edited(lab.root, second_reader(lab.root)))
    before = lab.contract_path.read_bytes()
    error = refused(code, lab.freeze)
    assert lab.contract_path.read_bytes() == before
    first, last = lab.ledger.events()
    assert (last["status"], last["error"], last["outputs"]) == ("failed", error.to_dict(), {})
    assert first["status"] == "ok"


@pytest.mark.parametrize("version", [1, 2, 3])
def test_prospective_needs_the_version_before_it(lab: Lab, version: int) -> None:
    changes = {"mode": "prospective", "version": version, "second_reader": second_reader(lab.root)}
    write_json(lab.contract_path, sourced(lab.root, exploratory_contract(**changes)))
    if version == 2:
        lab.freeze()
        assert load_contract(lab.contract_path) == sealed(lab.root, **changes)
    else:
        refused("previous_version_not_frozen", lab.freeze)
        assert "content_sha256" not in json.loads(lab.contract_path.read_text())


def test_a_failed_freeze_of_the_version_before_does_not_count(tmp_path: Path) -> None:
    lab = Lab(tmp_path, freeze=False)
    refused("role_not_allowed", lab.freeze, "verifier")
    program = second_reader(tmp_path)
    changes = {"mode": "prospective", "version": 2, "second_reader": program}
    write_json(lab.contract_path, sourced(tmp_path, exploratory_contract(**changes)))
    refused("previous_version_not_frozen", lab.freeze)


# Order, roles and trust in the state and the ledger


def test_every_phase_out_of_order(lab: Lab) -> None:
    with lab.open() as run:
        for done, name in enumerate(HERE):
            for later in HERE[done + 1 :]:
                before = run.state.digests
                error = refused("phase_out_of_order", lab.phase, run, later)
                assert isinstance(error, PreconditionError)
                assert run.state.digests == before
            lab.phase(run, name)
        assert verdicts(run) == VERDICTS


def test_every_wrong_role(tmp_path: Path) -> None:
    lab = Lab(tmp_path, freeze=False)
    wrong = [role for role in ROLES if role != "operator"]
    for role in wrong:
        assert isinstance(refused("role_not_allowed", lab.freeze, role), PolicyDeniedError)
    lab.freeze()
    with lab.open() as run:
        operator = run.actor
        for name in HERE:
            for role in set(wrong) - set(PHASES[name]):
                run.actor = Actor(role, "agent-other", "session-other")
                refused("role_not_allowed", lab.phase, run, name)
                assert lab.ledger.events()[-1]["actor"] == run.actor.to_dict()
            run.actor = operator
            lab.phase(run, name)


def version(lab: Lab, number: int, **changes: Any) -> dict[str, Any]:
    """An exploratory contract of this version, to be frozen in lab."""
    made = exploratory_contract(version=number, second_reader=second_reader(lab.root), **changes)
    return sourced(lab.root, made)


def test_a_new_contract_version_starts_clean(lab: Lab) -> None:
    frozen = lab.contract_path.read_bytes()
    checked(lab)
    write_json(lab.contract_path, version(lab, 2, **EDITED))
    lab.freeze()
    with lab.open() as run:
        assert (run.state.phase, run.state.digests) == ("", {})
        assert not any(run.usage.to_dict().values())
        refused("phase_out_of_order", lab.phase, run, "acquire_sources")
        lab.phase(run, "register_sources")
    lab.contract_path.write_bytes(frozen)
    with lab.open() as run:
        assert verdicts(run) == VERDICTS


@pytest.mark.parametrize("version", [1, 2])
def test_a_contract_the_ledger_did_not_freeze_is_refused(lab: Lab, version: int) -> None:
    write_json(lab.contract_path, frozen_contract(version=version, **EDITED))
    with lab.open() as run:
        refused("phase_out_of_order", lab.phase, run, "register_sources")


def test_a_contract_edited_under_its_stamp_does_not_open(lab: Lab) -> None:
    write_json(lab.contract_path, {**load_contract(lab.contract_path), **EDITED})
    refused("contract_drift", lab.open)


@pytest.mark.parametrize("change", ["swap", "drop"])
@pytest.mark.parametrize("name", [*(OUTPUT[phase] for phase in HERE[:-1]), "frame"])
def test_a_hand_edited_state_is_refused(lab: Lab, name: str, change: str) -> None:
    with lab.open() as run:
        lab.advance(run, "compare_readers")
        state = saved(run)
        other = run.store.put_asset([])  # a digest that the store does hold
    if change == "swap":
        state["digests"][name] = other
    else:
        del state["digests"][name]
    write_json(run.state_path, state)
    with lab.open() as run:
        refused("phase_out_of_order", lab.phase, run, "check_population")


def test_a_state_from_another_contract_is_refused(lab: Lab) -> None:
    with lab.open() as run:
        lab.advance(run, "check_population")
    write_json(lab.contract_path, version(lab, 2))
    sha256 = lab.freeze().outputs["contract"]
    run.state_path.rename(run.state_path.with_name(f"{sha256}.json"))
    refused("state_mismatch", lab.open)


@pytest.mark.parametrize("changes", [{}, EDITED], ids=["same text", "edited"])
def test_a_frozen_version_cannot_run_as_exploratory(lab: Lab, changes: dict[str, Any]) -> None:
    write_json(lab.contract_path, exploratory_contract(**changes))
    assert isinstance(refused("contract_version_frozen", lab.open), PolicyDeniedError)
    write_json(lab.contract_path, sourced(lab.root, exploratory_contract(version=2, **changes)))
    assert checked(lab) == VERDICTS


def test_a_contract_edit_does_not_hide_a_rolled_back_ledger(lab: Lab) -> None:
    with lab.open() as run:
        lab.advance(run, "decode_population")
    drop_last_event(lab.ledger.path)
    write_json(lab.contract_path, version(lab, 2, **EDITED))
    lab.freeze()
    refused("ledger_tampered", lab.open)


def add_foreign_event(path: Path) -> None:
    Ledger(path).append(
        {
            "investigation": "other-widgets",
            "phase": "register_sources",
            "actor": Actor("operator", "agent-other", "session-other").to_dict(),
            "action": "run frozen",
            "status": "ok",
        }
    )


def drop_last_event(path: Path) -> None:
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))


@pytest.mark.parametrize("moment", ["open", "phase"])
@pytest.mark.parametrize(
    ("damage", "code"),
    [
        (add_foreign_event, "investigation_mismatch"),
        (drop_last_event, "ledger_tampered"),
        (Path.unlink, "ledger_tampered"),
        (lambda path: path.write_bytes(path.read_bytes()[:-9]), "ledger_torn"),
    ],
    ids=["foreign", "truncated", "deleted", "torn"],
)
def test_a_foreign_or_cut_ledger_is_refused(
    lab: Lab, moment: str, damage: Callable[[Path], None], code: str
) -> None:
    with lab.open() as run:
        lab.advance(run, "decode_population")
        before = saved(run)
        if moment == "phase":
            damage(lab.ledger.path)
            refused(code, lab.phase, run, "validate_population")
            assert saved(run)["digests"] == before["digests"]
    if moment == "open":
        damage(lab.ledger.path)
        refused(code, lab.open)
        assert saved(run) == before


def test_freeze_refuses_a_foreign_ledger(tmp_path: Path) -> None:
    lab = Lab(tmp_path, freeze=False)
    add_foreign_event(lab.ledger.path)
    before = lab.contract_path.read_bytes(), lab.ledger.path.read_bytes()
    refused("investigation_mismatch", lab.freeze)
    assert (lab.contract_path.read_bytes(), lab.ledger.path.read_bytes()) == before


def test_a_data_root_serves_one_investigation(tmp_path: Path) -> None:
    labs = []
    for name in ("synthetic-widgets", "other-widgets"):
        (tmp_path / name).mkdir()
        labs.append(Lab(tmp_path / name, investigation=name))
    first, second = labs
    first.reach("register_sources")
    own, second.data_root = second.data_root, first.data_root
    before = {path: path.read_bytes() for path in first.root.rglob("*") if path.is_file()}
    assert isinstance(refused("data_root_shared", second.open), PreconditionError)
    assert before == {path: path.read_bytes() for path in first.root.rglob("*") if path.is_file()}
    second.data_root = own
    second.reach("register_sources")
    first.reach("acquire_sources")


# Resuming


def test_each_phase_in_another_session(lab: Lab) -> None:
    for name in HERE:
        with lab.open(f"session-{name}") as run:
            lab.phase(run, name)
    with lab.open("session-last") as run:
        assert verdicts(run) == VERDICTS
        assert run.state.phase == "check_population"
    sessions = [event["actor"]["session_id"] for event in lab.ledger.events()]
    assert sessions == ["session-freeze", *(f"session-{name}" for name in HERE), "session-check_population"]


@pytest.mark.parametrize(("owner", "name", "events"), [(Ledger, "append", 0), (RunState, "save", 1)])
@pytest.mark.parametrize("phase", HERE)
def test_crash_around_the_event(
    lab: Lab, monkeypatch: pytest.MonkeyPatch, phase: str, owner: Any, name: str, events: int
) -> None:
    with lab.open() as run:
        if phase != HERE[0]:
            lab.advance(run, HERE[HERE.index(phase) - 1])
        before = run.state.digests
        saves = 0
        if (phase, name) == ("check_population", "save"):  # one before each solver call goes through
            saves = sum(verdict in ("SAT", "UNSAT") for verdict in VERDICTS.values())
        with monkeypatch.context() as patch, pytest.raises(Killed):
            kill_at(patch, owner, name, after=saves)
            lab.phase(run, phase)
    assert [event["phase"] for event in lab.ledger.events()].count(phase) == events
    with lab.open("session-2") as run:
        assert run.state.digests == before  # the result without a state does not count
        for later in HERE[HERE.index(phase) + 1 :]:
            refused("phase_out_of_order", lab.phase, run, later)
        lab.advance(run, "check_population")
        assert verdicts(run) == VERDICTS


@pytest.mark.parametrize(("owner", "name", "events"), [(Ledger, "append", 0), (os, "replace", 1)])
def test_crash_during_freeze(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, events: int
) -> None:
    lab = Lab(tmp_path, freeze=False)
    before = lab.contract_path.read_bytes()
    with monkeypatch.context() as patch, pytest.raises(Killed):
        kill_at(patch, owner, name)
        lab.freeze()
    assert lab.contract_path.read_bytes() == before
    assert len(lab.ledger.events()) == events
    lab.freeze()
    assert load_contract(lab.contract_path) == sealed(tmp_path, second_reader=second_reader(tmp_path))
    assert len(lab.ledger.events()) == 1


def test_rerunning_a_phase_drops_later_digests(lab: Lab) -> None:
    with lab.open() as run:
        lab.advance(run, "check_population")
        lab.phase(run, "acquire_sources")
        assert list(saved(run)["digests"]) == ["registry", "sources"]
        assert saved(run)["phase"] == "acquire_sources"
        refused("phase_out_of_order", lab.phase, run, "check_population")
        lab.advance(run, "check_population")
        assert verdicts(run) == VERDICTS


def test_a_failed_rerun_keeps_the_last_good_digests(lab: Lab) -> None:
    with lab.open() as run:
        lab.advance(run, "check_population")
        good = saved(run)
    with lab.open("session-2", reader=reading(lambda rows: [{}])) as run:
        refused("observation_invalid", lab.phase, run, "decode_population")
        kept = saved(run)
        assert (kept["phase"], kept["digests"]) == (good["phase"], good["digests"])
        assert kept["ledger_head"] == lab.ledger.head()
    with lab.open("session-3") as run:
        lab.phase(run, "check_population")
        assert verdicts(run) == VERDICTS


# Failures


@pytest.mark.parametrize(
    ("error", "kind", "code", "status"),
    [
        (
            BlockedError("x", code="domain_adapter_missing", next_action="Implement decode.", retryable=True),
            BlockedError,
            "domain_adapter_missing",
            "blocked",
        ),
        (
            ValidationError("x", code="bad_file", next_action="Get another file."),
            ValidationError,
            "bad_file",
            "failed",
        ),
        (RuntimeError("x"), BettongError, "adapter_failed", "failed"),
    ],
    ids=["blocked", "failed", "unexpected"],
)
def test_a_failure_is_recorded_and_resumable(
    lab: Lab, error: Exception, kind: type[BettongError], code: str, status: str
) -> None:
    with lab.open(reader=patched(Reader, decode=raising(error))) as run:
        raised = refused(code, lab.advance, run, "decode_population")
        assert type(raised) is kind
        assert raised.next_action
        if isinstance(error, BettongError):
            assert (raised.next_action, raised.retryable) == (error.next_action, error.retryable)
        event = lab.ledger.events()[-1]
        assert (event["phase"], event["status"], event["outputs"]) == ("decode_population", status, {})
        assert event["error"] == raised.to_dict()
        assert (saved(run)["phase"], saved(run)["ledger_head"]) == ("acquire_sources", lab.ledger.head())
    with lab.open("session-2") as run:
        lab.advance(run, "check_population")


def test_an_interrupt_is_recorded_and_raised_as_it_is(lab: Lab) -> None:
    with lab.open(reader=patched(Reader, decode=raising(KeyboardInterrupt()))) as run:
        with pytest.raises(KeyboardInterrupt):
            lab.advance(run, "decode_population")
        assert lab.ledger.events()[-1]["error"]["code"] == "interrupted"
    assert checked(lab) == VERDICTS


@pytest.mark.parametrize("target", [Ledger, RunState])
def test_the_first_error_wins_when_recording_fails(
    lab: Lab, monkeypatch: pytest.MonkeyPatch, target: type
) -> None:
    blocked = BlockedError("x", code="domain_adapter_missing", next_action="Implement decode.")
    with lab.open(reader=patched(Reader, decode=raising(blocked))) as run:
        lab.advance(run, "acquire_sources")
        spent = saved(run)["counters"]["runtime_seconds"]
        with monkeypatch.context() as patch:
            full = PreconditionError("disk full", code="write_failed")
            patch.setattr(target, "append" if target is Ledger else "save", raising(full))
            refused("domain_adapter_missing", lab.phase, run, "decode_population")
        if target is Ledger:
            assert saved(run)["counters"]["runtime_seconds"] > spent
    assert checked(lab) == VERDICTS


def assert_not_shown(text: str, error: BaseException) -> None:
    link: BaseException | None = error
    while link is not None:  # a printed traceback hides a suppressed context, a debugger does not
        assert text not in "".join([repr(link), str(vars(link)), *traceback.format_exception(link)])
        link = link.__cause__ or link.__context__


def chained() -> Exception:
    error = RuntimeError(SECRET)
    error.__cause__ = KeyError(SECRET)
    return error


LEAKS: dict[str, Callable[[], Exception]] = {
    "plain": chained,
    "message": lambda: BlockedError(SECRET, code="lab_stopped", next_action="Try again."),
    "code": lambda: ValidationError("x", code=SECRET),
}


def exact(result: dict[str, Any]) -> dict[str, Any]:
    return {"derivation": {**result["derivation"], "kind": "exact"}}


@pytest.mark.parametrize("leak", LEAKS)
@pytest.mark.parametrize(
    "place", ["decode", "expected_units", "check", "solver", "replay", "credentials", "transport"]
)
def test_a_secret_in_a_lab_exception_goes_nowhere(lab: Lab, place: str, leak: str) -> None:
    fail = raising(LEAKS[leak]())
    changes: dict[str, Any] = {
        "decode": {"reader": patched(Reader, decode=fail)},
        "expected_units": {"reader": patched(Reader, expected_units=fail)},
        "check": {"checker": patched(Checker, check=fail)},
        "solver": {"solver": fail},
        "replay": {"checker": claiming(exact), "replay": fail},
    }.get(place, {})
    with lab.open(**changes) as run:
        with pytest.raises(BettongError) as caught:
            if changes:
                lab.advance(run, "check_population")
            else:
                lab.phase(run, "register_sources")
                lab.phase(run, "acquire_sources", **{place: fail})
    assert lab.ledger.events()[-1]["error"] == caught.value.to_dict()
    assert_not_shown(SECRET, caught.value)
    for path in lab.root.rglob("*"):
        assert not path.is_file() or SECRET.encode() not in path.read_bytes(), path


# Acquiring sources


def test_a_registry_may_list_hosts_the_contract_does_not_allow(lab: Lab) -> None:
    write_json(lab.registry_path, registry(feed=["widgets.example", "elsewhere.example"]))
    assert checked(lab) == VERDICTS


@pytest.mark.parametrize("redirect", [False, True], ids=["direct", "redirect"])
@pytest.mark.parametrize(
    ("contract", "source", "allowed"),
    [
        ("a.feed.example", "a.feed.example", True),
        ("*.feed.example", "a.feed.example", True),
        ("a.feed.example", "*.feed.example", True),
        ("*.feed.example", "*.feed.example", True),
        ("a.feed.example", "b.feed.example", False),
        ("b.feed.example", "a.feed.example", False),
        ("*.feed.example", "b.feed.example", False),
        ("b.feed.example", "*.feed.example", False),
        ("*.other.example", "*.feed.example", False),
        ("*.feed.example", "*.other.example", False),
    ],
)
def test_a_host_must_be_allowed_by_contract_and_source(
    tmp_path: Path, contract: str, source: str, allowed: bool, redirect: bool
) -> None:
    start = "widgets.example"  # both allow it
    policy = {**exploratory_contract()["policy"], "allowed_hosts": [start, contract]}
    lab = Lab(tmp_path, policy=policy)
    write_json(lab.registry_path, registry(feed=[start, source]))
    target = "https://a.feed.example/feed.json"
    script = [StubResponse(source_bytes("feed"))]
    if redirect:
        script.insert(0, StubResponse(status=302, headers={"Location": target}))
    transport, asked = StubTransport(*script), []

    def credentials(host: str) -> dict[str, str]:
        asked.append(host)
        return {}

    lab.requests = [{"source_id": "feed", "url": FEED_URL if redirect else target}]
    options = {"transport": transport, "credentials": credentials}
    with lab.open() as run:
        lab.phase(run, "register_sources")
        if allowed:
            lab.phase(run, "acquire_sources", **options)
            assert [item["url"] for item in asset(run, "sources")] == [target]
        else:
            error = refused("host_not_allowed", lab.phase, run, "acquire_sources", **options)
            assert isinstance(error, PolicyDeniedError)
            assert "sources" not in run.state.digests
    contacted = [FEED_URL] * redirect + [target] * allowed
    assert [request.url for request in transport.requests] == contacted
    assert asked == ([start] if redirect else ["a.feed.example"] * allowed)


@pytest.mark.parametrize(
    ("requests", "code"),
    [
        ([{"source_id": "unknown", "url": FEED_URL}], "source_not_registered"),
        ([{"source_id": "unknown", "path": "archive.json"}], "source_not_registered"),
        ([], "request_invalid"),
        ([{"source_id": "feed"}], "request_invalid"),
        ([{"source_id": "feed", "url": FEED_URL, "path": "archive.json"}], "request_invalid"),
    ],
    ids=["unregistered url", "unregistered path", "none", "no location", "two locations"],
)
def test_bad_requests_are_refused_before_any_contact(lab: Lab, requests: Any, code: str) -> None:
    transport = StubTransport()
    lab.requests = requests
    with lab.open() as run:
        lab.phase(run, "register_sources")
        refused(code, lab.phase, run, "acquire_sources", transport=transport)
        assert run.usage.objects == 0
    assert transport.requests == []


def test_the_same_bytes_twice_are_refused(lab: Lab) -> None:
    lab.requests = [{"source_id": name, "path": str(lab.archive_path)} for name in SOURCES]
    with lab.open() as run:
        refused("duplicate_source", lab.advance, run, "acquire_sources")


@pytest.mark.parametrize("status", [200, 404, 500])
def test_queries_and_credentials_are_sent_but_not_recorded(lab: Lab, status: int) -> None:
    moved = "https://widgets.example/moved.json"
    transport = StubTransport(
        StubResponse(status=302, headers={"Location": f"{moved}?sig=hunter2"}),
        StubResponse(source_bytes("feed"), status=status),
    )
    lab.requests = [{"source_id": "feed", "url": f"{FEED_URL}?key=hunter2"}]
    options = {"transport": transport, "credentials": lambda host: {"Authorization": "hunter2"}}
    with lab.open() as run:
        lab.phase(run, "register_sources")
        if status == 200:
            lab.phase(run, "acquire_sources", **options)
            assert [source["url"] for source in asset(run, "sources")] == [moved]
        else:
            error = refused("fetch_failed", lab.phase, run, "acquire_sources", **options)
            assert "hunter2" not in "".join(traceback.format_exception(error))
            assert (lab.ledger.events()[-1]["status"], error.retryable) == ("blocked", status == 500)
    assert [request.url.partition("?")[2] for request in transport.requests] == ["key=hunter2", "sig=hunter2"]
    assert all(request.headers["Authorization"] == "hunter2" for request in transport.requests)
    for path in lab.root.rglob("*"):
        assert not path.is_file() or b"hunter2" not in path.read_bytes(), path


BYTES = sum(len(source_bytes(name)) for name in SOURCES)


def test_exact_budgets_are_enough(tmp_path: Path) -> None:
    lab = Lab(tmp_path, budgets=budgets(max_total_bytes=BYTES, max_objects=2, max_solver_calls=2))
    assert checked(lab) == VERDICTS


@pytest.mark.parametrize("last", SOURCES, ids=lambda name: f"{name} last")
@pytest.mark.parametrize("budget", [{"max_total_bytes": BYTES - 1}, {"max_objects": 1}])
def test_one_less_is_not(tmp_path: Path, budget: dict[str, int], last: str) -> None:
    lab = Lab(tmp_path, budgets=budgets(**budget))
    lab.requests.sort(key=lambda request: request["source_id"] == last)
    with lab.open() as run:
        refused("budget_exceeded", lab.advance, run, "acquire_sources")
        assert "sources" not in run.state.digests
        assert saved(run)["counters"]["objects"] >= 1  # the first source stays paid for
        assert saved(run)["counters"]["total_bytes"] > 0


def test_a_local_file_that_grows_after_its_size_is_charged_is_refused_and_stored_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = Lab(tmp_path)
    lab.requests = [{"source_id": "archive", "path": str(lab.archive_path)}]
    with lab.open() as run:
        lab.phase(run, "register_sources")
        charge = run.usage.charge

        def grow(policy: Any, **amounts: int) -> None:
            charge(policy, **amounts)
            lab.archive_path.write_bytes(lab.archive_path.read_bytes() + b"\n" + b"growth" * 100)

        monkeypatch.setattr(run.usage, "charge", grow)
        refused("object_too_large", lab.phase, run, "acquire_sources")
        assert "sources" not in run.state.digests
    grown = sha256_hex(lab.archive_path.read_bytes())
    assert not [path for path in lab.data_root.rglob("*") if path.name.startswith(grown)]


@pytest.mark.parametrize("budget", ["max_total_bytes", "max_objects", "max_runtime_seconds"])
@pytest.mark.parametrize("source", range(2), ids=SOURCES)
def test_a_budget_of_zero_means_none(tmp_path: Path, budget: str, source: int) -> None:
    lab = Lab(tmp_path, budgets=budgets(**{budget: 0}))
    lab.requests = [lab.requests[source]]
    transport = StubTransport(StubResponse(source_bytes("feed")))
    with lab.open() as run:
        if budget == "max_runtime_seconds":
            refused("budget_exceeded", lab.phase, run, "register_sources")
        else:
            lab.phase(run, "register_sources")
            refused("budget_exceeded", lab.phase, run, "acquire_sources", transport=transport)
    assert transport.requests == []


def test_failed_downloads_stay_paid_for_in_later_sessions(tmp_path: Path) -> None:
    lab = Lab(tmp_path, budgets=budgets(max_objects=2))
    lab.requests = lab.requests[:1]
    with lab.open() as run:
        lab.phase(run, "register_sources")
    for attempt in (1, 2, 3):
        transport = StubTransport(StubResponse(b"busy", status=503))
        with lab.open(f"session-{attempt}") as run:
            code = "fetch_failed" if attempt < 3 else "budget_exceeded"
            refused(code, lab.phase, run, "acquire_sources", transport=transport)
            assert saved(run)["counters"]["objects"] == min(attempt, 2)
        assert len(transport.requests) == (attempt < 3)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(time, "monotonic", clock)
    return clock


def test_runtime_is_charged_in_whole_seconds(lab: Lab, clock: Clock) -> None:
    with lab.open(reader=patched(Reader, expected_units=clock.slow(2.5, Reader.expected_units))) as run:
        lab.advance(run, "decode_population")
        before = run.usage.runtime_seconds
        lab.phase(run, "validate_population")
        assert saved(run)["counters"]["runtime_seconds"] == before + 3


@pytest.mark.parametrize("phase", HERE[1:])
def test_an_overrun_fails_the_phase_and_is_never_refunded(
    lab: Lab, clock: Clock, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    cap = exploratory_contract()["budgets"]["max_runtime_seconds"]
    late = cap + 100
    transport = StubTransport(StubResponse(source_bytes("feed")))
    changes = {
        "acquire_sources": {},
        "decode_population": {"reader": patched(Reader, decode=clock.slow(late, Reader.decode))},
        "validate_population": {
            "reader": patched(Reader, expected_units=clock.slow(late, Reader.expected_units))
        },
        "compare_readers": {},
        "check_population": {"checker": patched(Checker, check=clock.slow(late, Checker.check))},
    }[phase]
    options = {"transport": clock.slow(late, transport)} if phase == "acquire_sources" else {}
    if phase == "compare_readers":
        monkeypatch.setattr(pipeline, "run_second", clock.slow(late, pipeline.run_second))
    with lab.open(**changes) as run:
        lab.advance(run, HERE[HERE.index(phase) - 1])
        refused("budget_exceeded", lab.phase, run, phase, **options)
        assert OUTPUT[phase] not in run.state.digests
        assert saved(run)["counters"]["runtime_seconds"] == cap
    untouched = raising(AssertionError("lab code ran without a budget"))
    reader = patched(Reader, decode=untouched, expected_units=untouched)
    with lab.open("session-2", reader=reader, checker=patched(Checker, check=untouched)) as run:
        refused("budget_exceeded", lab.phase, run, phase)
        assert saved(run)["counters"]["runtime_seconds"] == cap


# Observations


def with_first(change: Callable[[dict[str, Any]], dict[str, Any]]) -> Any:
    """A reader whose first row of each file is merged with change(row)."""
    return reading(lambda rows: [{**rows[0], **change(rows[0])}, *rows[1:]])


def texts(table: str, **values: str) -> Any:
    """A reader that gives every row of table these texts."""
    return reading(
        lambda rows: [
            {**row, "values": {**row["values"], **values}} if row["table"] == table else row for row in rows
        ]
    )


def test_statuses_stay_distinct_and_keep_the_raw_text(tmp_path: Path) -> None:
    lab = Lab(tmp_path, freeze=False, second_reader=NO_SECOND)
    odd = {"1": "", "2": "n/a", "3": "2.50"}
    got: list[Any] = []

    def check(self: Any, claim_id: str, unit_ref: str, rows: Any, contract: Any) -> dict[str, Any]:
        if unit_ref == "widget-1":
            got.extend(row["values"]["reading"] for row in rows["readings"])
        return Checker.check(self, claim_id, unit_ref, rows, contract)

    def change(rows: Rows) -> Rows:
        if rows[0]["unit_ref"] != "widget-1":
            return rows
        kept = [row for row in rows if (row["unit_ref"], row["table"]) != ("widget-1", "readings")]
        odds = [{**rows[1], "ref": f"odd {n}", "values": {"n": n, "reading": t}} for n, t in odd.items()]
        return kept + odds

    with lab.open(reader=reading(change), checker=patched(Checker, check=check)) as run:
        lab.advance(run, "check_population")
        kept = [row["values"] for row in stored_rows(run) if row["ref"].startswith("odd")]
    assert [values["reading"] for values in kept] == list(odd.values())
    assert got == [
        {"raw": "", "value": None, "status": "missing", "reason": "missing_value"},
        {"raw": "n/a", "value": None, "status": "invalid", "reason": "not_a_number"},
        {"raw": "2.50", "value": "5/2", "status": "ok", "reason": ""},
    ]


@pytest.mark.parametrize(
    "values",
    [
        {"mean": {"raw": "2", "value": "2", "status": "ok", "reason": ""}},
        {"mean": 2},
        {"mean": None},
        {"mean": ["2"]},
        {},
        {"mean": "2", "odd": "2"},
        "2",
        None,
    ],
    ids=str,
)
def test_a_reader_that_does_not_give_the_tables_text_is_refused(lab: Lab, values: Any) -> None:
    with lab.open(reader=with_first(lambda row: {"values": values})) as run:
        lab.advance(run, "acquire_sources")
        refused("observation_invalid", lab.phase, run, "decode_population")
        assert "observations" not in run.state.digests


@pytest.mark.parametrize(
    ("reader", "phase", "code"),
    [
        (with_first(lambda row: {"source_sha256": "b" * 64}), "decode_population", "observation_invalid"),
        (with_first(lambda row: {"claim_id": "mean"}), "decode_population", "observation_invalid"),
        (with_first(lambda row: {"table": "guess"}), "decode_population", "observation_invalid"),
        (with_first(lambda row: {"note": "extra"}), "decode_population", "observation_invalid"),
        (with_first(lambda row: {"unit_ref": ""}), "decode_population", "observation_invalid"),
        (with_first(lambda row: {"ref": ""}), "decode_population", "observation_invalid"),
        (with_first(lambda row: {"unit_ref": row["unit_ref"] + "x"}), "validate_population", "out_of_frame"),
        (reading(lambda rows: [*rows, rows[0]]), "decode_population", "duplicate_record"),
        (
            reading(lambda rows: [*rows, *[row for row in rows if row["table"] == "readings"][:1]]),
            "decode_population",
            "duplicate_record",
        ),
        (
            patched(Reader, expected_units=lambda self, contract: [*pairs(UNITS), ("mean", "widget-1")]),
            "validate_population",
            "duplicate_unit",
        ),
        *(
            (
                patched(Reader, expected_units=lambda self, contract, bad=bad: [*pairs(UNITS), bad]),
                "validate_population",
                "expected_units_invalid",
            )
            for bad in (("mean", 5), ("mean", ""), ("median", "widget-1"), "widget-1", ["mean", "widget-9"])
        ),
    ],
    ids=[
        "source named",
        "claim named",
        "unknown table",
        "extra key",
        "empty unit ref",
        "empty ref",
        "out of frame",
        "reported twice",
        "record twice",
        "expected twice",
        "bad unit",
        "empty unit",
        "expected claim unknown",
        "unit without a claim",
        "not a tuple",
    ],
)
def test_a_bad_population_is_refused(lab: Lab, reader: Any, phase: str, code: str) -> None:
    with lab.open(reader=reader) as run:
        lab.advance(run, HERE[HERE.index(phase) - 1])
        assert isinstance(refused(code, lab.phase, run, phase), ValidationError)


def test_a_reader_may_reuse_one_dict(lab: Lab) -> None:
    def decode(self: Any, path: Path, contract: Any) -> Any:
        shared: dict[str, Any] = {}
        for row in Reader.decode(self, path, contract):
            shared.clear()
            shared.update(row)
            yield shared

    assert checked(lab, reader=patched(Reader, decode=decode)) == VERDICTS


def test_a_row_that_is_sound_once_copied_is_not_lost(lab: Lab) -> None:
    class Shy(dict[str, str]):
        """Says it has no text when asked, and is written with all of it."""

        def get(self, key: str, default: Any = None) -> Any:
            return None

    assert checked(lab, reader=with_first(lambda row: {"values": Shy(row["values"])})) == VERDICTS


@pytest.mark.parametrize("phase", ["decode_population", "validate_population", "check_population"])
def test_a_contract_changed_after_open_is_refused(lab: Lab, phase: str) -> None:
    with lab.open() as run:
        lab.advance(run, HERE[HERE.index(phase) - 1])
        run.contract["question"] = "A changed question?"
        refused("contract_drift", lab.phase, run, phase)


def test_a_reader_that_changes_the_file_is_refused(lab: Lab) -> None:
    def decode(self: Any, path: Path, contract: Any) -> Rows:
        rows = list(Reader.decode(self, path, contract))
        path.chmod(0o600)
        path.write_bytes(path.read_bytes() + b" ")
        return rows

    with lab.open(reader=patched(Reader, decode=decode)) as run:
        refused("object_corrupt", lab.advance, run, "decode_population")
        assert "observations" not in run.state.digests


CELL = "hunter2"


def hunted(**fields: Any) -> dict[str, Any]:
    """Adapters whose first observation of each file has these fields."""
    return {"reader": with_first(lambda row: fields)}


@pytest.mark.parametrize(
    "changes",
    [
        {"reader": reading(lambda rows: [{**row, "unit_ref": CELL + row["unit_ref"]} for row in rows])},
        hunted(claim_id=CELL),
        hunted(table=CELL),
        hunted(source_sha256=CELL),
        hunted(**{CELL: 1}),
        hunted(**{CELL: object()}),
        hunted(values={CELL: CELL}),
        hunted(values={"mean": {CELL: CELL}}),
        {"reader": reading(lambda rows: [{**rows[0], "ref": CELL}] * 2)},
        {"reader": patched(Reader, expected_units=lambda self, contract: pairs([CELL, CELL]))},
        {"reader": patched(Reader, expected_units=lambda self, contract: [(CELL, "widget-1")])},
        {"checker": claiming(lambda _: {"reported": {CELL: CELL}})},
        {"checker": claiming(lambda _: {CELL: CELL})},
        {"checker": claiming(lambda _: {"recomputed": {CELL: " "}})},
        {"checker": claiming(lambda _: {"recomputed": {CELL: 1}})},
        {"checker": claiming(lambda _: {"recomputed": {CELL: object()}})},
        {"checker": claiming(lambda _: {"unit_ref": CELL})},
        {"checker": claiming(lambda _: {"claim_id": CELL})},
        {"checker": claiming(lambda _: {"verdict": CELL})},
        {"checker": claiming(lambda _: {"tolerances_applied": [CELL]})},
        {"checker": claiming(lambda _: {"derivation": {"kind": CELL, "payload": CELL}})},
    ],
    ids=[
        "unit",
        "claim",
        "table",
        "source",
        "key",
        "no JSON",
        "field",
        "value not text",
        "ref",
        "expected unit",
        "expected claim",
        "reported",
        "extra field",
        "blank recomputed",
        "recomputed",
        "claim no JSON",
        "claimed unit",
        "claimed claim",
        "verdict",
        "tolerance",
        "derivation",
    ],
)
def test_refusals_never_quote_data(lab: Lab, changes: dict[str, Any]) -> None:
    with lab.open(**changes) as run:
        with pytest.raises(BettongError) as caught:
            lab.advance(run, "check_population")
    assert_not_shown(CELL, caught.value)
    assert lab.ledger.events()[-1]["error"] == caught.value.to_dict()
    assert CELL.encode() not in lab.ledger.path.read_bytes() + run.state_path.read_bytes()


def test_a_unit_with_records_only_is_missing_and_gets_no_evidence(tmp_path: Path) -> None:
    lab = Lab(tmp_path, freeze=False, second_reader=NO_SECOND)
    reader = reading(
        lambda rows: [row for row in rows if (row["unit_ref"], row["table"]) != ("widget-1", "published")]
    )
    with lab.open(reader=reader) as run:
        lab.advance(run, "check_population")
        assert missing_pairs(run) == [["mean", "widget-1"], ["mean", "widget-4"]]
        assert verdicts(run) == {unit: VERDICTS[unit] for unit in ("widget-2", "widget-3")}


# Checking


def test_an_index_that_lost_a_pack_is_refused(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    with lab.open() as run:
        lab.advance(run, "compare_readers")
        target, get_asset = run.state.digests["observations"], Store.get_asset

        def lost(self: Store, digest: str) -> Any:
            return {"packs": []} if digest == target else get_asset(self, digest)

        monkeypatch.setattr(Store, "get_asset", lost)
        refused("frame_mismatch", lab.phase, run, "check_population")
        assert "evidence" not in run.state.digests


def answering(verdict: Any) -> Callable[..., Any]:
    return lambda *_: SolverResult(verdict, engine="z3") if isinstance(verdict, Verdict) else verdict


@pytest.mark.parametrize(
    ("answer", "first", "second"),
    [
        (Verdict.SAT, "SAT", "ERROR"),
        (Verdict.UNSAT, "ERROR", "UNSAT"),
        (Verdict.UNKNOWN, "UNKNOWN", "UNKNOWN"),
        (Verdict.TIMEOUT, "TIMEOUT", "TIMEOUT"),
        (Verdict.ERROR, "ERROR", "ERROR"),
        ("SAT", "ERROR", "ERROR"),  # not a SolverResult
        (None, "ERROR", "ERROR"),
        (SolverResult(None, engine="z3"), "ERROR", "ERROR"),
    ],
)
def test_solver_and_checker_must_agree(lab: Lab, answer: Any, first: str, second: str) -> None:
    with lab.open(solver=answering(answer)) as run:
        lab.advance(run, "check_population")
        assert verdicts(run) == {"widget-1": first, "widget-2": second, "widget-3": "UNAVAILABLE"}
        given = str(answer) if isinstance(answer, Verdict) else "ERROR"
        assert methods(evidence(run)["widget-1"]) == {"checker": "SAT", "solver": given}


def test_a_solver_must_name_its_engine(lab: Lab) -> None:
    with lab.open(solver=lambda *_: SolverResult(Verdict.SAT)) as run:
        refused("engine_mismatch", lab.advance, run, "check_population")
        assert "evidence" not in run.state.digests


@pytest.mark.parametrize("verdict", ["UNKNOWN", "TIMEOUT", "ERROR"])
def test_the_solver_never_upgrades_the_checker(lab: Lab, verdict: str) -> None:
    solver = Scripted([Verdict.SAT] * 3)
    result = checked(lab, checker=claiming(lambda _: {"verdict": verdict}), solver=solver)
    assert (result["widget-1"], result["widget-2"]) == (verdict, verdict)
    assert result["widget-3"] == ("ERROR" if verdict == "ERROR" else "UNAVAILABLE")  # an error stays blocked
    assert solver.calls == []


def test_exact_derivations_use_the_replay_adapter(tmp_path: Path) -> None:
    lab = Lab(tmp_path, budgets=budgets(max_solver_calls=0))
    with lab.open(checker=claiming(exact), replay=lambda record: Verdict.SAT) as run:
        lab.advance(run, "check_population")
        assert verdicts(run) == {"widget-1": "SAT", "widget-2": "ERROR", "widget-3": "UNAVAILABLE"}
        assert methods(evidence(run)["widget-2"]) == {"checker": "UNSAT", "replay": "SAT"}


class LeanAdapter:
    def serialize(self, claim: Any) -> str:
        return ""

    def parse(self, stdout: str) -> Verdict:
        return Verdict(stdout.strip())


ECHO = ["/bin/echo", "UNSAT"]  # a re-decider that finds a contradiction in everything


def lean_lab(root: Path, command: list[str]) -> Lab:
    return Lab(root, solver=independent(command))


def test_a_required_re_decider_joins_the_solver(tmp_path: Path) -> None:
    lab = lean_lab(tmp_path, ECHO)
    with lab.open(lean=LeanBridge(ECHO, 10, LeanAdapter())) as run:
        lab.advance(run, "check_population")
        assert verdicts(run) == {"widget-1": "ERROR", "widget-2": "UNSAT", "widget-3": "UNAVAILABLE"}
        assert methods(evidence(run)["widget-1"]) == {"checker": "SAT", "solver": "SAT", "lean": "UNSAT"}
        assert run.usage.solver_calls == 4  # two units, each decided by both


@pytest.mark.parametrize(
    ("declared", "command", "timeout", "code"),
    [
        (ECHO, ["/bin/echo", "SAT"], 10, "command_not_allowed"),
        (ECHO, ["/bin/cat", "UNSAT"], 10, "command_not_allowed"),
        (ECHO, ECHO, 11, "command_not_allowed"),
        (["/nonexistent/re-decider"], ["/nonexistent/re-decider"], 10, "redecider_missing"),
    ],
    ids=["arguments", "binary", "timeout", "absent binary"],
)
def test_a_re_decider_must_be_the_declared_one_and_exist(
    tmp_path: Path, declared: list[str], command: list[str], timeout: float, code: str
) -> None:
    lab = lean_lab(tmp_path, declared)
    with lab.open(lean=LeanBridge(command, timeout, LeanAdapter())) as run:
        refused(code, lab.advance, run, "check_population")
        assert "evidence" not in run.state.digests


@pytest.mark.parametrize("kind", ["exact", "lean-input", "smtlib"])
def test_no_second_method_blocks_until_one_is_supplied(tmp_path: Path, kind: str) -> None:
    # smtlib has its solver, but this contract also requires the re-decider.
    lab = lean_lab(tmp_path, ECHO) if kind == "smtlib" else Lab(tmp_path)
    checker = claiming(lambda result: {"derivation": {**result["derivation"], "kind": kind}})
    with lab.open(checker=checker) as run:
        error = refused("second_method_missing", lab.advance, run, "check_population")
        assert isinstance(error, BlockedError)
        event = lab.ledger.events()[-1]
        assert (event["status"], event["error"]) == ("blocked", error.to_dict())
        assert run.state.phase == "compare_readers"
    if kind == "exact":

        def replay(record: Any) -> Verdict:
            return Verdict(VERDICTS[record["subject"]["ref"]])

        assert checked(lab, checker=checker, replay=replay) == VERDICTS


@pytest.mark.parametrize("cap", [0, 1])
def test_solver_calls_have_a_budget_across_sessions(tmp_path: Path, cap: int) -> None:
    lab = Lab(tmp_path, budgets=budgets(max_solver_calls=cap))
    for session, calls in (("session-1", cap), ("session-2", 0)):
        solver = fake_solver()
        with lab.open(session, solver=solver) as run:
            refused("budget_exceeded", lab.advance, run, "check_population")
            assert saved(run)["counters"]["solver_calls"] == cap
        assert len(solver.calls) == calls


@pytest.mark.parametrize(
    ("table", "blank"),
    [("published", {"mean": ""}), ("readings", {"reading": ""})],
    ids=["reported", "record"],
)
def test_a_unit_without_values_is_unavailable_whatever_the_methods_say(
    tmp_path: Path, table: str, blank: dict[str, str]
) -> None:
    lab = Lab(tmp_path, freeze=False, second_reader=NO_SECOND)
    sure = {**claim_result("2", ("1", "3")), "recomputed": {"mean": "2"}}
    checker = claiming(lambda result: {**sure, "unit_ref": result["unit_ref"]})
    result = checked(lab, reader=texts(table, **blank), checker=checker, solver=answering(Verdict.SAT))
    assert result == dict.fromkeys(CASES, "UNAVAILABLE")


@pytest.mark.parametrize(
    ("reading_text", "recomputed"),
    [
        ("", {"reading": "0"}),
        ("n/a", {"reading": "0"}),
        ("", {"readings.reading": "0"}),
        ("2", {"mean": ""}),
        ("2", {"mean": " \t"}),
    ],
    ids=["missing", "invalid", "full name", "blank", "white space"],
)
def test_a_null_field_cannot_become_a_number(
    tmp_path: Path, reading_text: str, recomputed: dict[str, str]
) -> None:
    lab = Lab(tmp_path, freeze=False, second_reader=NO_SECOND)
    checker = claiming(lambda _: {"recomputed": recomputed})
    with lab.open(reader=texts("readings", reading=reading_text), checker=checker) as run:
        lab.advance(run, "compare_readers")
        refused("claim_invalid", lab.phase, run, "check_population")


@pytest.mark.parametrize("stated", ["2", "0", None])
def test_a_checker_cannot_state_a_published_value(tmp_path: Path, stated: str | None) -> None:
    lab = Lab(tmp_path, freeze=False, second_reader=NO_SECOND)
    with lab.open(
        reader=texts("published", mean=""), checker=claiming(lambda _: {"reported": {"mean": stated}})
    ) as run:
        refused("claim_invalid", lab.advance, run, "check_population")
        assert "evidence" not in run.state.digests


@pytest.mark.parametrize("blank", ["", " "])
def test_a_blank_text_is_not_a_value(lab: Lab, blank: str) -> None:
    checker = claiming(lambda _: {"recomputed": {"mean": blank}})
    with lab.open(checker=checker, solver=answering(Verdict.SAT)) as run:
        lab.advance(run, "compare_readers")
        refused("claim_invalid", lab.phase, run, "check_population")


def test_a_population_mismatch_is_unknown_never_a_contradiction(lab: Lab) -> None:
    short = {"population": {"expected": 3, "observed": 2}}
    result = checked(lab, checker=claiming(lambda _: short))
    assert (result["widget-1"], result["widget-2"]) == ("UNKNOWN", "UNKNOWN")


def test_a_checker_sees_one_unit_and_cannot_change_anything(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    def check(self: Any, claim_id: str, unit_ref: str, rows: Any, contract: dict[str, Any]) -> dict[str, Any]:
        result = Checker.check(self, claim_id, unit_ref, rows, contract)
        seen[unit_ref] = {
            table: [
                (row["ref"], {name: entry["raw"] for name, entry in row["values"].items()}) for row in found
            ]
            for table, found in rows.items()
        }
        rows["readings"].clear()
        rows["published"][0]["values"].clear()
        rows["published"][0]["ref"] = "changed"
        contract.clear()
        return result

    records = []
    for name, checker in (("plain", Checker()), ("greedy", patched(Checker, check=check))):
        (tmp_path / name).mkdir()
        lab = Lab(tmp_path / name)
        with lab.open(checker=checker) as run:
            lab.advance(run, "check_population")
            records.append(evidence(run))
            rows = stored_rows(run)
            assert run.contract == load_contract(lab.contract_path)
    assert records[0] == records[1]
    for unit in CASES:
        assert seen[unit] == {
            table: [
                (row["ref"], row["values"])
                for row in rows
                if (row["unit_ref"], row["table"]) == (unit, table)
            ]
            for table in ("published", "readings")
        }


@pytest.mark.parametrize(
    "change",
    [
        {"unit_ref": "widget-9"},
        {"claim_id": "median"},
        {"verdict": "PROBABLY"},
        {"subclaims": [{"id": "method:solver", "verdict": "SAT", "detail": "forged"}]},
        {"derivation": {"kind": "smtlib", "payload": ""}, "verdict": "SAT"},
    ],
    ids=["unit", "claim", "verdict", "forged method", "no payload"],
)
def test_a_malformed_claim_is_refused(lab: Lab, change: dict[str, Any]) -> None:
    with lab.open(checker=claiming(lambda _: change)) as run:
        refused("claim_invalid", lab.advance, run, "check_population")
        assert "evidence" not in run.state.digests
