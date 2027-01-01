"""The worked example: the rule stated a second time, compared with the contract, and a few cases worked by hand.

Pure functions on parsed input: nothing here knows of the ledger or the pipeline. A mismatch or an error names places
with the names the contract has, and never a value of the contract: it reaches a ledger.
"""

import math
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from copy import deepcopy
from fractions import Fraction
from typing import Any, NoReturn

from bettong.compare import (
    _TEXT,
    Mismatch,
    _authored,
    _check_shape,
    _clean,
    _compiled,
    _rested,
    _unsupported,
)
from bettong.documents import _named, date_columns, effective, row_dates
from bettong.errors import ValidationError
from bettong.exact import format_rational, parse_rational
from bettong.linear import solve_problem
from bettong.rules import Rules, build_problem, decide, only_readings, read_unit, reading_forms, used_fields
from bettong.solver import Verdict

_PRINTED = re.compile(r"[+-]?[0-9]+(?:\.([0-9]+))?")
_TIMEOUT_SECONDS = 60  # for each solve; a case of an example is small
_OUTCOMES = {"fits": "fits", "fails": "contradicts", "undecided": "unknown"}
_NOT_EXACT = "sides_not_exact"
_ADVICE = "move one of the two terms across the equation"


def expand_example(value: Any) -> dict[str, Any]:
    """Expand a compact worked example and validate the resulting full shape.

    Full examples pass through unchanged. Compact examples use a shared ``files`` list, file names in each
    case, positional rows in the author's field order, and pairs of explicit equation sides. A point side
    denotes the same value at both bounds. Raises ValidationError (schema_invalid); no side effects.
    """

    def invalid() -> NoReturn:
        raise ValidationError(
            "invalid compact example",
            code="schema_invalid",
            next_action="Correct the compact example's structure and explicit values.",
        )

    if not isinstance(value, dict) or value.get("schema") != "bettong.example-compact/1":
        _check_shape(value)
        return value
    try:
        result = deepcopy(value)
        result["schema"] = "bettong.example/1"
        files = result.pop("files")
        cases = result["cases"]
        if not isinstance(files, list) or not isinstance(cases, list) or len(cases) > 1000:
            invalid()
        by_name: dict[str, Any] = {}
        folded: set[str] = set()
        for file in files:
            if not isinstance(file, dict) or not isinstance(file.get("name"), str):
                invalid()
            name = file["name"]
            if name.casefold() in folded:
                invalid()
            folded.add(name.casefold())
            by_name[name] = file
        tables: dict[str, list[str]] = {}
        for table in result["rule"]["tables"]:
            name = table["id"]
            fields = [field["id"] for field in table["fields"]]
            if not isinstance(name, str) or name in tables or any(not isinstance(f, str) for f in fields):
                invalid()
            if len(set(fields)) != len(fields):
                invalid()
            tables[name] = fields
        used: set[str] = set()
        for case in cases:
            refs = case["files"]
            if not isinstance(refs, list) or len(refs) > 100 or any(not isinstance(ref, str) for ref in refs):
                invalid()
            if len(refs) != len(set(refs)):
                invalid()
            used.update(refs)
            case["files"] = [by_name[ref] for ref in refs]
            for table, rows in case["rows"].items():
                if not isinstance(rows, list):
                    invalid()
                for at, row in enumerate(rows):
                    if isinstance(row, list):
                        fields = tables[table]
                        if len(row) != len(fields) or any(not isinstance(cell, str) for cell in row):
                            invalid()
                        rows[at] = dict(zip(fields, row, strict=True))
            for reading in case.get("readings", {}).values():
                for at, equation in enumerate(reading["equations"]):
                    if isinstance(equation, list):
                        if len(equation) != 2:
                            invalid()
                        sides = []
                        for side in equation:
                            if isinstance(side, str):
                                side = [side, side, side]
                            if (
                                not isinstance(side, list)
                                or len(side) != 3
                                or any(not isinstance(number, str) for number in side)
                            ):
                                invalid()
                            sides.append(dict(zip(("value", "low", "high"), side, strict=True)))
                        reading["equations"][at] = dict(zip(("left", "right"), sides, strict=True))
        if used != by_name.keys():
            invalid()
        _check_shape(result)
        return result
    except (KeyError, TypeError, AttributeError, RecursionError):
        invalid()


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
    rules: Rules, contract_part: Mapping[str, Any], position: int, case: Mapping[str, Any], numbers: bool
) -> Iterator[Mismatch]:
    """numbers: compare each side too, with advice and reason words; only for the rule of the example's author."""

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
    reasons: dict[str, str] = {}
    verdict = unknown
    if names:
        applying = only_readings(rules, claim_id, names)
        decision = decide(applying, claim_id, rows, timeout_seconds=_TIMEOUT_SECONDS)
        found = sides(applying, claim_id, rows) if numbers else {}
        for entry in decision["readings"]:
            outcomes[entry["id"]] = _OUTCOMES[entry["result"]]
            computed[entry["id"]] = found.get(entry["id"])
            reasons[entry["id"]] = entry["reason"] or ""
        if not data.unavailable:  # as evidence.declared_verdict
            verdict = decision["verdict"]
    for name, outcome in outcomes.items():
        if name not in given:
            yield wrong("reading", None, name)
            continue
        if numbers:
            advice = _ADVICE if computed[name] == {"reason": _NOT_EXACT} else ""
            for equation, side, what, expected in _wrong_numbers(given[name]["equations"], computed[name]):
                yield wrong(what, expected, name, equation, side, advice)
        if given[name]["outcome"] != outcome:
            reason = reasons.get(name, "") if numbers else ""
            yield wrong("outcome", given[name]["outcome"], name, advice=reason)
    if extra := sorted(given.keys() - outcomes.keys()):
        yield wrong("readings", ", ".join(extra))
    if case["verdict"] != verdict:
        yield wrong("verdict", case["verdict"])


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
    rules: Rules, example: Mapping[str, Any], contract_part: Mapping[str, Any], *, numbers: bool = True
) -> list[Mismatch]:
    """Return every point on which the cases of a worked example and Bettong differ: none when they agree.

    Params: example is the parsed example.json; contract_part holds the "tables", "claims" and "documents" of a
    checked contract, the documents already checked; rules are compiled from the same tables and claims. Each case
    gives rows for exactly its claim's tables, and for a "linear" claim every reading, each number of each side
    (compared by value), each outcome and the verdict. numbers False leaves the sides out: a contract may state an
    equation with its sides swapped or scaled, so numbers are checked against the author's own rule only. Only the readings that effective names are decided: the others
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
        for item in _case(rules, contract_part, position, case, numbers)
    ]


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


def check_own(example: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Return what the author of an example can see of it without the contract: (what is wrong, tables dropped).

    As own_problems, with what is wrong and what is lacking in one list, and the same errors.
    """
    wrong, lacking, dropped = own_problems(example)
    return wrong + lacking, dropped


def own_problems(example: Mapping[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """Return (cases that are wrong, what is lacking, tables dropped) of an example, without the contract.

    Params: example is the parsed example.json. Its own rule, dates and cases are checked against one another and
    nothing else: lacking is a rule that does not compile or "rests_on" that does not cover it, else what the cases
    do not cover; wrong is the cases' mismatches. The text is for the author: it may repeat the author's own names. Tables that no claim of the
    author uses are left out, and their ids returned.
    Raises ValidationError: schema_invalid, reading_not_supported, and from deciding PreconditionError. No side
    effects.
    """
    _check_shape(example)
    try:
        rule, dropped = _authored(example)
        rules = _compiled(rule["tables"], rule["claims"])
    except ValidationError as error:
        return [], [f"rule: {error}"], []
    except RecursionError:
        return [], ["rule: nested too deeply to check"], []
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
        return [], found, dropped
    part = {"tables": rule["tables"], "claims": claims, "documents": documents}
    try:
        for claim in claims:
            effective(claims, documents, claim["id"], [])
            row_dates(rules, part, claim["id"], {})
    except ValidationError as error:
        if error.code != "contract_invalid":
            raise
        return [], [f"rule: {error}"], dropped
    wrong = places(check_example(rules, example, part))
    return wrong, missing_cases(rules, example, part), dropped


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


def _uncovered(
    rules: Rules, claim_id: str, units: Sequence[Mapping[str, Any]], dates: Sequence[tuple[str, str]]
) -> Iterator[str]:
    """Yield the codes and limits of a claim that no row of its cases reaches, by number and never by text."""
    claim = rules.claims[claim_id]

    def rows(table: str) -> Iterator[Mapping[str, str]]:
        return (row for unit in units for row in unit[table])

    for table, name in sorted(set(used_fields(rules, claim_id)).union(dates)):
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
    ranges = {
        (item.table, *bounds)
        for reading in claim.readings
        for _, terms in reading.equations
        for _, term in terms
        for item in (term, *term.times)
        for bounds in item.ranges
    }
    for at, (table, name, minus, low, high) in enumerate(sorted(ranges, key=str), 1):
        sides = set()
        for row in rows(table):
            fields = rules.tables[table].fields
            found_ = [None if row[n] in fields[n].missing else _number(row[n]) for n in (name, minus) if n]
            numbers = [number for number in found_ if number is not None]
            if len(numbers) == len(found_):
                value = numbers[0] - (numbers[1] if minus else 0)
                sides.add((low is None or low <= value) and (high is None or value <= high))
        for side, word in ((True, "inside"), (False, "outside")):
            if side not in sides:
                yield f"no case with a row {word} range filter {at}, on {table}.{name}"
    ends: dict[tuple[str, str, str], list[tuple[Fraction, tuple[str, Any]]]] = {}
    for reading in claim.readings:
        for (table, name), radius in sorted(reading.radius.items()):
            field = rules.tables[table].fields[name]
            if radius != ("constant", Fraction()):
                for end, limit in (("min", field.low), ("max", field.high)):
                    if limit is not None:
                        if field.whole:  # no number of the field lies beyond the whole one inside the limit
                            limit = Fraction((math.ceil if end == "min" else math.floor)(limit))
                        ends.setdefault((table, name, end), []).append((limit, radius))
    for (table, name, end), found in ends.items():
        field = rules.tables[table].fields[name]
        if not any(_near(field, radius, row, name, limit) for row in rows(table) for limit, radius in found):
            yield f"no case with {table}.{name} within its limit of its {end}"


def missing_cases(
    rules: Rules, example: Mapping[str, Any], contract_part: Mapping[str, Any], *, numbers: bool = True
) -> list[str]:
    """Return what the cases of a worked example do not cover: nothing when they are enough.

    Params: as check_example; ask only when compare_rules and check_example find nothing, since what is missing tells
    about the rule. Only cases without a mismatch count.
    Each reading of a "linear" claim needs a case that fits it, and one that contradicts it but fits with every radius
    doubled; any contradiction will do where no radius moves a number, or the example says "no_near_miss" for it. A
    "lab" claim needs a case of verdict SAT and one of UNSAT, two such with the same records and a published number
    one unit of its last printed place apart. Each claim needs every missing code of every field it uses;
    for each code filter every code it names and a text it does not name; for each range filter a row inside and one outside;
    and for each min or max of a field with a radius
    a number within its radius of it. Codes are numbered in sorted order. numbers as in check_example.
    Raises ValidationError as check_example. No side effects.
    """
    _check_shape(example)
    agreed = [
        (at, case)
        for at, case in enumerate(example["cases"])
        if next(_case(rules, contract_part, at, case, numbers), None) is None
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
        columns = date_columns(rules, contract_part, claim_id)
        missing += [
            f"{head}: {line}" for line in _uncovered(rules, claim_id, [case["rows"] for case in own], columns)
        ]
    return missing
