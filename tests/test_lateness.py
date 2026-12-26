"""Results already seen in one exploratory investigation constrain later readings."""

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from lab import asset, sourced, write_json
from test_declared import ONE, TWO, UNITS, by_unit, every, flows, linear, make, opened

import bettong.rules
from bettong.contracts import load_contract


def study(root: Path, claim: dict[str, Any] = ONE) -> Any:
    return make(root, {"u1": UNITS["u1"], "u2": UNITS["u2"]}, claims=(claim,), freeze=False)


def edition(lab: Any, claim: dict[str, Any], **changes: Any) -> None:
    contract = load_contract(lab.contract_path)
    contract.update(version=contract["version"] + 1, claims=[deepcopy(claim)], **changes)
    write_json(lab.contract_path, sourced(lab.root, contract))


def checked(lab: Any, session: str = "session-1") -> dict[str, dict[str, Any]]:
    with opened(lab, session=session) as run:
        lab.advance(run, "check_population")
        return by_unit(every(run), run.contract["claims"][0]["id"])


def test_event_is_durable_before_the_first_decision_and_linked_to_terminal_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = study(tmp_path / "lab")
    real = bettong.rules.solve_problem
    seen = []

    def solve(problem: Any, **options: Any) -> Any:
        events = lab.ledger.events()
        marker = [event for event in events if event["phase"] == "results_started"]
        assert marker, "the first decision must follow a durable results_started event"
        seen.append(marker[-1])
        return real(problem, **options)

    monkeypatch.setattr(bettong.rules, "solve_problem", solve)
    checked(lab)
    assert seen
    marker = seen[0]
    terminal = [e for e in lab.ledger.events() if e["phase"] == "check_population"][-1]
    assert terminal["inputs"]["results_started"] == marker["hash"]
    assert {"frame", "observations", "started", "total/half-hours"} <= marker["outputs"].keys()
    with opened(lab) as run:
        assert run.store.get_asset(marker["outputs"]["frame"]) == asset(run, "frame")


def test_new_reading_cannot_turn_a_seen_contradiction_into_a_headline_fit(tmp_path: Path) -> None:
    lab = study(tmp_path / "lab")
    first = checked(lab)
    assert first["u2"]["verdict"] == "UNSAT"
    # The second reading fits u2 exactly, but was declared only after the first result.
    added = linear(flows("half-hours", "1/2"), flows("late", "3/4"))
    edition(lab, added)
    later = checked(lab, "session-2")
    assert later["u2"]["late"] == ["late"]
    assert later["u2"]["dropped"] == []
    assert later["u2"]["verdict"] == "UNSAT"


def test_dropping_an_earlier_reading_cannot_create_a_contradiction(tmp_path: Path) -> None:
    lab = study(tmp_path / "lab", TWO)
    checked(lab)
    edition(lab, linear(flows("half-hours", "1/2")))
    later = checked(lab, "session-2")
    assert len(later["u2"]["dropped"]) == 1
    assert later["u2"]["late"] == []
    assert later["u2"]["verdict"] == "UNKNOWN"
    assert later["u1"]["verdict"] == "SAT"


@pytest.mark.parametrize(
    "change", ["rename reading", "rename claim", "reorder", "description", "longer timeout"]
)
def test_names_order_descriptions_and_longer_timeout_do_not_make_a_reading_late(
    tmp_path: Path, change: str
) -> None:
    lab = study(tmp_path / "lab", TWO)
    checked(lab)
    contract = load_contract(lab.contract_path)
    claim = deepcopy(contract["claims"][0])
    if change == "rename reading":
        claim["readings"][0]["id"] = "renamed"
    elif change == "rename claim":
        claim["id"] = "renamed"
        contract["regression"]["expected"]["renamed"] = contract["regression"]["expected"].pop("total")
    elif change == "reorder":
        claim["readings"].reverse()
    elif change == "description":
        claim["description"] = "A corrected description"
        claim["readings"][0]["description"] = "A corrected reading description"
    else:
        contract["solver"]["timeout_seconds"] += 1
    contract["version"] += 1
    contract["claims"] = [claim]
    write_json(lab.contract_path, contract)
    later = checked(lab, "session-2")
    assert all(record["late"] == [] and record["dropped"] == [] for record in later.values())
    assert later["u1"]["verdict"] == "SAT"
    assert later["u2"]["verdict"] == "UNSAT"


@pytest.mark.parametrize("change", ["radius", "missing code", "expected keys", "lower timeout"])
def test_verdict_changing_declarations_cannot_be_hidden_by_the_same_id(tmp_path: Path, change: str) -> None:
    lab = study(tmp_path / "lab")
    checked(lab)
    contract = load_contract(lab.contract_path)
    claim = contract["claims"][0]
    if change == "radius":
        claim["readings"][0]["uses"]["tank.total"]["radius"] = {"constant": "10"}
    elif change == "missing code":
        contract["tables"][0]["fields"][0]["missing"].append("-998")
    elif change == "expected keys":
        claim["expect"]["logs"]["keys"] = [["0"], ["2"]]
    else:
        contract["solver"]["timeout_seconds"] -= 1
    contract["version"] += 1
    write_json(lab.contract_path, contract)
    later = checked(lab, "session-2")
    assert later["u2"]["late"] == ["half-hours"]
    assert later["u2"]["verdict"] == "UNKNOWN"


def test_new_unit_does_not_inherit_the_lateness_of_an_old_unit(tmp_path: Path) -> None:
    from test_declared import Reader

    lab = study(tmp_path / "lab")
    checked(lab)
    edition(lab, linear(flows("half-hours", "1/2"), flows("late", "3/4")))
    units = {"u1": UNITS["u1"], "u2": UNITS["u2"], "u3": UNITS["u2"]}
    write_json(lab.archive_path, units)
    lab.adapters["reader"] = Reader(units)
    later = checked(lab, "session-2")
    assert later["u2"]["late"] == ["late"]
    assert later["u3"]["late"] == []
    assert later["u3"]["verdict"] == "SAT"


@pytest.mark.parametrize("missing", ["frame", "observations", "started"])
def test_missing_earlier_asset_blocks_rather_than_assuming_no_exposure(tmp_path: Path, missing: str) -> None:
    from lab import refused
    from test_declared import Reader

    lab = study(tmp_path / "lab")
    checked(lab)
    marker = next(e for e in lab.ledger.events() if e["phase"] == "results_started")
    (lab.data_root / "assets" / f"{marker['outputs'][missing]}.json").unlink()
    units = {"u2": ("4.6", ["2", "4"])}
    write_json(lab.archive_path, units)
    lab.adapters["reader"] = Reader(units)
    edition(lab, linear(flows("half-hours", "1/2"), flows("late", "3/4")))
    with opened(lab, session="session-2") as run:
        refused("earlier_results_missing", lab.advance, run, "check_population")


def test_failed_attempt_proving_zero_decisions_does_not_make_a_fix_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bettong.errors import BettongError

    lab = study(tmp_path / "lab")
    with opened(lab) as run:
        lab.advance(run, "compare_readers")
        with monkeypatch.context() as patch:

            def fail(*args: Any, **kwargs: Any) -> Any:
                raise RuntimeError("synthetic failure before any decision returns")

            patch.setattr(bettong.rules, "solve_problem", fail)
            with pytest.raises(BettongError):
                lab.phase(run, "check_population")
        marker = next(e for e in lab.ledger.events() if e["phase"] == "results_started")
        terminal = [e for e in lab.ledger.events() if e["phase"] == "check_population"][-1]
        assert terminal["status"] == "failed"
        assert terminal["inputs"]["results_started"] == marker["hash"]
        assert run.store.get_asset(terminal["outputs"]["decided"]) == {"decided": 0}
    edition(lab, linear(flows("half-hours", "1/2"), flows("fixed", "3/4")))
    later = checked(lab, "session-2")
    assert later["u2"]["late"] == []
    assert later["u2"]["verdict"] == "SAT"


def test_golden_units_are_exposed_by_the_prior_event(tmp_path: Path) -> None:
    from test_declared import GOLD, Reader

    lab = study(tmp_path / "lab")
    checked(lab)
    edition(lab, linear(flows("half-hours", "1/2"), flows("late", "3/4")))
    units = {"gold-sat": GOLD["gold-sat"]}
    write_json(lab.archive_path, units)
    lab.adapters["reader"] = Reader(units)
    later = checked(lab, "session-2")
    assert later["gold-sat"]["late"] == ["late"]
    assert later["gold-sat"]["verdict"] == "SAT"


def test_interruption_without_a_zero_decision_record_is_treated_as_exposure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lab import Killed, kill_at

    from bettong.errors import BettongError

    lab = study(tmp_path / "lab")
    with opened(lab) as run:
        lab.advance(run, "compare_readers")
        with monkeypatch.context() as patch:
            kill_at(patch, bettong.rules, "solve_problem")
            with pytest.raises((Killed, BettongError)):
                lab.phase(run, "check_population")
    marker = next(e for e in lab.ledger.events() if e["phase"] == "results_started")
    assert not any(e["phase"] == "check_population" and e["seq"] > marker["seq"] for e in lab.ledger.events())
    edition(lab, linear(flows("half-hours", "1/2"), flows("late", "3/4")))
    later = checked(lab, "session-2")
    assert later["u2"]["late"] == ["late"]
    assert later["u2"]["verdict"] == "UNSAT"


def test_changed_data_alone_does_not_make_an_existing_reading_late(tmp_path: Path) -> None:
    from test_declared import Reader

    lab = study(tmp_path / "lab")
    first = checked(lab)
    assert first["u2"]["verdict"] == "UNSAT"
    edition(lab, ONE)
    units = {"u2": ("3.0", ["2", "4"])}
    write_json(lab.archive_path, units)
    lab.adapters["reader"] = Reader(units)
    later = checked(lab, "session-2")
    assert later["u2"]["late"] == []
    assert later["u2"]["dropped"] == []
    assert later["u2"]["verdict"] == "SAT"


def test_identical_retry_after_zero_decisions_still_exposes_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bettong.errors import BettongError

    lab = study(tmp_path / "lab")
    with opened(lab) as run:
        lab.advance(run, "compare_readers")
        with monkeypatch.context() as patch:

            def fail(*args: Any, **kwargs: Any) -> Any:
                raise RuntimeError("synthetic failure")

            patch.setattr(bettong.rules, "solve_problem", fail)
            with pytest.raises(BettongError):
                lab.phase(run, "check_population")
        lab.phase(run, "check_population")
    edition(lab, linear(flows("half-hours", "1/2"), flows("late", "3/4")))
    later = checked(lab, "session-2")
    assert later["u2"]["late"] == ["late"]
    assert later["u2"]["verdict"] == "UNSAT"


def test_lost_state_cannot_erase_ledger_exposure(tmp_path: Path) -> None:
    lab = study(tmp_path / "lab")
    checked(lab)
    with opened(lab) as run:
        state_path = run.state_path
    state_path.unlink()
    edition(lab, linear(flows("half-hours", "1/2"), flows("late", "3/4")))
    assert checked(lab, "session-2")["u2"]["late"] == ["late"]


def test_new_data_root_with_same_ledger_cannot_hide_missing_history(tmp_path: Path) -> None:
    from lab import refused

    lab = study(tmp_path / "lab")
    checked(lab)
    lab.data_root = tmp_path / "new-data"
    edition(lab, linear(flows("half-hours", "1/2"), flows("late", "3/4")))
    with opened(lab, session="session-2") as run:
        refused("earlier_results_missing", lab.advance, run, "check_population")


def test_history_counts_changed_data_and_removed_verdicts(tmp_path: Path) -> None:
    from test_declared import Reader

    lab = study(tmp_path / "lab")
    checked(lab)
    edition(lab, ONE)
    units = {"u2": ("3.0", ["2", "4"])}
    write_json(lab.archive_path, units)
    lab.adapters["reader"] = Reader(units)
    with opened(lab, session="session-2") as run:
        lab.advance(run, "build_audit_report")
        history = asset(run, "audit")["headline"]["history"]
    assert history["claims"]["total"]["data_changed"] == 1
    assert history["claims"]["total"]["verdict_changed"] == 1
    assert history["claims"]["total"]["added_after_results"] == 0
    assert history["no_longer_expected"]["total"].get("SAT") == 1


@pytest.mark.parametrize("field", ["late", "dropped"])
def test_rebuilding_audit_refuses_resealed_forged_lateness(tmp_path: Path, field: str) -> None:
    from lab import refused
    from test_declared import forge_check

    lab = study(tmp_path / "lab", TWO)
    checked(lab)
    edition(lab, linear(flows("half-hours", "1/2"), flows("late", "3/4")))
    with opened(lab, session="session-2") as run:
        lab.advance(run, "check_population")

        def lie(record: dict[str, Any], honest: Any) -> None:
            record[field] = []

        forge_check(run, ("total", "u1"), lie)
        lab.advance(run, "build_audit_report")
        refused("lateness_mismatch", lab.phase, run, "qualify_investigation")
