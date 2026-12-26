"""Late-only missing numbers must not erase a timely decision."""

from copy import deepcopy
from typing import Any

import pytest
from test_declared import LOGS, TANK, _number, flows, linear

from bettong.evidence import check_held, decide_record, replay_declared, replay_evidence, replayer
from bettong.testing import exploratory_contract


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
