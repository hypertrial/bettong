"""Declared rules: what is refused at load, every reason for UNKNOWN, and verdicts checked against ranges
worked out by hand. All data is invented. Assertions use codes, reasons and verdicts only.
"""

import copy
import json
import math
import pickle
import random
import re
import sys
import time
from collections import Counter
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import bettong.rules
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.contracts import contract_content_sha256, reading_bases
from bettong.documents import rules_of
from bettong.errors import ValidationError
from bettong.evidence import decide_record, declared_verdict, replay_evidence, replayer
from bettong.linear import check_answer, solve_problem
from bettong.plan import _reading_plan
from bettong.rules import (
    build_problem,
    check_decision,
    claim_rows,
    compile_rules,
    decide,
    expand_certificate,
    read_unit,
    replay_decision,
)
from bettong.solver import Verdict
from bettong.testing import exploratory_contract

EXACT = {"radius": {"constant": "0"}}


def const(radius: str) -> dict:
    return {"radius": {"constant": radius}}


def printed(places: Any) -> dict:
    return {"radius": {"printed": places}}


def num(id: str, unit: str = "kg", whole: bool = False, missing=("",), **extra: str) -> dict:
    head = {"id": id, "kind": "number", "meaning": id, "unit": unit, "whole": whole}
    return head | {"missing": list(missing)} | extra


def word(id: str, missing=("",)) -> dict:
    return {"id": id, "kind": "text", "meaning": id, "missing": list(missing)}


def reported(*fields: dict, id: str = "tank") -> dict:
    return {"id": id, "role": "reported", "description": id, "key": [], "fields": list(fields)}


def record(*fields: dict, id: str = "logs", key: str = "n", rows: str = "rows") -> dict:
    head = {"id": id, "role": "record", "description": id, "row_unit": rows, "key": [key]}
    return head | {"fields": [word(key), *fields]}


def f(ref: str, **extra: Any) -> dict:
    return {"field": ref, **extra}


def number(text: str, unit: str = "kg", **extra: Any) -> dict:
    return {"constant": text, "unit": unit, **extra}


def over(kind: str, ref: str = "logs.x", **extra: Any) -> dict:
    return {kind: ref, **extra}


def eq(left: Any, right: Any, relation: str = "=") -> dict:
    sides = [side if isinstance(side, list) else [side] for side in (left, right)]
    return {"left": sides[0], "is": relation, "right": sides[1]}


def reading(uses: dict, *equations: dict, id: str = "plain", unknowns: dict | None = None) -> dict:
    head = {"id": id, "description": id, "uses": uses}
    return head | {"unknowns": unknowns or {}, "equations": list(equations)}


def claim(*readings: dict, id: str = "total", expect: dict | None = None) -> dict:
    head = {"id": id, "description": id, "population_id": "units", "check": "linear"}
    return head | {"expect": expect or {}, "readings": list(readings)}


ANY = {"logs": {"unstated": "the source gives no number of rows"}}


def rules_for(tables: list, *readings: dict, expect: dict | None = None) -> Any:
    record_tables = [table["id"] for table in tables if table["role"] == "record"]
    expect = expect or {name: {"unstated": "not given"} for name in record_tables}
    return compile_rules(tables, [claim(*readings, expect=expect)])


def logs(*values: Any, **columns: list) -> list[dict]:
    """Record rows with keys "0", "1", ... and field x, plus any further columns."""
    return [
        {"n": str(i), "x": value} | {name: column[i] for name, column in columns.items()}
        for i, value in enumerate(values)
    ]


def run(rules: Any, rows: dict, claim_id: str = "total") -> dict:
    decision = decide(rules, claim_id, rows, timeout_seconds=30)
    assert check_decision(rules, claim_id, rows, json.loads(json.dumps(decision, allow_nan=False)))
    return decision


def outcome(rules: Any, rows: dict) -> tuple[str, str]:
    decision = run(rules, rows)
    return decision["verdict"], decision["reason"]


SAT, UNSAT = ("SAT", ""), ("UNSAT", "")


def unknown(reason: str) -> tuple[str, str]:
    return ("UNKNOWN", reason)


# --- refusals at load -------------------------------------------------------------------------------------


def base() -> dict:
    tank = reported(num("total"), num("cap"), num("bags", "bags", True), word("label"))
    log = record(num("x"), num("w", "s"), num("err"), word("flag"), rows="bags")
    where = [{"field": "logs.flag", "keep": ["ok"], "drop": ["no"]}]
    uses = {"tank.total": printed(1), "logs.x": const("1/2")}
    plain = reading(uses, eq(f("tank.total"), over("sum", where=where)))
    return {"tables": [tank, log], "claims": [claim(plain, expect={"logs": {"count": 2}})]}


def plain(doc: dict) -> dict:
    return doc["claims"][0]["readings"][0]


def equation(doc: dict) -> dict:
    return plain(doc)["equations"][0]


def total_term(doc: dict) -> dict:
    return equation(doc)["left"][0]


def sum_term(doc: dict) -> dict:
    return equation(doc)["right"][0]


def where(doc: dict) -> dict:
    return sum_term(doc)["where"][0]


def tank_field(doc: dict, index: int) -> dict:
    return doc["tables"][0]["fields"][index]


def expect(doc: dict, value: dict) -> None:
    doc["claims"][0]["expect"]["logs"] = value


def use(doc: dict, ref: str, how: dict) -> None:
    plain(doc)["uses"][ref] = how


def left_times(doc: dict, factor: dict, unit_of_right: str = "kg") -> None:
    """Put a factor on both sides, so that the units still agree."""
    total_term(doc)["times"] = [factor]
    sum_term(doc)["times"] = [number("1", unit_of_right)]


def with_unknown(doc: dict, **extra: Any) -> None:
    plain(doc)["unknowns"]["k"] = {"meaning": "k", "unit": "kg", "whole": True} | extra
    equation(doc)["right"].append({"unknown": "k"})


def twin(doc: dict) -> None:
    other = copy.deepcopy(plain(doc)) | {"id": "again", "description": "the same again"}
    doc["claims"][0]["readings"].append(other)


def test_the_base_document_loads() -> None:
    compile_rules(**base())


def both_sides(left: dict, right: dict) -> Any:
    """Add an equation that holds two spellings of one term among other terms."""
    added = eq([f("tank.total"), left], [right, number("7")])
    return lambda d: plain(d)["equations"].append(added)


def keep_ok(*keep: str) -> list:
    return [{"field": "logs.flag", "keep": list(keep), "drop": ["no"]}]


def two_factors(first: str, second: str) -> dict:
    return number("5", times=[number(first, "1"), number(second, "1")])


SAME_TERM = {
    "identical": (number("1"), number("1")),
    "empty times": (number("1"), number("1", times=[])),
    "empty where": (over("sum"), over("sum", where=[])),
    "decimal": (number("1"), number("1.0")),
    "unreduced": (number("1/2"), number("2/4")),
    "unit": (number("1"), number("1", "kg*s/s")),
    "factor": (number("1", times=[number("2", "1")]), number("1", times=[number("2.0", "1")])),
    "factor order": (two_factors("2", "3"), two_factors("3", "2")),
    "keep order": (over("sum", where=keep_ok("ok", "b")), over("sum", where=keep_ok("b", "ok"))),
}


def rich(d: dict) -> None:
    """Give the reading two of everything that has an order, and every text that does not count."""
    plain(d)["unknowns"]["k"] = {"meaning": "k", "unit": "kg", "whole": True, "min": "0"}
    use(d, "tank.cap", const("0") | {"exact_because": "a set limit"})
    sum_term(d)["where"] = keep_ok("ok", "b") + [{"field": "logs.x", "present": True}]
    equation(d)["right"] += [{"unknown": "k"}, number("1/2")]
    plain(d)["equations"].append(eq(f("tank.total"), f("tank.cap"), ">="))


def second(d: dict) -> dict:
    return d["claims"][0]["readings"][1]


RESPELT = {
    "descriptions": lambda r: None,
    "meaning": lambda r: r["unknowns"]["k"].update(meaning="another word for it"),
    "reason": lambda r: r["uses"]["tank.cap"].update(exact_because="another reason"),
    "term order": lambda r: r["equations"][0]["right"].reverse(),
    "equation order": lambda r: r["equations"].reverse(),
    "filter order": lambda r: r["equations"][0]["right"][0]["where"].reverse(),
    "keep order": lambda r: r["equations"][0]["right"][0]["where"][0].update(keep=["b", "ok"]),
    "empty times": lambda r: r["equations"][0]["left"][0].update(times=[]),
    "constant": lambda r: r["equations"][0]["right"][2].update(constant="0.5"),
    "radius": lambda r: r["uses"]["logs.x"]["radius"].update(constant="2/4"),
    "limit": lambda r: r["unknowns"]["k"].update(min="0.0"),
    "unit": lambda r: r["unknowns"]["k"].update(unit="kg*s/s"),
}


def respelt(change: Any) -> Any:
    return lambda d: (rich(d), twin(d), change(second(d)))


# The nearest accepted forms of what REFUSALS breaks, so that a refusal there cannot be for another reason.
ACCEPTED = {
    "rich reading": rich,
    "two readings": lambda d: (rich(d), twin(d), second(d)["equations"][1].update({"is": "<="})),
    "empty times and where": lambda d: (total_term(d).update(times=[]), sum_term(d).update(where=[])),
    "readings with sides swapped": lambda d: (
        twin(d),
        equation(d).update({"is": "<="}),
        second(d)["equations"][0].update(
            left=equation(d)["right"], right=equation(d)["left"], **{"is": "<="}
        ),
    ),
    "readings with other limits": lambda d: (rich(d), twin(d), second(d)["unknowns"]["k"].update(min="1")),
    "readings with other radii": lambda d: (twin(d), second(d)["uses"]["logs.x"].update(const("1"))),
    "spelt constants": lambda d: equation(d)["right"].extend([number("1.0"), number("2/4", "kg*s/s")]),
    "no drop": lambda d: where(d).pop("drop"),
    "exact factor": lambda d: (left_times(d, f("tank.cap")), use(d, "tank.cap", EXACT)),
    "exact weight": lambda d: (
        sum_term(d).update(weight="logs.w"),
        total_term(d).update(times=[number("1", "s")]),
        use(d, "logs.w", EXACT),
    ),
    "radius field": lambda d: (
        use(d, "logs.x", {"radius": {"field": "logs.err"}}),
        use(d, "logs.err", EXACT),
    ),
    "count_field": lambda d: expect(d, {"count_field": "tank.bags"}),
    "unknown": lambda d: with_unknown(d, min="1", max="1"),
    "exact_because": lambda d: use(d, "logs.x", const("0") | {"exact_because": "counted"}),
    "expected keys": lambda d: expect(d, {"keys": [["0"], ["1"]]}),
    "extra equation": lambda d: plain(d)["equations"].append(eq(f("tank.total"), number("5"), "<=")),
}


@pytest.mark.parametrize("change", ACCEPTED.values(), ids=ACCEPTED)
def test_the_accepted_forms_load(change: Any) -> None:
    document = base()
    change(document)
    compile_rules(**document)


CLAIM, TANK, LOGS = "$.claims[0]", "$.tables[0]", "$.tables[1]"
REFUSALS = {
    "duplicate table": ("$.tables", lambda d: d["tables"].append(copy.deepcopy(d["tables"][0]))),
    "duplicate field": (TANK, lambda d: d["tables"][0]["fields"].append(num("total"))),
    "duplicate claim": ("$.claims", lambda d: d["claims"].append(copy.deepcopy(d["claims"][0]))),
    "duplicate reading": (
        CLAIM,
        lambda d: (
            twin(d),
            d["claims"][0]["readings"][1].update(id="plain"),
            d["claims"][0]["readings"][1]["equations"][0].update({"is": "<="}),
        ),
    ),
    "unknown field": (CLAIM, lambda d: total_term(d).update(field="tank.nothing")),
    "unknown table": (CLAIM, lambda d: total_term(d).update(field="attic.total")),
    "unknown in uses": (CLAIM, lambda d: use(d, "tank.nothing", EXACT)),
    "unknown count table": (CLAIM, lambda d: equation(d)["right"].append({"count": "attic"})),
    "unknown unknown": (CLAIM, lambda d: equation(d)["right"].append({"unknown": "k"})),
    "unknown expect table": (CLAIM, lambda d: d["claims"][0]["expect"].update(attic={"count": 1})),
    "unknown where field": (CLAIM, lambda d: where(d).update(field="logs.nothing")),
    "unknown weight": (CLAIM, lambda d: sum_term(d).update(weight="logs.nothing")),
    "unknown radius field": (CLAIM, lambda d: use(d, "logs.x", {"radius": {"field": "logs.nothing"}})),
    "unknown count_field": (CLAIM, lambda d: expect(d, {"count_field": "tank.nothing"})),
    "unknown key field": (LOGS, lambda d: d["tables"][1].update(key=["nothing"])),
    "record field as reported": (CLAIM, lambda d: equation(d)["left"].append(f("logs.x"))),
    "sum of reported field": (CLAIM, lambda d: equation(d)["right"].append(over("sum", "tank.total"))),
    "sum of text field": (CLAIM, lambda d: equation(d)["right"].append(over("sum", "logs.flag"))),
    "count of reported table": (
        CLAIM,
        lambda d: equation(d)["right"].append({"count": "tank"}),
    ),
    "keep on number field": (CLAIM, lambda d: where(d).update(field="logs.x")),
    "present on text field": (
        CLAIM,
        lambda d: sum_term(d).update(where=[{"field": "logs.flag", "present": True}]),
    ),
    "where on another table": (CLAIM, lambda d: where(d).update(field="tank.label")),
    "text weight": (CLAIM, lambda d: sum_term(d).update(weight="logs.flag")),
    "text radius field": (CLAIM, lambda d: use(d, "logs.x", {"radius": {"field": "logs.flag"}})),
    "radius field elsewhere": (
        CLAIM,
        lambda d: (use(d, "logs.x", {"radius": {"field": "tank.cap"}}), use(d, "tank.cap", EXACT)),
    ),
    "radius field other unit": (
        CLAIM,
        lambda d: (use(d, "logs.x", {"radius": {"field": "logs.w"}}), use(d, "logs.w", EXACT)),
    ),
    "text count_field": (CLAIM, lambda d: expect(d, {"count_field": "tank.label"})),
    "count_field not whole": (
        CLAIM,
        lambda d: (tank_field(d, 1).update(unit="bags"), expect(d, {"count_field": "tank.cap"})),
    ),
    "count_field not in the row unit": (
        CLAIM,
        lambda d: (tank_field(d, 2).update(unit="kg"), expect(d, {"count_field": "tank.bags"})),
    ),
    "count in another unit": (CLAIM, lambda d: equation(d)["right"].append({"count": "logs"})),
    "row_unit says nothing": (LOGS, lambda d: d["tables"][1].update(row_unit="count")),
    "count_field not exact": (
        CLAIM,
        lambda d: (
            expect(d, {"count_field": "tank.bags"}),
            equation(d)["left"].append(f("tank.bags", times=[number("1", "kg/bags")])),
            use(d, "tank.bags", const("1")),
        ),
    ),
    "record table without key": (LOGS, lambda d: d["tables"][1].update(key=[])),
    "reported table with key": (TANK, lambda d: d["tables"][0].update(key=["label"])),
    "keep and drop overlap": (CLAIM, lambda d: where(d).update(drop=["ok"])),
    "expect missing": (CLAIM, lambda d: d["claims"][0].update(expect={})),
    "expect for unused table": (CLAIM, lambda d: d["claims"][0]["expect"].update(tank={"count": 1})),
    "repeated expected keys": (CLAIM, lambda d: expect(d, {"keys": [["0"], ["0"]]})),
    "too many key parts": (CLAIM, lambda d: expect(d, {"keys": [["0", "1"]]})),
    "too few key parts": (CLAIM, lambda d: expect(d, {"keys": [[]]})),
    "units differ": (CLAIM, lambda d: equation(d)["right"].append(number("1", "s"))),
    "factor not exact": (CLAIM, lambda d: (left_times(d, f("tank.cap")), use(d, "tank.cap", const("1")))),
    "factor sum not exact": (CLAIM, lambda d: left_times(d, over("sum"))),
    "weight not exact": (
        CLAIM,
        lambda d: (
            sum_term(d).update(weight="logs.w"),
            total_term(d).update(times=[number("1", "s")]),
            use(d, "logs.w", printed(0)),
        ),
    ),
    "uses nobody needs": (CLAIM, lambda d: use(d, "tank.cap", EXACT)),
    "uses nobody needs on a record field": (CLAIM, lambda d: use(d, "logs.w", EXACT)),
    "term field not in uses": (CLAIM, lambda d: plain(d)["uses"].pop("tank.total")),
    "record field not in uses": (CLAIM, lambda d: plain(d)["uses"].pop("logs.x")),
    "factor not in uses": (CLAIM, lambda d: left_times(d, f("tank.cap"))),
    "weight not in uses": (
        CLAIM,
        lambda d: (sum_term(d).update(weight="logs.w"), total_term(d).update(times=[number("1", "s")])),
    ),
    "radius field not in uses": (CLAIM, lambda d: use(d, "logs.x", {"radius": {"field": "logs.err"}})),
    "unused unknown": (
        CLAIM,
        lambda d: plain(d)["unknowns"].update(k={"meaning": "k", "unit": "kg", "whole": False}),
    ),
    "unknown min over max": (CLAIM, lambda d: with_unknown(d, min="2", max="1")),
    "field min over max": (TANK, lambda d: tank_field(d, 2).update(min="2", max="1")),
    "exact_because with a radius": (
        CLAIM,
        lambda d: plain(d)["uses"]["logs.x"].update(exact_because="counted"),
    ),
    "exact_because with printed": (
        CLAIM,
        lambda d: plain(d)["uses"]["tank.total"].update(exact_because="counted"),
    ),
    "two readings alike": (CLAIM, twin),
    "no reported field": (CLAIM, lambda d: plain(d)["equations"].append(eq(over("sum"), number("5")))),
    "sides alike": (CLAIM, lambda d: plain(d)["equations"].append(eq(f("tank.total"), f("tank.total")))),
    "text field as a term": (CLAIM, lambda d: equation(d)["left"].append(f("tank.label"))),
    "text field as a factor": (CLAIM, lambda d: left_times(d, f("tank.label"))),
    "weight in a reported table": (CLAIM, lambda d: sum_term(d).update(weight="tank.cap")),
    "count_field in a record table": (
        CLAIM,
        lambda d: (
            d["tables"][1]["fields"].append(num("z", "bags", True)),
            expect(d, {"count_field": "logs.z"}),
        ),
    ),
    "repeated key field": (LOGS, lambda d: d["tables"][1].update(key=["n", "n"])),
    "field with no whole number in its limits": (
        TANK,
        lambda d: tank_field(d, 2).update(min="1/4", max="3/4"),
    ),
    "unknown with no whole number in its limits": (CLAIM, lambda d: with_unknown(d, min="1/4", max="3/4")),
}


@pytest.mark.parametrize(("path", "change"), REFUSALS.values(), ids=REFUSALS)
def test_a_bad_rule_is_refused_with_its_path(path: str, change: Any) -> None:
    document = base()
    change(document)
    with pytest.raises(ValidationError) as info:
        compile_rules(**document)
    assert info.value.code == "rules_invalid"
    assert path in info.value.message


REFUSALS |= {f"same term, {name}": (CLAIM, both_sides(*terms)) for name, terms in SAME_TERM.items()}
REFUSALS |= {f"readings differ in {name} only": (CLAIM, respelt(change)) for name, change in RESPELT.items()}
REFUSALS |= {
    f"row_unit {unit!r} has no dimension": (LOGS, lambda d, unit=unit: d["tables"][1].update(row_unit=unit))
    for unit in ("1", "h/h", "s*s^-1", "m^0")
}

SHAPES = {
    "extra key": (CLAIM, lambda d: d["claims"][0].update(colour="red")),
    "extra term key": (CLAIM, lambda d: total_term(d).update(colour="red")),
    "no missing list": (TANK, lambda d: tank_field(d, 0).pop("missing")),
    "no role": (TANK, lambda d: d["tables"][0].pop("role")),
    "two kinds of term": (CLAIM, lambda d: total_term(d).update(constant="1", unit="kg")),
    "unknown relation": (CLAIM, lambda d: equation(d).update({"is": "<"})),
    "no equations": (CLAIM, lambda d: plain(d).update(equations=[])),
    "empty side": (CLAIM, lambda d: equation(d).update(left=[])),
    "two expectations": (CLAIM, lambda d: expect(d, {"count": 2, "unstated": "no"})),
    "float radius": (CLAIM, lambda d: use(d, "logs.x", {"radius": {"constant": 0.5}})),
    "negative radius": (CLAIM, lambda d: use(d, "logs.x", const("-1/2"))),
    "negative decimals": (CLAIM, lambda d: use(d, "tank.total", printed(-1))),
    "number without unit": (TANK, lambda d: tank_field(d, 0).pop("unit")),
    "number without whole": (TANK, lambda d: tank_field(d, 0).pop("whole")),
    "text with unit": (TANK, lambda d: tank_field(d, 3).update(unit="kg")),
    "upper case table id": (TANK, lambda d: d["tables"][0].update(id="Tank")),
    "spaced claim id": (CLAIM, lambda d: d["claims"][0].update(id="a b")),
    "factor is an unknown": (CLAIM, lambda d: (with_unknown(d), left_times(d, {"unknown": "k"}))),
    "keep and drop empty": (CLAIM, lambda d: where(d).update(keep=[], drop=[])),
    "keep empty": (CLAIM, lambda d: where(d).update(keep=[])),
    "keep absent": (CLAIM, lambda d: where(d).pop("keep")),
    "no row_unit": (LOGS, lambda d: d["tables"][1].pop("row_unit")),
    "row_unit on a reported table": (TANK, lambda d: d["tables"][0].update(row_unit="bags")),
    "bad row_unit": (LOGS, lambda d: d["tables"][1].update(row_unit="m//s")),
    "count with a unit": (CLAIM, lambda d: equation(d)["right"].append({"count": "logs", "unit": "kg"})),
    "whole on a text field": (TANK, lambda d: tank_field(d, 3).update(whole=True)),
    "min on a text field": (TANK, lambda d: tank_field(d, 3).update(min="0")),
    "max on a text field": (TANK, lambda d: tank_field(d, 3).update(max="1")),
    "times inside times": (
        CLAIM,
        lambda d: left_times(d, number("1", "1", times=[number("1", "1")]), "1"),
    ),
}


@pytest.mark.parametrize(("path", "change"), SHAPES.values(), ids=SHAPES)
def test_a_bad_shape_is_refused(path: str, change: Any) -> None:
    document = base()
    change(document)
    with pytest.raises(ValidationError) as info:
        compile_rules(**document)
    assert info.value.code in {"schema_invalid", "rules_invalid"}
    assert path.split("[")[0] in info.value.message


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["tables"].append(reported(num("a"), id="spare\n")),
        lambda d: tank_field(d, 3).update(id="label\n"),
        lambda d: d["claims"][0].update(id="total\n"),
        lambda d: plain(d).update(id="plain\n"),
        lambda d: plain(d)["unknowns"].update({"k\n": {"meaning": "k", "unit": "kg", "whole": True}}),
    ],
    ids=["table", "field", "claim", "reading", "unknown"],
)
def test_an_id_with_a_trailing_newline_is_refused(change: Any) -> None:
    document = base()
    change(document)
    with pytest.raises(ValidationError) as info:
        compile_rules(**document)
    assert info.value.code == "schema_invalid"


def test_a_key_field_in_a_term_needs_no_uses_entry_and_is_exact() -> None:
    table = record()
    table["fields"][0] = num("n", "h", True)
    term = eq(f("tank.a"), over("sum", "logs.n"))
    rules = rules_for([reported(num("a", "h")), table], reading({"tank.a": EXACT}, term))
    rows = {"tank": [{"a": "3"}], "logs": [{"n": "1"}, {"n": "2"}]}
    assert build_problem(rules, "total", "plain", rows).values == ()
    assert outcome(rules, rows) == SAT
    assert outcome(rules, rows | {"tank": [{"a": "7/2"}]}) == UNSAT


@pytest.mark.parametrize("listed", [False, True])
def test_a_foreign_radius_field_is_one_problem(listed: bool) -> None:
    document = base()
    use(document, "logs.x", {"radius": {"field": "tank.cap"}})
    if listed:
        use(document, "tank.cap", EXACT)
    with pytest.raises(ValidationError) as info:
        compile_rules(**document)
    assert info.value.message.count("$.") == 1
    assert "$.claims[0].readings[0].uses.logs.x" in info.value.message


def test_every_problem_is_listed_up_to_twenty() -> None:
    document = base()
    equation(document)["left"] += [f(f"tank.none{i}") for i in range(2)]
    with pytest.raises(ValidationError) as info:
        compile_rules(**document)
    assert info.value.message.count("$.") >= 2
    equation(document)["left"] += [f(f"tank.none{i}") for i in range(2, 40)]
    with pytest.raises(ValidationError) as info:
        compile_rules(**document)
    assert 10 <= info.value.message.count("$.") <= 20


def test_lab_claims_and_hyphen_ids_load_and_rules_are_frozen_and_picklable() -> None:
    document = base()
    plain(document)["id"] = "all-hours"
    lab = {"id": "by-lab", "description": "d", "population_id": "p", "check": "lab", "fields": ["tank.total"]}
    document["claims"].append(lab)
    rules = compile_rules(**document)
    rows = {"tank": [TANK_ROW], "logs": logs("4", "6", w=["1", "1"], err=["0", "0"], flag=["ok", "ok"])}
    decision = run(rules, rows)
    assert decision["verdict"] == "SAT"
    assert run(pickle.loads(pickle.dumps(rules)), rows) == decision
    equation(document)["is"] = ">="  # the caller's own objects no longer matter
    document["tables"][0]["fields"][0]["missing"].append("10.0")
    assert run(rules, rows) == decision
    with pytest.raises(AttributeError):
        rules.claims = ()


TANK_ROW = {"total": "10.0", "cap": "0", "bags": "0", "label": "a"}


# --- units ------------------------------------------------------------------------------------------------


def two_units(left: str, right: str) -> Any:
    table = reported(num("a", left), num("b", right))
    return rules_for([table], reading({"tank.a": EXACT, "tank.b": EXACT}, eq(f("tank.a"), f("tank.b"))))


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("mm/h*h", "mm"),
        ("m^2", "m*m"),
        ("1/s", "s^-1"),
        ("kg*s", "s*kg"),
        ("m/s/s", "m/s^2"),
        ("kg*m/kg", "m"),
        ("m/m", "1"),
        ("percent of bins*bins/bins", "percent of bins"),
        ("count of bins", "count of bins"),
        ("day_2 widgets", "day_2 widgets"),
    ],
)
def test_units_that_are_the_same(left: str, right: str) -> None:
    assert outcome(two_units(left, right), {"tank": [{"a": "2", "b": "2"}]}) == SAT
    assert outcome(two_units(left, right), {"tank": [{"a": "2", "b": "3"}]}) == UNSAT


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("h", "min"),
        ("h", "hours"),
        ("kg", "g"),
        ("m^2", "m"),
        ("1", "s"),
        ("m/s", "s/m"),
        ("percent of bins", "1"),
        *[(name, name) for name in ("percent", "%", "ratio", "fraction", "rate", "count", "number")],
        ("kg*count", "kg*count"),
        ("percent/h", "percent/h"),
    ],
)
def test_units_that_differ_or_say_too_little(left: str, right: str) -> None:
    with pytest.raises(ValidationError) as info:
        two_units(left, right)
    assert info.value.code in ({"rules_invalid", "schema_invalid"} if "%" in left else {"rules_invalid"})


@pytest.mark.parametrize(("left", "factor"), [("m/s", "1"), ("1/s", "1"), ("m", "1/s")])
def test_a_factor_cannot_make_a_divisor_vanish(left: str, factor: str) -> None:
    right = "m" if "m" in left else "1"
    tables = [reported(num("a", left), num("b", right))]
    term = f("tank.a", times=[number("1", factor)])
    with pytest.raises(ValidationError) as info:
        rules_for(tables, reading({"tank.a": EXACT, "tank.b": EXACT}, eq(term, f("tank.b"))))
    assert info.value.code == "rules_invalid"


@pytest.mark.parametrize(
    "unit", ["", "2m", "_m", "m^", "m^x", "m^1.5", "m//s", "m**s", "*m", "m/", "(m)", "2"]
)
def test_bad_unit_text(unit: str) -> None:
    with pytest.raises(ValidationError) as info:
        two_units(unit, unit)
    assert info.value.code in {"rules_invalid", "schema_invalid"}


def test_a_long_run_of_spaces_in_a_unit_is_read_in_one_way() -> None:
    before = time.process_time()
    test_bad_unit_text("m" + " " * 100_000 + "!")
    assert time.process_time() - before < 5  # 2,000 spaces once took 8 s, growing with their cube


@pytest.mark.parametrize("term", [number("1", "count"), {"unknown": "k"}], ids=["constant", "unknown"])
def test_a_term_unit_is_checked_too(term: dict) -> None:
    unit = term.get("unit", "rate")
    spare = {"k": {"meaning": "k", "unit": unit, "whole": True}} if "unknown" in term else {}
    with pytest.raises(ValidationError) as info:
        rules_for([reported(num("a"))], reading({"tank.a": EXACT}, eq(f("tank.a"), term), unknowns=spare))
    assert info.value.code == "rules_invalid"


def test_half_hour_readings_cannot_pass_for_hours() -> None:
    tables = [reported(num("depth", "mm")), record(num("x", "mm/h"), rows="readings")]
    uses = {"tank.depth": printed(1), "logs.x": EXACT}
    rows = {"count": "logs"}
    with pytest.raises(ValidationError) as info:
        rules_for(tables, reading(uses, eq(f("tank.depth"), over("mean", times=[rows]))))
    assert info.value.code == "rules_invalid"
    hours = over("mean", times=[rows, number("1/2", "h/readings")])
    rules = rules_for(tables, reading(uses, eq(f("tank.depth"), hours)))
    assert outcome(rules, {"tank": [{"depth": "3.0"}], "logs": logs("2", "4")}) == SAT
    assert outcome(rules, {"tank": [{"depth": "6.0"}], "logs": logs("2", "4")}) == UNSAT


# --- reading the text -------------------------------------------------------------------------------------


def equal_pair(**field: Any) -> Any:
    table = reported(num("a", **field), num("b"))
    return rules_for([table], reading({"tank.a": EXACT, "tank.b": EXACT}, eq(f("tank.a"), f("tank.b"))))


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("+5", "5"),
        ("-5", "-5"),
        (".5", "1/2"),
        ("-.5", "-1/2"),
        ("5.", "5"),
        ("007", "7"),
        ("1e3", "1000"),
        ("1E+3", "1000"),
        ("25e-2", "1/4"),
        ("1e001", "10"),
        ("6/4", "3/2"),
        ("-6/4", "-3/2"),
        ("0" * 639 + "5", "5"),
    ],
)
def test_text_that_is_a_number(text: str, value: str) -> None:
    rules = equal_pair()
    assert outcome(rules, {"tank": [{"a": text, "b": value}]}) == SAT
    assert outcome(rules, {"tank": [{"a": text, "b": str(Fraction(value) + Fraction(1, 1000))}]}) == UNSAT


BAD_TEXT = ["<5", "1,234", "NaN", "nan", "inf", "-inf", " 5", "5 ", "5\n", "\t5", "1_000", "0x10", "5%"]
BAD_TEXT += [".", "+", "--5", "e3", "1e", "1e1000", "1/0", "1/", "/2", "1.2.3", "\u0665", "\uff15", ""]
BAD_TEXT += ["0" * 640 + "5", "1/" + "0" * 640 + "5", "1e640", "1e-640", "9" * 320 + "." + "9" * 321]


@pytest.mark.parametrize("text", BAD_TEXT, ids=ascii)
def test_text_that_is_not_a_number(text: str) -> None:
    rules = equal_pair(missing=())
    assert outcome(rules, {"tank": [{"a": text, "b": "5"}]}) == unknown("not_a_number")


def test_arithmetic_is_exact() -> None:
    table = reported(num("a"), num("b"), num("c"))
    uses = {f"tank.{name}": EXACT for name in "abc"}
    rules = rules_for([table], reading(uses, eq([f("tank.a"), f("tank.b")], f("tank.c"))))
    assert outcome(rules, {"tank": [{"a": "0.1", "b": "0.2", "c": "0.3"}]}) == SAT
    big = "10000000000000000"
    assert outcome(rules, {"tank": [{"a": big + ".1", "b": "0", "c": big}]}) == UNSAT


def test_missing_codes_match_the_exact_text_only() -> None:
    # Past mistake: a missing code read as a number.
    tank = reported(num("total", missing=("", "-999"), min="0"))
    uses = {"tank.total": EXACT}
    rules = rules_for([tank], reading(uses, eq(f("tank.total"), number("-999"))))
    assert outcome(rules, {"tank": [{"total": "-999"}]}) == unknown("missing_value")
    assert outcome(rules, {"tank": [{"total": "-999.0"}]}) == unknown("outside_range")
    assert outcome(rules, {"tank": [{"total": " -999"}]}) == unknown("not_a_number")
    mean = rules_for(
        [reported(num("total")), record(num("x", missing=("-999",)))],
        reading(
            {"tank.total": EXACT, "logs.x": EXACT},
            eq(f("tank.total"), over("mean")),
        ),
    )
    rows = {"tank": [{"total": "-497.5"}], "logs": logs("4", "-999")}
    assert outcome(mean, rows) == unknown("missing_value")


@pytest.mark.parametrize(
    "row",
    [{}, {"a": "1"}, {"a": "1", "b": "1", "c": "1"}, {"a": 1, "b": "1"}, {"a": 1.5, "b": "1"}],
)
def test_rows_that_do_not_fit_the_table_are_an_error(row: dict) -> None:
    rules = equal_pair()
    with pytest.raises(ValidationError) as info:
        decide(rules, "total", {"tank": [row]}, timeout_seconds=30)
    assert info.value.code == "rows_invalid"
    with pytest.raises(ValidationError) as info:
        build_problem(rules, "total", "plain", {"tank": [row]})
    assert info.value.code == "rows_invalid"


# --- radii ------------------------------------------------------------------------------------------------


def near(how: dict, extra_uses: dict | None = None, **field: Any) -> Any:
    """a, read with radius `how`, equals b, read exactly."""
    table = reported(num("a", **field), num("b"), num("err"))
    uses = {"tank.a": how, "tank.b": EXACT} | (extra_uses or {})
    return rules_for([table], reading(uses, eq(f("tank.a"), f("tank.b"))))


@pytest.mark.parametrize(
    ("how", "text", "radius"),
    [
        (const("0"), "10", "0"),
        (const("1/20"), "10", "1/20"),
        (printed(0), "10", "1/2"),
        (printed(2), "3.10", "1/200"),
        (printed(1), "-3.0", "1/20"),
        (printed("text"), "12", "1/2"),
        (printed("text"), "-7", "1/2"),
        (printed("text"), "12.50", "1/200"),
        (printed("text"), "10.0", "1/20"),
    ],
)
def test_radius_kinds_reach_their_edges_and_no_further(how: dict, text: str, radius: str) -> None:
    rules = near(how)
    value, step = Fraction(text), Fraction(1, 10**9)
    for sign in (1, -1):
        edge = value + sign * Fraction(radius)
        assert outcome(rules, {"tank": [{"a": text, "b": str(edge), "err": ""}]}) == SAT
        assert outcome(rules, {"tank": [{"a": text, "b": str(edge + sign * step), "err": ""}]}) == UNSAT


@pytest.mark.parametrize(
    ("err", "b", "expected"),
    [
        ("1/4", "10.25", SAT),
        ("0.25", "9.75", SAT),
        ("0.25", "10.26", UNSAT),
        ("0", "10", SAT),
        ("-0.1", "10", unknown("negative_radius")),
        ("", "10", unknown("missing_value")),
        ("?", "10", unknown("not_a_number")),
    ],
)
def test_radius_from_a_field(err: str, b: str, expected: tuple) -> None:
    rules = near({"radius": {"field": "tank.err"}}, {"tank.err": EXACT})
    assert outcome(rules, {"tank": [{"a": "10", "b": b, "err": err}]}) == expected


@pytest.mark.parametrize(
    ("places", "text"),
    [
        (1, "5"),
        (1, "5.00"),
        (2, "5.0"),
        (0, "5.0"),
        (1, "5.0e0"),
        (0, "5e0"),
        (0, "10/2"),
        # Past mistake: a rounding rule applied to text whose zeros had been stripped.
        ("text", "10"),
        ("text", "0"),
        ("text", "-300"),
        ("text", "1.5e1"),
        ("text", "3/2"),
    ],
)
def test_decimals_that_cannot_be_read_off_the_text(places: Any, text: str) -> None:
    rows = {"tank": [{"a": text, "b": "5", "err": ""}]}
    assert outcome(near(printed(places)), rows) == unknown("decimals_unclear")


@pytest.mark.parametrize(
    ("text", "b", "expected"),
    [
        ("0.0", "0", SAT),
        ("0.0", "0.05", SAT),
        ("0.0", "-0.01", UNSAT),  # the true value obeys min
        ("10.0", "10", SAT),
        ("10.0", "10.01", UNSAT),  # and max
        ("-0.1", "0", unknown("outside_range")),
        ("10.1", "10", unknown("outside_range")),
    ],
)
def test_the_printed_interval_is_cut_to_min_and_max(text: str, b: str, expected: tuple) -> None:
    rules = near(printed(1), min="0", max="10")
    assert outcome(rules, {"tank": [{"a": text, "b": b, "err": ""}]}) == expected


def test_outside_range_touching_the_limit_and_exact_fields() -> None:
    touching = near(const("1"), min="0")
    assert outcome(touching, {"tank": [{"a": "-1", "b": "0", "err": ""}]}) == SAT
    assert outcome(touching, {"tank": [{"a": "-1", "b": "-0.5", "err": ""}]}) == UNSAT
    row = {"a": "-1", "b": "-1", "err": ""}
    assert outcome(near(EXACT, min="0"), {"tank": [row]}) == unknown("outside_range")


def test_an_exact_whole_field_with_a_fraction() -> None:
    assert outcome(equal_pair(whole=True), {"tank": [{"a": "5/2", "b": "5/2"}]}) == unknown("not_whole")
    assert outcome(equal_pair(whole=True), {"tank": [{"a": "4/2", "b": "2"}]}) == SAT


def test_a_whole_value_read_with_a_radius_stays_whole() -> None:
    tables = [reported(num("a", whole=True), num("b"))]
    uses = {"tank.a": const("1"), "tank.b": EXACT}
    twice = [f("tank.a"), f("tank.a")]
    rules = rules_for(tables, reading(uses, eq(twice, f("tank.b"))))
    assert outcome(rules, {"tank": [{"a": "5", "b": "10"}]}) == SAT
    assert outcome(rules, {"tank": [{"a": "5", "b": "9"}]}) == UNSAT  # no whole a is 9/2


def test_a_whole_field_with_no_whole_number_left_inside_its_limits() -> None:
    rows = {"tank": [{"a": "4", "b": "7/2", "err": ""}]}
    assert outcome(near(const("1/2"), whole=True, max="7/2"), rows) == unknown("outside_range")


@pytest.mark.parametrize(
    ("text", "expected"), [("5/2", unknown("not_whole")), ("2.95", SAT), ("3.2", unknown("not_whole"))]
)
def test_no_whole_number_within_the_radius(text: str, expected: tuple) -> None:
    rows = {"tank": [{"a": text, "b": "3", "err": ""}]}
    assert outcome(near(const("1/10"), whole=True), rows) == expected


@pytest.mark.parametrize(
    ("err", "expected"),
    [("0.5", SAT), ("1/2", SAT), ("-1", unknown("outside_range")), ("2", unknown("outside_range"))],
)
def test_a_radius_field_is_read_with_its_own_limits(err: str, expected: tuple) -> None:
    tables = [reported(num("a"), num("b"), num("err", min="0", max="1"))]
    uses = {"tank.a": {"radius": {"field": "tank.err"}}, "tank.b": EXACT, "tank.err": EXACT}
    rules = rules_for(tables, reading(uses, eq(f("tank.a"), f("tank.b"))))
    assert outcome(rules, {"tank": [{"a": "10", "b": "10.5", "err": err}]}) == expected


# --- reasons and their order ------------------------------------------------------------------------------


def busy() -> Any:
    """tank.total + tank.bags + site.cap = sum(logs.x where ok) + sum(gauges.z where on)."""
    tables = [
        reported(num("total", min="0"), num("bags", "bags", True)),
        reported(num("cap", min="0"), id="site"),
        record(num("x"), num("err"), word("flag")),
        record(num("z"), word("state"), id="gauges", key="m"),
    ]
    uses = {
        "tank.total": printed(1),
        "tank.bags": EXACT,
        "site.cap": EXACT,
        "logs.x": {"radius": {"field": "logs.err"}},
        "logs.err": EXACT,
        "gauges.z": EXACT,
    }
    keep = [{"field": "logs.flag", "keep": ["ok"], "drop": ["no"]}]
    on = [{"field": "gauges.state", "keep": ["on"], "drop": ["off"]}]
    left = [f("tank.total"), f("tank.bags", times=[number("1", "kg/bags")]), f("site.cap")]
    right = [over("sum", where=keep), over("sum", "gauges.z", where=on)]
    expected = {"logs": {"count": 3}, "gauges": {"unstated": "not given"}}
    return rules_for(tables, reading(uses, eq(left, right)), expect=expected)


def busy_rows() -> dict:
    return {
        "tank": [{"total": "10.0", "bags": "0"}],
        "site": [{"cap": "0"}],
        "logs": logs("4", "6", "0", err=["0"] * 3, flag=["ok"] * 3),
        "gauges": [{"m": "a", "z": "0", "state": "on"}],
    }


# In order of precedence.
SPOIL = [
    ("no_row", lambda r: r["tank"].clear()),
    ("repeated_row", lambda r: r["site"].append(dict(r["site"][0]))),
    ("no_records", lambda r: r["gauges"].clear()),
    ("missing_key", lambda r: r["logs"][2].update(n="")),
    ("repeated_key", lambda r: r["logs"].append(dict(r["logs"][0]))),
    ("unexpected_records", lambda r: r["logs"].append(r["logs"][0] | {"n": "9"})),
    ("missing_value", lambda r: r["logs"][1].update(x="")),
    ("not_a_number", lambda r: r["logs"][0].update(x="<5")),
    ("unlisted_code", lambda r: r["logs"][2].update(flag="maybe")),
    ("decimals_unclear", lambda r: [row.update(total="10") for row in r["tank"]]),
    ("negative_radius", lambda r: r["logs"][1].update(err="-1")),
    ("not_whole", lambda r: [row.update(bags="1/2") for row in r["tank"]]),
    ("outside_range", lambda r: [row.update(cap="-5") for row in r["site"]]),
    ("nothing_selected", lambda r: [row.update(state="off") for row in r["gauges"]]),
]


def test_the_busy_rules_fit_good_rows() -> None:
    assert outcome(busy(), busy_rows()) == SAT


@pytest.mark.parametrize(("reason", "spoil"), SPOIL, ids=[name for name, _ in SPOIL])
def test_each_reason(reason: str, spoil: Any) -> None:
    rows = busy_rows()
    spoil(rows)
    assert build_problem(busy(), "total", "plain", rows) == reason
    decision = run(busy(), rows)
    assert (decision["verdict"], decision["reason"], decision["review"]) == ("UNKNOWN", reason, [])
    assert decision["readings"] == [
        {"id": "plain", "result": "undecided", "reason": reason, "certificate": None, "wider": None}
    ]


@pytest.mark.parametrize("first", range(len(SPOIL) - 1), ids=[name for name, _ in SPOIL[:-1]])
def test_the_earlier_reason_wins(first: int) -> None:
    rules = busy()
    for later in range(first + 1, len(SPOIL)):
        rows = busy_rows()
        SPOIL[later][1](rows)
        SPOIL[first][1](rows)
        assert build_problem(rules, "total", "plain", rows) == SPOIL[first][0], SPOIL[later][0]


def test_only_what_the_reading_uses_is_examined() -> None:
    rows = busy_rows()
    rows["logs"] = logs("10", "<5", "0", err=["0", "junk", "0"], flag=["ok", "no", "ok"])
    rows["gauges"].append({"m": "b", "z": "junk", "state": "off"})
    assert outcome(busy(), rows) == SAT


def top_rules() -> Any:
    tables = [reported(num("top")), record(num("x"), word("flag"))]
    uses = {"tank.top": EXACT, "logs.x": const("1")}
    return rules_for(tables, reading(uses, eq(f("tank.top"), over("max"))))


def test_a_thousand_cases_are_allowed() -> None:
    rows = {"tank": [{"top": "5"}], "logs": logs(*["5"] * 1000, flag=["ok"] * 1000)}
    assert outcome(top_rules(), rows) == SAT


def test_too_many_cases() -> None:
    rules = top_rules()
    rows = {"tank": [{"top": "5"}], "logs": logs(*["5"] * 1001, flag=["ok"] * 1001)}
    assert not isinstance(build_problem(rules, "total", "plain", rows), str)
    assert outcome(rules, rows) == unknown("too_many_cases")


def test_data_reasons_come_before_solver_reasons_and_exact_extremes_need_no_cases() -> None:
    tables = [reported(num("top")), record(num("x"), word("flag"))]
    keep = [{"field": "logs.flag", "keep": ["rare"], "drop": ["ok"]}]
    both = eq(f("tank.top"), [over("max"), over("sum", where=keep)])
    wide = rules_for(tables, reading({"tank.top": EXACT, "logs.x": const("1")}, both))
    rows = {"tank": [{"top": "5"}], "logs": logs(*["5"] * 1001, flag=["ok"] * 1001)}
    assert outcome(wide, rows) == unknown("nothing_selected")
    exact = rules_for(tables, reading({"tank.top": EXACT, "logs.x": EXACT}, eq(f("tank.top"), over("max"))))
    problem = build_problem(exact, "total", "plain", rows)
    assert problem.extremes == () and problem.values == ()
    assert outcome(exact, rows) == SAT


@pytest.mark.parametrize("term", [f("tank.a"), over("sum"), over("max"), over("mean"), {"unknown": "k"}])
def test_the_same_term_twice_counts_twice(term: dict) -> None:
    ref = "logs.x" if set(term) & {"sum", "max", "mean"} else "tank.a"
    tables = [reported(num("a"), num("b"))] + ([record(num("x"))] if ref == "logs.x" else [])
    uses = {"tank.b": EXACT, ref: const("1/4")}
    spare = {}
    equations = [eq([term, term], f("tank.b"))]
    if "unknown" in term:
        spare = {"k": {"meaning": "k", "unit": "kg", "whole": False}}
        uses = {"tank.b": EXACT, "tank.a": const("1/4")}
        equations.append(eq(term, f("tank.a")))
    rules = rules_for(tables, reading(uses, *equations, unknowns=spare))
    for total, expected in [("10", SAT), ("10.5", SAT), ("5", UNSAT)]:
        rows = {"tank": [{"a": "5", "b": total}]} | ({"logs": logs("5")} if ref == "logs.x" else {})
        assert outcome(rules, rows) == expected


# --- expected rows ----------------------------------------------------------------------------------------


def counting(expected: dict) -> Any:
    tables = [reported(num("seen", "rows", True), num("want", "rows", True)), record(word("flag"))]
    keep = [{"field": "logs.flag", "keep": ["ok"], "drop": ["no"]}]
    count = {"count": "logs", "where": keep}
    plain_ = reading({"tank.seen": EXACT}, eq(f("tank.seen"), count))
    return rules_for(tables, plain_, expect={"logs": expected})


def counted(seen: int, *keys: str, want: str = "", flags: Any = None) -> dict:
    flags = flags or ["ok"] * len(keys)
    rows = [{"n": key, "flag": flag} for key, flag in zip(keys, flags, strict=True)]
    return {"tank": [{"seen": str(seen), "want": want}], "logs": rows}


@pytest.mark.parametrize(
    ("expected", "keys", "want", "reason"),
    [
        ({"keys": [["a"], ["b"]]}, "ba", "", ""),
        ({"keys": [["a"], ["b"]]}, "a", "", "unexpected_records"),
        ({"keys": [["a"], ["b"]]}, "abc", "", "unexpected_records"),
        ({"keys": [["a"], ["b"]]}, "ac", "", "unexpected_records"),
        ({"count": 2}, "ab", "", ""),
        ({"count": 2}, "a", "", "unexpected_records"),
        ({"count": 2}, "abc", "", "unexpected_records"),
        ({"count": 0}, "", "", "no_records"),
        ({"count": 0}, "a", "", "unexpected_records"),
        ({"count_field": "tank.want"}, "ab", "2", ""),
        ({"count_field": "tank.want"}, "ab", "2.0", ""),
        ({"count_field": "tank.want"}, "ab", "4/2", ""),
        ({"count_field": "tank.want"}, "ab", "3", "unexpected_records"),
        ({"count_field": "tank.want"}, "ab", "1", "unexpected_records"),
        ({"count_field": "tank.want"}, "ab", "5/2", "unexpected_records"),
        ({"count_field": "tank.want"}, "ab", "", "unexpected_records"),
        ({"count_field": "tank.want"}, "ab", "two", "unexpected_records"),
        ({"count_field": "tank.want"}, "ab", "-2", "unexpected_records"),
        ({"unstated": "not given"}, "abcde", "", ""),
        ({"unstated": "not given"}, "", "", "no_records"),
    ],
)
def test_expected_rows(expected: dict, keys: str, want: str, reason: str) -> None:
    got = outcome(counting(expected), counted(len(keys), *keys, want=want))
    assert got == (unknown(reason) if reason else SAT)


def test_expected_rows_are_all_the_rows_before_where() -> None:
    rows = counted(1, "a", "b", "c", flags=["no", "ok", "no"])
    assert outcome(counting({"count": 3}), rows) == SAT
    assert outcome(counting({"count": 1}), rows) == unknown("unexpected_records")


def test_a_count_of_nothing_is_zero() -> None:
    assert outcome(counting({"count": 2}), counted(0, "a", "b", flags=["no", "no"])) == SAT
    assert outcome(counting({"count": 2}), counted(1, "a", "b", flags=["no", "no"])) == UNSAT


def test_keys_of_two_parts() -> None:
    table = record(word("day"), num("x"))
    table["key"] = ["n", "day"]
    plain_ = reading(
        {"tank.a": EXACT, "logs.x": EXACT},
        eq(f("tank.a"), over("sum")),
    )
    rules = rules_for(
        [reported(num("a")), table], plain_, expect={"logs": {"keys": [["0", "1"], ["1", "0"]]}}
    )
    good = [{"n": "1", "day": "0", "x": "2"}, {"n": "0", "day": "1", "x": "3"}]
    assert outcome(rules, {"tank": [{"a": "5"}], "logs": good}) == SAT
    swapped = [{"n": "0", "day": "0", "x": "2"}, {"n": "1", "day": "1", "x": "3"}]
    assert outcome(rules, {"tank": [{"a": "5"}], "logs": swapped}) == unknown("unexpected_records")
    again = [good[0], good[0] | {"x": "3"}]
    assert outcome(rules, {"tank": [{"a": "5"}], "logs": again}) == unknown("repeated_key")


def number_keys(expected: dict) -> Any:
    log = record(num("x"))
    log["fields"][0] = num("n", "h", True)
    other = record(num("z"), id="gauges", key="m")
    tables = [reported(num("a")), log, other]
    uses = {"tank.a": EXACT, "logs.x": EXACT, "gauges.z": EXACT}
    term = eq(f("tank.a"), [over("sum"), over("sum", "gauges.z")])
    return rules_for(tables, reading(uses, term), expect={"logs": expected, "gauges": {"count": 1}})


def keyed(*keys: str, gauges: tuple = ("g",), x: str = "2") -> dict:
    rows = [{"n": key, "x": x} for key in keys]
    return {"tank": [{"a": "4"}], "logs": rows, "gauges": [{"m": key, "z": "0"} for key in gauges]}


@pytest.mark.parametrize(
    ("unit", "reason"),
    [
        (keyed("1", "2"), ""),
        (keyed("abc", "1"), "not_a_number"),
        (keyed("1", " 2"), "not_a_number"),
        (keyed("1", "1.0"), "repeated_key"),  # one number is one key
        (keyed("2/2", "1"), "repeated_key"),
        (keyed("abc", ""), "missing_key"),
        (keyed("abc", "1", gauges=("",)), "missing_key"),
        (keyed("abc", "abc"), "not_a_number"),
        (keyed("abc", "1", "1"), "not_a_number"),
        (keyed("abc"), "not_a_number"),  # before the count
        (keyed("abc", "1", gauges=("g", "g")), "not_a_number"),
        (keyed("abc", "1", x=""), "not_a_number"),
    ],
)
def test_a_number_key_must_be_a_number(unit: dict, reason: str) -> None:
    rules = number_keys({"count": 2})
    assert outcome(rules, unit) == (unknown(reason) if reason else SAT)
    mixed = unit | {"logs": unit["logs"][::-1]}
    assert outcome(rules, mixed) == (unknown(reason) if reason else SAT)


def test_expected_keys_compare_text_and_repeats_compare_values() -> None:
    rules = number_keys({"keys": [["1"], ["2"]]})
    assert outcome(rules, keyed("2", "1")) == SAT
    assert outcome(rules, keyed("1.0", "2")) == unknown("unexpected_records")
    assert outcome(rules, keyed("1", "1.0")) == unknown("repeated_key")


# --- where ------------------------------------------------------------------------------------------------


def filtered(kind: str, *filters: dict) -> Any:
    tables = [reported(num("a")), record(num("x"), word("flag"), word("side"))]
    plain_ = reading(
        {"tank.a": EXACT, "logs.x": EXACT},
        eq(f("tank.a"), over(kind, where=list(filters))),
    )
    return rules_for(tables, plain_)


def keep_drop(field: str, keep: list, drop: list) -> dict:
    return {"field": f"logs.{field}", "keep": keep, "drop": drop}


PRESENT = {"field": "logs.x", "present": True}


def flagged(a: str, values: list, flags: list, sides: list | None = None) -> dict:
    sides = sides or ["l"] * len(values)
    return {"tank": [{"a": a}], "logs": logs(*values, flag=flags, side=sides)}


@pytest.mark.parametrize(("kind", "value"), [("sum", "6"), ("mean", "3"), ("min", "2"), ("max", "4")])
def test_present_skips_missing_values(kind: str, value: str) -> None:
    assert outcome(filtered(kind, PRESENT), flagged(value, ["2", "", "4"], ["ok"] * 3)) == SAT
    assert outcome(filtered(kind), flagged(value, ["2", "", "4"], ["ok"] * 3)) == unknown("missing_value")
    nothing = flagged(value, ["", ""], ["ok"] * 2)
    assert outcome(filtered(kind, PRESENT), nothing) == unknown("nothing_selected")


@pytest.mark.parametrize("kind", ["sum", "mean", "min", "max"])
def test_nothing_selected(kind: str) -> None:
    rules = filtered(kind, keep_drop("flag", ["ok"], ["no"]))
    assert outcome(rules, flagged("0", ["2", "4"], ["no", "no"])) == unknown("nothing_selected")


def test_every_filter_must_hold() -> None:
    rules = filtered("sum", keep_drop("flag", ["ok"], ["no"]), keep_drop("side", ["l"], ["r"]))
    rows = flagged("1", ["1", "2", "4", "8"], ["ok", "no", "ok", "no"], ["l", "l", "r", "r"])
    assert outcome(rules, rows) == SAT


def test_a_missing_code_cannot_drop_a_row() -> None:
    rules = filtered("sum", keep_drop("flag", ["ok"], ["no", ""]))
    assert outcome(rules, flagged("2", ["2", "4"], ["ok", ""])) == unknown("missing_value")
    assert outcome(rules, flagged("2", ["2", "4"], ["ok", "no"])) == SAT


def test_where_text_that_is_missing_or_unlisted() -> None:
    rules = filtered("sum", keep_drop("flag", ["ok"], ["no"]))
    assert outcome(rules, flagged("2", ["2", "4"], ["ok", ""])) == unknown("missing_value")
    assert outcome(rules, flagged("2", ["2", "4"], ["ok", "OK"])) == unknown("unlisted_code")
    assert outcome(rules, flagged("2", ["2", "4"], ["ok", "ok "])) == unknown("unlisted_code")
    for keep_only in ({"field": "logs.flag", "keep": ["ok"]}, keep_drop("flag", ["ok"], [])):
        rules = filtered("sum", keep_only)
        assert outcome(rules, flagged("6", ["2", "4"], ["ok", "ok"])) == SAT
        assert outcome(rules, flagged("2", ["2", "4"], ["ok", "no"])) == unknown("unlisted_code")


def test_count_field_outside_the_limits_of_its_field_is_unusable() -> None:
    tables = [reported(num("want", "rows", True, max="1")), record(num("x"))]
    term = eq(over("sum"), f("tank.want", times=[number("1", "kg/rows")]))
    uses = {"tank.want": EXACT, "logs.x": EXACT}
    rules = rules_for(tables, reading(uses, term), expect={"logs": {"count_field": "tank.want"}})
    assert outcome(rules, {"tank": [{"want": "1"}], "logs": logs("1")}) == SAT
    # the value itself is also out of range; the count is judged first
    assert outcome(rules, {"tank": [{"want": "2"}], "logs": logs("1", "1")}) == unknown("unexpected_records")


@pytest.mark.parametrize("field", ["x", "y"])
def test_present_does_not_count_text_that_is_no_number(field: str) -> None:
    tables = [reported(num("a", "rows")), record(num("x"), num("y"))]
    present = [{"field": f"logs.{field}", "present": True}]
    term = eq(f("tank.a"), {"count": "logs", "where": present})
    rules = rules_for(tables, reading({"tank.a": EXACT}, term))
    rows = [{"n": n, "x": v, "y": v} for n, v in [("0", "1"), ("1", "<5"), ("2", "")]]
    assert outcome(rules, {"tank": [{"a": "2"}], "logs": rows}) == unknown("not_a_number")


@pytest.mark.parametrize("dropped_first", [True, False])
@pytest.mark.parametrize(
    ("other", "spoilt", "reason"),
    [
        ("side", {"side": ""}, "missing_value"),
        ("side", {"side": "??"}, "unlisted_code"),
        ("y", {"y": "<5"}, "not_a_number"),
        ("y", {"y": ""}, ""),
    ],
)
def test_a_row_dropped_by_a_text_filter_is_out(
    dropped_first: bool, other: str, spoilt: dict, reason: str
) -> None:
    tables = [reported(num("a")), record(num("x"), num("y"), word("flag"), word("side"))]
    by_side = keep_drop("side", ["l"], ["r"])
    filters = [
        keep_drop("flag", ["ok"], ["no"]),
        by_side if other == "side" else {"field": "logs.y", "present": True},
    ]
    term = over("sum", where=filters if dropped_first else filters[::-1])
    rules = rules_for(tables, reading({"tank.a": EXACT, "logs.x": EXACT}, eq(f("tank.a"), term)))
    good = {"n": "0", "x": "1", "y": "1", "flag": "ok", "side": "l"}
    out = good | {"n": "1", "x": "junk", "flag": "no"} | spoilt
    assert outcome(rules, {"tank": [{"a": "1"}], "logs": [good, out]}) == SAT
    if reason:  # the same text in a row that is not dropped is reported
        kept = good | {"n": "1"} | spoilt
        assert outcome(rules, {"tank": [{"a": "1"}], "logs": [good, kept]}) == unknown(reason)


# --- weights, factors and the problem that is built -------------------------------------------------------


def test_half_hour_factor() -> None:
    # Past mistake: rates per hour summed without the half hour that each row covers.
    tables = [reported(num("depth", "mm")), record(num("x", "mm/h"))]
    uses = {"tank.depth": printed(1), "logs.x": EXACT}
    with pytest.raises(ValidationError) as info:
        rules_for(tables, reading(uses, eq(f("tank.depth"), over("sum"))))
    assert info.value.code == "rules_invalid"
    half = over("sum", times=[number("1/2", "h")])
    rules = rules_for(tables, reading(uses, eq(f("tank.depth"), half)))
    assert outcome(rules, {"tank": [{"depth": "3.0"}], "logs": logs("2", "4")}) == SAT
    assert outcome(rules, {"tank": [{"depth": "6.0"}], "logs": logs("2", "4")}) == UNSAT


def test_weighted_mean() -> None:
    tables = [reported(num("avg")), record(num("x"), num("w", "s", True))]
    uses = {"tank.avg": printed(1), "logs.x": EXACT, "logs.w": EXACT}
    weighted = over("sum", weight="logs.w")
    rules = rules_for(tables, reading(uses, eq(f("tank.avg", times=[over("sum", "logs.w")]), weighted)))
    rows = logs("10", "20", w=["3", "1"])
    assert outcome(rules, {"tank": [{"avg": "12.5"}], "logs": rows}) == SAT
    assert outcome(rules, {"tank": [{"avg": "15.0"}], "logs": rows}) == UNSAT


def test_a_missing_weight_or_factor_is_not_zero() -> None:
    tables = [reported(num("a"), num("k", "1", True)), record(num("x"), num("w", "1", True))]
    uses = {"tank.a": EXACT, "tank.k": EXACT, "logs.x": EXACT, "logs.w": EXACT}
    term = over("sum", weight="logs.w")
    rules = rules_for(tables, reading(uses, eq(f("tank.a", times=[f("tank.k")]), term)))
    rows = {"tank": [{"a": "2", "k": "1"}], "logs": logs("2", "3", w=["1", ""])}
    assert outcome(rules, rows) == unknown("missing_value")
    rows = {"tank": [{"a": "2", "k": ""}], "logs": logs("2", "3", w=["1", "0"])}
    assert outcome(rules, rows) == unknown("missing_value")


@pytest.mark.parametrize(
    ("limits_", "total", "other", "expected"),
    [
        ({"max": "2"}, "2", "2", SAT),
        ({"max": "2"}, "3", "3", UNSAT),
        ({"min": "-1"}, "-2", "-2", UNSAT),
        ({}, "-2", "-2", SAT),
        ({}, "5/2", "5/2", UNSAT),  # whole
        ({}, "2", "3", UNSAT),  # one unknown, not one per equation
    ],
)
def test_an_unknown_obeys_its_limits(limits_: dict, total: str, other: str, expected: tuple) -> None:
    spare = {"k": {"meaning": "k", "unit": "kg", "whole": True} | limits_}
    uses = {"tank.a": EXACT, "tank.b": EXACT}
    both = [eq(f("tank.a"), {"unknown": "k"}), eq(f("tank.b"), {"unknown": "k"})]
    rules = rules_for([reported(num("a"), num("b"))], reading(uses, *both, unknowns=spare))
    assert outcome(rules, {"tank": [{"a": total, "b": other}]}) == expected


@pytest.mark.parametrize(
    ("factor", "value"),
    [
        (number("-3", "1"), "-3"),
        ({"count": "logs"}, "3"),
        (f("tank.k"), "5"),
        (over("sum", "logs.k"), "12"),
        (over("mean", "logs.k"), "4"),
        (over("min", "logs.k"), "2"),
        (over("max", "logs.k"), "7"),
    ],
    ids=["constant", "count", "field", "sum", "mean", "min", "max"],
)
def test_each_kind_of_factor(factor: dict, value: str) -> None:
    ref = next(iter(factor.values()))
    tables = [reported(num("a"), num("k", "1", True))]
    tables += [record(num("k", "1", True))] if ref.startswith("logs") else []
    uses = {"tank.a": EXACT} | ({ref: EXACT} if ref.endswith(".k") else {})
    one = number("1", "kg/rows" if "count" in factor else "kg", times=[factor])
    rules = rules_for(tables, reading(uses, eq(f("tank.a"), one)))
    rows = {
        "tank": [{"a": value, "k": "5"}],
        "logs": [{"n": n, "k": k} for n, k in zip("abc", "237", strict=True)],
    }
    if len(tables) == 1:
        del rows["logs"]
    assert outcome(rules, rows) == SAT
    rows["tank"][0]["a"] = str(Fraction(value) + 1)
    assert outcome(rules, rows) == UNSAT


def test_factors_multiply() -> None:
    tables = [reported(num("a", "kg*s*m"))]
    term = number("2", "kg", times=[number("3", "s"), number("5", "m")])
    rules = rules_for(tables, reading({"tank.a": EXACT}, eq(f("tank.a"), term)))
    assert outcome(rules, {"tank": [{"a": "30"}]}) == SAT
    assert outcome(rules, {"tank": [{"a": "10"}]}) == UNSAT


def limits(problem: Any) -> list:
    return sorted((value.low, value.high, value.whole) for value in problem.values)


def q(*texts: str) -> tuple:
    return tuple(Fraction(text) for text in texts)


def test_widen_multiplies_radii_only() -> None:
    tables = [reported(num("a", min="0"), num("b", max="10"), num("c", "bags", True))]
    uses = {"tank.a": printed(0), "tank.b": const("2"), "tank.c": EXACT}
    left = [f("tank.a"), f("tank.c", times=[number("1", "kg/bags")])]
    rules = rules_for(tables, reading(uses, eq(left, f("tank.b"))))
    rows = {"tank": [{"a": "0", "b": "9", "c": "3"}]}
    for widen, expected in [
        (1, [(*q("0", "1/2"), False), (*q("7", "10"), False)]),
        (2, [(*q("0", "1"), False), (*q("5", "10"), False)]),
    ]:
        problem = build_problem(rules, "total", "plain", rows, widen=widen)
        assert limits(problem) == expected
        assert [row.constant for row in problem.equations] in ([Fraction(3)], [Fraction(-3)])


def test_one_field_of_one_row_is_one_unknown_value() -> None:
    tables = [reported(num("a"), num("b"), num("c"))]
    uses = {"tank.a": printed(0), "tank.b": EXACT, "tank.c": EXACT}
    rules = rules_for(tables, reading(uses, eq(f("tank.a"), f("tank.b")), eq(f("tank.a"), f("tank.c"))))
    rows = {"tank": [{"a": "5", "b": "4.8", "c": "5.2"}]}  # each alone fits, both together cannot
    assert len(build_problem(rules, "total", "plain", rows).values) == 1
    assert outcome(rules, rows) == UNSAT


def test_row_order_does_not_change_anything() -> None:
    tables = [reported(num("top"), num("avg")), record(num("x"), word("flag"))]
    uses = {"tank.top": printed(0), "tank.avg": printed(1), "logs.x": printed(0)}
    keep = [{"field": "logs.flag", "keep": ["ok"], "drop": ["no"]}]
    both = [eq(f("tank.top"), over("max", where=keep)), eq(f("tank.avg"), over("mean", where=keep))]
    rules = rules_for(tables, reading(uses, *both))
    rows = logs("3", "9", "4", "7", "1", flag=["ok", "no", "ok", "ok", "ok"])
    shuffler = random.Random(7)
    for tank in ({"top": "7", "avg": "3.8"}, {"top": "20", "avg": "3.8"}):
        unit = {"tank": [tank], "logs": rows}
        first, problem = run(rules, unit), build_problem(rules, "total", "plain", unit)
        for _ in range(4):
            mixed = {"tank": [tank], "logs": shuffler.sample(rows, len(rows))}
            assert run(rules, mixed) == first
            assert build_problem(rules, "total", "plain", mixed) == problem
            assert check_decision(rules, "total", mixed, first)
    spoiled = logs("", "9", "<5", flag=["ok"] * 3)
    for order in (spoiled, spoiled[::-1]):
        assert outcome(rules, {"tank": [tank], "logs": order}) == unknown("missing_value")


# --- shapes a lab would declare ---------------------------------------------------------------------------


def share_rules() -> Any:
    tables = [reported(num("share", "percent of bins"), num("bins", "bins", True))]
    full = {"full": {"meaning": "full bins", "unit": "bins", "whole": True, "min": "0"}}
    left = f("tank.share", times=[f("tank.bins")])
    right = {"unknown": "full", "times": [number("100", "percent of bins")]}
    uses = {"tank.share": printed(0), "tank.bins": EXACT}
    return rules_for(tables, reading(uses, eq(left, right), unknowns=full))


def test_percent_of_a_known_total_is_a_whole_count() -> None:
    rules = share_rules()
    assert outcome(rules, {"tank": [{"share": "29", "bins": "7"}]}) == SAT  # 2 of 7
    decision = run(rules, {"tank": [{"share": "33", "bins": "7"}]})  # no whole number of 7 rounds to 33
    assert decision["verdict"] == "UNSAT"


def test_joint_mean_and_maximum_of_twenty_four_records() -> None:
    tables = [reported(num("avg"), num("top")), record(num("x"))]
    uses = {"tank.avg": printed(1), "tank.top": printed(0), "logs.x": printed(0)}
    rules = rules_for(
        tables,
        reading(uses, eq(f("tank.avg"), over("mean")), eq(f("tank.top"), over("max"))),
        expect={"logs": {"keys": [[str(hour)] for hour in range(24)]}},
    )
    rows = logs(*[str(10 + hour % 5) for hour in range(24)])  # mean 11.91.., largest 14
    for avg, top, expected in [
        ("11.9", "14", SAT),
        ("12.3", "14", SAT),
        ("12.5", "14", UNSAT),
        ("11.9", "16", UNSAT),
        ("11.9", "12", UNSAT),
    ]:
        assert outcome(rules, {"tank": [{"avg": avg, "top": top}], "logs": rows}) == expected


def test_rounding_limits_neither_too_tight_nor_too_generous() -> None:
    # Past mistake: a published rounded figure compared too strictly, then too loosely.
    tables = [reported(num("avg")), record(num("x"))]
    term = eq(f("tank.avg"), over("mean"))
    loose = rules_for(tables, reading({"tank.avg": printed(1), "logs.x": EXACT}, term))
    strict = rules_for(tables, reading({"tank.avg": EXACT, "logs.x": EXACT}, term))
    rows = {"tank": [{"avg": "10.3"}], "logs": logs("10", "10", "11")}
    assert outcome(loose, rows) == SAT
    assert outcome(strict, rows) == UNSAT
    assert outcome(loose, rows | {"logs": logs("10", "10.54", "10.54")}) == UNSAT  # 10.36
    rounded = rules_for(tables, reading({"tank.avg": printed(1), "logs.x": printed(0)}, term))
    assert outcome(rounded, rows | {"logs": logs("10", "10", "10")}) == SAT  # the inputs are rounded too


# --- readings and review ----------------------------------------------------------------------------------


def three_readings() -> Any:
    tables = [reported(num("total"), num("cap"), num("spare")), record(num("x", whole=True))]
    used = {"tank.total": printed(0), "logs.x": EXACT}
    return rules_for(
        tables,
        reading(used, eq(f("tank.total"), over("sum")), id="by-sum"),
        reading(
            {"tank.total": printed(0), "tank.cap": const("0") | {"exact_because": "a set limit"}},
            eq(f("tank.total"), f("tank.cap")),
            id="by-cap",
        ),
        reading(
            {"tank.total": printed(0), "tank.spare": const("0") | {"exact_because": "a set limit"}},
            eq(f("tank.total"), f("tank.spare")),
            id="by-spare",
        ),
    )


def three(total: str, cap: str, spare: str, *values: str) -> dict:
    return {"tank": [{"total": total, "cap": cap, "spare": spare}], "logs": logs(*(values or ("2", "3")))}


@pytest.mark.parametrize(
    ("unit", "expected", "results"),
    [
        (three("5", "90", "90"), SAT, ["fits", "fails", "fails"]),
        (three("90", "90", "5"), SAT, ["fails", "fits", "fails"]),
        (three("5", "", "x"), SAT, ["fits", "undecided", "undecided"]),
        (three("90", "", "90"), SAT, ["fails", "undecided", "fits"]),
        (three("90", "70", "60"), UNSAT, ["fails", "fails", "fails"]),
        (three("90", "", "x"), unknown("missing_value"), ["fails", "undecided", "undecided"]),
        (three("90", "x", ""), unknown("not_a_number"), ["fails", "undecided", "undecided"]),
        (three("90", "70", "x"), unknown("not_a_number"), ["fails", "fails", "undecided"]),
    ],
)
def test_several_readings(unit: dict, expected: tuple, results: list) -> None:
    decision = run(three_readings(), unit)
    assert (decision["verdict"], decision["reason"]) == expected
    assert [item["id"] for item in decision["readings"]] == ["by-sum", "by-cap", "by-spare"]
    assert [item["result"] for item in decision["readings"]] == results
    for item in decision["readings"]:
        assert (item["certificate"] is None) == (item["result"] == "undecided")
        assert bool(item["reason"]) == (item["result"] == "undecided")
        assert (item["wider"] is None) == (decision["verdict"] != "UNSAT")
    if decision["verdict"] != "UNSAT":
        assert decision["review"] == []


def one_total(total_use: dict, x_use: dict, whole: bool = False) -> Any:
    tables = [reported(num("total")), record(num("x", whole=whole))]
    term = eq(f("tank.total"), over("sum"))
    return rules_for(tables, reading({"tank.total": total_use, "logs.x": x_use}, term))


def unit_of(total: str, *values: str) -> dict:
    return {"tank": [{"total": total}], "logs": logs(*values)}


@pytest.mark.parametrize(
    ("x_use", "whole", "total", "review", "wider"),
    [
        (const("0") | {"exact_because": "counted"}, False, "10", ["fits_wider"], "fits"),
        (const("0"), False, "10", ["assumed_exact", "fits_wider"], "fits"),
        (const("0"), False, "30", ["assumed_exact"], "fails"),
        (const("0"), True, "10", ["fits_wider"], "fits"),
        (const("0"), True, "30", [], "fails"),
        (printed(1), False, "30", [], "fails"),
    ],
)
def test_review_flags(x_use: dict, whole: bool, total: str, review: list, wider: str) -> None:
    # 11 is outside 10 +/- 1/2 and inside 10 +/- 1
    decision = run(one_total(printed(0), x_use, whole), unit_of(total, "11.0" if not whole else "11"))
    assert (decision["verdict"], decision["review"]) == ("UNSAT", review)
    assert decision["readings"][0]["wider"]["result"] == wider
    assert decision["readings"][0]["wider"]["reason"] == ""
    assert decision["readings"][0]["wider"]["certificate"] is not None


def test_review_is_for_unsat_only_and_counts_any_reading() -> None:
    assert run(one_total(printed(0), EXACT), unit_of("11", "11"))["review"] == []
    tables = [reported(num("total"), num("cap"))]
    rules = rules_for(
        tables,
        reading({"tank.total": printed(0), "tank.cap": printed(0)}, eq(f("tank.total"), f("tank.cap"))),
        reading(
            {"tank.total": printed(0), "tank.cap": EXACT},
            eq(f("tank.total"), f("tank.cap")),
            id="cap-exact",
        ),
    )
    decision = run(rules, {"tank": [{"total": "10", "cap": "20"}]})
    assert decision["review"] == ["assumed_exact"]
    decision = run(rules, {"tank": [{"total": "10", "cap": "11"}]})
    assert (decision["verdict"], decision["review"]) == ("SAT", [])


# --- an oracle: ranges worked out by hand -----------------------------------------------------------------


def dec(tenths: int) -> str:
    whole, tenth = divmod(abs(tenths), 10)
    return f"{'-' if tenths < 0 else ''}{whole}.{tenth}"


def meets(low: Fraction, high: Fraction, relation: str) -> bool:
    """Whether some value of [low, high] stands in the relation to 0."""
    return {"=": low <= 0 <= high, "<=": low <= 0, ">=": high >= 0}[relation]


def interval(value: Fraction, radius: Fraction, floor: Fraction | None = None) -> tuple:
    low, high = value - radius, value + radius
    return (low if floor is None else max(low, floor)), high


def check_against(rules: Any, rows: dict, fits: bool, fits_wider: bool, seen: Counter, note: str) -> None:
    decision = run(rules, rows)
    assert decision["verdict"] == ("SAT" if fits else "UNSAT"), f"{note}: {rows}"
    seen[decision["verdict"]] += 1
    if not fits:
        wider = decision["readings"][0]["wider"]["result"]
        assert wider == ("fits" if fits_wider else "fails"), f"wider {note}: {rows}"
        seen["wider " + wider] += 1


def enough(seen: Counter) -> None:
    assert min(seen[name] for name in ("SAT", "UNSAT", "wider fits", "wider fails")) >= 5, seen


def test_oracle_for_one_linear_equation() -> None:
    rng = random.Random(1)
    seen: Counter = Counter()
    for _ in range(12):
        ka, kb = (rng.choice([Fraction(-2), Fraction(-1), Fraction(1, 2), Fraction(3)]) for _ in "ab")
        relation = rng.choice(["=", "=", "<=", ">="])
        radius_b = rng.choice([Fraction(0), Fraction(1, 10), Fraction(2)])
        tables = [reported(num("a"), num("b"), num("c"))]
        uses = {"tank.a": printed(1), "tank.b": const(str(radius_b)), "tank.c": printed(0)}
        left = [f("tank.a", times=[number(str(ka), "1")]), f("tank.b", times=[number(str(kb), "1")])]
        rules = rules_for(tables, reading(uses, eq(left, f("tank.c"), relation)))
        for _ in range(20):
            a, b = rng.randint(-60, 60), rng.randint(-60, 60)
            c = round((ka * a + kb * b) / 10) + rng.randint(-4, 4)
            results = []
            for widen in (1, 2):
                parts = [
                    (ka, interval(Fraction(a, 10), widen * Fraction(1, 20))),
                    (kb, interval(Fraction(b, 10), widen * radius_b)),
                    (Fraction(-1), interval(Fraction(c), widen * Fraction(1, 2))),
                ]
                low = sum(min(k * lo, k * hi) for k, (lo, hi) in parts)
                high = sum(max(k * lo, k * hi) for k, (lo, hi) in parts)
                results.append(meets(low, high, relation))
            rows = {"tank": [{"a": dec(a), "b": dec(b), "c": str(c)}]}
            check_against(rules, rows, *results, seen, f"({ka})a + ({kb})b {relation} c, radius {radius_b}")
    enough(seen)


# Each rises with every one of its arguments, so its range runs from the lows to the highs.
AGGREGATES = {
    "sum": (["sum"], sum),
    "mean": (["mean"], lambda xs: sum(xs) / len(xs)),
    "min": (["min"], min),
    "max": (["max"], max),
    "max + sum": (["max", "sum"], lambda xs: max(xs) + sum(xs)),
    "max + min": (["max", "min"], lambda xs: max(xs) + min(xs)),
}


@pytest.mark.parametrize("name", AGGREGATES)
def test_oracle_for_aggregates_of_records(name: str) -> None:
    kinds, of = AGGREGATES[name]
    rng = random.Random(name)
    seen: Counter = Counter()
    tables = [reported(num("a")), record(num("x", min="0"))]
    uses = {"tank.a": printed(1), "logs.x": printed(0)}
    for relation in ("=", "<=", ">="):
        rules = rules_for(tables, reading(uses, eq(f("tank.a"), [over(k) for k in kinds], relation)))
        for _ in range(30 if relation == "=" else 8):
            xs = [rng.randint(0, 9) for _ in range(rng.randint(1, 4))]
            a = math.floor(of([Fraction(x) for x in xs]) * 10) + rng.choice([-25, -11, -5, 0, 5, 11, 25])
            results = []
            for widen in (1, 2):
                ranges = [interval(Fraction(x), Fraction(widen, 2), Fraction(0)) for x in xs]
                low_a, high_a = interval(Fraction(a, 10), Fraction(widen, 20))
                low = low_a - of([high for _, high in ranges])
                high = high_a - of([low_ for low_, _ in ranges])
                results.append(meets(low, high, relation))
            rows = {"tank": [{"a": dec(a)}], "logs": logs(*map(str, xs))}
            check_against(rules, rows, *results, seen, f"a {relation} {name}")
    assert seen["SAT"] >= 5 and seen["UNSAT"] >= 5, seen


def test_oracle_for_a_rounded_share_of_whole_things() -> None:
    rules = share_rules()
    seen: Counter = Counter()
    for bins in (1, 3, 7, 13):
        for share in range(0, 101, 4):
            results = [
                any(abs(Fraction(100 * k, bins) - share) <= Fraction(widen, 2) for k in range(bins + 3))
                for widen in (1, 2)
            ]
            rows = {"tank": [{"share": str(share), "bins": str(bins)}]}
            check_against(rules, rows, *results, seen, "share")
    assert seen["SAT"] >= 5 and seen["UNSAT"] >= 5, seen


# --- a value that nothing tests ---------------------------------------------------------------------------

UNTESTED = unknown("value_not_tested")
ROWS_TO_ONE = number("1", "1/rows")
NIL, FIVE = number("0", "1"), number("5", "1")


def ones(*names: str, x: bool = False) -> tuple[list, dict]:
    """A reported table of dimensionless exact fields, and on request a record table with one such field."""
    tables = [reported(*(num(name, "1") for name in names))]
    tables += [record(num("x", "1"))] if x else []
    uses = {f"tank.{name}": EXACT for name in names} | ({"logs.x": EXACT} if x else {})
    return tables, uses


def bin_count(*factors: dict, **extra: Any) -> dict:
    return {"count": "logs", "times": [ROWS_TO_ONE, *factors], **extra}


def bare_rows(count: int) -> list:
    return [{"n": str(i)} for i in range(count)]


@pytest.mark.parametrize("relation", ["=", "<=", ">="])
@pytest.mark.parametrize("form", ["term", "rounded term", "factor"])
def test_a_published_value_that_cancels_is_not_tested(form: str, relation: str) -> None:
    tables = [reported(num("t", "1")), record()]
    t, three = f("tank.t"), number("3", "1")
    if form == "factor":
        left, right = bin_count(t), three | {"times": [t]}
    else:
        left, right = t | {"times": [{"count": "logs"}, ROWS_TO_ONE]}, t | {"times": [three]}
    how = printed(0) if form == "rounded term" else EXACT
    rules = rules_for(tables, reading({"tank.t": how}, eq(left, right, relation)))
    rows = {"tank": [{"t": "5"}], "logs": bare_rows(3)}
    problem = build_problem(rules, "total", "plain", rows)
    decision = run(rules, rows)
    assert (decision["verdict"], decision["reason"], decision["review"]) == (*UNTESTED, [])
    (item,) = decision["readings"]
    assert (item["result"], item["reason"], item["wider"]) == ("undecided", "value_not_tested", None)
    assert check_answer(problem, Verdict.SAT, item["certificate"])
    if form != "rounded term":  # with two rows the value counts again
        assert outcome(rules, rows | {"logs": bare_rows(2)}) == (SAT if relation == "<=" else UNSAT)


@pytest.mark.parametrize(
    ("term", "x"),
    [
        (bin_count(f("tank.t"), where=[{"field": "logs.x", "present": True}]), ["", ""]),
        (over("sum", times=[f("tank.t")]), ["3", "-3"]),
        (over("sum", times=[f("tank.t")]), ["0", "0"]),
    ],
    ids=["zero count", "cancelling sum", "zero sum"],
)
def test_a_factor_of_nothing_is_not_tested_and_a_contradiction_stands(term: dict, x: list) -> None:
    tables, uses = ones("t", x=True)
    if "count" in term:
        del uses["logs.x"]
    rows = {"tank": [{"t": "5"}], "logs": logs(*x)}
    assert outcome(rules_for(tables, reading(uses, eq(term, NIL))), rows) == UNTESTED
    assert outcome(rules_for(tables, reading(uses, eq(term, FIVE))), rows) == UNSAT


@pytest.mark.parametrize("kind", ["sum", "mean", "min", "max"])
def test_a_factor_of_an_uncertain_aggregate(kind: str) -> None:
    tables = [reported(num("t", "1")), record(num("x", "1"))]
    uses = {"tank.t": EXACT, "logs.x": printed(0)}
    t = f("tank.t")
    both = [over(kind, times=[t]), over(kind, times=[t, number("-1", "1")])]
    zeros = {"tank": [{"t": "5"}], "logs": logs("0", "0")}
    assert outcome(rules_for(tables, reading(uses, eq(both, NIL))), zeros) == UNTESTED
    assert outcome(rules_for(tables, reading(uses, eq(both, FIVE))), zeros) == UNSAT
    # printed as 0 is not known to be 0, so here the factor counts
    assert outcome(rules_for(tables, reading(uses, eq(over(kind, times=[t]), NIL))), zeros) == SAT


@pytest.mark.parametrize("kind", ["max", "min"])
def test_an_extreme_over_one_row_is_that_rows_value(kind: str) -> None:
    tables = [reported(num("pct", "1")), record(num("x", "1"), word("flag"))]
    uses = {"tank.pct": EXACT, "logs.x": printed(0)}
    where = [{"field": "logs.flag", "keep": ["ok"], "drop": ["no"]}]
    pct = f("tank.pct")
    term = eq(over(kind, times=[pct], where=where), over("sum", times=[pct], where=where))
    rules = rules_for(tables, reading(uses, term))
    one = {"tank": [{"pct": "5"}], "logs": logs("0", "7", flag=["ok", "no"])}
    assert build_problem(rules, "total", "plain", one).extremes == ()
    assert outcome(rules, one) == UNTESTED
    two = one | {"logs": logs("0", "0", flag=["ok", "ok"])}
    assert len(build_problem(rules, "total", "plain", two).extremes) == 1
    assert outcome(rules, two) == SAT


@pytest.mark.parametrize("order", [("total", "rate"), ("rate", "total")])
def test_a_rate_of_zero(order: tuple) -> None:
    tables, uses = ones("seen", "total", "rate")
    base_, factor = (f(f"tank.{name}") for name in order)
    rules = rules_for(tables, reading(uses, eq(f("tank.seen"), base_ | {"times": [factor]})))
    for seen, rate, expected in [("5", "0", UNSAT), ("0", "0", UNTESTED), ("4", "1/10", SAT)]:
        assert outcome(rules, {"tank": [{"seen": seen, "total": "40", "rate": rate}]}) == expected


def test_a_value_counts_if_it_counts_in_any_equation() -> None:
    tables, uses = ones("t", "u")
    tables.append(record())
    t_count = f("tank.t", times=[{"count": "logs"}, ROWS_TO_ONE])
    t_three = f("tank.t", times=[number("3", "1")])
    nine = number("9", "1")
    cancels = eq(t_count, t_three)

    def got(u: str, *equations: dict) -> tuple:
        used = {
            name: how for name, how in uses.items() if "tank.u" in json.dumps(equations) or name != "tank.u"
        }
        table = tables if "tank.u" in used else [reported(num("t", "1")), record()]
        rules = rules_for(table, reading(used, *equations))
        row = {"t": "5", "u": u} if "tank.u" in used else {"t": "5"}
        return outcome(rules, {"tank": [row], "logs": bare_rows(3)})

    assert got("", cancels, eq(f("tank.t"), FIVE)) == SAT
    assert got("", cancels, eq(f("tank.t"), nine)) == UNSAT
    assert got("9", cancels, eq(f("tank.u"), nine)) == UNTESTED
    assert got("8", cancels, eq(f("tank.u"), nine)) == UNSAT
    assert got("9", eq([t_count, f("tank.u")], [t_three, nine])) == UNTESTED  # one live value is not enough
    assert got("8", eq([t_count, f("tank.u")], [t_three, nine])) == UNSAT


@pytest.mark.parametrize(
    ("least", "pct", "n", "expected"),
    [
        ("0", "7", "0", UNTESTED),
        ("0", "0", "0", UNTESTED),
        ("1", "7", "0", UNSAT),
        ("0", "50", "4", SAT),
    ],
)
def test_a_percent_of_none(least: str, pct: str, n: str, expected: tuple) -> None:
    tables, uses = ones("pct", "n")
    spare = {"k": {"meaning": "k", "unit": "1", "whole": True, "min": least}}
    term = eq(f("tank.pct", times=[f("tank.n")]), {"unknown": "k", "times": [number("100", "1")]})
    rules = rules_for(tables, reading(uses, term, unknowns=spare))
    assert outcome(rules, {"tank": [{"pct": pct, "n": n}]}) == expected


def test_an_untested_reading_beside_others() -> None:
    tables, uses = ones("t", "u")
    nil = reading({"tank.t": EXACT}, eq(f("tank.t", times=[NIL]), NIL), id="nil")
    other = reading(uses, eq(f("tank.t"), f("tank.u")), id="other")
    rules = rules_for(tables, nil, other)
    for u, expected in [("5", SAT), ("6", UNTESTED)]:
        decision = run(rules, {"tank": [{"t": "5", "u": u}]})
        assert (decision["verdict"], decision["reason"]) == expected
        assert decision["readings"][0]["reason"] == "value_not_tested" and decision["review"] == []


def rate_rules() -> Any:
    tables, uses = ones("seen", "total", "rate")
    uses["tank.seen"] = printed(0)
    product = f("tank.total", times=[f("tank.rate")])
    return rules_for(tables, reading(uses, eq(f("tank.seen"), product)))


def rate_rows(seen: str, rate: str = "0") -> dict:
    return {"tank": [{"seen": seen, "total": "40", "rate": rate}]}


def test_the_same_holds_at_twice_the_radii() -> None:
    rules, rows = rate_rules(), rate_rows("1")  # 0 is outside 1 +/- 1/2 and inside 1 +/- 1
    decision = run(rules, rows)
    assert (decision["verdict"], decision["review"]) == ("UNSAT", ["assumed_exact", "wider_undecided"])
    wider = decision["readings"][0]["wider"]
    assert (wider["result"], wider["reason"]) == ("undecided", "value_not_tested")
    problem = build_problem(rules, "total", "plain", rows, widen=2)
    assert check_answer(problem, Verdict.SAT, wider["certificate"])
    decision = run(rules, rate_rows("3"))
    assert (decision["review"], decision["readings"][0]["wider"]["result"]) == (["assumed_exact"], "fails")


def point_of(rules: Any, rows: dict, widen: int = 1) -> dict:
    """A certificate that really does satisfy the reading's Problem."""
    problem = build_problem(rules, "total", "plain", rows, widen=widen)
    answer = solve_problem(problem, timeout_seconds=30)
    assert answer.verdict == Verdict.SAT
    return answer.certificate


def claimed_fit(certificate: dict) -> dict:
    item = {"id": "plain", "result": "fits", "reason": "", "certificate": certificate, "wider": None}
    return {"verdict": "SAT", "reason": "", "review": [], "readings": [item]}


def not_tested(certificate: Any) -> dict:
    decision = undecided("value_not_tested")
    decision["readings"][0]["certificate"] = certificate
    return decision


def test_a_valid_point_does_not_make_an_untested_value_fit() -> None:
    rules = rate_rules()
    tested = rate_rows("4", "1/10")
    assert check_decision(rules, "total", tested, claimed_fit(point_of(rules, tested)))
    untested = rate_rows("0")
    point = point_of(rules, untested)
    assert not check_decision(rules, "total", untested, claimed_fit(point))
    assert check_decision(rules, "total", untested, not_tested(point))


WRONG_POINTS = [
    None,
    {},
    {"point": []},
    {"point": ["999"]},
    {"point": ["0", "0"]},
    {"point": [0]},
    {"cases": []},
]


@pytest.mark.parametrize("certificate", WRONG_POINTS, ids=str)
def test_value_not_tested_needs_the_point_that_fits(certificate: Any) -> None:
    rules = rate_rules()
    assert not check_decision(rules, "total", rate_rows("0"), not_tested(certificate))


def test_value_not_tested_cannot_hide_a_contradiction() -> None:
    rules = rate_rules()
    failing, fitting = rate_rows("5"), rate_rows("0")  # total is untested in both
    borrowed = point_of(rules, fitting)
    real = run(rules, failing)
    assert real["verdict"] == "UNSAT"
    # the true proof that it fails is no point that fits
    assert not check_decision(rules, "total", failing, not_tested(real["readings"][0]["certificate"]))
    for certificate in [borrowed, {"point": ["5"]}, *WRONG_POINTS]:
        assert not check_decision(rules, "total", failing, not_tested(certificate)), certificate
    # and in wider: at "3" the reading fails at both radii
    failing = rate_rows("3")
    for certificate in [borrowed, {"point": ["3"]}, *WRONG_POINTS]:
        decision = run(rules, failing)
        forged = {"result": "undecided", "reason": "value_not_tested", "certificate": certificate}
        decision["readings"][0]["wider"] = forged
        decision["review"] = ["assumed_exact", "wider_undecided"]
        assert not check_decision(rules, "total", failing, decision), certificate


def test_value_not_tested_cannot_be_claimed_where_every_value_counts() -> None:
    rules = rate_rules()
    for rows in (rate_rows("4", "1/10"), rate_rows("9", "1/10")):
        assert not check_decision(rules, "total", rows, undecided("value_not_tested"))
    tested = rate_rows("4", "1/10")
    assert not check_decision(rules, "total", tested, not_tested(point_of(rules, tested)))
    assert not check_decision(rules, "total", rate_rows(""), undecided("value_not_tested"))


def test_an_untested_decision_altered_anywhere_is_refused() -> None:
    rules = rate_rules()
    for rows in (rate_rows("0"), rate_rows("1")):  # untested as it is, and only at twice the radii
        decision = run(rules, rows)
        accepted = [name for name, other in altered(decision) if check_decision(rules, "total", rows, other)]
        assert accepted == []


def test_wider_cannot_be_forged_either_way() -> None:
    rules, rows = rate_rules(), rate_rows("1")
    decision = run(rules, rows)
    wider = decision["readings"][0]["wider"]
    decision["readings"][0]["wider"] = {"result": "fits", "reason": "", "certificate": wider["certificate"]}
    decision["review"] = ["assumed_exact", "fits_wider"]
    assert not check_decision(rules, "total", rows, decision)
    two = two_claims()
    for spoilt in ([0], [1], [0, 1]):
        decision = run(two, FAILS)
        for index in spoilt:  # every value counts here, so even the true point is no excuse
            item = decision["readings"][index]["wider"]
            item.update(result="undecided", reason="value_not_tested")
        decision["review"] = ["assumed_exact", "wider_undecided" if len(spoilt) == 2 else "fits_wider"]
        assert not check_decision(two, "total", FAILS, decision), spoilt


def test_a_solver_that_never_reaches_a_fit_keeps_its_own_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    tables = [reported(num("top"), num("k", "1")), record(num("x"), word("flag"))]
    uses = {"tank.top": EXACT, "tank.k": EXACT, "logs.x": const("1")}
    idle = eq(f("tank.k", times=[NIL]), NIL)
    rules = rules_for(tables, reading(uses, eq(f("tank.top"), over("max")), idle))
    rows = {"tank": [{"top": "5", "k": "1"}], "logs": logs(*["5"] * 1001, flag=["ok"] * 1001)}
    assert outcome(rules, rows) == unknown("too_many_cases")
    small = rows | {"logs": logs("5", flag=["ok"])}
    assert outcome(rules, small) == UNTESTED
    stub_solver(monkeypatch, build_problem(rules, "total", "plain", small), Verdict.TIMEOUT, "timeout")
    assert outcome(rules, small) == unknown("timeout")


# Oracle: change one published number at a time and see whether left minus right moves.

NAMES = "abc"


def random_term(rng: random.Random) -> list:
    """A base and up to two factors: field names, whole numbers, "count" and "sum"; no name twice."""
    atoms = [*NAMES, *NAMES, "count", "sum", -1, 0, 1, 2]
    term: list = []
    for _ in range(rng.choice([1, 2, 2, 3])):
        atom = rng.choice(atoms)
        if not (isinstance(atom, str) and atom in term):
            term.append(atom)
    return term


def declared(term: list) -> dict:
    def one(atom: Any) -> list:
        if atom == "count":
            return [{"count": "logs"}, ROWS_TO_ONE]
        if atom == "sum":
            return [over("sum")]
        return [f(f"tank.{atom}") if isinstance(atom, str) else number(str(atom), "1")]

    head, *rest = [part for atom in term for part in one(atom)]
    return head | ({"times": rest} if rest else {})


def difference(sides: list, numbers: dict) -> int:
    def value(term: list) -> int:
        return math.prod(numbers[atom] if isinstance(atom, str) else atom for atom in term)

    left, right = sides
    return sum(map(value, left)) - sum(map(value, right))


def random_equation(rng: random.Random) -> tuple:
    while True:
        sides = [[random_term(rng) for _ in range(rng.choice([1, 1, 2]))] for _ in "lr"]
        left, right = ([sorted(map(str, term)) for term in side] for side in sides)
        named = any(
            atom in NAMES for side in sides for term in side for atom in term if isinstance(atom, str)
        )
        if named and not any(term in right for term in left):
            return sides, rng.choice(["=", "<=", ">="])


def test_oracle_for_what_is_tested() -> None:
    rng = random.Random(5)
    seen: Counter = Counter()
    for _ in range(150):
        equations = [random_equation(rng) for _ in range(rng.choice([1, 1, 2]))]
        atoms = {atom for sides, _ in equations for side in sides for term in side for atom in term}
        names = sorted(atom for atom in atoms if isinstance(atom, str) and atom in NAMES)
        tables, uses = ones(*names, x="sum" in atoms)
        if "count" in atoms and "sum" not in atoms:
            tables.append(record())
        written = [eq(*[[declared(t) for t in side] for side in sides], how) for sides, how in equations]
        rules = rules_for(tables, reading(uses, *written))
        for _ in range(3):
            x = [rng.choice([-2, 0, 2]) for _ in range(rng.randint(1, 3))]
            numbers = {name: rng.choice([-1, 0, 0, 1, 2, 3]) for name in names}
            numbers |= {"count": len(x), "sum": sum(x)}
            gaps = [difference(sides, numbers) for sides, _ in equations]
            holds = all(
                meets(Fraction(gap), Fraction(gap), how)
                for gap, (_, how) in zip(gaps, equations, strict=True)
            )
            tested = all(
                any(
                    difference(sides, numbers | {name: numbers[name] + 1}) != gap
                    for gap, (sides, _) in zip(gaps, equations, strict=True)
                )
                for name in names
            )
            rows = {"tank": [{name: str(numbers[name]) for name in names}]}
            if "sum" in atoms:
                rows["logs"] = logs(*map(str, x))
            elif "count" in atoms:
                rows["logs"] = bare_rows(len(x))
            expected = UNSAT if not holds else SAT if tested else UNTESTED
            assert outcome(rules, rows) == expected, f"{equations} with {numbers}"
            seen[expected[0]] += 1
    assert min(seen[name] for name in ("SAT", "UNSAT", "UNKNOWN")) >= 20, seen


# --- check_decision ---------------------------------------------------------------------------------------


def two_claims() -> Any:
    tables = [reported(num("total"), num("cap")), record(num("x"))]
    by_sum = reading(
        {"tank.total": printed(0), "logs.x": const("0")},
        eq(f("tank.total"), over("sum")),
        id="by-sum",
    )
    by_top = reading(
        {"tank.total": printed(0), "logs.x": const("1/4"), "tank.cap": printed(0)},
        eq(f("tank.total"), over("max")),
        eq(f("tank.cap"), over("sum"), ">="),
        id="by-top",
    )
    low = reading(
        {"tank.total": printed(0), "tank.cap": printed(0)}, eq(f("tank.total"), f("tank.cap"), "<=")
    )
    expected = {"logs": {"count": 2}}
    return compile_rules(tables, [claim(by_sum, by_top, expect=expected), claim(low, id="under-cap")])


def two(total: str, cap: str, *values: str) -> dict:
    return {"tank": [{"total": total, "cap": cap}], "logs": logs(*values)}


FAILS = two("10", "20", "11", "0")  # neither reading; by-sum fits at twice the radius
FITS_BOTH = two("5", "20", "5", "0")
HOLE = two("5", "20", "", "0")


def test_the_decisions_used_below() -> None:
    rules = two_claims()
    failing = run(rules, FAILS)
    assert (failing["verdict"], failing["review"]) == ("UNSAT", ["assumed_exact", "fits_wider"])
    assert [item["result"] for item in run(rules, FITS_BOTH)["readings"]] == ["fits", "fits"]
    assert run(rules, HOLE)["verdict"] == "UNKNOWN"


def nodes(value: Any, at: tuple = ()) -> Any:
    yield at, value
    if isinstance(value, dict | list):
        for key, item in value.items() if isinstance(value, dict) else enumerate(value):
            yield from nodes(item, (*at, key))


def altered(decision: dict) -> Any:
    """Every copy of decision with one node replaced or removed, or one key or item added."""
    for at, value in nodes(decision):
        changes = [None, 7, "zzz", [], {}, 1.5] if at else [None]
        for change in [c for c in changes if type(c) is not type(value) or c != value]:
            if not at:
                yield "root", change
                continue
            mutated = copy.deepcopy(decision)
            parent = mutated
            for key in at[:-1]:
                parent = parent[key]
            parent[at[-1]] = change
            yield f"{at} -> {change!r}", mutated
        if at:
            mutated = copy.deepcopy(decision)
            parent = mutated
            for key in at[:-1]:
                parent = parent[key]
            del parent[at[-1]]
            yield f"{at} removed", mutated


@pytest.mark.parametrize("unit", [FAILS, FITS_BOTH, HOLE], ids=["unsat", "sat", "unknown"])
def test_a_decision_altered_anywhere_is_refused(unit: dict) -> None:
    rules = two_claims()
    decision = run(rules, unit)
    accepted = [name for name, other in altered(decision) if check_decision(rules, "total", unit, other)]
    assert accepted == []


def test_a_decision_with_something_added_is_refused() -> None:
    rules = two_claims()
    decision = run(rules, FAILS)
    for at in [(), ("readings", 0), ("readings", 0, "wider")]:
        mutated = copy.deepcopy(decision)
        target = mutated
        for key in at:
            target = target[key]
        target["note"] = "extra"
        assert not check_decision(rules, "total", FAILS, mutated), at
    for key, extra in [("review", "wider_undecided"), ("readings", decision["readings"][0])]:
        mutated = copy.deepcopy(decision)
        mutated[key].append(extra)
        assert not check_decision(rules, "total", FAILS, mutated), key


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(verdict="SAT"),
        lambda d: d.update(verdict="UNKNOWN", reason="timeout"),
        lambda d: d.update(review=[]),
        lambda d: d.update(review=["fits_wider"]),
        lambda d: d.update(review=["fits_wider", "assumed_exact"]),
        lambda d: d.update(readings=d["readings"][:1]),
        lambda d: d.update(readings=d["readings"][1:]),
        lambda d: d.update(readings=d["readings"][::-1]),
        lambda d: d.update(readings=[d["readings"][0], d["readings"][0]]),
        lambda d: d["readings"][0].update(id="by-top"),
        lambda d: d["readings"][0].update(result="fits"),
        lambda d: d["readings"][0].update(wider=None),
        lambda d: d["readings"][0]["wider"].update(result="fails"),
        lambda d: d["readings"][0].update(certificate=d["readings"][0]["wider"]["certificate"]),
        lambda d: d["readings"][0]["wider"].update(certificate=d["readings"][0]["certificate"]),
        lambda d: [
            a.update(certificate=b)
            for a, b in zip(d["readings"], [r["certificate"] for r in d["readings"][::-1]], strict=True)
        ],
    ],
)
def test_a_forged_unsat_is_refused(change: Any) -> None:
    rules = two_claims()
    decision = run(rules, FAILS)
    change(decision)
    assert not check_decision(rules, "total", FAILS, decision)


def test_a_decision_is_for_its_own_rows_and_claim() -> None:
    rules = two_claims()
    units = [FAILS, FITS_BOTH, HOLE, two("5", "20", "x", "0"), two("5", "20", "5")]
    decisions = [run(rules, unit) for unit in units]
    for index, unit in enumerate(units):
        for other, decision in enumerate(decisions):
            assert check_decision(rules, "total", unit, decision) == (index == other), (index, other)
    for unit, decision in zip(units, decisions, strict=True):
        assert not check_decision(rules, "under-cap", unit, decision)
    assert not check_decision(rules, "total", FITS_BOTH, run(rules, FITS_BOTH, "under-cap"))


def undecided(reason: str) -> dict:
    item = {"id": "plain", "result": "undecided", "reason": reason, "certificate": None, "wider": None}
    return {"verdict": "UNKNOWN", "reason": reason, "review": [], "readings": [item]}


def test_solver_reasons_need_a_problem_and_too_many_cases_is_recomputed() -> None:
    rules = busy()
    spoiled = busy_rows()
    spoiled["logs"][0]["x"] = ""
    for reason in ("timeout", "too_many_splits", "number_too_long", "solver_gave_up"):
        assert check_decision(rules, "total", busy_rows(), undecided(reason)), reason
        assert not check_decision(rules, "total", spoiled, undecided(reason)), reason
    for reason in ("too_many_cases", "value_not_tested", "no_row", "missing_value", "", "bored"):
        assert not check_decision(rules, "total", busy_rows(), undecided(reason)), reason
    assert not check_decision(rules, "total", spoiled, undecided("not_a_number"))
    assert check_decision(rules, "total", spoiled, undecided("missing_value"))


def test_a_thousand_cases_are_not_too_many_to_check() -> None:
    rows = {"tank": [{"top": "5"}], "logs": logs(*["5"] * 1000, flag=["ok"] * 1000)}
    assert not check_decision(top_rules(), "total", rows, undecided("too_many_cases"))


def test_a_timeout_cannot_be_claimed_over_the_case_limit() -> None:
    for count, accepted in [(1000, True), (1001, False)]:
        rows = {"tank": [{"top": "5"}], "logs": logs(*["5"] * count, flag=["ok"] * count)}
        assert check_decision(top_rules(), "total", rows, undecided("timeout")) == accepted


def test_a_true_point_is_no_fit_over_the_case_limit() -> None:
    rules = top_rules()
    rows = {"tank": [{"top": "5"}], "logs": logs(*["5"] * 1001, flag=["ok"] * 1001)}
    point = {"point": ["5"] * 1001}
    assert check_answer(build_problem(rules, "total", "plain", rows), Verdict.SAT, point, max_cases=1001)
    assert not check_decision(rules, "total", rows, claimed_fit(point))


@pytest.mark.parametrize(
    ("one", "other", "verdict"),
    [
        (("30", "2", "3"), ("1", "20", "30"), Verdict.UNSAT),
        (("5", "2", "3"), ("50", "20", "30"), Verdict.SAT),
    ],
    ids=["fails", "fits"],
)
def test_a_certificate_of_another_unit_is_refused(one: tuple, other: tuple, verdict: Verdict) -> None:
    rules = one_total(printed(0), printed(0))
    units = [unit_of(*one), unit_of(*other)]
    decisions = [run(rules, unit) for unit in units]
    for here, there in [(0, 1), (1, 0)]:
        moved = copy.deepcopy(decisions[here])
        certificate = decisions[there]["readings"][0]["certificate"]
        problem = build_problem(rules, "total", "plain", units[here])
        assert moved["verdict"] == verdict and not check_answer(problem, verdict, certificate)
        moved["readings"][0]["certificate"] = certificate
        assert not check_decision(rules, "total", units[here], moved)


@pytest.mark.parametrize("certificate", [{}, {"point": []}, {"cases": []}, "", 0])
def test_an_undecided_reading_has_no_certificate(certificate: Any) -> None:
    over_limit = {"tank": [{"top": "5"}], "logs": logs(*["5"] * 1001, flag=["ok"] * 1001)}
    for rules, rows, reason in [
        (busy(), busy_rows(), "timeout"),
        (top_rules(), over_limit, "too_many_cases"),
    ]:
        decision = undecided(reason)
        assert check_decision(rules, "total", rows, decision), reason
        decision["readings"][0]["certificate"] = certificate
        assert not check_decision(rules, "total", rows, decision), reason


class Agrees:
    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = object.__hash__


class Explodes:
    def __eq__(self, other: object) -> bool:
        raise RuntimeError("no")

    __hash__ = object.__hash__


def cyclic() -> list:
    loop: list = []
    loop.append(loop)
    return loop


def deep() -> list:
    nest: list = []
    for _ in range(100_000):
        nest = [nest]
    return nest


HOSTILE = [object, Agrees, Explodes, cyclic, deep, lambda: float("nan"), lambda: b"UNSAT", lambda: {1, 2}]
HOSTILE += [lambda: "9" * 1_000_000, lambda: 10**10_000, lambda: {1: 2}, lambda: ("fails",)]
HOSTILE += [lambda: {"cases": 5}, lambda: {"cases": [None]}, lambda: {"cases": []}, lambda: {"point": 5}]
HOSTILE += [lambda: {"point": [1, 2]}, lambda: {"point": ["1/0"]}, lambda: {"point": ["9" * 100_000]}]


@pytest.mark.parametrize("make", HOSTILE, ids=range(len(HOSTILE)))
def test_hostile_values_are_refused_without_raising(make: Any) -> None:
    rules = two_claims()
    for unit in (FAILS, FITS_BOTH):
        decision = run(rules, unit)
        assert check_decision(rules, "total", unit, make()) is False
        assert replay(rules, unit, make()) == REFUSED
        places = [at for at, _ in nodes(decision) if at and (len(at) < 4 or at[-1] == "certificate")]
        for at in places:
            mutated = copy.deepcopy(decision)
            parent = mutated
            for key in at[:-1]:
                parent = parent[key]
            parent[at[-1]] = make()
            assert check_decision(rules, "total", unit, mutated) is False, at
            assert replay(rules, unit, mutated) == REFUSED, at


def test_a_real_solver_reason() -> None:
    # 2k - 2m = 1 has no whole solution, and no limit on k or m ever says so.
    spare = {name: {"meaning": name, "unit": "kg", "whole": True} for name in ("k", "m")}
    two_k = {"unknown": "k", "times": [number("2", "1")]}
    two_m = {"unknown": "m", "times": [number("2", "1")]}
    odd = eq(f("tank.a"), number("1"))
    rules = rules_for(
        [reported(num("a"))],
        reading({"tank.a": EXACT}, eq(two_k, [two_m, f("tank.a")]), odd, unknowns=spare),
    )
    decision = run(rules, {"tank": [{"a": "1"}]})
    assert (decision["verdict"], decision["reason"]) == unknown("too_many_splits")


def stub_solver(monkeypatch: pytest.MonkeyPatch, stubbed: Any, verdict: Verdict, reason: str) -> None:
    """Make the solver give up with `reason` on the problem `stubbed`, and work as usual on any other."""
    real = bettong.rules.solve_problem

    def solve(problem: Any, **limits_: Any) -> Any:
        if problem == stubbed:
            return SimpleNamespace(verdict=verdict, certificate=None, detail=reason, work=0)
        return real(problem, **limits_)

    monkeypatch.setattr(bettong.rules, "solve_problem", solve)


SOLVER_REASONS = [(Verdict.TIMEOUT, "timeout"), (Verdict.UNKNOWN, "too_many_splits")]
SOLVER_REASONS += [(Verdict.UNKNOWN, "number_too_long"), (Verdict.UNKNOWN, "solver_gave_up")]


@pytest.mark.parametrize(("verdict", "reason"), SOLVER_REASONS)
def test_a_solver_that_gives_up_decides_nothing(
    monkeypatch: pytest.MonkeyPatch, verdict: Verdict, reason: str
) -> None:
    rules = one_total(printed(0), EXACT)
    unit = unit_of("30", "11")
    stub_solver(monkeypatch, build_problem(rules, "total", "plain", unit), verdict, reason)
    decision = run(rules, unit)
    assert (decision["verdict"], decision["reason"], decision["review"]) == ("UNKNOWN", reason, [])
    assert decision["readings"] == [
        {"id": "plain", "result": "undecided", "reason": reason, "certificate": None, "wider": None}
    ]


@pytest.mark.parametrize(("verdict", "reason"), SOLVER_REASONS)
def test_an_undecided_wider_run_is_flagged(
    monkeypatch: pytest.MonkeyPatch, verdict: Verdict, reason: str
) -> None:
    rules = one_total(printed(0), const("0") | {"exact_because": "counted"})
    unit = unit_of("10", "11")
    stub_solver(monkeypatch, build_problem(rules, "total", "plain", unit, widen=2), verdict, reason)
    decision = run(rules, unit)
    assert (decision["verdict"], decision["review"]) == ("UNSAT", ["wider_undecided"])
    assert decision["readings"][0]["wider"] == {"result": "undecided", "reason": reason, "certificate": None}


def test_one_reading_that_fits_wider_outweighs_an_undecided_one(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = two_claims()
    stub_solver(
        monkeypatch, build_problem(rules, "total", "by-top", FAILS, widen=2), Verdict.TIMEOUT, "timeout"
    )
    decision = run(rules, FAILS)
    assert decision["review"] == ["assumed_exact", "fits_wider"]
    assert [item["wider"]["result"] for item in decision["readings"]] == ["fits", "undecided"]


@pytest.mark.parametrize(
    ("total", "x", "reason"),
    [
        ("2", "1", ""),
        ("3/2", "1", "not_whole"),
        ("-1", "1", "outside_range"),
        ("2", "11", "outside_range"),
        ("2", "1e-999", ""),  # its lowest terms take more than 1000 characters: no number
    ],
)
def test_the_limits_of_a_listed_number_hold_for_lab_claims(total: str, x: str, reason: str) -> None:
    tables = [
        reported(num("total", whole=True, min="0")),
        record(num("x", max="10"), num("y")),
    ]
    lab = {"id": "total", "description": "d", "population_id": "p", "check": "lab"}
    rules = compile_rules(tables, [{**lab, "fields": ["tank.total", "logs.x", "logs.y"]}])
    rows = {
        "tank": [{"ref": "1", "values": {"total": total}}],
        "logs": [{"ref": "2", "values": {"n": "1", "x": x, "y": "1"}}],
    }
    data = read_unit(rules, "total", rows)
    assert (data.reason, data.unavailable) == (reason, x == "1e-999")
    assert data.reported["tank.total"] == total  # a value outside its limits stays visible
    assert read_unit(rules, "total", {**rows, "logs": []}).null_fields == {
        "logs.n",
        "logs.x",
        "logs.y",
        "n",
        "x",
        "y",
    }


@pytest.mark.parametrize(
    ("key", "reason"), [("1", ""), ("3/2", "not_whole"), ("11", "outside_range"), ("x", "not_a_number")]
)
def test_a_number_key_is_held_to_its_limits_on_both_paths(key: str, reason: str) -> None:
    logs = record(num("x"), id="logs") | {"fields": [num("n", whole=True, max="10"), num("x")]}
    tables = [reported(num("total")), logs]
    linear = claim(
        reading(
            {"tank.total": const("0"), "logs.x": const("0")},
            eq(f("tank.total"), over("sum")),
        ),
        expect={"logs": {"unstated": "not said"}},
    )
    lab = {"id": "by-lab", "description": "d", "population_id": "p", "check": "lab"}
    rules = compile_rules(tables, [linear, {**lab, "fields": ["tank.total", "logs.x"]}])
    values = {"tank": [{"total": "1"}], "logs": [{"n": key, "x": "1"}]}
    assert outcome(rules, values) == (unknown(reason) if reason else ("SAT", ""))
    rows = {table: [{"ref": "1", "values": row} for row in found] for table, found in values.items()}
    assert read_unit(rules, "by-lab", rows).reason == reason


# --- the rows of a record, and replaying someone else's decision ------------------------------------------

REFUSED = ("mismatch", "not_from_rows")


def replay(rules: Any, rows: dict, decision: object, timeout: float | None = None) -> tuple[str, str]:
    return replay_decision(rules, "total", rows, decision, timeout_seconds=timeout)


def test_claim_rows_are_the_claim_tables_in_one_order() -> None:
    tables = [reported(num("a")), record(num("x"), word("flag")), record(num("y"), id="other")]
    keep = [{"field": "logs.flag", "keep": ["ok"], "drop": ["no"]}]
    total = claim(reading({"tank.a": EXACT, "logs.x": EXACT}, eq(f("tank.a"), over("sum", where=keep))))
    total["expect"] = ANY
    uses = {"tank.a": EXACT, "other.y": EXACT}
    second = claim(reading(uses, eq(f("tank.a"), over("sum", "other.y"))), id="second")
    second["expect"] = {"other": {"unstated": "not said"}}
    rules = compile_rules(tables, [total, second])
    rows = logs("2", "5", "3", flag=["ok", "no", "ok"])
    unit = {"other": [{"n": "0", "y": "1"}], "logs": rows, "tank": [{"a": "5"}]}
    found = claim_rows(rules, "total", unit)
    assert list(found) == ["tank", "logs"] and found["logs"] == rows
    assert all(a is b for a, b in zip(found["logs"], rows, strict=True))  # the very rows given
    decision = run(rules, unit)
    assert run(rules, found) == decision and check_decision(rules, "total", found, decision)
    twice = {"tank": [{"a": "7"}, {"a": "5"}], "logs": rows[::-1] + [rows[0] | {"x": "1"}]}
    assert claim_rows(rules, "total", twice) == claim_rows(
        rules, "total", {table: found[::-1] for table, found in twice.items()}
    )
    assert claim_rows(rules, "total", {}) == {"tank": [], "logs": []}
    for call, code in [
        (lambda: claim_rows(rules, "total", {"logs": [{"n": "1"}]}), "rows_invalid"),
        (lambda: claim_rows(rules, "none", {}), "claim_unknown"),
        (lambda: replay_decision(rules, "total", {"x": []}, {}, timeout_seconds=None), "rows_invalid"),
        (lambda: replay(rules, unit, decision, timeout=0), "invalid_timeout"),
    ]:
        with pytest.raises(ValidationError) as info:
            call()
        assert info.value.code == code


def test_replay_says_what_a_decision_is_worth(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = two_claims()
    for unit in (FAILS, FITS_BOTH):
        assert replay(rules, unit, run(rules, unit)) == ("verified", "")
    hole = run(rules, HOLE)
    assert replay(rules, HOLE, hole) == ("inconclusive", "missing_value")
    assert replay(rules, FAILS, hole) == REFUSED

    def solved(*args: Any, **options: Any) -> Any:
        raise AssertionError("nothing is solved offline")

    # Somebody's word for it: a unit that can be decided, said to have run out of time.
    said = {"verdict": "UNKNOWN", "reason": "timeout", "review": []}
    item = {"result": "undecided", "reason": "timeout", "certificate": None, "wider": None}
    said["readings"] = [item | {"id": reading_id} for reading_id in ("by-sum", "by-top")]
    with monkeypatch.context() as patch:
        patch.setattr(bettong.rules, "solve_problem", solved)
        assert replay(rules, FAILS, said) == ("inconclusive", "unproven")
    assert replay(rules, FAILS, said, timeout=30) == ("mismatch", "decided_otherwise")
    stub_solver(monkeypatch, build_problem(rules, "total", "by-sum", FAILS), Verdict.TIMEOUT, "timeout")
    stub = bettong.rules.solve_problem

    def give_up(problem: Any, **options: Any) -> Any:
        if problem == build_problem(rules, "total", "by-top", FAILS):
            return SimpleNamespace(verdict=Verdict.TIMEOUT, certificate=None, detail="timeout", work=0)
        return stub(problem, **options)

    monkeypatch.setattr(bettong.rules, "solve_problem", give_up)
    assert replay(rules, FAILS, said, timeout=30) == ("inconclusive", "timeout")
    # another word for the same: the reason given is what deciding again came to, not what the record says
    stub_solver(
        monkeypatch, build_problem(rules, "total", "by-sum", FAILS), Verdict.UNKNOWN, "solver_gave_up"
    )
    assert replay(rules, FAILS, said, timeout=30) == ("inconclusive", "solver_gave_up")


# --- limits on the work of a check ------------------------------------------------------------------------


def too_large(rules: Any, rows: dict, reason: str) -> dict:
    """The decision, which is UNKNOWN for a size and is accepted as it stands."""
    decision = run(rules, rows)
    assert (decision["verdict"], decision["reason"], decision["review"]) == ("UNKNOWN", reason, [])
    assert all(item["certificate"] is None and item["wider"] is None for item in decision["readings"])
    return decision


@pytest.mark.parametrize(
    ("limit", "value"),
    [("MAX_CLAIM_ROWS", 2), ("_MAX_PASS_BITS", 4), ("_MAX_ROW_WALKS", 0)],
)
def test_a_problem_over_a_limit_is_not_tried(monkeypatch: pytest.MonkeyPatch, limit: str, value: int) -> None:
    rules = two_claims()
    decision = run(rules, FAILS)
    monkeypatch.setattr(bettong.rules, limit, value)
    assert not check_decision(rules, "total", FAILS, decision)
    again = too_large(rules, FAILS, "problem_too_large")
    assert replay(rules, FAILS, again) == ("inconclusive", "problem_too_large")  # data, so it is shown


@pytest.mark.parametrize(
    ("limit", "value"),
    [("MAX_DECISION_BYTES", 200), ("_MAX_CERTIFICATE_BITS", 1), ("_MAX_CHECK_WORK", 0)],
)
def test_a_certificate_over_a_limit_is_neither_kept_nor_accepted(
    monkeypatch: pytest.MonkeyPatch, limit: str, value: int
) -> None:
    rules = one_total(printed(0), printed(0))
    unit = unit_of("30", "2", "3")
    decision = run(rules, unit)
    certificate = decision["readings"][0]["certificate"]
    certificate["trees"][0]["combine"] = [
        [i, str(Fraction(m) / 3)] for i, m in certificate["trees"][0]["combine"]
    ]
    assert check_decision(rules, "total", unit, decision)  # a third of each multiplier proves it as well
    monkeypatch.setattr(bettong.rules, limit, value)
    assert not check_decision(rules, "total", unit, decision)
    if limit != "_MAX_CERTIFICATE_BITS":
        again = too_large(rules, unit, "certificate_too_large")
        assert replay(rules, unit, again) == ("inconclusive", "unproven")


def test_a_certificate_too_costly_to_check_is_not_given(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = one_total(printed(0), printed(0))
    unit = unit_of("5", "2", "3")
    assert run(rules, unit)["verdict"] == "SAT"
    # A point with a denominator: every number of it is another bit of the common one.
    monkeypatch.setattr(bettong.rules, "_MAX_CERTIFICATE_BITS", 0)
    real = bettong.rules.solve_problem

    def thirds(problem: Any, **options: Any) -> Any:
        answer = real(problem, **options)
        return SimpleNamespace(verdict=answer.verdict, certificate={"point": ["1/3"]}, detail="", work=0)

    monkeypatch.setattr(bettong.rules, "solve_problem", thirds)
    too_large(rules, unit, "certificate_too_large")


def test_keys_chosen_to_share_one_hash_are_told_apart_at_once() -> None:
    keys = [str(i * (2**61 - 1)) for i in range(1, 30_001)]  # as numbers, all have the hash 0
    logs_table = record(num("x"), id="logs") | {"fields": [num("n", whole=True), num("x")]}
    total = claim(reading({"tank.a": EXACT, "logs.x": EXACT}, eq(f("tank.a"), over("sum"))), expect=ANY)
    rules = compile_rules([reported(num("a")), logs_table], [total])
    rows = {"tank": [{"a": "30000"}], "logs": [{"n": key, "x": "1"} for key in keys]}
    problem = build_problem(rules, "total", "plain", rows)
    assert not isinstance(problem, str)


# --- a month of hourly records: each distinct tree of a certificate once ----------------------------------


def month_rules() -> Any:
    tables = [reported(num("m"), num("top")), record(num("x"))]
    uses = {"tank.m": printed(1), "tank.top": printed(1)}
    equations = eq(f("tank.m"), over("mean")), eq(f("tank.top"), over("max"))
    radii = {"a": "1/20", "b": "1/2", "c": "1/10"}
    readings = [reading(uses | {"logs.x": const(r)}, *equations, id=name) for name, r in radii.items()]
    return rules_for(tables, *readings)


def month_of(count: int, mean_off: int = 0, top_off: int = 0) -> dict:
    draw = random.Random(count)
    tenths = [draw.randint(50, 600) for _ in range(count)]
    mean = sum(tenths) / count / 10 + mean_off
    top = max(tenths) / 10 + top_off
    return {"tank": [{"m": f"{mean:.1f}", "top": f"{top:.1f}"}], "logs": logs(*(str(t / 10) for t in tenths))}


@pytest.mark.parametrize(
    ("off", "verdict", "distinct"), [((0, 0), "SAT", 0), ((3, 0), "UNSAT", 1), ((0, 3), "UNSAT", 744)]
)
def test_a_month_of_hourly_records_is_decided(off: tuple, verdict: str, distinct: int) -> None:
    rules, rows = month_rules(), month_of(744, *off)
    decision = run(rules, rows)
    assert (decision["verdict"], decision["reason"]) == (verdict, "")
    for reading_id, entry in zip("abc", decision["readings"], strict=True):
        certificate = entry["certificate"]
        assert len(certificate.get("trees", [])) == distinct
        full = expand_certificate(certificate)
        assert check_answer(build_problem(rules, "total", reading_id, rows), Verdict(verdict), full)


def test_a_tree_not_named_as_it_must_be_is_refused() -> None:
    rules, rows = month_rules(), month_of(5, 0, 3)
    decision = run(rules, rows)
    certificate = decision["readings"][0]["certificate"]
    cases, trees = certificate["cases"], certificate["trees"]
    assert (cases, len(trees)) == ([0, 1, 2, 3, 4], 5)
    assert expand_certificate(certificate) == {"cases": trees}
    wrong = [
        {"cases": [*cases[:-1], 5], "trees": trees},  # out of range
        {"cases": [*cases[:-1], -1], "trees": trees},
        {"cases": [False, True, 2, 3, 4], "trees": trees},
        {"cases": [*cases[:-1], "4"], "trees": trees},
        {"cases": cases, "trees": [*trees, {"combine": []}]},  # unused
        {"cases": [*cases, 5], "trees": [*trees, trees[0]]},  # doubled
        {"cases": 5, "trees": trees},
        {"cases": cases, "trees": None},
        {"cases": cases, "trees": trees, "x": []},
        {"cases": trees},  # every tree written out
    ]
    for other in wrong:
        assert expand_certificate(other) is None, other
        forged = copy.deepcopy(decision)
        forged["readings"][0]["certificate"] = other
        assert not check_decision(rules, "total", rows, forged), other
    # well formed, but the trees do not stand at their cases
    forged = copy.deepcopy(decision)
    forged["readings"][0]["certificate"] = {"cases": cases[::-1], "trees": trees}
    assert not check_decision(rules, "total", rows, forged)
    for other in [None, [], "", {"point": 1.5}]:
        assert expand_certificate(other) is None, other


def test_the_wider_certificates_are_given_up_before_the_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = one_total(printed(0), printed(0))
    unit = unit_of("30", "2", "3")
    full = run(rules, unit)
    without = copy.deepcopy(full)
    without["readings"][0]["wider"] = {
        "result": "undecided",
        "reason": "certificate_too_large",
        "certificate": None,
    }
    without["review"] = ["wider_undecided"]
    monkeypatch.setattr(bettong.rules, "MAX_DECISION_BYTES", len(canonical_json_bytes(full)) - 1)
    assert run(rules, unit) == without
    assert replay(rules, unit, without) == ("verified", "unproven")
    assert replay(rules, unit, without, timeout=30) == ("verified", "")


def test_a_result_rewritten_as_a_solvers_reason_is_found_out(monkeypatch: pytest.MonkeyPatch) -> None:
    ran_out = {"result": "undecided", "reason": "timeout", "certificate": None}
    mismatch = ("mismatch", "decided_otherwise")
    rules = one_total(printed(0), printed(0))
    fits_wider = unit_of("7", "2", "3")  # 5 +/- 1 as printed, 5 +/- 2 wider
    hidden = run(rules, fits_wider)
    assert "fits_wider" in hidden["review"]
    hidden["readings"][0]["wider"] = ran_out
    hidden["review"] = ["wider_undecided"]
    assert replay(rules, fits_wider, hidden) == ("verified", "unproven")
    assert replay(rules, fits_wider, hidden, timeout=30) == mismatch
    two = two_claims()
    said = run(two, FITS_BOTH)
    said["readings"][1] |= ran_out  # SAT stands on the other reading
    assert replay(two, FITS_BOTH, said) == ("verified", "unproven")
    assert replay(two, FITS_BOTH, said, timeout=30) == mismatch
    # deciding again ends for a reason of the data, so the solver's reason was never true
    rate = rate_rules()
    assert replay(rate, rate_rows("0"), undecided("timeout"), timeout=30) == mismatch
    # deciding again ends for a solver's reason at the same place
    unit = unit_of("30", "2", "3")
    real = run(rules, unit)
    other = copy.deepcopy(real)
    other["readings"][0]["wider"] = ran_out
    other["review"] = ["wider_undecided"]
    wider = build_problem(rules, "total", "plain", unit, widen=2)
    stub_solver(monkeypatch, wider, Verdict.UNKNOWN, "solver_gave_up")
    assert replay(rules, unit, other, timeout=30) == ("verified", "unproven")
    assert replay(rules, unit, real, timeout=30) == ("verified", "")  # no one's word in it


def test_long_numerators_make_a_problem_too_large(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = one_total(printed(0), printed(0))
    monkeypatch.setattr(bettong.rules, "_MAX_PASS_BITS", 200)
    assert run(rules, unit_of("5", "2", "3"))["verdict"] == "SAT"
    assert outcome(rules, unit_of("5", "2", str(10**40))) == unknown("problem_too_large")


@pytest.mark.parametrize("value", [[8] * 99, [-(10**30), 0, 9, 10], [False, None, True], {"a": [1023]}])
def test_the_size_counted_is_not_below_the_bytes_written(monkeypatch: pytest.MonkeyPatch, value: Any) -> None:
    monkeypatch.setattr(bettong.rules, "MAX_DECISION_BYTES", len(canonical_json_bytes(value)) - 1)
    assert not bettong.rules._within_bytes(value)


@pytest.mark.parametrize("limit", [640, 4300, 0])
def test_a_text_is_read_the_same_whatever_the_digit_limit(limit: int) -> None:
    before = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(limit)
        for text in ["7" * 640, "0" * 639 + "5", "1e639", "." + "3" * 499]:
            assert bettong.rules._value_of(text) is not None, len(text)
        for text in ["7" * 641, "0" * 700 + "5", "1e640", "1e-640", "9" * 320 + "." + "9" * 321]:
            assert bettong.rules._value_of(text) is None, len(text)
    finally:
        sys.set_int_max_str_digits(before)


# --- caps on what a rule set may declare -------------------------------------------------------------------


def capped(
    readings: int = 1,
    terms: int = 2,
    factors: int = 0,
    keys: int = 1,
    chars: int = 1,
    radius: str = "0",
    limit: str = "0",
    constants: tuple = (),
) -> Any:
    """Rules in which one thing is as large as asked: a = a number, plus more numbers on the left."""
    log = record(num("x")) | {"key": [f"k{i}" for i in range(keys)]}
    log["fields"] = [word(f"k{i}") for i in range(keys)] + [num("x", min=limit)]
    extra = [number(text) for text in constants] + [
        number(str(i + 100)) for i in range(terms - 2 - len(constants))
    ]
    a = f("tank.a", times=[number("1", "1")] * factors) if factors else f("tank.a")
    built = [
        reading(
            {"tank.a": const(radius), "logs.x": EXACT},
            eq([a, *extra], number(str(i + 1).zfill(chars))),
            eq(f("tank.a"), over("sum"), ">="),
            id=f"r{i}",
        )
        for i in range(readings)
    ]
    return compile_rules([reported(num("a")), log], [claim(*built, expect=ANY)])


# the second equation adds two terms
AT_CAPS = {
    "readings": ({"readings": 16}, {"readings": 17}, "$.claims[0]:"),
    "terms": ({"terms": 98}, {"terms": 99}, "reading 'r0'"),
    "factors": ({"factors": 8}, {"factors": 9}, "reading 'r0'"),
    "key columns": ({"keys": 8}, {"keys": 9}, "table 'logs'"),
    "a constant": ({"chars": 200}, {"chars": 201}, "reading 'r0'"),
    "a radius": ({"radius": "0." + "0" * 198}, {"radius": "0." + "0" * 199}, "reading 'r0'"),
    "a limit": ({"limit": "-" + "1" * 199}, {"limit": "-" + "1" * 200}, "field 'x'"),
    "constants together": (
        {"terms": 4, "constants": (f"1/{10**150 + 1}",)},
        {"terms": 5, "constants": (f"1/{10**190 + 1}", f"1/{10**190 + 3}")},
        "reading 'r0'",
    ),
}


@pytest.mark.parametrize(("within", "over_it", "where"), AT_CAPS.values(), ids=AT_CAPS)
def test_rules_over_a_cap_are_refused(within: dict, over_it: dict, where: str) -> None:
    capped(**within)
    with pytest.raises(ValidationError) as info:
        capped(**over_it)
    assert info.value.code == "rules_invalid"
    assert where in info.value.message


def test_long_numbers_together_make_a_problem_too_large() -> None:
    rules = equal_pair()
    long = f"1/{10**600}"
    assert outcome(rules, {"tank": [{"a": long, "b": long}]}) == SAT
    for a, b in [(f"1/{10**500 + 1}", f"1/{10**500 + 3}"), (str(10**600), f"1/{10**400 + 1}")]:
        assert outcome(rules, {"tank": [{"a": a, "b": b}]}) == unknown("problem_too_large"), (a, b)


def test_long_factors_make_a_problem_too_large() -> None:
    table = reported(num("a", unit="1"), num("b", unit="1"))
    product = f("tank.a", times=[f("tank.a")] * 5)
    rules = rules_for([table], reading({"tank.a": EXACT, "tank.b": EXACT}, eq(product, f("tank.b"))))
    assert outcome(rules, {"tank": [{"a": str(10**100), "b": str(10**600)}]}) == SAT
    assert outcome(rules, {"tank": [{"a": str(10**200), "b": "1"}]}) == unknown("problem_too_large")


def test_rules_that_take_too_many_bytes_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    capped()
    monkeypatch.setattr(bettong.rules, "_MAX_RULES_BYTES", 100)
    with pytest.raises(ValidationError) as info:
        capped()
    assert info.value.code == "rules_invalid"


def test_each_table_is_judged_once_and_each_reading_by_its_own_tables() -> None:
    logs_table, gauges = record(num("x")), record(num("z"), id="gauges", key="m")
    narrow = reading({"tank.a": EXACT, "logs.x": EXACT}, eq(f("tank.a"), over("sum")), id="narrow")
    uses = {"tank.a": EXACT, "logs.x": EXACT, "gauges.z": EXACT}
    wide = reading(uses, eq(f("tank.a"), [over("sum"), over("sum", "gauges.z")]), id="wide")
    rules = rules_for([reported(num("a")), logs_table, gauges], narrow, wide)
    rows = {"tank": [{"a": "4"}], "logs": [{"n": "0", "x": "2"}] * 2, "gauges": [{"m": "", "z": "0"}]}
    decision = run(rules, rows)
    assert [entry["reason"] for entry in decision["readings"]] == ["repeated_key", "missing_key"]


def test_the_examples_of_the_rules_page_load_and_decide_as_it_says() -> None:
    page = (Path(__file__).resolve().parents[1] / "docs" / "RULES.md").read_text(encoding="utf-8")
    tables: list[dict[str, Any]] = []
    claims: list[dict[str, Any]] = []
    seen = 0
    for block in re.findall(r"```json\n(.*?)```", page, re.DOTALL):
        example = json.loads(block)
        tables, claims = example.get("tables", tables), example.get("claims", claims)
        if "claims" in example:
            compile_rules(tables, claims)
        elif "rows" in example:
            rules = compile_rules(tables, claims)
            decision = decide(rules, claims[0]["id"], example["rows"], timeout_seconds=30)
            assert (decision["verdict"], decision["reason"]) == (example["verdict"], example["reason"]), block
        seen += 1
    assert seen == page.count("```json") == 7
    # The page's table of reasons names every one the code can give.
    reasons = (*bettong.rules._VALUE_REASONS, *bettong.rules._TABLE_REASONS, *bettong.rules._SOLVER_REASONS)
    reasons += ("no_row", "repeated_row", "no_records", "value_not_tested", "too_many_cases")
    assert [reason for reason in reasons if f"`{reason}`" not in page] == []


def test_late_and_dropped_readings_are_checked_and_replayed() -> None:
    tables = [reported(num("top")), record(num("x"), word("flag"))]
    uses = {"tank.top": EXACT, "logs.x": EXACT}
    rules = rules_for(
        tables,
        reading(uses, eq(f("tank.top"), over("max")), id="old"),
        reading(uses, eq(f("tank.top"), over("sum")), id="new"),
    )
    rows = {"tank": [{"top": "4"}], "logs": logs("2", "2", flag=["ok", "ok"])}
    decision = decide(rules, "total", rows, timeout_seconds=30, late=["new"])
    assert (decision["verdict"], [r["result"] for r in decision["readings"]]) == ("UNSAT", ["fails", "fits"])
    assert decision["readings"][1]["wider"] is None
    assert check_decision(rules, "total", rows, decision, late=["new"])
    assert not check_decision(rules, "total", rows, decision)
    assert (
        replay_decision(rules, "total", rows, decision, timeout_seconds=None, late=["new"])[0] == "verified"
    )
    dropped = decide(rules, "total", rows, timeout_seconds=30, late=["new"], dropped=["a" * 64])
    assert (dropped["verdict"], dropped["reason"]) == ("UNKNOWN", "reading_dropped")
    assert check_decision(rules, "total", rows, dropped, late=["new"], dropped=["a" * 64])
    assert not check_decision(rules, "total", rows, dropped, late=["new"])
    all_late = decide(rules, "total", rows, timeout_seconds=30, late=["new", "old"])
    assert (all_late["verdict"], all_late["reason"]) == ("UNKNOWN", "declared_late")
    assert check_decision(rules, "total", rows, all_late, late=["new", "old"])


# --- rows by a number --------------------------------------------------------------------------------------


def between(**bounds: str) -> dict:
    return {"field": "logs.t", **bounds}


def ranged(*filters: dict, kind: str = "count", **field: Any) -> Any:
    tables = [reported(num("a")), record(num("x"), num("t", **field), num("s"), word("flag"))]
    named = {name for item in filters for name in (item["field"], item.get("minus")) if name != "logs.flag"}
    uses = dict.fromkeys(["tank.a", *filter(None, named)], EXACT)
    term = {"count": "logs"} if kind == "count" else {kind: "logs.x"}
    if kind != "count":
        uses["logs.x"] = EXACT
    if kind == "count":
        tables[0] = reported(num("a", "rows"))
    return rules_for(tables, reading(uses, eq(f("tank.a"), {**term, "where": list(filters)})))


def sheet(a: str, t: list, s: list | None = None, flags: list | None = None) -> dict:
    columns = {"t": t, "s": s or ["0"] * len(t), "flag": flags or ["ok"] * len(t)}
    return {"tank": [{"a": a}], "logs": logs(*["1"] * len(t), **columns)}


@pytest.mark.parametrize(
    ("bounds", "count"),
    [
        ({"at_least": "0", "at_most": "5"}, "3"),  # both ends included
        ({"at_least": "5", "at_most": "5"}, "1"),
        ({"at_least": "0"}, "4"),
        ({"at_most": "0"}, "2"),
        ({"at_least": "10"}, "0"),  # no row: count is 0
    ],
)
def test_a_number_filter_includes_its_ends(bounds: dict, count: str) -> None:
    assert outcome(ranged(between(**bounds)), sheet(count, ["-1/10", "0", "2.5", "5", "5.01"])) == SAT


def test_a_number_filter_less_another_field_is_exact() -> None:
    rules = ranged(between(minus="logs.s", at_least="0.2", at_most="0.2"), kind="sum")
    assert outcome(rules, sheet("2", ["0.3", "1.2", "1.2"], ["0.1", "1", "1.1"])) == SAT
    assert outcome(rules, sheet("1", ["0.3"], [""])) == unknown("missing_value")
    assert outcome(rules, sheet("1", ["0.3"], ["?"])) == unknown("not_a_number")


def test_a_number_filter_with_no_number_is_unknown() -> None:
    rules = ranged(between(at_least="0"))
    assert outcome(rules, sheet("1", ["1", ""])) == unknown("missing_value")
    assert outcome(rules, sheet("1", ["1", "<5"])) == unknown("not_a_number")


def test_a_row_left_out_by_a_code_filter_is_not_read() -> None:
    drop = keep_drop("flag", ["ok"], ["no"])
    rows = sheet("1", ["1", ""], flags=["ok", "no"])
    for filters in ((drop, between(at_least="0")), (between(at_least="0"), drop)):
        assert outcome(ranged(*filters), rows) == SAT
    present = {"field": "logs.t", "present": True}
    assert outcome(ranged(present, between(at_least="0")), sheet("1", ["1", ""])) == SAT


@pytest.mark.parametrize(
    "bad",
    [
        {"at_least": "1", "at_most": "0"},
        {"minus": "logs.flag", "at_least": "0"},
        {"minus": "tank.a", "at_least": "0"},
        {"at_least": "1" * 201},
    ],
)
def test_a_bad_number_filter_is_refused(bad: dict) -> None:
    with pytest.raises(ValidationError) as info:
        ranged(between(**bad))
    assert info.value.code == "rules_invalid"


@pytest.mark.parametrize(
    "bad", [{}, {"minus": "logs.s"}, {"at_least": "0", "keep": ["a"]}, {"at_least": "0", "present": True}]
)
def test_a_number_filter_of_a_bad_shape_is_refused(bad: dict) -> None:
    with pytest.raises(ValidationError) as info:
        ranged(between(**bad))
    assert info.value.code == "schema_invalid"


@pytest.mark.parametrize("name", ["t", "s"])
def test_a_tested_field_is_exact_and_of_one_unit(name: str) -> None:
    where = [between(minus="logs.s", at_least="0")]
    tables = [reported(num("a", "rows")), record(num("t"), num("s"))]
    uses = {"tank.a": EXACT, "logs.t": EXACT, "logs.s": EXACT, f"logs.{name}": const("1")}
    for bad in (
        (tables, uses),
        ([tables[0], record(num("t"), num("s", "m"))], uses | {f"logs.{name}": EXACT}),
    ):
        with pytest.raises(ValidationError) as info:
            rules_for(bad[0], reading(bad[1], eq(f("tank.a"), {"count": "logs", "where": where})))
        assert info.value.code == "rules_invalid"


def test_each_number_filter_is_one_pass() -> None:
    none, one, two = (
        ranged(*filters).claims["total"].walks
        for filters in ((), (between(at_least="0"),), (between(at_least="0"), between(at_most="9")))
    )
    assert (one - none, two - one) == (2, 2)  # each is doubled for wider radii


# Taken from the unmodified 4.1.0 code: a contract without number filters keeps its hashes.
def test_contracts_without_number_filters_keep_their_hashes() -> None:
    path = Path(__file__).parents[1] / "examples" / "synthetic-widgets" / "contract.json"
    contract = json.loads(path.read_text())
    assert contract_content_sha256(contract) == (
        "1571cc7d2d959cbeb097b4ac01d2c1325fbac8eab6d99abcba19ee6f01583a3a"
    )
    assert digest_of(reading_bases(contract)) == (
        "3b8a5b464ddfc1e66e5a055c07103e7d614623b90c46921678405be36717d58e"
    )
    contract["claims"] = [item for item in contract["claims"] if item["id"] == "mean"]
    term = contract["claims"][0]["readings"][0]["equations"][1]["right"][0]
    term["where"] = [{"field": "reading.reading", "present": True}]
    rules = rules_of(contract["tables"], contract["claims"])
    plans = [_reading_plan(rules, item) for item in rules.claims["mean"].readings]
    assert digest_of(plans) == "1163c9c3f4addef167ef4039031e02e55b480908129cd371f3040e7db6baf322"


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize(("published", "verdict"), [("0", "SAT"), ("4", "UNSAT")])
def test_a_field_only_a_range_reads_does_not_make_a_unit_unavailable(
    present: bool, published: str, verdict: str
) -> None:
    first = {"field": "logs.t", "present": True} if present else keep_drop("flag", ["ok"], ["no"])
    rules = ranged(first, between(at_least="0"))
    rows = sheet(published, ["", ""], flags=["no", "no"])
    assert declared_verdict(read_unit(rules, "total", rows_of(rows)), run(rules, rows)).value == verdict


def rows_of(rows: dict) -> dict:
    return {
        table: [{"ref": str(at), "values": row} for at, row in enumerate(found)]
        for table, found in rows.items()
    }


def test_a_summed_field_without_a_value_is_still_unavailable() -> None:
    rules = ranged(between(at_least="0"), kind="sum")
    rows = sheet("0", ["1"])
    rows["logs"][0]["x"] = ""
    assert read_unit(rules, "total", rows_of(rows)).unavailable


@pytest.mark.parametrize(("kind", "value"), [("mean", "3"), ("min", "2"), ("max", "4")])
def test_a_range_picks_the_rows_of_a_mean_and_an_extreme(kind: str, value: str) -> None:
    rows = sheet(value, ["1", "1", "-1"])
    for row, x in zip(rows["logs"], ["2", "4", "100"], strict=True):
        row["x"] = x
    assert outcome(ranged(between(at_least="0"), kind=kind), rows) == SAT


@pytest.mark.parametrize("name", ["field", "minus"])
def test_a_tested_field_in_another_table_is_refused(name: str) -> None:
    tables = [reported(num("a", "rows")), record(num("t")), record(num("u"), id="other")]
    where = {"field": "logs.t", "minus": "logs.t", "at_least": "0"} | {name: "other.u"}
    uses = {"tank.a": EXACT, "logs.t": EXACT, "other.u": EXACT}
    with pytest.raises(ValidationError) as info:
        rules_for(tables, reading(uses, eq(f("tank.a"), {"count": "logs", "where": [where]})))
    assert info.value.code == "rules_invalid"


def range_contract() -> dict:
    tables = [reported(num("a", "rows")), record(num("t"), num("s"), num("u"))]
    where = [{"field": "logs.t", "minus": "logs.s", "at_least": "0"}]
    uses = {"tank.a": EXACT, "logs.t": EXACT, "logs.s": EXACT}
    plain_ = reading(uses, eq(f("tank.a"), {"count": "logs", "where": where}))
    golden = {"golden_ref": "g", "golden_sha256": "0" * 64, "expected": {"total": {"g": "SAT"}}}
    claims = [claim(plain_, expect={"logs": {"unstated": "u"}}) | {"population_id": "widgets"}]
    return exploratory_contract(tables=tables, claims=claims, regression=golden)


@pytest.mark.parametrize(
    "change",
    [
        lambda term, uses: term["where"][0].update(at_least="1"),
        lambda term, uses: term["where"][0].update(at_most="9"),
        lambda term, uses: (
            term["where"][0].update(minus="logs.u"),
            uses.update({"logs.u": uses.pop("logs.s")}),
        ),
        lambda term, uses: term["where"][0].pop("minus") and uses.pop("logs.s"),
        lambda term, uses: (term.pop("where"), uses.pop("logs.t"), uses.pop("logs.s")),
    ],
    ids=["bound", "another bound", "minus", "no minus", "no range"],
)
def test_a_changed_range_changes_the_reading_basis(change: Any) -> None:
    contract = range_contract()
    before = reading_bases(contract)
    one = contract["claims"][0]["readings"][0]
    change(one["equations"][0]["right"][0], one["uses"])
    assert reading_bases(contract) != before


@pytest.mark.parametrize(("published", "verdict"), [("1", "SAT"), ("2", "UNSAT")])
def test_a_record_with_a_range_is_replayed(published: str, verdict: str) -> None:
    contract = range_contract()
    under = replayer(contract)
    values = [("tank", {"a": published}), ("logs", {"n": "0", "t": "2", "s": "1", "u": ""})]
    values.append(("logs", {"n": "1", "t": "1", "s": "2", "u": ""}))
    rows: dict = {}
    for at, (table, row) in enumerate(values):
        rows.setdefault(table, []).append({"ref": f"r{at}", "source_sha256": "a" * 64, "values": row})
    sources = {"a" * 64: {"id": "s", "url": "local:s", "sha256": "a" * 64}}
    record, _ = decide_record(under, "total", "u1", rows, sources, timeout_seconds=under.timeout)
    found = replay_evidence(record, contract=contract)
    assert (found.status, found.verdict.value) == ("verified", verdict)
