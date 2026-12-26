"""The worked example: the rule stated a second time, compared with the contract, and a few cases worked by hand.

Pure functions on parsed input: nothing here knows of the ledger or the pipeline. A mismatch or an error names places
with the names the contract has, and never a value of the contract: it reaches a ledger.
"""

import math
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import PurePosixPath
from typing import Any

from jsonschema import Draft202012Validator

from bettong.documents import _cited, _common, _named, _spans, effective, row_dates
from bettong.errors import ValidationError
from bettong.exact import format_rational, parse_rational
from bettong.linear import solve_problem
from bettong.rules import (
    Rules,
    build_problem,
    compile_rules,
    decide,
    only_readings,
    read_unit,
    reading_forms,
    unit_powers,
    used_fields,
)
from bettong.schemas import load_schema, raise_problems
from bettong.solver import Verdict

_PRINTED = re.compile(r"[+-]?[0-9]+(?:\.([0-9]+))?")
_REF = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*")
# The part of a path of compile_rules that holds no name the author chose.
_PLACE = re.compile(
    r"\$(?:\.(?:tables|claims|fields|readings|equations|left|right|times|where|key|expect|unit|row_unit|weight"
    r"|radius|uses|unknowns|min|max|keys|count_field|missing|check|is)(?![a-z0-9_])|\[[0-9]+\])*"
)
_TIMEOUT_SECONDS = 60  # for each solve; a case of an example is small
_OUTCOMES = {"fits": "fits", "fails": "contradicts", "undecided": "unknown"}
_NOT_EXACT = "sides_not_exact"
_ADVICE = "move one of the two terms across the equation"
_CUT = "cut from a source"
_TEXT = "not stated"  # stands for every text that carries no rule
_NOT_RULE = frozenset(("cites", "exact_because", "date_field", "undated_because"))
_NAMED_KEYS = ("uses", "unknowns", "expect")  # their keys are names, whatever those are
# The keys the example schema names: only these go into the path of a problem, any other key may be data.
_EXAMPLE_KEYS = frozenset(
    "schema author agent_id session_id documents from to copies_confirmed rule tables claims rests_on reading "
    "equations unknowns objections no_near_miss document place text cases id claim unit_ref files name sha256 "
    "origin rows readings verdict outcome left right value low high".split()
)

# The two sides of each equation.


def _side(form: Any, values: Any, extremes: Any, printed: Any) -> dict[str, str] | None:
    """Return the value of one side as printed, its smallest and its largest, or None when those two cannot be
    told: a number that raises the side in one place and lowers it in another.
    """
    linear, over, constant = form
    signs: dict[int, set[bool]] = {}
    for index, factor in linear.items():
        if factor:
            signs.setdefault(index, set()).add(factor > 0)
    for number, factor in over.items():
        if factor:
            for index in extremes[number].members:
                signs.setdefault(index, set()).add(factor > 0)
    if any(len(found) > 1 for found in signs.values()):
        return None

    def end(index: int, largest: bool) -> Fraction:
        upper = largest == (True in signs.get(index, {True}))
        value = values[index]
        limit = value.high if upper else value.low
        return Fraction((math.floor if upper else math.ceil)(limit)) if value.whole else limit

    def total(pick: Any) -> str:
        found = constant + sum(factor * pick(index) for index, factor in linear.items())
        for number, factor in over.items():
            extreme = extremes[number]
            found += factor * (max if extreme.kind == "max" else min)(map(pick, extreme.members))
        return format_rational(Fraction(found))

    return {
        "value": total(printed.__getitem__),
        "low": total(lambda index: end(index, False)),
        "high": total(lambda index: end(index, True)),
    }


def _sides_of(
    rules: Rules, claim_id: str, reading_id: str, rows: Mapping[str, Sequence[Mapping[str, str]]]
) -> list[dict[str, Any]] | dict[str, str]:
    found = reading_forms(rules, claim_id, reading_id, rows)
    if isinstance(found, str):
        return {"reason": found}
    equations, values, extremes, printed = found
    entries = []
    for left, right, unknowns in equations:
        entry: dict[str, Any] = {
            "left": _side(left, values, extremes, printed),
            "right": _side(right, values, extremes, printed),
        }
        if None in entry.values():
            return {"reason": _NOT_EXACT}
        if unknowns:
            entry["unknowns"] = unknowns
        entries.append(entry)
    return entries


def sides(rules: Rules, claim_id: str, rows: Mapping[str, Sequence[Mapping[str, str]]]) -> dict[str, Any]:
    """Return for each reading of a claim the two sides of each equation over one unit's rows.

    Params: rows as bettong.rules.build_problem takes them.
    Returns reading id -> [{"left": {"value", "low", "high"}, "right": {...}}] in the order of the equations, all
    rationals as text: value from the printed numbers, low and high the smallest and largest the side can be when
    each number moves within its radius and its field's min and max, whole numbers by whole steps, each side for
    itself. Terms with an unknown are left out, and the entry then lists them in "unknowns". A reading without
    such numbers is {"reason"}: that of bettong.rules.build_problem, or "sides_not_exact" when a number raises a
    side through one maximum or minimum and lowers it through another term (moving that term to the other side
    of the equation removes this). A "lab" claim has no reading, so {}.
    Raises ValidationError (claim_unknown, rows_invalid). No side effects.
    """
    rules.claim_tables(claim_id)  # claim_unknown
    return {
        reading.id: _sides_of(rules, claim_id, reading.id, rows)
        for reading in rules.claims[claim_id].readings
    }


# The worked example.


@dataclass(frozen=True)
class Mismatch:
    """One thing in a case of a worked example that Bettong does not find so.

    It holds nothing that Bettong worked out, so no caller can print such a thing: expected is what the example
    itself says, and may hold its data. case is the case's id and position its place in "cases", "" and None for the
    example as a whole; reading and equation are "" and None where none is meant; side is "left", "right" or "".
    advice says what the author can do, without data.
    """

    case: str
    position: int | None
    reading: str
    equation: int | None
    side: str
    name: str
    expected: str | None
    advice: str = ""


def places(mismatches: Iterable[Mismatch]) -> list[str]:
    """Return where each mismatch is, without any data, such as for a ledger. No side effects."""
    found = []
    for item in mismatches:
        parts = [
            "" if item.position is None else f"cases[{item.position}]",
            item.reading and f"reading {_named(item.reading)}",
            "" if item.equation is None else f"equations[{item.equation}]",
            item.side,
            item.name,
        ]
        line = " ".join(part for part in parts if part)
        found.append(f"{line}: {item.advice}" if item.advice else line)
    return found


def _check_shape(example: object) -> None:
    """Raise ValidationError (schema_invalid) unless example has the shape of bettong.example/1.

    One file name, whatever its case, has one sha256 and one origin in all cases.
    """

    def where(path: Iterable[str | int]) -> str:
        text = "$"
        for part in path:
            if isinstance(part, str) and part not in _EXAMPLE_KEYS:
                break
            text += f"[{part}]" if isinstance(part, int) else f".{part}"
        return text

    try:
        errors = Draft202012Validator(load_schema("example")).iter_errors(example)
        problems = {f"{where(error.absolute_path)}: {error.validator}" for error in errors}
    except RecursionError:
        problems = {"$: nested too deeply to check"}
    if not problems:
        ids: set[str] = set()
        files: dict[str, object] = {}
        for at, case in enumerate(example["cases"]):  # type: ignore[index]  # the schema said so
            if case["id"] in ids:
                problems.add(f"$.cases[{at}].id: used twice")
            ids.add(case["id"])
            for number, file in enumerate(case["files"]):
                if files.setdefault(file["name"].casefold(), file) != file:
                    problems.add(f"$.cases[{at}].files[{number}]: the name of another file")
    raise_problems(
        "example",
        problems,
        code="schema_invalid",
        next_action="Correct the listed places to match the bettong.example/1 schema.",
    )


def example_files(example: Mapping[str, Any]) -> dict[str, str]:
    """Return name -> sha256 of the raw files of a worked example, for a caller that checks and reads them.

    No file is opened here. Raises ValidationError (schema_invalid). No side effects.
    """
    _check_shape(example)
    return {file["name"]: file["sha256"] for case in example["cases"] for file in case["files"]}


def _wrong_numbers(
    given: Sequence[Mapping[str, Any]], computed: list[dict[str, Any]] | dict[str, str]
) -> Iterator[tuple[int | None, str, str, str]]:
    """Yield (equation, side, name, expected) for each number of a reading that differs."""
    if isinstance(computed, dict):  # no numbers: the example then has none either, unless they cannot be told
        if given or computed["reason"] == _NOT_EXACT:
            yield None, "", "equations", str(len(given))
        return
    if len(given) != len(computed):
        yield None, "", "equations", str(len(given))
        return
    for at, (expected, found) in enumerate(zip(given, computed, strict=True)):
        for side in ("left", "right"):
            for name in ("value", "low", "high"):
                if parse_rational(expected[side][name]) != parse_rational(found[side][name]):
                    yield at, side, name, expected[side][name]
        names = sorted(expected.get("unknowns", []))
        if names != found.get("unknowns", []):
            yield at, "", "unknowns", ", ".join(names)


def _case(
    rules: Rules, contract_part: Mapping[str, Any], position: int, case: Mapping[str, Any]
) -> Iterator[Mismatch]:
    def wrong(
        name: str,
        expected: str | None,
        reading: str = "",
        equation: int | None = None,
        side: str = "",
        advice: str = "",
    ) -> Mismatch:
        return Mismatch(case["id"], position, reading, equation, side, name, expected, advice)

    claim_id, rows = case["claim"], case["rows"]
    claim = rules.claims.get(claim_id)
    if claim is None:
        yield wrong("claim", claim_id)
        return
    if set(rows) != set(claim.tables):
        yield wrong("rows", ", ".join(sorted(rows)))
        return
    wrapped = {
        table: [{"ref": str(at), "values": row} for at, row in enumerate(found)]
        for table, found in rows.items()
    }
    try:
        data = read_unit(rules, claim_id, wrapped)
    except ValidationError as error:
        if error.code != "rows_invalid":
            raise
        yield wrong("rows", None)
        return
    dates = row_dates(rules, contract_part, claim_id, rows)
    names = effective(contract_part["claims"], contract_part["documents"], claim_id, dates)
    if names == []:  # the pipeline refuses such a unit
        yield wrong("rule_not_effective", None, advice="no reading applies on the dates of its rows")
        return
    given = case.get("readings")
    unknown = "UNAVAILABLE" if data.unavailable else "UNKNOWN"
    if not claim.readings:  # the lab's checker gives the verdict, which only qualification can run
        if given is not None:
            yield wrong("readings", ", ".join(sorted(given)))
        if names is None and case["verdict"] != unknown:
            yield wrong("verdict", case["verdict"])
        return
    given = given or {}
    why = "no_date" if names is None else "not_effective"
    outcomes = {reading.id: "unknown" if names is None else why for reading in claim.readings}
    computed: dict[str, Any] = {name: {"reason": why} for name in outcomes}
    verdict = unknown
    if names:
        applying = only_readings(rules, claim_id, names)
        decision = decide(applying, claim_id, rows, timeout_seconds=_TIMEOUT_SECONDS)
        found = sides(applying, claim_id, rows)
        for entry in decision["readings"]:
            outcomes[entry["id"]] = _OUTCOMES[entry["result"]]
            computed[entry["id"]] = found[entry["id"]]
        if not data.unavailable:  # as evidence.declared_verdict
            verdict = decision["verdict"]
    for name, outcome in outcomes.items():
        if name not in given:
            yield wrong("reading", None, name)
            continue
        advice = _ADVICE if computed[name] == {"reason": _NOT_EXACT} else ""
        for equation, side, what, expected in _wrong_numbers(given[name]["equations"], computed[name]):
            yield wrong(what, expected, name, equation, side, advice)
        if given[name]["outcome"] != outcome:
            yield wrong("outcome", given[name]["outcome"], name)
    if extra := sorted(given.keys() - outcomes.keys()):
        yield wrong("readings", ", ".join(extra))
    if case["verdict"] != verdict:
        yield wrong("verdict", case["verdict"])


# The two statements of the rule, in one form.


def _clean(node: object, drop: frozenset[str] = frozenset(), named: bool = False) -> Any:
    """Return a copy without null values and without the keys in drop, names excepted."""
    if isinstance(node, dict):
        return {
            key: _clean(value, drop, key in _NAMED_KEYS)
            for key, value in node.items()
            if value is not None and (named or key not in drop)
        }
    return [_clean(item, drop) for item in node] if isinstance(node, list) else node


def _dicts(node: object) -> list[dict[str, Any]]:
    values = node.values() if isinstance(node, dict) else node if isinstance(node, list) else ()
    return [value for value in values if isinstance(value, dict)]


def _walk(node: object) -> Iterator[tuple[str, object]]:
    """Yield (key, value) of every entry at any depth, "" as the key of a list's items."""
    items = node.items() if isinstance(node, dict) else [("", item) for item in node]  # type: ignore[attr-defined]
    for key, value in items:
        yield key, value
        if isinstance(value, dict | list):
            yield from _walk(value)


def _compiled(tables: list[Any], claims: list[Any]) -> Rules:
    """Compile a rule as a contract or an example states it: texts that carry no rule may be left out."""
    tables, claims = (_clean(list(part), _NOT_RULE) for part in (tables, claims))
    for table in _dicts(tables):
        table.setdefault("description", _TEXT)
        for field in _dicts(table.get("fields")):
            field.setdefault("meaning", _TEXT)
    for claim in _dicts(claims):
        claim.setdefault("description", _TEXT)
        claim.setdefault("population_id", _TEXT)
        for expected in _dicts(claim.get("expect")):
            if "unstated" in expected:
                expected["unstated"] = _TEXT
        for reading in _dicts(claim.get("readings")):
            reading.setdefault("description", _TEXT)
            reading.setdefault("unknowns", {})
            for unknown in _dicts(reading["unknowns"]):
                unknown.setdefault("meaning", _TEXT)
    return compile_rules(tables, claims)


def _authored(example: Mapping[str, Any]) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Return the author's tables and claims without the tables that no claim uses, and the ids of those."""
    rule = _clean(example["rule"])
    used: set[object] = set()
    for key, value in _walk(rule["claims"]):
        used.update(
            text.partition(".")[0] for text in (key, value) if isinstance(text, str) and _REF.fullmatch(text)
        )
        if key == "count" and isinstance(value, str):
            used.add(value)
    dropped = [
        table["id"]
        for table in rule["tables"]
        if isinstance(table.get("id"), str) and table["id"] not in used
    ]
    for claim in rule["claims"]:
        if isinstance(expect := claim.get("expect"), dict):
            claim["expect"] = {name: found for name, found in expect.items() if name not in dropped}
    rule["tables"] = [table for table in rule["tables"] if table.get("id") not in dropped]
    return rule, dropped


def _limits(low: Fraction | None, high: Fraction | None, whole: bool) -> tuple[object, object]:
    if not whole:
        return low, high
    return None if low is None else math.ceil(low), None if high is None else math.floor(high)


def _expected(key: Sequence[str], kind: str, argument: Any) -> tuple[str, object]:
    if kind == "keys":  # the key is a set: its tuples in one order
        order = sorted(range(len(key)), key=key.__getitem__)
        return kind, frozenset(tuple(row[at] for at in order) for row in argument)
    return kind, None if kind == "unstated" else argument


def _equation(rules: Rules, expect: Mapping[str, tuple[str, Any]], relation: str, terms: Any) -> object:
    """Return an equation as one side, scaled, or None when all its terms vanish.

    Every term gets one coefficient, the product of its constants; equal terms are added; the largest coefficient
    becomes 1 or -1; ">=" is turned into "<=", and "=" equals its negative.
    """
    found: dict[object, Fraction] = {}
    for sign, term in terms:
        coefficient = Fraction(sign)
        parts: Counter[tuple[object, ...]] = Counter()
        for item in (term, *term.times):
            if item.kind == "constant":
                coefficient *= item.number
                continue
            kind, (expected, argument) = item.kind, expect.get(item.table, ("", None))
            rows = argument if expected == "count" else len(argument) if expected == "keys" else 0
            if kind == "mean" and rows and not item.where:  # over exactly so many rows, a sum divided by them
                kind, coefficient = "sum", coefficient / rows
            where = frozenset(
                (name, None if keep is None else keep - rules.tables[item.table].fields[name].missing, drop)
                for name, keep, drop in item.where
            )
            parts[kind, item.table, item.name, where, item.weight] += 1
        key = frozenset(parts.items())
        found[key] = found.get(key, 0) + coefficient
    found = {key: value for key, value in found.items() if value}
    if not found:
        return None
    if relation == ">=":
        relation, found = "<=", {key: -value for key, value in found.items()}
    top = max(map(abs, found.values()))
    one = frozenset((key, value / top) for key, value in found.items())
    return relation, frozenset(
        (one, frozenset((key, -value) for key, value in one))
    ) if relation == "=" else one


_Place = tuple[str, ...]


def _form(
    rules: Rules, part: Mapping[str, Any]
) -> tuple[dict[_Place, object], dict[tuple[str, str], list[object]]]:
    """Return place -> value of everything in a rule that carries meaning, and the equations of each reading.

    Params: part holds the "tables" and "claims" the rules were compiled from, for the dates and the unit names.
    """
    found: dict[_Place, object] = {}
    equations: dict[tuple[str, str], list[object]] = {}
    raw = {table["id"]: table for table in part["tables"]}
    for claim in part["claims"]:
        claim_id = claim["id"]
        compiled = rules.claims[claim_id]
        at: _Place = ("claims", claim_id)
        found[at] = "linear" if compiled.readings else "lab"
        found[*at, "tables"] = frozenset(compiled.tables)
        dated = "undated_because" not in claim
        found[*at, "dated"] = dated
        for table_id, (kind, argument) in compiled.expect.items():
            found[*at, "expect", table_id] = _expected(rules.tables[table_id].key, kind, argument)
        if not compiled.readings:
            found[*at, "fields"] = frozenset(compiled.fields)
        for reading, stated in zip(compiled.readings, claim.get("readings", ()), strict=True):
            head = (*at, "readings", reading.id)
            found[head] = True
            for cell, radius in reading.radius.items():
                found[*head, "uses", *cell] = radius
            for name, unknown in reading.unknowns.items():
                unit = unit_powers(stated["unknowns"][name]["unit"])
                limits = _limits(unknown.low, unknown.high, unknown.whole)
                found[*head, "unknowns", name] = unit, unknown.whole, limits
            equations[claim_id, reading.id] = [
                _equation(rules, compiled.expect, relation, terms) for relation, terms in reading.equations
            ]
        cells = used_fields(rules, claim_id)
        for table_id in compiled.tables:
            table = rules.tables[table_id]
            here: _Place = ("tables", table_id)
            found[here] = "reported" if table.reported else "record"
            found[*here, "key"] = frozenset(table.key)
            found[*here, "row_unit"] = raw[table_id].get("row_unit") and unit_powers(
                raw[table_id]["row_unit"]
            )
            if dated:
                found[*here, "date_field"] = raw[table_id].get("date_field")
            for name in {name for used, name in cells if used == table_id} | set(table.key):
                field, there = table.fields[name], (*here, "fields", name)
                found[there] = "number" if field.number else "text"
                found[*there, "missing"] = field.missing
                if field.number:
                    declared = next(item for item in raw[table_id]["fields"] if item["id"] == name)
                    low, high = _limits(field.low, field.high, field.whole)
                    found[*there, "unit"] = unit_powers(declared["unit"])
                    found[*there, "whole"] = field.whole
                    found[*there, "min"] = low
                    found[*there, "max"] = high
    return found, equations


def _listed(part: Mapping[str, Any]) -> dict[_Place, list[str]]:
    """Return place of a list of names -> the names a rule declares there, in its order."""
    found: dict[_Place, list[str]] = {
        ("tables",): [table["id"] for table in part["tables"]],
        ("claims",): [claim["id"] for claim in part["claims"]],
    }
    for table in part["tables"]:
        found["tables", table["id"], "fields"] = [field["id"] for field in table["fields"]]
    for claim in part["claims"]:
        head = ("claims", claim["id"], "readings")
        found[head] = [reading["id"] for reading in claim.get("readings", ())]
        for reading in claim.get("readings", ()):
            found[*head, reading["id"], "unknowns"] = list(reading.get("unknowns", ()))
    return found


def _place(key: _Place, known: Mapping[_Place, list[str]], theirs: Mapping[_Place, list[str]]) -> str:
    """Return a place as text, with the contract's names only: any other is told by its position in the example."""
    for at, part in enumerate(key):
        within = key[:at]
        if (at == 3 and within[2] == "expect") or (at == 5 and within[4] == "uses"):
            within = ("tables",)
        elif at == 6 and within[4] == "uses":
            within = ("tables", within[5], "fields")
        if within in theirs and part not in known.get(within, ()):
            return f"{'.'.join(key[:at])}: unknown {within[-1][:-1]} at position {theirs[within].index(part)}"
    return ".".join(key)


def _differences(
    mine: tuple[Rules, Mapping[str, Any]], other: tuple[Rules, Mapping[str, Any]]
) -> Iterator[str]:
    """Yield the places at which the author's rule (other) is not the contract's (mine)."""
    (ours, our_equations), (theirs, their_equations) = _form(*mine), _form(*other)
    known, listed = _listed(mine[1]), _listed(other[1])
    absent = object()
    differing = [key for key in {**ours, **theirs} if ours.get(key, absent) != theirs.get(key, absent)]
    for key in differing:
        if not any(key[:end] in differing for end in range(2, len(key))):  # what is missing is named once
            yield _place(key, known, listed)
    for name, found in our_equations.items():
        if name not in their_equations:
            continue
        rest = Counter(item for item in their_equations[name] if item is not None)
        head = f"claims.{name[0]}.readings.{name[1]}.equations"
        told = False
        for at, item in enumerate(found):
            if item is None:
                continue
            if rest[item]:
                rest[item] -= 1
            else:
                told = True
                yield f"{head}[{at}]"
        if +rest and not told:
            yield head


def _rested(entry: Mapping[str, Any]) -> Iterator[tuple[str, str, Any]]:
    """Yield (what, name, places) of each part of one reading of "rests_on"."""
    yield "reading", "", entry["reading"]
    for at, places_ in enumerate(entry.get("equations", ())):
        yield "equations", f"[{at}]", places_
    for name, places_ in entry.get("unknowns", {}).items():
        yield "unknowns", name, places_


def _unsupported(part: Mapping[str, Any], example: Mapping[str, Any]) -> None:
    """Raise ValidationError (reading_not_supported) when the author did not find a part of the rule."""
    known = {
        claim["id"]: [item["id"] for item in claim.get("readings", ())] or ["lab"] for claim in part["claims"]
    }
    found = []
    for at, (claim_id, readings) in enumerate(example["rests_on"].items()):
        claim = f"claim {_named(claim_id)}" if claim_id in known else f"unknown claim at position {at}"
        for number, (name, entry) in enumerate(readings.items()):
            reading = _named(name) if name in known.get(claim_id, ()) else f"at position {number}"
            found += [
                f"{claim}, reading {reading}" for _, _, places_ in _rested(entry) if places_ == "not_found"
            ]
    raise_problems(
        "readings",
        found,
        code="reading_not_supported",
        next_action="Correct the reading, or cite the document that states it, in a new contract version.",
    )


def _unrested(part: Mapping[str, Any], example: Mapping[str, Any]) -> Iterator[tuple[str, str]]:
    """Yield where "rests_on" does not cover exactly the readings, equations and unknowns of the author's rule."""
    for claim in part["claims"]:
        for reading in claim.get("readings", [{"id": "lab", "equations": []}]):
            entry = example["rests_on"].get(claim["id"], {}).get(reading["id"])
            if (
                entry is None
                or len(entry.get("equations", ())) != len(reading["equations"])
                or entry.get("unknowns", {}).keys() != reading.get("unknowns", {}).keys()
            ):
                yield claim["id"], reading["id"]


def _rests_differences(contract_part: Mapping[str, Any], example: Mapping[str, Any]) -> Iterator[str]:
    """Yield where the author's rule rests elsewhere than the contract's: no shared document, or other days."""
    spans = _spans(contract_part["documents"])
    for claim in contract_part["claims"]:
        unknown_names = {name for reading in claim.get("readings", ()) for name in reading["unknowns"]}
        for name, cited in _cited(claim)[0].items():
            at = f"rests_on.{claim['id']}.{name}"
            entry = example["rests_on"].get(claim["id"], {}).get(name)
            if entry is None:
                yield at
                continue
            named: set[str] = set()
            for number, (what, item, places_) in enumerate(_rested(entry)):
                documents = {place["document"] for place in places_}
                named |= documents
                if not documents & cited:
                    if what == "unknowns":
                        item = (
                            f".{item}" if item in unknown_names else f": unknown unknown at position {number}"
                        )
                    yield at if what == "reading" else f"{at}.{what}{item}"
            if "undated_because" not in claim and _common(spans, named & spans.keys()) != _common(
                spans, cited
            ):
                yield f"{at}: other days"


def _document_differences(contract_part: Mapping[str, Any], example: Mapping[str, Any]) -> Iterator[str]:
    documents = {entry["id"]: entry for entry in contract_part["documents"]}
    given = example["documents"]
    for name, entry in documents.items():
        if name not in given:
            yield f"documents.{name}"
        else:
            yield from (f"documents.{name}.{end}" for end in ("from", "to") if given[name][end] != entry[end])
    for at, name in enumerate(given):
        if name not in documents:
            yield f"documents: unknown document at position {at}"
    if set(example["copies_confirmed"]) != documents.keys():
        yield "copies_confirmed"


def compare_rules(contract_part: Mapping[str, Any], example: Mapping[str, Any]) -> list[Mismatch]:
    """Return every place at which the example states the rule, its dates or its sources otherwise than the contract.

    Params: contract_part holds the "tables", "claims" and "documents" of a checked contract; example is the parsed
    example.json. Both rules are compiled and brought into one form, so that neither order, spelling of a number,
    scaling of an equation nor any text makes a difference. A Mismatch holds only its name, the place: with names the
    contract has, never a value of either side. A rule of the author that does not compile gives the places of
    compile_rules. No file is opened.
    Raises ValidationError: schema_invalid, reading_not_supported, example_objection (the author names something
    that the tables and fields cannot say), and as compile_rules for a contract that was not checked. No side
    effects.
    """
    _check_shape(example)
    _unsupported(contract_part, example)
    if objections := example["objections"]:
        raise ValidationError(
            f"the example has {len(objections)} objection(s), at positions 0 to {len(objections) - 1}",
            code="example_objection",
            next_action="Read the objections in the example and the documents, and change what is wrong.",
        )
    mine = _compiled(contract_part["tables"], contract_part["claims"])
    declared = {
        (claim["id"], reading["id"])
        for claim in contract_part["claims"]
        for reading in claim.get("readings", [{"id": "lab"}])
    }
    try:
        authored = _authored(example)[0]
        other = _compiled(authored["tables"], authored["claims"])
    except ValidationError as error:
        found = [f"rule: {place}" for place in _PLACE.findall(str(error))]
    except RecursionError:
        found = ["rule: nested too deeply to check"]
    else:
        found = [
            *_document_differences(contract_part, example),
            *_differences((mine, contract_part), (other, authored)),
            *(
                f"rests_on.{claim}.{reading}"  # what only the author declares is named above
                for claim, reading in _unrested(authored, example)
                if (claim, reading) in declared
            ),
            *_rests_differences(contract_part, example),
        ]
    return [Mismatch("", None, "", None, "", name, None) for name in dict.fromkeys(found)]


def remarks(contract_part: Mapping[str, Any], example: Mapping[str, Any]) -> list[str]:
    """Return what a reviewer should look at though it refuses nothing, with the contract's names only.

    Documents the author rests a reading on beside those it cites, and readings for which the author says that no
    case can be just outside the limits. Raises ValidationError (schema_invalid). No side effects.
    """
    _check_shape(example)
    documents = {entry["id"] for entry in contract_part["documents"]}
    found = []
    for claim in contract_part["claims"]:
        for name, cited in _cited(claim)[0].items():
            at = f"claim {_named(claim['id'])}, reading {_named(name)}"
            if entry := example["rests_on"].get(claim["id"], {}).get(name):
                named = {
                    item["document"]
                    for _, _, places_ in _rested(entry)
                    if places_ != "not_found"
                    for item in places_
                }
                found += [
                    f"{at}: the example also names document {_named(item)}"
                    for item in sorted(named & documents - cited)
                ]
                if named - documents:
                    found.append(f"{at}: the example also names an unknown document")
            if name in example.get("no_near_miss", {}).get(claim["id"], {}):
                found.append(f"{at}: no_near_miss is said")
    return found


def _fits_wider(
    rules: Rules, claim_id: str, reading_id: str, rows: Mapping[str, Sequence[Mapping[str, str]]]
) -> bool:
    built = build_problem(rules, claim_id, reading_id, rows, widen=2)
    if isinstance(built, str):
        return False
    return solve_problem(built, timeout_seconds=_TIMEOUT_SECONDS).verdict == Verdict.SAT


def _one_step(
    rules: Rules,
    claim_id: str,
    first: Mapping[str, Sequence[Mapping[str, str]]],
    second: Mapping[str, Sequence[Mapping[str, str]]],
) -> bool:
    """Return True when two units of a "lab" claim have the same records, and one published number of theirs
    differs by one unit in its last printed place, all else being equal.
    """
    differ = []
    for table in rules.claim_tables(claim_id):
        one, other = first[table], second[table]
        if not rules.tables[table].reported:
            if sorted(sorted(row.items()) for row in one) != sorted(sorted(row.items()) for row in other):
                return False
        elif len(one) != 1 or len(other) != 1:
            return False
        else:
            differ += [(table, name) for name in one[0] if one[0][name] != other[0][name]]
    if len(differ) != 1 or differ[0] not in rules.claims[claim_id].fields:
        return False
    table, name = differ[0]
    texts = first[table][0][name], second[table][0][name]
    matches = [_PRINTED.fullmatch(text) for text in texts]
    if not rules.tables[table].fields[name].number or None in matches:
        return False
    places = {len(match[1] or "") for match in matches if match}
    one_value, other_value = map(_number, texts)
    if len(places) != 1 or one_value is None or other_value is None:
        return False
    return abs(one_value - other_value) == Fraction(1, 10 ** places.pop())


def check_example(
    rules: Rules, example: Mapping[str, Any], contract_part: Mapping[str, Any]
) -> list[Mismatch]:
    """Return every point on which the cases of a worked example and Bettong differ: none when they agree.

    Params: example is the parsed example.json; contract_part holds the "tables", "claims" and "documents" of a
    checked contract, the documents already checked; rules are compiled from the same tables and claims. Each case
    gives rows for exactly its claim's tables, and for a "linear" claim every reading, each number of each side
    (compared by value), each outcome and the verdict. Only the readings that effective names are decided: the others
    are "not_effective" without equations; with no_date every reading is "unknown" without equations. A case in which
    no reading applies is a mismatch. Of a "lab" claim only the shape of the rows, and the verdict of a case with
    no_date, are checked. No file of the example is opened, and its author is not compared with anyone.
    The order is that of the cases.
    Raises ValidationError: schema_invalid, contract_invalid (dates, as row_dates and effective) and, from deciding,
    PreconditionError (solver_missing).
    """
    _check_shape(example)
    return [
        item
        for position, case in enumerate(example["cases"])
        for item in _case(rules, contract_part, position, case)
    ]


def check_own(example: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Return what the author of an example can see of it without the contract: (what is wrong, tables dropped).

    Params: example is the parsed example.json. Its own rule, dates and cases are checked against one another and
    nothing else: a rule that does not compile, "rests_on" that does not cover it, the cases' mismatches, then what
    the cases lack. The text is for the author: it may repeat the author's own names. Tables that no claim of the
    author uses are left out, and their ids returned.
    Raises ValidationError: schema_invalid, reading_not_supported, and from deciding PreconditionError. No side
    effects.
    """
    _check_shape(example)
    try:
        rule, dropped = _authored(example)
        rules = _compiled(rule["tables"], rule["claims"])
    except ValidationError as error:
        return [f"rule: {error}"], []
    except RecursionError:
        return ["rule: nested too deeply to check"], []
    _unsupported(rule, example)
    documents = [{"id": name, **span} for name, span in example["documents"].items()]
    found = [f"rests_on.{claim}.{reading}" for claim, reading in _unrested(rule, example)]
    if set(example["copies_confirmed"]) != example["documents"].keys():
        found.append("copies_confirmed: not the documents listed under documents")
    claims = _clean(rule["claims"], frozenset(("cites", "exact_because")))
    for claim in claims if not found else ():
        for reading in claim.get("readings", [claim]):
            entry = example["rests_on"][claim["id"]]["lab" if reading is claim else reading["id"]]
            reading["cites"] = [
                {"document": item["document"], "quote": _TEXT, "place": item["place"]}
                for _, _, places_ in _rested(entry)
                for item in places_
            ]
            if {item["document"] for item in reading["cites"]} - example["documents"].keys():
                found.append(f"rests_on.{claim['id']}: a document that documents does not list")
    if found:
        return found, dropped
    part = {"tables": rule["tables"], "claims": claims, "documents": documents}
    try:
        for claim in claims:
            effective(claims, documents, claim["id"], [])
            row_dates(rules, part, claim["id"], {})
    except ValidationError as error:
        if error.code != "contract_invalid":
            raise
        return [f"rule: {error}"], dropped
    return places(check_example(rules, example, part)) + missing_cases(rules, example, part), dropped


def _exact(rules: Rules, reading: Any) -> bool:
    """Return True when no limit of a reading moves anything: all 0, or below a half on a whole number."""
    return all(
        kind == "constant" and (not radius or rules.tables[table].fields[name].whole and 2 * radius < 1)
        for (table, name), (kind, radius) in reading.radius.items()
    )


def _number(text: str) -> Fraction | None:
    try:
        return parse_rational(text)
    except ValidationError:
        return None


def _near(field: Any, radius: tuple[str, Any], row: Mapping[str, str], name: str, limit: Fraction) -> bool:
    """Return True when the number of a row lies within its radius of a limit."""
    text = row[name]
    number = None if text in field.missing else _number(text)
    kind, argument = radius
    if kind == "field":
        argument = _number(row[argument])
    elif kind == "printed":
        match = _PRINTED.fullmatch(text)
        places_ = argument if argument is not None else len(match[1] or "") if match else 0
        argument = Fraction(1, 2 * 10**places_)
    return number is not None and argument is not None and abs(number - limit) <= argument


def _uncovered(rules: Rules, claim_id: str, units: Sequence[Mapping[str, Any]]) -> Iterator[str]:
    """Yield the codes and limits of a claim that no row of its cases reaches, by number and never by text."""
    claim = rules.claims[claim_id]

    def rows(table: str) -> Iterator[Mapping[str, str]]:
        return (row for unit in units for row in unit[table])

    for table, name in used_fields(rules, claim_id):
        field = rules.tables[table].fields[name]
        texts = {row[name] for row in rows(table)}
        for at, code in enumerate(sorted(field.missing), 1):
            if code not in texts:
                yield f"no case with missing code {at} of {table}.{name}"
    codes: dict[tuple[str, str], set[str]] = {}
    for reading in claim.readings:
        for _, terms in reading.equations:
            for _, term in terms:
                for item in (term, *term.times):
                    for name, keep, drop in item.where:
                        if keep is not None:
                            codes.setdefault((item.table, name), set()).update(keep | drop)
    for (table, name), named in sorted(codes.items()):
        missing = rules.tables[table].fields[name].missing
        texts = {row[name] for row in rows(table)}
        for at, code in enumerate(sorted(named - missing), 1):
            if code not in texts:
                yield f"no case with code {at} of {table}.{name} in a row"
        if not texts - named - missing:
            yield f"no case with a row whose {table}.{name} is a text that no filter names"
    ends: dict[tuple[str, str, str], list[tuple[Fraction, tuple[str, Any]]]] = {}
    for reading in claim.readings:
        for (table, name), radius in sorted(reading.radius.items()):
            field = rules.tables[table].fields[name]
            if radius != ("constant", Fraction()):
                for end, limit in (("min", field.low), ("max", field.high)):
                    if limit is not None:
                        ends.setdefault((table, name, end), []).append((limit, radius))
    for (table, name, end), found in ends.items():
        field = rules.tables[table].fields[name]
        if not any(_near(field, radius, row, name, limit) for row in rows(table) for limit, radius in found):
            yield f"no case with {table}.{name} within its limit of its {end}"


def missing_cases(rules: Rules, example: Mapping[str, Any], contract_part: Mapping[str, Any]) -> list[str]:
    """Return what the cases of a worked example do not cover: nothing when they are enough.

    Params: as check_example; ask only when compare_rules and check_example find nothing, since what is missing tells
    about the rule. Only cases without a mismatch count.
    Each reading of a "linear" claim needs a case that fits it, and one that contradicts it but fits with every radius
    doubled; any contradiction will do where no radius moves a number, or the example says "no_near_miss" for it. A
    "lab" claim needs a case of verdict SAT and one of UNSAT, two such with the same records and a published number
    one unit of its last printed place apart. Each claim needs every missing code of every field it uses;
    for each filter every code it names and a text it does not name; and for each min or max of a field with a radius
    a number within its radius of it. Codes are numbered in sorted order. Of each kind of file, told by its suffix,
    one is "cut from a source".
    Raises ValidationError as check_example. No side effects.
    """
    _check_shape(example)
    agreed = [
        (at, case)
        for at, case in enumerate(example["cases"])
        if next(_case(rules, contract_part, at, case), None) is None
    ]
    missing = []
    for claim_id, claim in rules.claims.items():
        own = [case for _, case in agreed if case["claim"] == claim_id]
        head = f"claim {_named(claim_id)}"
        for reading in claim.readings:
            at_ = f"{head}, reading {_named(reading.id)}"
            found = {
                outcome: [case["rows"] for case in own if case["readings"][reading.id]["outcome"] == outcome]
                for outcome in ("fits", "contradicts")
            }
            if not found["fits"]:
                missing.append(f"{at_}: no case that fits")
            if _exact(rules, reading) or reading.id in example.get("no_near_miss", {}).get(claim_id, {}):
                if not found["contradicts"]:
                    missing.append(f"{at_}: no case that contradicts it")
            elif not any(_fits_wider(rules, claim_id, reading.id, rows) for rows in found["contradicts"]):
                missing.append(f"{at_}: no case that contradicts it and fits with every radius doubled")
        if not claim.readings:
            verdicts = {case["verdict"] for case in own}
            missing += [
                f"{head}: no case of verdict {word}" for word in ("SAT", "UNSAT") if word not in verdicts
            ]
            if {"SAT", "UNSAT"} <= verdicts and not any(
                _one_step(rules, claim_id, one["rows"], other["rows"])
                for one in own
                if one["verdict"] == "SAT"
                for other in own
                if other["verdict"] == "UNSAT"
            ):
                missing.append(
                    f"{head}: no SAT and UNSAT case with the same records whose published number differs by one unit "
                    "in its last printed place"
                )
        missing += [f"{head}: {line}" for line in _uncovered(rules, claim_id, [case["rows"] for case in own])]
    files = [
        (at, number, PurePosixPath(file["name"]).suffix.lower(), file["origin"] == _CUT)
        for at, case in agreed
        for number, file in enumerate(case["files"])
    ]
    seen = {suffix for _, _, suffix, cut in files if cut}
    for at, number, suffix, _ in files:
        if suffix not in seen:  # once for each kind, by the place of its first file
            seen.add(suffix)
            missing.append(f"files: no file of the kind of cases[{at}].files[{number}] is {_CUT}")
    return missing
