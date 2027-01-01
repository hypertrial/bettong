"""The two statements of the rule, the contract's and the author's, brought into one form and compared.

Pure functions on parsed input: nothing here knows of the ledger or the pipeline. A mismatch or an error names places
with the names the contract has, and never a value of the contract: it reaches a ledger.
"""

import math
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from jsonschema import Draft202012Validator

from bettong.documents import _cited, _common, _named, _spans, rules_of
from bettong.errors import ValidationError
from bettong.rules import Rules, unit_powers, used_fields
from bettong.schemas import load_schema, raise_problems

_REF = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*")
# The part of a path of compile_rules that holds no name the author chose.
_PLACE = re.compile(
    r"\$(?:\.(?:tables|claims|fields|readings|equations|left|right|times|where|key|expect|unit|row_unit|weight"
    r"|radius|uses|unknowns|min|max|keys|count_field|missing|check|is|tested_by)(?![a-z0-9_])|\[[0-9]+\])*"
)
_TEXT = "not stated"  # stands for every text that carries no rule
_NOT_RULE = frozenset(("cites", "exact_because", "date_field", "undated_because"))
_NAMED_KEYS = ("uses", "unknowns", "expect")  # their keys are names, whatever those are
# The keys the example schema names: only these go into the path of a problem, any other key may be data.
_EXAMPLE_KEYS = frozenset(
    "schema author agent_id session_id documents from to copies_confirmed rule tables claims rests_on reading "
    "equations unknowns objections no_near_miss document place text cases id claim unit_ref files name sha256 "
    "origin rows readings verdict outcome left right value low high".split()
)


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
            if field.get("kind") == "number":
                field.setdefault("whole", False)  # null means not stated, so false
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
                unknown.setdefault("whole", False)
    return rules_of(tables, claims)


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
    """Return an equation as one side, scaled, or None when it has no term at all.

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
            if (
                kind == "mean" and rows and not (item.where or item.ranges)
            ):  # over exactly so many rows, a sum divided by them
                kind, coefficient = "sum", coefficient / rows
            where = frozenset(
                (name, None if keep is None else keep - rules.tables[item.table].fields[name].missing, drop)
                for name, keep, drop in item.where
            )
            parts[kind, item.table, item.name, where, item.ranges, item.weight] += 1
        key = frozenset(parts.items())
        found[key] = found.get(key, 0) + coefficient
    found = {key: value for key, value in found.items() if value or key}  # a term times 0 still reads rows
    if not found:
        return None
    if relation == ">=":
        relation, found = "<=", {key: -value for key, value in found.items()}
    top = max(map(abs, found.values())) or 1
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
            found[*here, "tested_by"] = raw[table_id].get("tested_by")
            found[*here, "row_unit"] = raw[table_id].get("row_unit") and unit_powers(
                raw[table_id]["row_unit"]
            )
            names = {name for used, name in cells if used == table_id} | set(table.key)
            if dated:
                date_field = raw[table_id].get("date_field")
                found[*here, "date_field"] = date_field
                if isinstance(date_field, str) and date_field in table.fields:
                    names.add(date_field)
            for name in names:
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
    mine: tuple[Rules, Mapping[str, Any]], other: tuple[Rules, Mapping[str, Any]], tables: list[str]
) -> Iterator[str]:
    """Yield the places at which the author's rule (other) is not the contract's (mine).

    tables are the ids of the author's tables as the example lists them, before those that no claim uses are dropped.
    """
    (ours, our_equations), (theirs, their_equations) = _form(*mine), _form(*other)
    known, listed = _listed(mine[1]), {**_listed(other[1]), ("tables",): list(tables)}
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
            *_differences(
                (mine, contract_part),
                (other, authored),
                [table.get("id") for table in example["rule"]["tables"]],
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
