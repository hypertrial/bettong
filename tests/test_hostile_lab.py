"""Invented failures across the boundaries of a declared synthetic investigation."""

from copy import deepcopy
from pathlib import Path
from typing import Any

from lab import asset, refused
from test_declared import (
    CHECK,
    LOGS,
    ONE,
    QUALIFY,
    TANK,
    Reader,
    by_unit,
    decision,
    every,
    failures,
    flows,
    linear,
    make,
    opened,
    redecide,
    resealed,
)
from test_example import (
    checked,
    dated_case,
    dated_gauge,
    fits_case,
    judged,
    meter_part,
    numbers,
)
from test_review import candidate, entries
from test_rules import EXACT, eq, f, logs, num, over, reading, record, reported, rules_for

from bettong.canonical import canonical_json_bytes
from bettong.evidence import replay_evidence
from bettong.headline import Headline
from bettong.rules import compile_rules, decide


def test_unsupported_true_is_not_a_declared_proof(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab", claims=(ONE,))
    lab.reach(CHECK)
    with opened(lab) as run:
        honest = by_unit(every(run))
        record_ = resealed(
            honest["u2"],
            lambda r, _: redecide(r, lambda d: d["readings"][0].update(certificate=True)),
            honest,
        )
        refused("verdict_mismatch", replay_evidence, record_, contract=run.contract)
        assert honest["u2"]["derivation"]["kind"] == "declared"


def test_published_text_invented_by_first_reader_is_rejected(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab", claims=(ONE,))

    class InventingReader(Reader):
        def decode(self, path: Path, contract: dict[str, Any]) -> Any:
            for row in super().decode(path, contract):
                if row["unit_ref"] == "u1" and row["table"] == "tank":
                    row["values"]["total"] = "8.0"
                yield row

    lab.adapters["reader"] = InventingReader(lab.adapters["reader"].units)
    with opened(lab) as run:
        lab.advance(run, "validate_population")
        refused("readers_disagree", lab.phase, run, "compare_readers")
        refused("phase_out_of_order", lab.phase, run, CHECK)


def test_missing_code_is_not_a_number(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab", {"missing": ("-999", ["2", "4"])}, claims=(ONE,))
    lab.reach(CHECK)
    with opened(lab) as run:
        record_ = every(run)[0]
    assert record_["reported"]["tank.total"] is None
    assert record_["verdict"] == "UNAVAILABLE"


def test_factor_and_quantity_units_and_worked_example(tmp_path: Path) -> None:
    no_factor = deepcopy(ONE)
    no_factor["readings"][0]["equations"][0]["right"] = [{"sum": "logs.rate"}]
    refused("rules_invalid", make, tmp_path / "factor", claims=(no_factor,))
    wrong_unit = deepcopy(ONE)
    wrong_unit["readings"][0]["equations"][0]["right"][0]["times"][0]["unit"] = "items"
    refused("rules_invalid", make, tmp_path / "unit", claims=(wrong_unit,))
    different = deepcopy(TANK)
    different["fields"][0]["unit"] = "items"
    refused("rules_invalid", compile_rules, [different, LOGS], [ONE])
    wrong = fits_case()
    wrong["readings"]["energy"]["equations"][0]["right"] = numbers("30", "29", "31")
    assert {(m.reading, m.side) for m in checked(meter_part(), wrong)} == {("energy", "right")}


def test_undecided_and_ineffective_rules_do_not_prove_a_claim(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab", {"missing": ("3.0", ["", "4"])}, claims=(ONE,))
    lab.reach(CHECK)
    with opened(lab) as run:
        record_ = every(run)[0]
    assert (record_["verdict"], decision(record_)["reason"]) == ("UNKNOWN", "missing_value")
    aside = judged("not_effective")
    old_case = dated_case(("2023-05-01", "2023-05-02"), "UNKNOWN", aside, aside)
    assert [m.name for m in checked(dated_gauge(), old_case)] == ["rule_not_effective"]


def test_wider_rounding_needs_review_and_generous_radius_fails_control(tmp_path: Path) -> None:
    lab = make(tmp_path / "tight", claims=(ONE,))
    lab.reach(QUALIFY)
    with opened(lab) as run:
        record_ = by_unit(every(run))["u4"]
        selected = asset(run, "review")
    assert (record_["verdict"], decision(record_)["review"]) == ("UNSAT", ["fits_wider"])
    assert any(entry["reason"] == "fits_wider" for entry in selected)
    assert entries(lab)
    refused("contradictions_unreviewed", candidate, lab)
    wide = linear(flows("half-hours", "1/2", {"constant": "1/5"}))
    assert "negative_control_failed" in failures(make(tmp_path / "generous", claims=(wide,)))


def test_late_rule_cannot_change_headline() -> None:
    tables = [reported(num("top")), record(num("x"))]
    uses = {"tank.top": EXACT, "logs.x": EXACT}
    old = reading(uses, eq(f("tank.top"), over("max")), id="old")
    new = reading(uses, eq(f("tank.top"), over("sum")), id="new")
    rules = rules_for(tables, old, new)
    unit = {"tank": [{"top": "4"}], "logs": logs("2", "2")}
    answer = decide(rules, "total", unit, timeout_seconds=30, late=["new"])
    assert (answer["verdict"], [part["result"] for part in answer["readings"]]) == (
        "UNSAT",
        ["fails", "fits"],
    )
    from test_rules import claim

    projection = Headline(
        {"tables": tables, "claims": [claim(old, new, expect={"logs": {"unstated": "any"}})]}
    )
    projection.add(
        "total",
        {
            "verdict": "UNSAT",
            "late": ["new"],
            "dropped": [],
            "rows": {},
            "derivation": {"kind": "declared", "payload": canonical_json_bytes(answer).decode()},
        },
    )
    assert (
        projection.claims["total"]["fits"],
        projection.claims["total"]["contradicts"],
        projection.claims["total"]["fits_by_reading"]["new"],
        projection.claims["total"]["late_changes"],
    ) == (0, 1, 0, 1)


def test_shared_wrong_time_factor_can_pass_checks(tmp_path: Path) -> None:
    # Both readers can agree on the transcribed text while the contract gives each half hour one hour.
    wrong = linear(flows("whole-hour", "1", {"constant": "0"}))
    from test_declared import control

    units = {"w": ("30.0", ["10", "20"])}
    golden = {"gold-sat": ("30.0", ["10", "20"]), "gold-unsat": ("40.0", ["10", "20"])}
    controls = (
        control("fits", "total", "30.0", ["10", "20"], "SAT"),
        control("fails", "total", "40.0", ["10", "20"], "UNSAT"),
    )
    lab = make(tmp_path / "shared", units, claims=(wrong,), gold=golden, controls=controls)
    lab.reach("promote_publication")
    with opened(lab) as run:
        assert by_unit(every(run))["w"]["verdict"] == "SAT"
    assert lab.publication_dir.is_dir() and list(lab.publication_dir.iterdir())

    # A worked example repeating that same assumption validates it, but an independent half-hour calculation exposes it.
    mistaken = deepcopy(meter_part())
    factor = mistaken["claims"][0]["readings"][0]["equations"][0]["right"][0]["times"][0]
    factor["constant"] = "1"
    case = fits_case()
    case["rows"]["meter"][0]["energy"] = "30.0"
    side = case["readings"]["energy"]["equations"][0]
    side["left"] = numbers("30", "599/20", "601/20")
    side["right"] = numbers("30", "29", "31")
    assert checked(mistaken, case) == []
    assert {(m.reading, m.side) for m in checked(meter_part(), case)} >= {("energy", "right")}
