"""Late-only missing numbers must not erase a timely decision."""

from copy import deepcopy
from dataclasses import replace
from datetime import date
from typing import Any

import pytest
from test_declared import LOGS, TANK, _number, flows, linear

from bettong.evidence import check_held, decide_record, replay_declared, replay_evidence, replayer
from bettong.testing import exploratory_contract


@pytest.mark.parametrize(("total", "expected"), [("3.0", "SAT"), ("4.5", "UNSAT")])
@pytest.mark.parametrize("new_extra", [True, False])
def test_out_of_period_late_missing_field_does_not_veto(total: str, expected: str, new_extra: bool) -> None:
    tank = deepcopy(TANK)
    tank["fields"].extend(
        [_number("extra", "litres"), {"id": "day", "kind": "text", "meaning": "day", "missing": [""]}]
    )
    late = flows("late", "1/2")
    late["uses"]["tank.extra"] = late["uses"].pop("tank.total")
    late["equations"][0]["left"] = [{"field": "tank.extra"}]
    claim = linear(flows("half-hours", "1/2"), late, flows("other", "1"))
    golden = {"golden_ref": "g", "golden_sha256": "0" * 64, "expected": {"total": {"g": "SAT"}}}
    under = replayer(exploratory_contract(tables=[tank, LOGS], claims=[claim], regression=golden))
    dates = {
        "total": (
            (("tank", "day"),),
            (
                ("half-hours", date(2020, 1, 1).toordinal(), date(2020, 12, 31).toordinal()),
                ("late", date(2021, 1, 1).toordinal(), date(2021, 12, 31).toordinal()),
                ("other", date(2020, 1, 1).toordinal(), date(2020, 12, 31).toordinal()),
            ),
        )
    }
    under = under._replace(rules=replace(under.rules, dates=dates))
    digest = "a" * 64
    rows = {
        "tank": [
            {
                "ref": "tank",
                "source_sha256": digest,
                "values": {"total": total, "extra": "-999", "day": "2020-06-01"},
            }
        ],
        "logs": [
            {"ref": f"log {n}", "source_sha256": digest, "values": {"n": str(n), "rate": rate}}
            for n, rate in enumerate(("2", "4"))
        ],
    }
    sources = {digest: {"id": "s", "url": "local:s", "sha256": digest}}
    record, _ = decide_record(
        under,
        "total",
        "u",
        rows,
        sources,
        timeout_seconds=under.timeout,
        late=["late", "other"] if new_extra else ["other"],
    )
    assert record["left_out"] == ["late"]
    assert record["with_late"] == "UNAVAILABLE"
    # A missing field of a pre-existing reading still has its original effect when another reading is added.
    assert record["verdict"] == (expected if new_extra else "UNAVAILABLE")
    outcome = replay_declared(record, under, timeout_seconds=under.timeout)
    assert outcome.status == ("verified" if new_extra else "inconclusive")


@pytest.mark.parametrize("late_field", ["tank.extra", "logs.extra"])
@pytest.mark.parametrize(("total", "expected"), [("3.0", "SAT"), ("4.5", "UNSAT")])
def test_missing_late_only_number_preserves_timely_verdict(
    late_field: str, total: str, expected: str
) -> None:
    tank, logs = deepcopy(TANK), deepcopy(LOGS)
    table, name = late_field.split(".")
    (tank if table == "tank" else logs)["fields"].append(
        _number(name, "litres" if table == "tank" else "litres/hours")
    )
    late = flows("late", "1/2")
    if table == "tank":
        late["uses"][late_field] = late["uses"].pop("tank.total")
        late["equations"][0]["left"] = [{"field": late_field}]
    else:
        late["uses"][late_field] = late["uses"].pop("logs.rate")
        late["equations"][0]["right"][0]["sum"] = late_field
    claim = linear(flows("half-hours", "1/2"), late)
    golden = {"golden_ref": "g", "golden_sha256": "0" * 64, "expected": {"total": {"g": "SAT"}}}
    contract = exploratory_contract(tables=[tank, logs], claims=[claim], regression=golden)
    under = replayer(contract)
    digest = "a" * 64
    rows: dict[str, list[dict[str, Any]]] = {
        "tank": [{"ref": "tank", "source_sha256": digest, "values": {"total": total}}],
        "logs": [
            {"ref": f"log {n}", "source_sha256": digest, "values": {"n": str(n), "rate": rate}}
            for n, rate in enumerate(("2", "4"))
        ],
    }
    for row in rows[table]:
        row["values"][name] = "-999"
    sources = {digest: {"id": "s", "url": "local:s", "sha256": digest}}
    record, decision = decide_record(
        under, "total", "u", rows, sources, timeout_seconds=under.timeout, late=["late"]
    )
    assert decision["verdict"] == expected
    assert record["verdict"] == expected
    check_held(record, under.rules)
    assert replay_declared(record, under, timeout_seconds=under.timeout).status == "verified"
    assert replay_evidence(record, contract=contract).status == "verified"


def test_missing_timely_number_still_makes_the_record_unavailable() -> None:
    claim = linear(flows("half-hours", "1/2"))
    golden = {"golden_ref": "g", "golden_sha256": "0" * 64, "expected": {"total": {"g": "SAT"}}}
    contract = exploratory_contract(tables=[TANK, LOGS], claims=[claim], regression=golden)
    under = replayer(contract)
    digest = "a" * 64
    rows = {
        "tank": [{"ref": "tank", "source_sha256": digest, "values": {"total": ""}}],
        "logs": [
            {"ref": f"log {n}", "source_sha256": digest, "values": {"n": str(n), "rate": rate}}
            for n, rate in enumerate(("2", "4"))
        ],
    }
    sources = {digest: {"id": "s", "url": "local:s", "sha256": digest}}
    record, _ = decide_record(under, "total", "u", rows, sources, timeout_seconds=under.timeout)
    assert record["verdict"] == "UNAVAILABLE"
    assert replay_evidence(record, contract=contract).status == "inconclusive"


def test_only_tables_needed_by_timely_decisions_count_toward_reader_minimum(tmp_path) -> None:
    from test_declared import make

    from bettong.audit import ReaderCounts, _second_failures
    from bettong.contracts import load_contract
    from bettong.second import listed_sha256

    lab = make(tmp_path / "lab", freeze=False)
    contract = load_contract(lab.contract_path)
    contract["tables"].append({**deepcopy(LOGS), "id": "extra"})
    claim = contract["claims"][0]
    claim["expect"]["extra"] = deepcopy(claim["expect"]["logs"])
    late = claim["readings"][1]
    late["uses"]["extra.rate"] = late["uses"].pop("logs.rate")
    late["equations"][0]["right"][0]["sum"] = "extra.rate"
    counts = ReaderCounts(contract)
    counts.add("total", {"late": [late["id"]], "verdict": "SAT"})
    claims = {"total": {"check": "linear", "expected": 1, "compatible": 1, "contradictory": 0}}
    found = {
        "program_sha256": listed_sha256(contract["second_reader"]["files"]),
        "pairs": {"total": 1},
        "rows": {"tank": 1, "logs": 2, "extra": 0},
        "verdicts": {},
    }
    assert _second_failures(found, contract, claims, counts) == []
    found["rows"]["logs"] = 0
    assert _second_failures(found, contract, claims, counts)[0]["code"] == "audit_mismatch"
