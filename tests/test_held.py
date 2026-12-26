"""What holds a record to its own rows, and a run to the same state whatever cut it short.

Uses the tank lab of test_declared: "total" is a declared claim, "seen" a lab claim over the same units.
"""

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from lab import asset, refused
from test_declared import (
    ATTEST,
    CANDIDATE,
    CHECK,
    CONTROLS,
    ONE,
    QUALIFY,
    SEEN,
    TWO,
    UNITS,
    Record,
    build_kit,
    by_unit,
    copied,
    every,
    forge_candidate,
    make,
    on,
    opened,
    rekit,
    timing_out,
    with_decision,
    with_payload,
)

import bettong.rules
from bettong import pipeline, worker
from bettong.canonical import canonical_json_bytes, seal_record
from bettong.errors import BettongError
from bettong.evidence import decide_record, received, replay_declared, replay_evidence, replayer
from bettong.linear import Answer
from bettong.replaykit import verify_replay_kit
from bettong.solver import SolverResult, Verdict, run_solver
from bettong.testing import exploratory_contract


@pytest.fixture(scope="module")
def made(tmp_path_factory: pytest.TempPathFactory) -> tuple[Any, Path, list[Record]]:
    """A candidate with both claims, its kit and its records."""
    root = tmp_path_factory.mktemp("held")
    lab = make(root / "lab", claims=(TWO, SEEN))
    lab.reach(CANDIDATE)
    with opened(lab, session="session-look") as run:
        records = every(run)
    return lab, build_kit(lab, root / "kit"), records


def _value(path: str, value: Any) -> Any:
    def change(record: Record, honest: Any) -> None:
        *keys, last = path.split(".") if isinstance(path, str) else path
        target: Any = record
        for key in keys:
            target = target[int(key) if isinstance(target, list) else key]
        target[last] = value

    return change


def _reported(record: Record, honest: Any) -> None:
    record["reported"] = {"tank.total": "999"}


def _rows(record: Record, honest: Any) -> None:
    record["rows"]["tank"][0]["values"]["total"] = "77"


def _no_rows(record: Record, honest: Any) -> None:
    record["rows"] = {}


def _not_published(record: Record, honest: Any) -> None:
    record["rows"]["tank"] = []
    record["source"]["ref"] = record["rows"]["logs"][0]["ref"]
    record["reported"] = {"tank.total": None}
    record["verdict"] = "UNAVAILABLE"


def _missing_but_decided(record: Record, honest: Any) -> None:
    record["verdict"] = "SAT"
    record["derivation"] = honest["u1"]["derivation"]
    record["subclaims"] = []


FORGED = {
    "reported": ("u1", _reported, "verdict_mismatch"),
    "rows": ("u1", _rows, "verdict_mismatch"),
    "no rows": ("u1", _no_rows, "rows_invalid"),
    "no published row": ("u1", _not_published, "evidence_inconsistent"),
    "decided on a missing number": ("u6", _missing_but_decided, "verdict_mismatch"),
    "a note in the grain": ("u1", _value("subject.grain.note", "admitted"), "evidence_inconsistent"),
}


@pytest.mark.parametrize("name", FORGED)
def test_a_lab_record_that_its_rows_do_not_bear_out_is_refused(
    made: tuple[Any, Path, list[Record]], tmp_path: Path, name: str
) -> None:
    lab, kit, records = made
    unit, change, code = FORGED[name]
    honest = by_unit(records, "seen")
    twin = copied(lab, tmp_path / "lab")
    with opened(twin) as run:
        forge_candidate(run, ("seen", unit), lambda r, _: change(r, honest))
    with opened(twin, session="session-verifier", role="verifier") as run:
        refused(code, twin.phase, run, ATTEST)
    forged = rekit(kit, tmp_path / "kit", on(("seen", unit), lambda r, _: change(r, honest), honest))
    refused(code, verify_replay_kit, forged, solver=run_solver)
    record = deepcopy(honest[unit])
    change(record, honest)
    refused(code, replay_evidence, seal_record(record), solver=run_solver, contract=_contract(lab))


def _contract(lab: Any) -> dict[str, Any]:
    with opened(lab, session="session-look") as run:
        return deepcopy(run.contract)


def test_a_record_of_another_contract_or_with_another_text_of_its_decision_is_refused(
    made: tuple[Any, Path, list[Record]],
) -> None:
    lab, _, records = made
    contract = _contract(lab)
    record = by_unit(records, "seen")["u1"]
    other = seal_record({**record, "contract": {**record["contract"], "version": 7}})
    refused("contract_mismatch", replay_evidence, other, solver=run_solver, contract=contract)
    spaced = deepcopy(by_unit(records)["u1"])
    with_payload(spaced, " " + spaced["derivation"]["payload"])
    refused("verdict_mismatch", replay_evidence, seal_record(spaced), contract=contract)


# Time


def _short_of_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pipeline, "_time_left", lambda run: 0.5)


def test_a_timeout_in_less_time_than_the_contracts_is_over_budget_not_unknown(
    made: tuple[Any, Path, list[Record]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab, _, records = made
    under = replayer(_contract(lab))
    rows = by_unit(records)["u1"]["rows"]
    sources = {row["source_sha256"]: {"id": "s", "url": "local:s", "sha256": row["source_sha256"]}
               for found in rows.values() for row in found}  # fmt: skip
    monkeypatch.setattr(
        bettong.rules, "solve_problem", lambda *a, **k: Answer(Verdict.TIMEOUT, None, "timeout")
    )
    refused("budget_exceeded", decide_record, under, "total", "u1", rows, sources, timeout_seconds=0.5)
    record, _ = decide_record(under, "total", "u1", rows, sources, timeout_seconds=under.timeout)
    assert record["verdict"] == "UNKNOWN"


def test_a_checkers_payload_that_times_out_in_less_time_is_over_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = make(tmp_path / "lab", claims=(SEEN,))
    lab.adapters["solver"] = lambda payload, seconds: SolverResult(Verdict.TIMEOUT, "timeout", "z3")
    lab.reach("validate_population")
    _short_of_time(monkeypatch)
    with opened(lab) as run:
        refused("budget_exceeded", lab.advance, run, CHECK)


# The solver's word


def test_a_solvers_word_behind_a_missing_number_is_counted_and_decided_again(tmp_path: Path) -> None:
    number = {"kind": "number", "unit": "litres", "whole": False, "missing": [""]}
    table = {"id": "p", "role": "reported", "description": "p", "key": [],
             "fields": [{"id": name, "meaning": name, **number} for name in ("a", "b")]}  # fmt: skip
    exact = {"radius": {"constant": "0"}, "exact_because": "x"}

    def reading(id: str, right: dict[str, str], uses: list[str]) -> dict[str, Any]:
        equation = {"left": [{"field": "p.a"}], "is": "=", "right": [right]}
        return {"id": id, "description": id, "uses": dict.fromkeys(uses, exact), "unknowns": {},
                "equations": [equation]}  # fmt: skip

    claim = {"id": "c", "description": "c", "population_id": "widgets", "check": "linear", "expect": {},
             "readings": [reading("one", {"constant": "1", "unit": "litres"}, ["p.a"]),
                          reading("two", {"field": "p.b"}, ["p.a", "p.b"])]}  # fmt: skip
    golden = {"golden_ref": "g", "golden_sha256": "0" * 64, "expected": {"c": {"g": "SAT"}}}
    contract = exploratory_contract(tables=[table], claims=[claim], regression=golden)
    under = replayer(contract)
    rows = {"p": [{"ref": "x", "source_sha256": "a" * 64, "values": {"a": "2", "b": ""}}]}
    sources = {"a" * 64: {"id": "s", "url": "local:s", "sha256": "a" * 64}}
    record, said = decide_record(under, "c", "u", rows, sources, timeout_seconds=under.timeout)
    said["readings"][0].update(result="undecided", reason="timeout", certificate=None)
    said.update(reason="timeout", verdict="UNKNOWN")
    with_decision(record, said)
    found = replay_evidence(seal_record(record), contract=contract)
    assert (found.detail, found.unproven) == ("missing_data", True)
    again = pytest.raises(BettongError, replay_declared, seal_record(record), under,
                          timeout_seconds=under.timeout)  # fmt: skip
    assert again.value.code == "verdict_mismatch"


def test_qualification_counts_as_unproven_what_a_kit_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = make(tmp_path / "lab", {name: UNITS[name] for name in ("u1", "u2", "u5")}, claims=(ONE,),
               promotion=("1/4", 1))  # fmt: skip
    lab.reach("validate_population")
    real = bettong.rules.solve_problem

    def slow(problem: Any, **options: Any) -> Any:
        if "Fraction(89, 20)" in str(problem.equations) + str(problem.values):  # u2, every time
            return Answer(Verdict.TIMEOUT, None, "timeout")
        return real(problem, **options)

    monkeypatch.setattr(bettong.rules, "solve_problem", slow)
    with opened(lab) as run:
        lab.advance(run, QUALIFY)
        counted = asset(run, "qualification")["unproven"]
    assert counted == {"total": 1}
    assert verify_replay_kit(build_kit(lab, tmp_path / "kit"), workers=1).unproven == counted


# The same state however many workers, and whatever ran out of time


def _checked(
    lab: Any, root: Path, workers: int, patch: pytest.MonkeyPatch, times: int
) -> tuple[Any, list[str]]:
    twin = copied(lab, root)
    with patch.context() as inside, opened(twin, workers) as run:
        timing_out(inside, times)
        twin.advance(run, CHECK)
        return every(run), [entry["sha256"] for entry in asset(run, "evidence")["packs"]]


def test_packs_are_cut_as_if_the_final_decisions_had_been_there_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = make(tmp_path / "lab", claims=(ONE,))
    lab.reach("validate_population")
    for size in (2000, 3000, 4000, 5000):
        monkeypatch.setattr(pipeline, "PACK_BYTES", size)
        assert _checked(lab, tmp_path / f"a{size}", 1, monkeypatch, 0) == _checked(
            lab, tmp_path / f"b{size}", 1, monkeypatch, 2
        )


def test_a_record_decided_again_is_held_to_the_record_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = make(tmp_path / "lab", {"u1": UNITS["u3"]}, claims=(TWO,))
    lab.reach("validate_population")
    records, _ = _checked(lab, tmp_path / "plain", 1, monkeypatch, 0)
    monkeypatch.setattr(pipeline, "MAX_RECORD_BYTES", len(canonical_json_bytes(records[0])) - 1)
    timing_out(monkeypatch, 2)  # the record of the timeout fits, the final one does not
    with opened(lab) as run:
        refused("record_too_large", lab.advance, run, CHECK)


def test_a_failed_run_is_charged_the_same_for_any_number_of_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "_FEW", 1)
    monkeypatch.setattr(pipeline, "PACK_UNITS", 1)
    lab = make(tmp_path / "lab", claims=(ONE,))
    lab.reach("validate_population")
    charged = []
    for workers in (1, 4):
        twin = copied(lab, tmp_path / str(workers))
        with monkeypatch.context() as patch, opened(twin, workers) as run:
            real, stored = run.store.put_pack, []

            def failing(lines: Any, real: Any = real, stored: list[str] = stored) -> str:
                if len(stored) == 1:
                    raise OSError
                stored.append(real(lines))
                return stored[-1]

            patch.setattr(run.store, "put_pack", failing)
            with pytest.raises(BettongError):
                twin.advance(run, CHECK)
            charged.append(run.usage.solver_calls)
    assert charged[0] == charged[1] > 0


def test_the_solver_calls_charged_are_those_made(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab = make(tmp_path / "lab")
    lab.reach("build_audit_report")
    calls = timing_out(monkeypatch, 0)
    with opened(lab) as run:
        before = run.usage.solver_calls
        lab.advance(run, QUALIFY)
        assert run.usage.solver_calls - before == len(calls)


@pytest.mark.parametrize("controls", [None, 7, {"a": 1}, [CONTROLS[0], None]])
def test_junk_for_controls_is_a_failed_adapter(tmp_path: Path, controls: Any) -> None:
    lab = make(tmp_path / "lab", claims=(ONE,))
    lab.reach("build_audit_report")
    lab.adapters["controls"] = controls
    with opened(lab) as run:
        refused("adapter_failed", lab.phase, run, QUALIFY)


# Size


@pytest.mark.parametrize(("name", "value"), [("MAX_UNIT_BYTES", 400), ("MAX_CLAIM_CELLS", 2)])
@pytest.mark.parametrize("claim", [ONE, SEEN], ids=["linear", "lab"])
def test_a_unit_no_record_could_hold_is_refused_when_the_population_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: int, claim: dict[str, Any]
) -> None:
    lab = make(tmp_path / "lab", claims=(claim,))
    lab.reach("register_sources")
    monkeypatch.setattr(pipeline, name, value)
    with opened(lab) as run:
        error = refused("unit_too_large", lab.advance, run, "decode_population")
    assert "pack 0, unit 0" in str(error) and "u1" not in str(error)


def test_read_unit_reads_no_more_cells_than_its_limit(
    made: tuple[Any, Path, list[Record]], monkeypatch: pytest.MonkeyPatch
) -> None:
    lab, _, records = made
    monkeypatch.setattr(bettong.rules, "MAX_CLAIM_CELLS", 2)
    refused("unit_too_large", replay_evidence, by_unit(records)["u1"], contract=_contract(lab))


def test_a_worker_loads_the_rules_of_a_contract_once(made: tuple[Any, Path, list[Record]]) -> None:
    sent = replayer(_contract(made[0])).sent()
    assert received(sent).rules is received(sent).rules
