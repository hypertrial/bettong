"""The lab's command line, lab_main.

The verbs run the real pipeline on the toy lab of tests/lab.py, laid out as a consumer repository: contract,
registry, golden file, config, publication folder and ledger folder. Sources are local files, so nothing reaches
the network. Each test works in its own tmp_path. test_cli.py reuses make_lab, publish and verb to build a
promoted lab for the check command.
"""

import contextlib
import dataclasses
import hashlib
import io
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from lab import (
    CASES,
    CONTROLS,
    DECIDED,
    GOLDEN,
    MANUAL,
    Checker,
    Formatter,
    Reader,
    UnitLean,
    answer,
    claiming,
    fake_solver,
    golden_regression,
    independent,
    pairs,
    patched,
    raising,
    registry,
    second_reader,
    source_bytes,
    sourced,
    write_json,
    write_redecider,
)

from bettong.cli import lab_main
from bettong.errors import BlockedError
from bettong.leanbridge import LeanBridge
from bettong.ledger import Ledger
from bettong.pipeline import Adapters
from bettong.scaffold import init_investigation
from bettong.solver import Verdict
from bettong.testing import SYNTHETIC_EXPECTED, exploratory_contract

SLUG = "widgets"
DATA_ENV = "WIDGETS_LAB_TEST_DATA"
REVISION = "synthetic-revision"
WINDOW = "synthetic window"
FREEZE = ("--agent-id", "agent-operator", "--session-id", "session-operator")
OPERATOR = (*FREEZE, "--git-revision", REVISION)
AUDIT_PHASES = [
    "decode_population",
    "validate_population",
    "compare_readers",
    "check_population",
    "build_audit_report",
]
# The phases of each verb that publishes an edition, in the order publish() runs them.
EDITION_PHASES = {
    "fetch": ["register_sources", "acquire_sources"],
    "audit": AUDIT_PHASES,
    "qualify": ["qualify_investigation"],
    "review": ["review_contradictions"],
    "candidate": ["build_publication_candidate"],
    "attest": ["attest_publication"],
    "promote": ["promote_publication"],
}


class Lab(NamedTuple):
    """A toy consumer repository: its folders, its source requests and the lab's adapters."""

    repo: Path
    data: Path
    requests: list[dict[str, str]]
    adapters: Adapters


class Result(NamedTuple):
    """One lab_main call: its exit code, its envelope, the raw stdout, and what it wrote on stderr."""

    code: int
    envelope: dict[str, Any]
    stdout: str
    stderr: str


def make_lab(base: Path) -> Lab:
    """Lay out the toy lab under base: an exploratory contract "widgets" version 1 (not frozen yet), the registry,
    the golden file, an empty exceptions file, a data root, and two local sources.
    """
    repo, data = base / "repo", base / "data"
    for folder in ("contracts", "config", "publication", f"investigations/{SLUG}"):
        (repo / folder).mkdir(parents=True)
    data.mkdir()
    program = second_reader(repo / "contracts", units=list(CASES))
    contract = exploratory_contract(investigation=SLUG, regression=golden_regression(), second_reader=program)
    write_json(repo / f"contracts/{SLUG}-contract-v1.json", sourced(repo / "contracts", contract))
    write_json(repo / "contracts/data-sources.json", registry())
    write_json(repo / "config/exceptions.json", {"schema": "bettong.exceptions/1", "exceptions": []})
    (repo / "golden.json").write_text(json.dumps(GOLDEN), encoding="utf-8")
    feed, archive = base / "feed.json", base / "archive.json"
    feed.write_bytes(source_bytes("feed"))
    archive.write_bytes(source_bytes("archive"))
    requests = [{"source_id": "feed", "path": str(feed)}, {"source_id": "archive", "path": str(archive)}]
    adapters = Adapters(
        # Every unit of CASES is expected, so the population is complete and can be promoted.
        reader=patched(Reader, expected_units=lambda self, contract: pairs(list(CASES))),
        checker=Checker(),
        solver=fake_solver(),
        controls=CONTROLS,
        formatter=Formatter(),
    )
    return Lab(repo, data, requests, adapters)


def run(lab: Lab, argv: Sequence[str], adapters: Adapters | None = None) -> Result:
    """Call lab_main with argv on the lab, and return its exit code and what it printed."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = lab_main(
            list(argv),
            slug=SLUG,
            data_env=DATA_ENV,
            repo=lab.repo,
            adapters=adapters or lab.adapters,
            requests=lab.requests,
        )
    return Result(code, json.loads(out.getvalue()), out.getvalue(), err.getvalue())


def verb(lab: Lab, name: str, *flags: str, adapters: Adapters | None = None) -> Result:
    """Run one verb with the lab's data root given as --data-dir."""
    return run(lab, [name, "--data-dir", str(lab.data), *flags], adapters)


def verifier(session: str = "session-verifier") -> tuple[str, ...]:
    """The flags of a verifier's session. attest takes the verifier role by default."""
    return ("--agent-id", "agent-verifier", "--session-id", session, "--git-revision", REVISION)


def phases(result: Result) -> list[str]:
    """The phase names that a result reports, in order."""
    return [phase["phase"] for phase in result.envelope["data"]["phases"]]


def codes(result: Result) -> list[str]:
    """The error codes of a result's envelope."""
    return [error["code"] for error in result.envelope["errors"]]


def review_flags(lab: Lab) -> tuple[str, ...]:
    flags = ("--agent-id", "agent-review", "--session-id", "session-review", "--git-revision", REVISION)
    sheets = lab.data.parent / ("sheets-" + str(len(lab_events(lab))))
    listed = verb(lab, "review", *flags, "--list", str(sheets))
    assert listed.code == 0, listed.envelope["errors"]
    file = sheets / "answers.json"
    file.write_text(
        json.dumps(
            [
                {
                    "entry": json.loads(item.read_text())["entry"]["entry"],
                    "finding": "rule-holds",
                    "because": "The synthetic manual supports these calculations.",
                    "cites": [{"document": "manual", "place": "1", "quote": " ".join(MANUAL.split()[:8])}],
                }
                for item in sheets.glob("*.json")
            ]
        )
    )
    return (*flags, "--findings", str(file))


def lab_events(lab: Lab) -> list[dict[str, Any]]:
    return Ledger(lab.repo / f"investigations/{SLUG}/ledger.jsonl").events()


def publish(lab: Lab, session: str = "session-verifier", stop_after: str = "promote") -> dict[str, Result]:
    """Run fetch, audit, qualify, candidate, attest and promote in that order, up to stop_after.

    Each verb must exit 0. The attest step runs in the verifier's session.
    """
    flags = {
        "fetch": OPERATOR,
        "audit": (*OPERATOR, "--window", WINDOW),
        "qualify": OPERATOR,
        "candidate": OPERATOR,
        "attest": verifier(session),
        "promote": OPERATOR,
    }
    done: dict[str, Result] = {}
    for name in EDITION_PHASES:
        done[name] = verb(lab, name, *(review_flags(lab) if name == "review" else flags[name]))
        assert done[name].code == 0, done[name].envelope["errors"]
        if name == stop_after:
            break
    return done


def editions(lab: Lab) -> list[str]:
    """The names of the files in the publication folder, sorted."""
    return sorted(path.name for path in (lab.repo / "publication").iterdir())


def snapshot(root: Path) -> dict[str, bytes | None]:
    """Map each path under root to its bytes, or None for a folder."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


def test_the_verbs_take_one_edition_from_freeze_to_promote(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    done = {"freeze": verb(lab, "freeze", *FREEZE)} | publish(lab)
    assert {name: result.code for name, result in done.items()} == dict.fromkeys(done, 0)
    expected = {"freeze": ["freeze_contract"]} | EDITION_PHASES
    assert {name: phases(result) for name, result in done.items()} == expected
    assert {name: result.envelope["command"] for name, result in done.items()} == {
        name: f"{SLUG} {name}" for name in done
    }
    contract = json.loads((lab.repo / f"contracts/{SLUG}-contract-v1.json").read_text(encoding="utf-8"))
    assert contract["mode"] == "frozen"

    promoted = done["promote"].envelope["artifacts"]
    assert sorted(item["name"] for item in promoted) == editions(lab)
    assert len(promoted) == 3
    for item in promoted:
        assert item["sha256"] == hashlib.sha256(Path(item["path"]).read_bytes()).hexdigest()

    again = verb(lab, "promote", *OPERATOR)
    assert (again.code, again.envelope["artifacts"]) == (0, [])
    events = Ledger(lab.repo / f"investigations/{SLUG}/ledger.jsonl").events()
    promotions = [event["status"] for event in events if event["phase"] == "promote_publication"]
    assert promotions == ["ok", "ok"]


@pytest.mark.parametrize(
    ("role", "code"),
    [
        pytest.param("verifier", "same_session", id="same-session"),
        pytest.param("operator", "role_not_allowed", id="operator-role"),
    ],
)
def test_attest_is_refused_in_the_operators_session_and_a_verifier_still_succeeds(
    tmp_path: Path, role: str, code: str
) -> None:
    lab = make_lab(tmp_path)
    verb(lab, "freeze", *FREEZE)
    publish(lab, stop_after="candidate")
    refused = verb(lab, "attest", *OPERATOR, "--role", role)
    assert (refused.code, codes(refused)) == (4, [code])
    assert editions(lab) == []

    assert verb(lab, "attest", *verifier()).code == 0
    assert verb(lab, "promote", *OPERATOR).code == 0


def test_a_correction_publishes_a_second_edition_and_retires_the_first(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    verb(lab, "freeze", *FREEZE)
    publish(lab)
    first = set(editions(lab))
    corrected = verb(lab, "correct", *OPERATOR, "--reason", "synthetic reason")
    assert (corrected.code, phases(corrected)) == (0, ["open_correction"])

    second = publish(lab, session="session-verifier-2")["promote"].envelope["artifacts"]
    new = set(editions(lab)) - first
    retired = {name for name in new if name.endswith("-retired.json")}
    assert len(retired) == 1
    assert new == {item["name"] for item in second} | retired
    assert (
        len(editions(lab)) == 7
    )  # the first edition's three files, its retired notice, and the second's three


def test_replay_verb_replays_every_record_of_the_state(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    before_audit = verb(lab, "replay", *OPERATOR)
    assert (before_audit.code, codes(before_audit)) == (5, ["evidence_missing"])

    verb(lab, "freeze", *FREEZE)
    verb(lab, "fetch", *OPERATOR)
    assert verb(lab, "audit", *OPERATOR, "--window", WINDOW).code == 0
    replayed = verb(lab, "replay", *OPERATOR)
    assert replayed.code == 0
    assert phases(replayed) == ["replay_evidence_records"]
    report = replayed.envelope["data"]["phases"][0]["data"]
    assert (report["verified"], report["inconclusive"], report["failed"]) == (2, 1, 0)
    assert [(item["recorded"], item["status"]) for item in report["unverified"]] == [
        ("UNAVAILABLE", "inconclusive")
    ]


def test_a_lab_replay_ends_at_the_first_contradiction_and_reports_what_it_counted(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    exact = dataclasses.replace(
        lab.adapters,
        checker=claiming(lambda result: {"derivation": {"kind": "exact", "payload": "(exact)"}}),
        replay=lambda record: Verdict(record["verdict"]),
    )
    verb(lab, "freeze", *FREEZE)
    verb(lab, "fetch", *OPERATOR)
    assert verb(lab, "audit", *OPERATOR, "--window", WINDOW, adapters=exact).code == 0
    wrong = dataclasses.replace(exact, replay=lambda record: Verdict.SAT)
    replayed = verb(lab, "replay", *OPERATOR, adapters=wrong)
    assert (replayed.code, codes(replayed)) == (2, ["verdict_mismatch"])
    report = replayed.envelope["data"]["phases"][0]["data"]
    # widget-2 is the first that is contradicted, and the batch ends there.
    assert (report["verified"], report["inconclusive"], report["failed"]) == (1, 0, 1)

    # A batch whose event cannot be written reports what it counted itself, not what the last event holds.
    other = dataclasses.replace(exact, replay=lambda record: Verdict.UNSAT)
    unwritten = raising(BlockedError("synthetic", code="ledger_moved"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Ledger, "append", unwritten)
        again = verb(lab, "replay", *OPERATOR, adapters=other)
    assert codes(again) == ["verdict_mismatch"]
    failed = [
        item["unit_ref"]
        for found in (report, again.envelope["data"]["phases"][0]["data"])
        for item in found["unverified"]
        if item["status"] == "failed"
    ]
    assert len(failed) == 2 and failed[0] != failed[1]


def test_a_failure_in_the_middle_of_audit_reports_the_finished_phases(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    verb(lab, "freeze", *FREEZE)
    verb(lab, "fetch", *OPERATOR)
    checker = patched(
        Checker, check=raising(BlockedError("the checker is not written yet", code="domain_adapter_missing"))
    )
    failed = verb(
        lab,
        "audit",
        *OPERATOR,
        "--window",
        WINDOW,
        adapters=dataclasses.replace(lab.adapters, checker=checker),
    )
    assert (failed.code, codes(failed)) == (3, ["domain_adapter_missing"])
    assert phases(failed) == AUDIT_PHASES[:3]

    resumed = verb(lab, "audit", *OPERATOR, "--window", WINDOW)
    assert (resumed.code, phases(resumed)) == (0, AUDIT_PHASES)


def test_compare_readers_runs_that_step_alone_once_the_population_is_validated(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    verb(lab, "freeze", *FREEZE)
    verb(lab, "fetch", *OPERATOR)
    early = verb(lab, "compare-readers", *OPERATOR)
    assert (early.code != 0, phases(early)) == (True, [])
    checker = patched(Checker, check=raising(AssertionError("no claim is decided yet")))
    adapters = dataclasses.replace(lab.adapters, checker=checker)
    verb(lab, "audit", *OPERATOR, "--window", WINDOW, adapters=adapters)
    compared = verb(lab, "compare-readers", *OPERATOR, adapters=adapters)
    assert (compared.code, phases(compared)) == (0, ["compare_readers"])
    resumed = verb(lab, "audit", *OPERATOR, "--window", WINDOW)
    assert (resumed.code, phases(resumed)) == (0, AUDIT_PHASES)


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_a_missing_data_variable_is_refused_and_freeze_needs_no_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    lab = make_lab(tmp_path)
    if value is None:
        monkeypatch.delenv(DATA_ENV, raising=False)
    else:
        monkeypatch.setenv(DATA_ENV, value)
    refused = run(lab, ["doctor"])
    assert (refused.code, codes(refused)) == (5, ["data_root_missing"])
    assert DATA_ENV in refused.envelope["errors"][0]["message"]

    assert run(lab, ["freeze", *FREEZE]).code == 0
    monkeypatch.setenv(DATA_ENV, str(lab.data))
    assert run(lab, ["doctor"]).code == 0


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        pytest.param(["audit", *OPERATOR], ["--window"], id="audit-window"),
        pytest.param(
            ["fetch", "--agent-id", "a", "--session-id", "s"], ["--git-revision"], id="fetch-revision"
        ),
        pytest.param(
            ["promote", "--agent-id", "a", "--git-revision", "r"], ["--session-id"], id="promote-session"
        ),
        pytest.param(["correct", *OPERATOR], ["--reason"], id="correct-reason"),
        pytest.param(["freeze"], ["--agent-id", "--session-id"], id="freeze-identity"),
        pytest.param(["fetch", *OPERATOR, "--role", "boss"], ["--role"], id="role-choice"),
    ],
)
def test_missing_or_invalid_flags_are_usage_errors_that_name_the_flag(
    tmp_path: Path, argv: list[str], named: list[str]
) -> None:
    lab = make_lab(tmp_path)
    before = snapshot(tmp_path)
    result = run(lab, [argv[0], "--data-dir", str(lab.data), *argv[1:]])
    assert (result.code, codes(result)) == (2, ["usage_invalid"])
    message = result.envelope["errors"][0]["message"]
    assert all(flag in message for flag in named)
    assert snapshot(tmp_path) == before


def test_the_default_contract_is_the_highest_numbered_version(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    program = second_reader(lab.repo / "contracts")
    for version in (9, 10):
        write_json(
            lab.repo / f"contracts/{SLUG}-contract-v{version}.json",
            sourced(
                lab.repo / "contracts",
                exploratory_contract(investigation=SLUG, version=version, second_reader=program),
            ),
        )
    # A name whose suffix is not a number is not a version, whatever its value.
    write_json(
        lab.repo / f"contracts/{SLUG}-contract-vfinal.json",
        exploratory_contract(investigation=SLUG, version=99),
    )
    chosen = verb(lab, "freeze", *FREEZE)
    assert (chosen.code, phases(chosen)) == (0, ["freeze_contract"])
    assert chosen.envelope["data"]["phases"][0]["data"]["version"] == 10

    nine = lab.repo / f"contracts/{SLUG}-contract-v9.json"
    named = verb(lab, "freeze", *FREEZE, "--contract", str(nine))
    assert named.envelope["data"]["phases"][0]["data"]["version"] == 9

    for path in (lab.repo / "contracts").glob(f"{SLUG}-contract-v*.json"):
        path.unlink()
    assert codes(verb(lab, "freeze", *FREEZE)) == ["contract_missing"]


@pytest.mark.parametrize(
    ("checker", "exit_code", "errors", "verdicts"),
    [
        pytest.param(Checker(), 0, [], SYNTHETIC_EXPECTED, id="right"),
        # A claim the solver contradicts is refused by run_synthetic as verdict_mismatch, before the verdict map exists.
        pytest.param(
            claiming(
                lambda result: (
                    {"verdict": "SAT", "subclaims": [{"id": "mean", "verdict": "SAT", "detail": "x"}]}
                    if result["verdict"] == "UNSAT"
                    else {}
                )
            ),
            2,
            ["verdict_mismatch"],
            None,
            id="contradicted",
        ),
        # A checker that gives no decisive verdict for the infeasible case is named in the verdict map.
        pytest.param(
            claiming(
                lambda result: (
                    {
                        "verdict": "UNAVAILABLE",
                        "subclaims": [{"id": "mean", "verdict": "UNAVAILABLE", "detail": "x"}],
                    }
                    if result["verdict"] == "UNSAT"
                    else {}
                )
            ),
            2,
            ["synthetic_mismatch"],
            {"feasible": "SAT", "infeasible": "UNAVAILABLE", "empty": "UNAVAILABLE"},
            id="wrong",
        ),
        pytest.param(
            patched(Checker, check=raising(BlockedError("not written", code="domain_adapter_missing"))),
            3,
            ["domain_adapter_missing"],
            None,
            id="blocked",
        ),
    ],
)
def test_demo_passes_a_right_checker_and_names_the_mismatch_of_a_wrong_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    checker: Any,
    exit_code: int,
    errors: list[str],
    verdicts: dict[str, str] | None,
) -> None:
    lab = make_lab(tmp_path)
    monkeypatch.delenv(DATA_ENV, raising=False)
    before = snapshot(tmp_path)
    result = run(lab, ["demo"], adapters=dataclasses.replace(lab.adapters, checker=checker))
    assert (result.code, codes(result)) == (exit_code, errors)
    assert snapshot(tmp_path) == before  # the demo needs no data root and writes nothing
    if verdicts is not None:
        assert result.envelope["data"] == {"verdicts": verdicts, "expected": SYNTHETIC_EXPECTED}


def test_a_demo_checker_that_prints_leaves_one_envelope_on_stdout(tmp_path: Path) -> None:
    class Chatty(Checker):
        def check(self, claim_id: str, observations: Any, reported: Any, contract: Any) -> Any:
            print("the checker is talking")
            return super().check(claim_id, observations, reported, contract)

    lab = make_lab(tmp_path)
    result = run(lab, ["demo"], adapters=dataclasses.replace(lab.adapters, checker=Chatty()))
    assert result.code == 0
    assert result.stdout.count("\n") == 1
    assert result.envelope["data"]["verdicts"] == SYNTHETIC_EXPECTED


def test_the_log_line_names_the_verb_and_the_ledger_holds_its_event(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    done = run(lab, ["freeze", *FREEZE])
    (line,) = done.stderr.splitlines()
    log = json.loads(line)
    assert (log["command"], log["exit_code"], log["codes"]) == (f"{SLUG} freeze", 0, [])
    (event,) = Ledger(lab.repo / f"investigations/{SLUG}/ledger.jsonl").events()
    assert (event["phase"], event["status"], event["actor"]["role"]) == ("freeze_contract", "ok", "operator")


def test_a_lab_replay_without_a_replay_adapter_says_to_give_one(tmp_path: Path) -> None:
    """An exact derivation is audited with the lab's replay adapter. Replayed without one, it cannot be verified."""
    lab = make_lab(tmp_path)
    exact = dataclasses.replace(
        lab.adapters,
        checker=claiming(lambda result: {"derivation": {"kind": "exact", "payload": "(exact)"}}),
        replay=lambda record: Verdict(record["verdict"]),
    )
    verb(lab, "freeze", *FREEZE)
    verb(lab, "fetch", *OPERATOR)
    assert verb(lab, "audit", *OPERATOR, "--window", WINDOW, adapters=exact).code == 0
    replayed = verb(lab, "replay", *OPERATOR)
    assert (replayed.code, codes(replayed)) == (3, ["replay_inconclusive"])
    assert "adapters have no replay adapter" in replayed.envelope["errors"][0]["next_action"]


@pytest.mark.parametrize("variable_set", [False, True], ids=["variable-unset", "variable-set"])
def test_an_empty_data_dir_is_a_usage_error_and_never_falls_back_to_the_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable_set: bool
) -> None:
    lab = make_lab(tmp_path)
    if variable_set:
        monkeypatch.setenv(DATA_ENV, str(lab.data))
    else:
        monkeypatch.delenv(DATA_ENV, raising=False)
    result = run(lab, ["fetch", "--data-dir", "", *OPERATOR])
    assert (result.code, codes(result)) == (2, ["usage_invalid"])


def _solver_calls(lab: Lab) -> int:
    state = max((lab.data / "state").glob("*.json"), key=lambda path: path.stat().st_mtime)
    return json.loads(state.read_text(encoding="utf-8"))["counters"]["solver_calls"]


def test_the_solver_call_rule_in_the_agent_doc_is_what_a_real_run_spends(tmp_path: Path) -> None:
    """BETTONG_AGENT.md's rule, measured on a real run. D is the units that can be decided: the empty unit has no
    reported value, so it is UNAVAILABLE and never decided, and D is 2 here. G is the golden units."""
    (tmp_path / "repo").mkdir()
    init_investigation(SLUG, tmp_path / "repo")
    doc = (tmp_path / "repo" / "BETTONG_AGENT.md").read_text(encoding="utf-8")
    for formula in ("3·D + 2·G", "2·D + G", "each `replay`: D"):
        assert formula in doc
    decidable = sum(1 for published, readings in CASES.values() if published is not None and readings)
    golden = len(GOLDEN)

    lab = make_lab(tmp_path / "lab")
    verb(lab, "freeze", *FREEZE)
    verb(lab, "fetch", *OPERATOR)

    def spend(name: str, *flags: str) -> int:
        before = _solver_calls(lab)
        assert verb(lab, name, *flags).code == 0
        return _solver_calls(lab) - before

    full_pass = (
        spend("audit", *OPERATOR, "--window", WINDOW)
        + spend("qualify", *OPERATOR)
        + spend("review", *review_flags(lab))
        + spend("candidate", *OPERATOR)
        + spend("attest", *verifier())
    )
    assert full_pass == 3 * decidable + 2 * golden
    assert verb(lab, "promote", *OPERATOR).code == 0

    reproduction = (
        spend("fetch", *OPERATOR)
        + spend("audit", *OPERATOR, "--window", WINDOW)
        + spend("qualify", *OPERATOR)
        + spend("candidate", *OPERATOR)
    )
    assert reproduction == 2 * decidable + golden
    assert spend("replay", *OPERATOR) == decidable


def lean_make_lab(base: Path) -> tuple[Lab, Adapters]:
    """make_lab whose contract needs the fake re-decider (engine lean). The adapters returned carry its LeanBridge,
    so every verb that replays must be given them.
    """
    lab = make_lab(base)
    command = write_redecider(base)
    contract = lab.repo / f"contracts/{SLUG}-contract-v1.json"
    document = json.loads(contract.read_text(encoding="utf-8"))
    document["solver"] = independent(command)
    write_json(contract, document)
    return lab, dataclasses.replace(lab.adapters, lean=LeanBridge(command, 10, UnitLean()))


def test_a_lab_replay_with_the_re_decider_gone_exits_non_zero_and_names_it(tmp_path: Path) -> None:
    lab, adapters = lean_make_lab(tmp_path)
    verb(lab, "freeze", *FREEZE)
    verb(lab, "fetch", *OPERATOR)
    assert verb(lab, "audit", *OPERATOR, "--window", WINDOW, adapters=adapters).code == 0
    Path(adapters.lean.command[0]).unlink()
    replayed = verb(lab, "replay", *OPERATOR, adapters=adapters)
    assert replayed.code == 5
    assert codes(replayed) == ["redecider_missing"]


@pytest.mark.parametrize(
    "has_replay_adapter", [True, False], ids=["with-replay-adapter", "without-replay-adapter"]
)
def test_a_lab_replay_whose_re_decider_is_unavailable_is_not_told_it_has_no_replay_adapter(
    tmp_path: Path, has_replay_adapter: bool
) -> None:
    lab, adapters = lean_make_lab(tmp_path)
    if has_replay_adapter:
        adapters = dataclasses.replace(adapters, replay=lambda record: Verdict(record["verdict"]))
    verb(lab, "freeze", *FREEZE)
    verb(lab, "fetch", *OPERATOR)
    assert verb(lab, "audit", *OPERATOR, "--window", WINDOW, adapters=adapters).code == 0
    answer(tmp_path, {**DECIDED, "widget-1": "UNAVAILABLE"})
    replayed = verb(lab, "replay", *OPERATOR, adapters=adapters)
    assert (replayed.code, codes(replayed)) == (3, ["replay_inconclusive"])
    next_action = replayed.envelope["errors"][0]["next_action"]
    assert "no replay adapter" not in next_action
    assert "second method failed" in next_action


def test_restricted_lab_error_and_debug_do_not_expose_private_values(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    path = lab.repo / "contracts" / "data-sources.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["sources"][0].update(restricted=True, licence="synthetic licence")
    path.write_text(json.dumps(data), encoding="utf-8")
    secret = "private-marker-value"
    result = verb(lab, "fetch", "--agent-id", secret, "--session-id", "s", "--debug")
    assert result.code != 0
    assert secret not in result.stdout + result.stderr
    assert result.envelope["errors"][0]["message"] == "The command failed."
