"""Declared rules: checked once, then applied to one unit's raw text at a time.

This is the one place that reads a source's text into numbers. For a "linear" claim the text of a unit becomes a
Problem of exact numbers, which bettong.linear decides; for a "lab" claim it becomes the values the checker is given.
Anything unclear in the data is UNKNOWN with a reason, never a verdict. Anything unclear in a rule is refused when
it is loaded.
"""

import math
import re
from collections import Counter
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from fractions import Fraction
from functools import lru_cache
from typing import Any

from bettong.canonical import canonical_json_bytes
from bettong.errors import ValidationError
from bettong.exact import format_rational, parse_rational
from bettong.linear import Equation, Extreme, Problem, Value, check_answer, solve_problem
from bettong.schemas import raise_problems, validate_instance
from bettong.solver import Verdict, check_timeout

_KINDS = ("field", "sum", "mean", "min", "max", "count", "unknown", "constant")
# The reasons for UNKNOWN that come from reading values, in the order in which one is reported.
_VALUE_REASONS = (
    "problem_too_large",  # first: reading stops there, so no later reason is looked for
    "missing_value",
    "not_a_number",
    "unlisted_code",
    "decimals_unclear",
    "negative_radius",
    "not_whole",
    "outside_range",
    "nothing_selected",
)
_SOLVER_REASONS = (
    "too_many_splits",
    "number_too_long",
    "solver_gave_up",
    "timeout",
    "certificate_too_large",
)
_MAX_CASES = 1000  # solve_problem's default

# What a rule set may declare. Reading a unit costs in proportion to these, whoever wrote the rules.
_MAX_RULES_BYTES = 1 << 20  # tables and claims as canonical JSON: loading takes in proportion to it
_MAX_READINGS = 16  # in a claim
_MAX_TERMS = 100  # in the equations of a reading, factors aside
_MAX_FACTORS = 8  # in a term
_MAX_KEY_COLUMNS = 8  # of a table
_MAX_NUMBER_CHARS = 200  # of a number written in a rule
_MAX_CONSTANT_BITS = 1024  # of the common denominator of the numbers written in one reading
# Of a sum, and of the common denominator of the numbers read together with their longest numerator: about what
# linear can write (1,000 characters). Sums take time that grows with it.
_MAX_NUMBER_BITS = 3300
_DIGITS = 640  # no setting of the interpreter refuses to read or write an integer of so many digits
_DIGIT_RUN = re.compile("[0-9]+")
# What the keys or the expectation of a record table can say against it, the first one first.
_TABLE_REASONS = (
    "missing_key",
    "not_a_number",
    "not_whole",
    "outside_range",
    "repeated_key",
    "unexpected_records",
)

# What a check will take on. Honest units stay far below each; together they bound the work on a stranger's record.
MAX_DECISION_BYTES = 1 << 20  # one decision as canonical JSON
MAX_CLAIM_ROWS = 100_000  # one unit's rows in all the tables of a claim
# Rows, times the sums and such over them with their weights and filters, twice for wider radii.
_MAX_ROW_WALKS = 500_000
_MAX_PASS_BITS = 150_000_000  # the same passes, times the bits of the longest number that one of them handles
# One unit's cells of number fields, listed or keys, in the tables of a claim. More are not read: a hostile record
# holds enough of them to cost gigabytes and half a minute.
MAX_CLAIM_CELLS = 300_000
_ONE_CELL = ("constant", "unknown", "field")  # the terms that go over no rows
_MAX_CERTIFICATE_BITS = 4000  # the bits of the common denominator of one certificate's numbers
_MAX_CHECK_WORK = 2_000_000  # the units that check_answer counts, over all the certificates of one decision
_EXACT = ("constant", Fraction())
_BARE_UNITS = frozenset({"percent", "ratio", "fraction", "rate", "count", "number"})
# For stripped text. A name ends with \w, so that a long run of spaces can be read in one way only.
_UNIT = re.compile(r"1|([^\W\d_](?:[\w ]*\w)?)\s*(?:\^\s*(-?[0-9]{1,3}))?")
_NUMBER = re.compile(r"[+-]?(?:(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?|[0-9]+/[0-9]+)")
_PLAIN = re.compile(r"[+-]?(?:[0-9]+(?:\.([0-9]+))?|\.([0-9]+))")

_Cell = tuple[str, str]  # table id, field id
_Radius = tuple[
    str, Any
]  # ("constant", Fraction), ("field", field id) or ("printed", decimals, None: "text")
_Data = dict[str, list[Mapping[str, str]]]


@dataclass(frozen=True)
class _Field:
    number: bool
    missing: frozenset[str]
    unit: Counter[str] | None
    whole: bool
    low: Fraction | None
    high: Fraction | None


@dataclass(frozen=True)
class _Table:
    reported: bool
    row_unit: Counter[str] | None  # what one record is, None for a reported table
    key: tuple[str, ...]
    fields: dict[str, _Field]


@dataclass(frozen=True)
class _Term:
    kind: str  # one of _KINDS
    table: str
    name: str  # a field or an unknown
    number: Fraction  # a constant
    where: frozenset[tuple[str, frozenset[str] | None, frozenset[str]]]  # keep None: "present"
    weight: str
    times: tuple["_Term", ...]
    # (field, minus or "", at_least, at_most). Left out of serialized terms when empty, so digests do not move.
    ranges: frozenset[tuple[str, str, Fraction | None, Fraction | None]] = frozenset()


_Terms = tuple[tuple[int, _Term], ...]  # (sign, term)
_ONE = _Term("constant", "", "", Fraction(1), frozenset(), "", ())


@dataclass(frozen=True)
class _Reading:
    id: str
    tables: tuple[str, ...]  # every table whose rows this reading examines
    radius: dict[_Cell, _Radius]
    unknowns: dict[str, Value]
    equations: tuple[tuple[str, _Terms], ...]  # relation, and left minus right
    tests: tuple[tuple[_Terms, ...], ...]  # published values that may have no effect: left - right by each
    assumed_exact: bool


@dataclass(frozen=True)
class _Claim:
    expect: dict[str, tuple[str, Any]]
    readings: tuple[_Reading, ...]  # empty when the lab checks the claim
    tables: tuple[str, ...]  # in declared order
    # In order: what a lab claim lists, or the cells the readings of a linear one use.
    fields: dict[_Cell, None]
    walks: int = 0  # how often, at most, checking a decision goes over the rows


@dataclass(frozen=True)
class Rules:
    """Checked rules, made by compile_rules. Reusable for any number of units, and picklable.

    dates is empty unless bettong.documents.compile_contract filled it: for each dated claim its (table, field) date
    columns and (reading, first day, last day) of each reading, days as ordinals.
    """

    tables: dict[str, _Table]
    claims: dict[str, _Claim]
    dates: dict[str, tuple[tuple[tuple[str, str], ...], tuple[tuple[str, int, int], ...]]] = dataclass_field(
        default_factory=dict
    )

    def claim_tables(self, claim_id: str) -> tuple[str, ...]:
        """Return the ids of the tables a claim uses, reported and record, in declared order.

        Raises ValidationError (claim_unknown). No side effects.
        """
        claim = self.claims.get(claim_id)
        if claim is None:
            raise _not_declared("claim", claim_id, _NAME_A_CLAIM)
        return claim.tables

    def reported_fields(self) -> set[str]:
        """Return "table.field" for every reported field that some claim uses. No side effects."""
        cells: set[_Cell] = set()
        for claim in self.claims.values():
            cells.update(claim.fields, *(reading.radius for reading in claim.readings))
            cells.update(argument for kind, argument in claim.expect.values() if kind == "count_field")
        return {f"{table}.{name}" for table, name in cells if self.tables[table].reported}


@dataclass(frozen=True)
class UnitData:
    """One unit's rows as one claim sees them, and what they forbid. Made by read_unit."""

    rows: dict[str, list[dict[str, Any]]]  # per table of the claim, in key order: {"ref", "values"}
    reported: dict[str, str | None]  # "table.field": value or None, for each reported field the claim lists
    null_fields: frozenset[str]  # record "table.field" and bare field ids without a value in any row
    unavailable: bool  # a number the claim needs is not there
    reason: str  # why the rows cannot be relied on: "" or a data reason of linear claims


# Loading.


def _unique(items: list[dict[str, Any]], path: str, problems: set[str]) -> None:
    counts = Counter(item["id"] for item in items)
    problems.update(f"{path}: id {name!r} is used twice" for name, count in counts.items() if count > 1)


def _dimension(text: str, path: str, problems: set[str]) -> Counter[str] | None:
    """Return the powers of the names in a unit, or None for bad unit text."""
    parts = re.split(r"([*/])", text)
    powers: Counter[str] = Counter()
    for index in range(0, len(parts), 2):
        match = _UNIT.fullmatch(parts[index].strip())
        if match is None or (match[1] or "").lower() in _BARE_UNITS:
            problems.add(f"{path}: not a unit that says of what")
            return None
        if match[1]:
            sign = -1 if index and parts[index - 1] == "/" else 1
            powers[match[1]] += sign * int(match[2] or 1)
    return powers


def _product(first: Counter[str] | None, second: Counter[str] | None) -> Counter[str] | None:
    if first is None or second is None:
        return None
    total = first.copy()
    total.update(second)  # adds negative powers too, which + would drop
    return total


def _limits(raw: dict[str, Any], path: str, problems: set[str]) -> tuple[Fraction | None, Fraction | None]:
    low, high = (parse_rational(raw[name]) if name in raw else None for name in ("min", "max"))
    if low is not None and high is not None:
        if low > high or raw["whole"] and math.ceil(low) > math.floor(high):
            problems.add(f"{path}: no allowed value lies between min and max")
    return low, high


def _table(raw: dict[str, Any], path: str, problems: set[str]) -> _Table:
    _unique(raw["fields"], f"{path}.fields", problems)
    fields = {}
    for index, field in enumerate(raw["fields"]):
        at = f"{path}.fields[{index}]"
        number = field["kind"] == "number"
        unit = _dimension(field["unit"], f"{at}.unit", problems) if number else None
        whole = field.get("whole", False)
        limits = _limits(field, at, problems)
        fields[field["id"]] = _Field(number, frozenset(field["missing"]), unit, whole, *limits)
    reported, key = raw["role"] == "reported", tuple(raw["key"])
    if reported == bool(key):
        problems.add(f"{path}.key: empty for a reported table, and not empty for a record table")
    if len(set(key)) != len(key) or not set(key) <= fields.keys():
        problems.add(f"{path}.key: not distinct fields of the table")
    row_unit = None if reported else _dimension(raw["row_unit"], f"{path}.row_unit", problems)
    if row_unit is not None and not any(row_unit.values()):
        problems.add(f"{path}.row_unit: does not say what one row is")
    return _Table(reported, row_unit, key, fields)


def _content(term: _Term) -> frozenset[tuple[_Term, int]]:
    """Return a term as the things it multiplies, however they were spelled or ordered."""
    return frozenset(Counter((replace(term, times=()), *term.times)).items())


def _reading_content(reading: _Reading) -> tuple[frozenset[Any], ...]:
    equations = Counter(
        (relation, frozenset(Counter((sign, _content(term)) for sign, term in terms).items()))
        for relation, terms in reading.equations
    )
    return tuple(frozenset(part.items()) for part in (reading.radius, reading.unknowns, equations))


def _derivatives(terms: _Terms) -> dict[_Cell, list[tuple[int, _Term]]]:
    """Return, for each published value in terms, what changing it alone changes: each place it stands, taken out."""
    found: dict[_Cell, list[tuple[int, _Term]]] = {}
    for sign, term in terms:
        if term.kind == "field":
            found.setdefault((term.table, term.name), []).append((sign, replace(_ONE, times=term.times)))
        for index, factor in enumerate(term.times):
            if factor.kind == "field":
                rest = replace(term, times=term.times[:index] + term.times[index + 1 :])
                found.setdefault((factor.table, factor.name), []).append((sign, rest))
    return found


def _tests(equations: tuple[tuple[str, _Terms], ...]) -> tuple[tuple[_Terms, ...], ...]:
    """Return, for each published value that the data could leave without effect, its derivatives."""
    by_cell: dict[_Cell, list[_Terms]] = {}
    for _, terms in equations:
        for cell, derivative in _derivatives(terms).items():
            by_cell.setdefault(cell, []).append(tuple(derivative))
    return tuple(
        tuple(derivatives)
        for _, derivatives in sorted(by_cell.items())
        if not any(len(d) == 1 and d[0][1] == _ONE for d in derivatives)  # that one always has an effect
    )


class _ReadingCompiler:
    """Checks one reading against the tables, and notes what its terms need."""

    def __init__(
        self,
        tables: dict[str, _Table],
        expect: dict[str, tuple[str, Any]],
        raw: dict[str, Any],
        path: str,
        problems: set[str],
    ) -> None:
        self.tables, self.expect, self.raw, self.path, self.problems = tables, expect, raw, path, problems
        self.radius: dict[_Cell, _Radius] = {}
        self.explained: set[_Cell] = set()
        self.needed: set[_Cell] = set()
        self.refused: set[_Cell] = set()  # radius fields of another table, already reported
        self.touched: set[str] = set()
        self.unknowns: dict[str, Value] = {}
        self.units: dict[str, Counter[str] | None] = {}
        self.used_unknowns: set[str] = set()

    def compile(self) -> _Reading:
        raw, path = self.raw, self.path
        for name, unknown in raw["unknowns"].items():
            at = f"{path}.unknowns.{name}"
            self.units[name] = _dimension(unknown["unit"], f"{at}.unit", self.problems)
            self.unknowns[name] = Value(*_limits(unknown, at, self.problems), unknown["whole"])
        self.uses()
        equations = tuple(
            self.equation(equation, f"{path}.equations[{index}]")
            for index, equation in enumerate(raw["equations"])
        )
        for table, name in list(self.needed):
            kind, argument = self.radius[table, name]
            if kind == "field" and argument:
                self.need((table, argument), f"{path}.uses.{table}.{name}", exact=True)
        for table in list(self.touched):
            kind, argument = self.expect.get(table, ("", None))
            if kind == "count_field" and argument:
                self.touched.add(argument[0])
                if self.radius.get(argument, _EXACT) != _EXACT:
                    self.problems.add(f"{path}.uses.{argument[0]}.{argument[1]}: a count_field is exact")
        for table, name in self.radius.keys() - self.needed - self.refused:
            self.problems.add(f"{path}.uses.{table}.{name}: nothing needs it")
        for name in self.unknowns.keys() - self.used_unknowns:
            self.problems.add(f"{path}.unknowns.{name}: not used")
        assumed = any(
            self.radius[cell] == _EXACT
            and not self.tables[cell[0]].fields[cell[1]].whole
            and cell not in self.explained
            for cell in self.needed
        )
        tables = tuple(sorted(self.touched))
        return _Reading(raw["id"], tables, self.radius, self.unknowns, equations, _tests(equations), assumed)

    def field(self, ref: str, path: str, *, reported: bool | None, number: bool = True) -> _Cell | None:
        table_id, _, name = ref.partition(".")
        table = self.tables.get(table_id)
        field = table.fields.get(name) if table else None
        if table is None or field is None:
            self.problems.add(f"{path}: unknown field {ref!r}")
        elif reported is not None and table.reported != reported:
            self.problems.add(f"{path}: {ref!r} is not in a {'reported' if reported else 'record'} table")
        elif field.number != number:
            self.problems.add(f"{path}: {ref!r} is not a {'number' if number else 'text'} field")
        else:
            return table_id, name
        return None

    def uses(self) -> None:
        for ref, use in self.raw["uses"].items():
            at = f"{self.path}.uses.{ref}"
            cell = self.field(ref, at, reported=None)
            ((kind, argument),) = use["radius"].items()
            if kind == "constant":
                argument = parse_rational(argument)
            elif kind == "printed":
                argument = None if argument == "text" else argument
            else:
                other = self.field(argument, f"{at}.radius", reported=None)
                argument = ""
                if cell and other and other[0] != cell[0]:
                    self.problems.add(f"{at}.radius: in another table")
                    self.refused.add(other)
                elif cell and other:
                    argument = other[1]
                    fields = self.tables[cell[0]].fields
                    if fields[argument].unit != fields[cell[1]].unit:
                        self.problems.add(f"{at}.radius: not of the same unit")
            if "exact_because" in use and (kind, argument) != _EXACT:
                self.problems.add(f"{at}.exact_because: only with a constant radius of 0")
            if cell:
                self.radius[cell] = (kind, argument)
                if "exact_because" in use:
                    self.explained.add(cell)

    def need(self, cell: _Cell, path: str, *, exact: bool) -> None:
        table, name = cell
        if cell not in self.radius:
            if name not in self.tables[table].key:
                self.problems.add(f"{path}: {table}.{name} is used but not listed in uses")
                return
            self.radius[cell] = _EXACT
        self.needed.add(cell)
        if exact and self.radius[cell] != _EXACT:
            self.problems.add(f"{path}: {table}.{name} must be exact here")

    def equation(self, raw: dict[str, Any], path: str) -> tuple[str, _Terms]:
        left, right = (
            [self.term(term, f"{path}.{side}[{index}]") for index, term in enumerate(raw[side])]
            for side in ("left", "right")
        )
        units = [unit for _, unit in left + right if unit is not None]
        if any(unit != units[0] for unit in units):
            self.problems.add(f"{path}: units differ")
        if not any(t.kind == "field" for term, _ in left + right for t in (term, *term.times)):
            self.problems.add(f"{path}: no reported field")
        if {_content(term) for term, _ in left} & {_content(term) for term, _ in right}:
            self.problems.add(f"{path}: a term stands on both sides")
        return raw["is"], tuple((1, term) for term, _ in left) + tuple((-1, term) for term, _ in right)

    def term(
        self, raw: dict[str, Any], path: str, *, factor: bool = False
    ) -> tuple[_Term, Counter[str] | None]:
        """Return the checked term and its unit, None when that cannot be told."""
        kind = next(kind for kind in _KINDS if kind in raw)
        table, name, number, unit = "", "", Fraction(), None
        if "unit" in raw:
            unit = _dimension(raw["unit"], f"{path}.unit", self.problems)
        if kind == "constant":
            number = parse_rational(raw[kind])
        elif kind == "unknown":
            name = raw[kind]
            if name not in self.unknowns:
                self.problems.add(f"{path}: unknown {name!r} is not declared")
            self.used_unknowns.add(name)
            unit = self.units.get(name)
        elif kind == "count":
            if raw[kind] in self.tables and not self.tables[raw[kind]].reported:
                table = raw[kind]
                unit = self.tables[table].row_unit
            else:
                self.problems.add(f"{path}: {raw[kind]!r} is not a record table")
        elif cell := self.field(raw[kind], path, reported=kind == "field"):
            table, name = cell
            self.need(cell, path, exact=factor)
            unit = self.tables[table].fields[name].unit
        if table:
            self.touched.add(table)
        filters, ranges = [], []
        for index, item in enumerate(raw.get("where", ())):
            at = f"{path}.where[{index}]"
            if "at_least" in item or "at_most" in item:
                ranges.append(self.range(item, table, at))
            else:
                filters.append(self.filter(item, table, at))
        where = frozenset(filters)
        weight = ""
        if "weight" in raw and (cell := self.field(raw["weight"], f"{path}.weight", reported=False)):
            if table and cell[0] != table:
                self.problems.add(f"{path}.weight: in another table")
            self.need(cell, f"{path}.weight", exact=True)
            weight = cell[1]
            unit = _product(unit, self.tables[cell[0]].fields[weight].unit)
        times = []
        for index, item in enumerate(raw.get("times", ())):
            compiled, other = self.term(item, f"{path}.times[{index}]", factor=True)
            times.append(compiled)
            unit = _product(unit, other)
        return _Term(kind, table, name, number, where, weight, tuple(times), frozenset(ranges)), unit

    def filter(
        self, raw: dict[str, Any], table: str, path: str
    ) -> tuple[str, frozenset[str] | None, frozenset[str]]:
        present = "present" in raw
        cell = self.field(raw["field"], path, reported=False, number=present)
        if cell and table and cell[0] != table:
            self.problems.add(f"{path}: in another table than its term")
        name = cell[1] if cell else ""
        if present:
            return name, None, frozenset()
        keep, drop = frozenset(raw["keep"]), frozenset(raw.get("drop", ()))
        if keep & drop:
            self.problems.add(f"{path}: keep and drop must not overlap")
        missing = self.tables[cell[0]].fields[name].missing if cell else frozenset()
        return name, keep, drop - missing  # a missing code is no value, so it cannot drop a row

    def range(
        self, raw: dict[str, Any], table: str, path: str
    ) -> tuple[str, str, Fraction | None, Fraction | None]:
        cells = []
        for ref in (raw["field"], raw.get("minus")):
            cell = None if ref is None else self.field(ref, path, reported=False)
            if cell and table and cell[0] != table:
                self.problems.add(f"{path}: in another table than its term")
            elif cell:
                self.need(cell, path, exact=True)
            cells.append(cell)
        first, other = cells
        if (
            first
            and other
            and self.tables[first[0]].fields[first[1]].unit != self.tables[other[0]].fields[other[1]].unit
        ):
            self.problems.add(f"{path}.minus: not of the same unit")
        low, high = (parse_rational(raw[end]) if end in raw else None for end in ("at_least", "at_most"))
        if low is not None and high is not None and low > high:
            self.problems.add(f"{path}: at_least is more than at_most")
        return first[1] if first else "", other[1] if other else "", low, high


def _expectation(
    tables: dict[str, _Table], table_id: str, raw: dict[str, Any], path: str, problems: set[str]
) -> tuple[str, Any]:
    ((kind, argument),) = raw.items()
    if kind == "keys":
        keys = [tuple(key) for key in argument]
        table = tables.get(table_id)
        if table and any(len(key) != len(table.key) for key in keys):
            problems.add(f"{path}.keys: wrong number of parts")
        if len(set(keys)) != len(keys):
            problems.add(f"{path}.keys: a key is repeated")
        return kind, frozenset(keys)
    if kind == "count_field":
        source, _, name = argument.partition(".")
        field = tables[source].fields.get(name) if source in tables and tables[source].reported else None
        if field is None or not field.number or not field.whole:
            problems.add(f"{path}.count_field: not a whole number field of a reported table")
            return kind, None
        if table_id in tables and field.unit != tables[table_id].row_unit:
            problems.add(f"{path}.count_field: its unit is not the table's row_unit")
        return kind, (source, name)
    return kind, argument


def _lab_claim(tables: dict[str, _Table], raw: dict[str, Any], path: str, problems: set[str]) -> _Claim:
    cells: dict[_Cell, None] = {}
    for index, ref in enumerate(raw["fields"]):
        table_id, _, name = ref.partition(".")
        if table_id not in tables or name not in tables[table_id].fields:
            problems.add(f"{path}.fields[{index}]: unknown field {ref!r}")
        elif (table_id, name) in cells:
            problems.add(f"{path}.fields[{index}]: {ref!r} is listed twice")
        else:
            cells[table_id, name] = None
    if not any(tables[table].reported and tables[table].fields[name].number for table, name in cells):
        problems.add(f"{path}.fields: no number field of a reported table")
    used = {table for table, _ in cells}
    return _Claim({}, (), tuple(table for table in tables if table in used), cells)


def _over_caps(tables: list[dict[str, Any]], claims: list[dict[str, Any]]) -> set[str]:
    """Return where rules of a valid shape declare more than the caps allow."""
    problems: set[str] = set()

    def numbers(where: str, holder: dict[str, Any], *names: str) -> None:
        if any(len(holder.get(name, "")) > _MAX_NUMBER_CHARS for name in names):
            problems.add(f"{where}: a number of more than {_MAX_NUMBER_CHARS} characters")

    for index, table in enumerate(tables):
        at = f"$.tables[{index}]: table {table['id']!r}"
        if len(table["key"]) > _MAX_KEY_COLUMNS:
            problems.add(f"{at}: more than {_MAX_KEY_COLUMNS} key columns")
        for field in table["fields"]:
            numbers(f"{at}, field {field['id']!r}", field, "min", "max")
    for index, claim in enumerate(claims):
        readings = claim.get("readings", ())
        if len(readings) > _MAX_READINGS:
            problems.add(f"$.claims[{index}]: claim {claim['id']!r}: more than {_MAX_READINGS} readings")
        for number, reading in enumerate(readings):
            at = f"$.claims[{index}].readings[{number}]: claim {claim['id']!r}, reading {reading['id']!r}"
            terms = [
                term for equation in reading["equations"] for term in (*equation["left"], *equation["right"])
            ]
            if len(terms) > _MAX_TERMS:
                problems.add(f"{at}: more than {_MAX_TERMS} terms")
            if any(len(term.get("times", ())) > _MAX_FACTORS for term in terms):
                problems.add(f"{at}: more than {_MAX_FACTORS} factors in a term")
            written = [item for term in terms for item in (term, *term.get("times", ()))]
            written += [use["radius"] for use in reading["uses"].values()]
            for item in written:
                numbers(at, item, "constant")
                for rule in item.get("where", ()):
                    numbers(at, rule, "at_least", "at_most")
            for unknown in reading["unknowns"].values():
                numbers(at, unknown, "min", "max")
            common = 1
            for text in {item.get("constant", "0") for item in written}:
                if len(text) <= _MAX_NUMBER_CHARS and common.bit_length() <= _MAX_CONSTANT_BITS:
                    common = math.lcm(common, parse_rational(text).denominator)
            if common.bit_length() > _MAX_CONSTANT_BITS:
                problems.add(
                    f"{at}: its constants have a common denominator of more than {_MAX_CONSTANT_BITS} bits"
                )
    return problems


def _claim(tables: dict[str, _Table], raw: dict[str, Any], path: str, problems: set[str]) -> _Claim:
    if raw["check"] == "lab":
        return _lab_claim(tables, raw, path, problems)
    expect = {
        table: _expectation(tables, table, entry, f"{path}.expect.{table}", problems)
        for table, entry in raw["expect"].items()
    }
    _unique(raw["readings"], f"{path}.readings", problems)
    readings = tuple(
        _ReadingCompiler(tables, expect, reading, f"{path}.readings[{index}]", problems).compile()
        for index, reading in enumerate(raw["readings"])
    )
    if len({_reading_content(reading) for reading in readings}) != len(readings):
        problems.add(f"{path}.readings: two readings have the same content")
    used = {table for reading in readings for table in reading.tables if not tables[table].reported}
    problems.update(f"{path}.expect: nothing for table {table!r}" for table in used - expect.keys())
    problems.update(f"{path}.expect.{table}: the claim does not use it" for table in expect.keys() - used)
    touched = {table for reading in readings for table in reading.tables}
    walked = [
        term
        for reading in readings
        for terms in (
            *(terms for _, terms in reading.equations),
            *(d for test in reading.tests for d in test),
        )
        for _, term in terms
    ]
    items = [item for term in walked for item in (term, *term.times) if item.kind not in _ONE_CELL]
    walks = 2 * sum(
        1 + bool(item.weight) + len(item.where) + len(item.ranges) for item in items
    )  # twice: wider radii
    cells = {cell for reading in readings for cell in reading.radius}
    cells.update(argument for kind, argument in expect.values() if kind == "count_field" and argument)
    used_tables = tuple(table for table in tables if table in touched)
    return _Claim(expect, readings, used_tables, dict.fromkeys(sorted(cells)), walks)


def compile_rules(tables: list[dict[str, Any]], claims: list[dict[str, Any]]) -> Rules:
    """Check the declared tables and claims once, and return them ready to apply to any number of units.

    A table that no claim uses is a problem, as is a "lab" claim without a number field of a reported table. Caps:
    16 readings in a claim, 100 terms in a reading, 8 factors in a term, 8 key columns in a table, 200 characters in
    a number written in a rule, 1024 bits for the common denominator of those written in one reading, and 1 MiB of
    canonical JSON for the tables and claims together.
    Raises ValidationError: schema_invalid when the rules break the rules schema, else rules_invalid, listing each
    problem by its path, at most 20; rules over a cap are refused with only the caps listed. A table's "tested_by" that
    does not hold up is tested_by_not_record, tested_by_claim, tested_by_self, tested_by_reported, tested_by_fields,
    tested_by_filtered, tested_by_unpinned or tested_by_unsupported (a "lab" claim uses the table). No side effects.
    """
    try:
        size = len(canonical_json_bytes([tables, claims]))
    except ValidationError:  # not JSON: the schema says what is wrong
        size = 0
    if size > _MAX_RULES_BYTES:  # first: the checks below take in proportion to the size
        over = [f"$: the tables and claims take more than {_MAX_RULES_BYTES} bytes"]
        raise_problems("rule set", over, code="rules_invalid", next_action="Declare less in one rule set.")
    validate_instance("rules", {"schema": "bettong.rules/2", "tables": tables, "claims": claims})
    problems = _over_caps(tables, claims)  # first: nothing larger than the caps is compiled
    raise_problems("rule set", problems, code="rules_invalid", next_action="Correct the listed rules.")
    _unique(tables, "$.tables", problems)
    _unique(claims, "$.claims", problems)
    compiled = {
        table["id"]: _table(table, f"$.tables[{index}]", problems) for index, table in enumerate(tables)
    }
    by_claim = {
        claim["id"]: _claim(compiled, claim, f"$.claims[{index}]", problems)
        for index, claim in enumerate(claims)
    }
    used = {table for claim in by_claim.values() for table in claim.tables}
    problems.update(
        f"$.tables[{index}]: no claim uses it"
        for index, table in enumerate(tables)
        if table["id"] not in used
    )
    raise_problems("rule set", problems, code="rules_invalid", next_action="Correct the listed rules.")
    rules = Rules(compiled, by_claim)
    _check_tested_by(tables, rules)
    return rules


def _check_tested_by(tables: list[dict[str, Any]], rules: Rules) -> None:
    """Refuse a "tested_by" link unless its member claim pins, in every reading, each number of the joined table
    that any claim uses (a "lab" member: lists it among its fields), and every claim that uses that table is "linear", reads it in every reading with no
    tolerance on its numbers, and picks none of its rows by a code or a number.
    """

    def refuse(code: str, message: str) -> ValidationError:
        return ValidationError(message, code=code, next_action='Correct "tested_by" or the claim it names.')

    for index, raw in enumerate(tables):
        if "tested_by" not in raw:
            continue
        at, name, table = f"$.tables[{index}].tested_by", raw["id"], rules.tables[raw["id"]]
        if table.reported:
            raise refuse("tested_by_not_record", f"{at}: only a record table may be tested by a claim")
        member = rules.claims.get(raw["tested_by"])
        if member is None:
            raise refuse("tested_by_claim", f"{at}: no claim has this id")
        if name in member.tables:
            raise refuse("tested_by_self", f"{at}: the named claim uses this table itself")
        reported = [other for other in member.tables if rules.tables[other].reported]
        if len(reported) != 1:
            raise refuse("tested_by_reported", f"{at}: the named claim must use exactly one reported table")
        if rules.tables[reported[0]].fields != table.fields:
            raise refuse(
                "tested_by_fields",
                f"{at}: the fields differ from those of {reported[0]!r} in id, kind, unit, whole, min, max "
                "or missing",
            )
        totals = [claim for claim in rules.claims.values() if name in claim.tables]
        if any(not claim.readings for claim in totals):
            raise refuse("tested_by_unsupported", f'{at}: a "lab" claim uses the table')
        if any(
            item.table == name and (item.ranges or any(keep is not None for _, keep, _ in item.where))
            for claim in rules.claims.values()
            for reading in claim.readings
            for _, terms in reading.equations
            for _, term in terms
            for item in (term, *term.times)
        ):
            raise refuse("tested_by_filtered", f"{at}: a claim picks rows of the table by a code or a number")
        used = tested_numbers(rules, name)
        if not member.readings and (
            unpinned := sorted(f for f in used if (reported[0], f) not in member.fields)
        ):
            raise refuse(
                "tested_by_unpinned",
                f'{at}: the checker of the "lab" claim is not given {", ".join(unpinned)}',
            )
        for reading in member.readings:
            if unpinned := sorted(used - _pinned(reading)):
                raise refuse(
                    "tested_by_unpinned",
                    f"{at}: reading {reading.id!r} of the named claim does not pin {', '.join(unpinned)}",
                )
        for reading in (reading for claim in totals for reading in claim.readings):
            loose = any(cell[0] == name and radius != _EXACT for cell, radius in reading.radius.items())
            if name not in reading.tables or loose:
                raise refuse(
                    "tested_by_unpinned",
                    f"{at}: reading {reading.id!r} of a total leaves the table out, or a tolerance on it",
                )


def tested_numbers(rules: Rules, table: str) -> set[str]:
    """Return the number fields of a table that any claim uses. No errors for a table of rules, no side effects."""
    return {
        name
        for claim_id, claim in rules.claims.items()
        if table in claim.tables
        for other, name in used_fields(rules, claim_id)
        if other == table and rules.tables[table].fields[name].number
    }


def _pinned(reading: _Reading) -> set[str]:
    """Return the published fields that a reading pins: read without tolerance, in an "=" equation that holds no
    other published value and no unknown, multiplied by nothing but constants other than zero. A tolerance on the
    record data of that equation is not checked here: it is trusted, as for any claim.
    """
    pinned = set()
    for relation, terms in reading.equations:
        items = [(term, item) for _, term in terms for item in (term, *term.times)]
        published = [(term, item) for term, item in items if item.kind == "field"]
        if relation != "=" or len(published) != 1 or any(item.kind == "unknown" for _, item in items):
            continue
        ((term, found),) = published
        others = [item for item in (term, *term.times) if item is not found]
        if reading.radius[found.table, found.name] == _EXACT and all(
            item.kind == "constant" and item.number for item in others
        ):
            pinned.add(found.name)
    return pinned


# Reading one unit.


def _parse(text: str) -> Fraction | None:
    """Return the exact value of a number as written in the data, or None when text is not a number.

    A text with more than 640 digits in a row is not one, nor a number whose numerator or denominator has more, or
    whose lowest terms take more than 1000 characters. The interpreter's digit limit changes none of this.
    """
    if len(text) > 1000:
        return None
    # Only short texts are remembered, so that the memory stays small.
    return _parsed(text) if len(text) <= 100 else _value_of(text)


def _value_of(text: str) -> Fraction | None:
    if not _NUMBER.fullmatch(text):
        return None
    if len(text) > _DIGITS and max(map(len, _DIGIT_RUN.findall(text))) > _DIGITS:  # before any int() of it
        return None
    try:
        number = Fraction(text)
    except ZeroDivisionError:
        return None
    # Asked before str(), which a lowered digit limit also stops.
    if max(abs(number.numerator), number.denominator) >= 10**_DIGITS:
        return None
    return number if len(str(number)) <= 1000 else None


_parsed = lru_cache(maxsize=1 << 14)(_value_of)


def _half_unit(text: str, declared: int | None) -> Fraction | None:
    """Return half a unit of the last printed place, or None when the number of decimals is unclear."""
    match = _PLAIN.fullmatch(text)
    if match is None:
        return None
    places = len(match[1] or match[2] or "")
    # Counted from the text, a whole number ending in 0 may have been rounded to tens.
    unclear = places == 0 and text.endswith("0") if declared is None else places != declared
    return None if unclear else Fraction(1, 2 * 10**places)


def _cut(field: _Field, low: Fraction, high: Fraction) -> tuple[Fraction, Fraction]:
    """Return the interval cut to the field's min and max. It is empty (low > high) when it misses them."""
    return (
        low if field.low is None else max(low, field.low),
        high if field.high is None else min(high, field.high),
    )


def _limit_reason(field: _Field, number: Fraction, radius: Fraction) -> str:
    """Return why the field allows no value within radius of number, or ""."""
    if field.low is None and field.high is None and not field.whole:
        return ""  # nothing to break, and radius is not negative
    low, high = _cut(field, number - radius, number + radius)
    if field.whole and math.ceil(number - radius) > math.floor(number + radius):
        return "not_whole"
    if low > high or field.whole and math.ceil(low) > math.floor(high):
        return "outside_range"
    return ""


def _checked_rows(rules: Rules, rows: Mapping[str, Sequence[Mapping[str, str]]]) -> _Data:
    """Return every table's rows, in the order given. Raises ValidationError (rows_invalid)."""

    def valid(record: object, table: _Table) -> bool:
        return (
            isinstance(record, Mapping)
            and record.keys() == table.fields.keys()
            and all(isinstance(text, str) for text in record.values())
        )

    data: _Data = {}
    if isinstance(rows, Mapping) and all(table in rules.tables for table in rows):
        for table_id, table in rules.tables.items():
            records = rows.get(table_id, ())
            if not (isinstance(records, Sequence) and all(valid(record, table) for record in records)):
                break
            data[table_id] = list(records)
        else:
            return data
    raise ValidationError(
        "the rows do not have the declared tables and fields, all as text",
        code="rows_invalid",
        next_action="Give, for each declared table, a list of rows holding every declared field as a string.",
    )


def _sorted_rows(rules: Rules, rows: Mapping[str, Sequence[Mapping[str, str]]]) -> _Data:
    """Return _checked_rows with records in key order."""
    return {
        table: sorted(records, key=lambda record: [record[name] for name in rules.tables[table].key])
        for table, records in _checked_rows(rules, rows).items()
    }


def _as_expected(rules: Rules, data: _Data, expect: tuple[str, Any], keys: list[tuple[str, ...]]) -> bool:
    kind, argument = expect
    if kind == "keys":
        return set(keys) == argument
    if kind == "count":
        return len(keys) == argument
    if kind == "count_field":
        table, name = argument
        field, text = rules.tables[table].fields[name], data[table][0][name]
        number = None if text in field.missing else _parse(text)
        if number is None:
            return False
        low, high = _cut(field, number, number)
        return low <= high and number == len(keys)
    return True  # unstated


def _reported_reason(rules: Rules, tables: tuple[str, ...], data: _Data) -> str:
    """Return why a reported table among tables does not have exactly one row, or ""."""
    reported = [table for table in tables if rules.tables[table].reported]
    if any(not data[table] for table in reported):
        return "no_row"
    return "repeated_row" if any(len(data[table]) > 1 for table in reported) else ""


def _record_keys(rules: Rules, tables: tuple[str, ...], data: _Data) -> dict[str, list[tuple[str, ...]]]:
    """Return the keys of the rows of each record table among tables."""
    return {
        table: [tuple(record[name] for name in rules.tables[table].key) for record in data[table]]
        for table in tables
        if not rules.tables[table].reported
    }


def _key_reason(rules: Rules, keys: dict[str, list[tuple[str, ...]]]) -> str:
    """Return why the keys cannot tell the rows of their tables apart, or break their limits, or "".

    The parts of number fields are compared by value.
    """
    tables = [
        [
            (rules.tables[table].fields[name], [key[at] for key in found])
            for at, name in enumerate(rules.tables[table].key)
        ]
        for table, found in keys.items()
    ]
    if any(not field.missing.isdisjoint(parts) for columns in tables for field, parts in columns):
        return "missing_key"
    # Each part of a number field is read here once, for all that is asked of it.
    read = [
        [(field, [_parse(part) for part in parts] if field.number else parts) for field, parts in columns]
        for columns in tables
    ]
    numbers: list[tuple[_Field, Any]] = [
        (field, value) for columns in read for field, values in columns if field.number for value in values
    ]
    if any(number is None for _, number in numbers):
        return "not_a_number"
    broken = {_limit_reason(field, number, Fraction()) for field, number in numbers}
    if broken - {""}:
        return min(broken - {""}, key=_VALUE_REASONS.index)
    for found, columns in zip(keys.values(), read, strict=True):
        # A value is held as its text: a stranger can choose numbers whose hashes all collide, not texts.
        if len(set(zip(*(map(str, values) for _, values in columns), strict=True))) != len(found):
            return "repeated_key"
    return ""


def _shape(rules: Rules, claim: _Claim, reading: _Reading, data: _Data, seen: dict[str, str]) -> str:
    """Return why the rows a reading needs are not as declared, or "" when they are.

    seen keeps what is wrong with each record table, so that its keys are read once for all readings of a claim.
    """
    if reason := _reported_reason(rules, reading.tables, data):
        return reason
    records = [table for table in reading.tables if not rules.tables[table].reported]
    if not all(data[table] for table in records):
        return "no_records"
    for table in records:
        if table not in seen:
            keys = _record_keys(rules, (table,), data)
            expected = _key_reason(rules, keys) or _as_expected(rules, data, claim.expect[table], keys[table])
            seen[table] = "" if expected is True else expected or "unexpected_records"
    return min((seen[table] for table in records if seen[table]), key=_TABLE_REASONS.index, default="")


def solver_work(decision: Mapping[str, Any]) -> tuple[int, bool]:
    """Return how many problems of a decision of decide went to the solver, and whether one of them timed out."""
    parts = [part for entry in decision["readings"] for part in (entry, entry["wider"]) if part]
    calls = sum(
        part["certificate"] is not None or part["reason"] in (*_SOLVER_REASONS, "too_many_cases")
        for part in parts
    )
    return calls, any(part["reason"] == "timeout" for part in parts)


# What a lab claim's checker is given.


def _entry(field: _Field, text: str) -> dict[str, str | None]:
    """Read one text: a declared missing code, a text that is no number, or a value."""
    if text in field.missing:
        return {"raw": text, "value": None, "status": "missing", "reason": "missing_value"}
    if not field.number:
        return {"raw": text, "value": text, "status": "ok", "reason": ""}
    number = _parse(text)
    if number is None:
        return {"raw": text, "value": None, "status": "invalid", "reason": "not_a_number"}
    return {"raw": text, "value": format_rational(number), "status": "ok", "reason": ""}


def missing_cell(field: _Field, text: str) -> bool:
    """Return whether a cell is missing or invalid under its declared field."""
    return _entry(field, text)["status"] != "ok"


def _wanted(rules: Rules, claim: _Claim) -> dict[str, list[str]]:
    """Return by table the fields that are read for a claim: the listed ones and the keys, in declared order."""
    listed = set(claim.fields)  # a claim may list tens of thousands
    return {
        table_id: [
            name
            for name in rules.tables[table_id].fields
            if name in rules.tables[table_id].key or (table_id, name) in listed
        ]
        for table_id in claim.tables
    }


def claim_cells(rules: Rules, claim_id: str, rows: Mapping[str, int]) -> int:
    """Return the cells of number fields that read_unit reads for a declared claim, given each table's number of
    rows. More than MAX_CLAIM_CELLS are refused there.
    """
    return sum(
        rows.get(table_id, 0) * sum(rules.tables[table_id].fields[name].number for name in names)
        for table_id, names in _wanted(rules, rules.claims[claim_id]).items()
    )


def _range_only(claim: _Claim) -> set[_Cell]:
    """Return the cells of a linear claim that only a range reads: in the rows the other filters pass."""
    ranged: set[_Cell] = set()
    other: set[_Cell] = set()
    for reading in claim.readings:
        other.update(
            (table, argument) for (table, _), (kind, argument) in reading.radius.items() if kind == "field"
        )
        for _, terms in reading.equations:
            for _, term in terms:
                for item in (term, *term.times):
                    other.update((item.table, name) for name in (item.name, item.weight) if name)
                    ranged.update((item.table, name) for bounds in item.ranges for name in bounds[:2] if name)
    return ranged - other


def read_unit(
    rules: Rules, claim_id: str, rows: Mapping[str, Sequence[Mapping[str, Any]]], *, entries: bool = True
) -> UnitData:
    """Read one unit's text rows for one claim.

    Params: rows maps table ids to rows {"ref", "values"}, where values holds every declared field of the table
    as text; their order does not matter, and tables of other claims are ignored.

    The fields of a "lab" claim are those it lists; those of a "linear" claim are the cells its readings use, and
    its count fields. Returns the rows of the claim's tables, holding those fields and the keys, each as {"raw", "value",
    "status", "reason"}: status "missing" (a declared code, value None), "invalid" (a number field whose text is
    no number, value None) or "ok" (a rational in lowest terms, or the text of a text field). Also the published
    values, and what the rows forbid. A reported value is None unless its table has exactly one row with it.
    unavailable: a listed reported number is not ok in every row or has no row, a listed record number is ok in no
    row (not one that only a range filter reads), or a record table has no row. reason: a reported table without exactly one row, keys that do not tell
    rows apart, or a listed number that breaks its field's whole, min or max.

    With entries False, only what judges a record is read: rows is {} and null_fields empty, and the other
    values are the same, in much less memory.

    Raises ValidationError (claim_unknown, rows_invalid, and unit_too_large for more than MAX_CLAIM_CELLS
    number cells, before any is read). No side effects.
    """
    claim = rules.claims.get(claim_id)
    if claim is None:
        raise _not_declared("claim", claim_id, _NAME_A_CLAIM)
    wrapped = isinstance(rows, Mapping) and all(
        isinstance(records, Sequence)
        and all(
            isinstance(record, Mapping)
            and record.keys() == {"ref", "values"}
            and isinstance(record["ref"], str)
            and record["ref"]
            for record in records
        )
        for records in rows.values()
    )
    values = (
        {table: [record["values"] for record in records] for table, records in rows.items()}
        if wrapped
        else {}
    )
    data = _checked_rows(rules, values if wrapped else None)  # type: ignore[arg-type]  # None is refused

    if claim_cells(rules, claim_id, {table: len(found) for table, found in data.items()}) > MAX_CLAIM_CELLS:
        raise ValidationError(
            f"the unit holds more than {MAX_CLAIM_CELLS} number cells for the claim",
            code="unit_too_large",
            next_action="Have the reader name smaller units.",
        )
    wanted = _wanted(rules, claim)
    read: dict[str, list[dict[str, Any]]] = {}
    for table_id in claim.tables if entries else ():
        table = rules.tables[table_id]
        ordered = sorted(
            rows.get(table_id, ()),
            key=lambda row: (
                [row["values"][name] for name in table.key],
                row["ref"],
                [row["values"][name] for name in table.fields],
            ),
        )
        read[table_id] = [
            {
                "ref": row["ref"],
                "values": {
                    name: _entry(table.fields[name], row["values"][name]) for name in wanted[table_id]
                },
            }
            for row in ordered
        ]

    records = [table for table in claim.tables if not rules.tables[table].reported]
    unavailable = any(not data[table] for table in records)
    reported: dict[str, str | None] = {}
    broken: set[str] = set()
    filtering = _range_only(claim)
    for table_id, name in claim.fields:
        field = rules.tables[table_id].fields[name]
        published = rules.tables[table_id].reported
        limited = field.number and (field.low is not None or field.high is not None or field.whole)
        every, some = True, False
        for record in data[table_id]:
            text = record[name]
            value: object = None
            if text not in field.missing:
                value = _parse(text) if field.number else text
            every, some = every and value is not None, some or value is not None
            if limited:
                if value is not None:
                    broken.add(_limit_reason(field, value, Fraction()))  # type: ignore[arg-type]
            elif some and not published:
                break  # nothing that is left to read says more
        ok = bool(data[table_id]) and every if published else some
        if published:
            single = ok and len(data[table_id]) == 1
            reported[f"{table_id}.{name}"] = (
                _entry(field, data[table_id][0][name])["value"] if single else None
            )
        if field.number and (table_id, name) not in filtering:
            unavailable = unavailable or not ok

    cells = {(table, name) for table in records if entries for name in wanted[table]}
    null = {
        (table, name)
        for table, name in cells
        if all(row["values"][name]["value"] is None for row in read[table])
    }
    bare = {name for _, name in null} - {name for _, name in cells - null}
    null_fields = frozenset(bare | {f"{table}.{name}" for table, name in null})
    reason = (
        _reported_reason(rules, claim.tables, data)
        or _key_reason(rules, _record_keys(rules, claim.tables, data))
        or min(broken - {""}, key=_VALUE_REASONS.index, default="")
    )
    return UnitData(read, reported, null_fields, unavailable, reason)


class _Numbers:
    """One reading over one unit: reads the text its terms ask for, and collects values, extremes and reasons.

    A value read is a Fraction when exact, else the number of its Value, and None when a reason was added.
    With sums, problem() leaves out of each constant the counts and sums that lean/ can work out from the rows,
    and appends to sums their (factor, term), one list for each equation.
    """

    def __init__(
        self,
        rules: Rules,
        reading: _Reading,
        data: _Data,
        widen: int,
        passes: int,
        sums: list[list[tuple[Fraction, _Term]]] | None = None,
    ) -> None:
        self.sums = sums
        self.part: tuple[Fraction, _Term] | None = None  # of the last term read
        self.tables, self.reading, self.data, self.widen = rules.tables, reading, data, widen
        self.common, self.longest, self.passes = 1, 0, passes  # passes: all that a decision makes over rows
        self.reasons: set[str] = set()
        self.values: list[Value] = []
        self.extremes: dict[tuple[str, tuple[int, ...]], int] = {}
        self.cells: dict[tuple[str, str, int], int | Fraction | None] = {}
        self.unknowns: dict[str, int] = {}

    def form(
        self, terms: _Terms, parts: list[tuple[Fraction, _Term]] | None = None
    ) -> tuple[dict[int, Fraction], dict[int, Fraction], Fraction]:
        """Return the sum of terms: the factors of values, those of extremes, and the constant.

        With parts, the counts and sums that are sent as rows are appended to it and left out of the constant.
        """
        values: dict[int, Fraction] = {}
        extremes: dict[int, Fraction] = {}
        constant, sent = Fraction(), Fraction()
        for sign, term in terms:
            added = self.term(term, sign, values, extremes)
            constant = self.bounded(constant + added)  # of all of them, so that the limits are the same
            if parts is not None and self.part is not None:
                parts.append(self.part)
                sent += added
        return values, extremes, constant - sent

    def bounded(self, number: Fraction) -> Fraction:
        """Return number, and note problem_too_large when it is too long to go on with."""
        if max(number.numerator.bit_length(), number.denominator.bit_length()) > _MAX_NUMBER_BITS:
            self.reasons.add("problem_too_large")
        return number

    def too_slow(self, bits: int) -> bool:
        """Return True, and note problem_too_large, when every pass over rows cannot be that many bits long."""
        if bits * self.passes <= _MAX_PASS_BITS:
            return False
        self.reasons.add("problem_too_large")
        return True

    def problem(self) -> Problem | str:
        equations = []
        for relation, terms in self.reading.equations:
            parts: list[tuple[Fraction, _Term]] | None = None
            if self.sums is not None:
                parts = []
                self.sums.append(parts)
            values, extremes, constant = self.form(terms, parts)
            equations.append(Equation(relation, tuple(values.items()), tuple(extremes.items()), constant))
        if self.reasons:
            return min(self.reasons, key=_VALUE_REASONS.index)
        found = tuple(Extreme(kind, members) for kind, members in self.extremes)
        return Problem(tuple(self.values), found, tuple(equations))

    def tested(self) -> bool:
        """Return whether every published value in the equations has an effect in one. Call after problem()."""

        def effect(derivative: _Terms) -> bool:
            values, extremes, constant = self.form(derivative)
            return bool(constant or any(values.values()) or any(extremes.values()))

        return all(any(map(effect, derivatives)) for derivatives in self.reading.tests)

    def term(
        self, term: _Term, sign: int, values: dict[int, Fraction], extremes: dict[int, Fraction]
    ) -> Fraction:
        """Add sign * term to the factors of values and extremes, and return what it adds to the constant."""
        if "problem_too_large" in self.reasons:  # nothing more is worked out, so no number grows any longer
            return Fraction()
        scale = Fraction(sign)
        for factor in term.times:
            scale = self.bounded(scale * self.term(factor, 1, {}, {}))  # exact, so all of it is constant
        self.part = None  # set below for what lean/ works out; after the factors, which are not sent
        kind = term.kind
        if kind == "constant":
            return scale * term.number
        if kind == "unknown":
            index = self.unknowns.setdefault(term.name, len(self.values))
            if index == len(self.values):
                self.values.append(self.reading.unknowns[term.name])
            values[index] = self.bounded(values.get(index, Fraction()) + scale)
            return Fraction()
        if kind == "field":
            cells = [self.read(term.table, term.name, 0)]
        else:
            chosen = self.select(term)
            if kind == "count":
                if self.sums is not None:
                    self.part = scale, term
                return scale * len(chosen)
            if not chosen:
                self.reasons.add("nothing_selected")
                return Fraction()
            cells = [self.read(term.table, term.name, row) for row in chosen]
        if kind in ("min", "max") and len(cells) > 1:  # over one row, it is that row's value
            exact = [cell for cell in cells if isinstance(cell, Fraction)]
            if len(exact) == len(cells):
                return scale * (max(exact) if kind == "max" else min(exact))
            members = tuple(sorted(cell for cell in cells if type(cell) is int))
            if len(members) == len(cells):
                index = self.extremes.setdefault((kind, members), len(self.extremes))
                extremes[index] = self.bounded(extremes.get(index, Fraction()) + scale)
            return Fraction()
        if kind == "mean":
            scale /= len(cells)
        weights: list[int | Fraction | None] = [Fraction(1)] * len(cells)
        if term.weight:
            weights = [self.read(term.table, term.weight, row) for row in chosen]
        length = scale.numerator.bit_length() + scale.denominator.bit_length()
        if kind != "field" and self.too_slow(self.common.bit_length() + self.longest + length):
            return Fraction()
        total = Fraction()  # of the exact cells: added up first, and multiplied by scale once
        for cell, weight in zip(cells, weights, strict=True):
            if cell is None or not isinstance(weight, Fraction):
                continue
            if isinstance(cell, Fraction):
                total = self.bounded(total + (weight * cell if term.weight else cell))
            else:
                factor_of = scale * weight if term.weight else scale
                values[cell] = self.bounded(values[cell] + factor_of if cell in values else factor_of)
        if kind == "sum" and not term.weight and self.sums is not None:
            if all(isinstance(cell, Fraction) for cell in cells):
                self.part = scale, term
        return scale * total

    def select(self, term: _Term) -> list[int]:
        """Return the rows that pass every filter. A dropped row is examined no further, and ranges are read only
        in rows that the code filters pass, so order is free.
        """
        fields = self.tables[term.table].fields
        chosen = []
        for row, record in enumerate(self.data[term.table]):
            if any(record[name] in drop for name, _, drop in term.where):
                continue
            passes = True
            for name, keep, _ in term.where:
                text = record[name]
                if text in fields[name].missing:
                    passes = False
                    if keep is not None:
                        self.reasons.add("missing_value")
                elif keep is None:
                    if _parse(text) is None:
                        self.reasons.add("not_a_number")
                        passes = False
                elif text not in keep:
                    passes = False
                    self.reasons.add("unlisted_code")
            if passes and term.ranges:
                # every range of the row is read, whatever the others say
                passes = all([self.within(term.table, row, *bounds) for bounds in term.ranges])
            if passes:
                chosen.append(row)
        return chosen

    def within(
        self, table: str, row: int, name: str, minus: str, low: Fraction | None, high: Fraction | None
    ) -> bool:
        """Return whether a row's exact value, less that of minus, lies within the bounds, ends included."""
        value = self.read(table, name, row)
        other = self.read(table, minus, row) if minus else Fraction()
        if not isinstance(value, Fraction) or not isinstance(other, Fraction):
            return False  # a reason was added
        value -= other
        return (low is None or low <= value) and (high is None or value <= high)

    def read(self, table: str, name: str, row: int) -> int | Fraction | None:
        cell = table, name, row
        if cell not in self.cells:
            self.cells[cell] = self.convert(table, name, row)
        return self.cells[cell]

    def convert(self, table: str, name: str, row: int) -> int | Fraction | None:
        """Turn one text into an exact number or a new Value, or add the reason why it cannot."""
        if "problem_too_large" in self.reasons:  # nothing more is read, so no sum grows any longer
            return None
        field = self.tables[table].fields[name]
        text = self.data[table][row][name]
        if text in field.missing:
            self.reasons.add("missing_value")
            return None
        number = _parse(text)
        if number is None:
            self.reasons.add("not_a_number")
            return None
        kind, radius = self.reading.radius[table, name]
        if kind == "field":
            radius = self.read(table, radius, row)
            if not isinstance(radius, Fraction):
                return None
            if radius < 0:
                self.reasons.add("negative_radius")
                return None
        elif kind == "printed":
            radius = _half_unit(text, radius)
            if radius is None:
                self.reasons.add("decimals_unclear")
                return None
        for part in (number, radius):
            if self.common % part.denominator:
                self.common = math.lcm(self.common, part.denominator)
            self.longest = max(self.longest, part.numerator.bit_length())
        bits = self.common.bit_length() + self.longest
        if bits > _MAX_NUMBER_BITS:
            self.reasons.add("problem_too_large")
        if self.too_slow(bits) or "problem_too_large" in self.reasons:
            return None
        if reason := _limit_reason(field, number, radius):
            self.reasons.add(reason)
        elif kind == "constant" and not radius:
            return number
        else:
            wider = self.widen * radius
            self.values.append(Value(*_cut(field, number - wider, number + wider), field.whole))
            return len(self.values) - 1
        return None


def _columns(term: _Term) -> tuple[list[str], list[str]]:
    """Return the number fields and the code fields that a count or sum reads."""
    numbers = [term.name] if term.kind == "sum" else []
    numbers += [name for name, keep, _ in term.where if keep is None]
    numbers += [name for bounds in term.ranges for name in bounds[:2] if name]
    return numbers, [name for name, keep, _ in term.where if keep is not None]


def _rows_line(rules: Rules, data: _Data, sums: list[list[tuple[Fraction, _Term]]]) -> dict[str, Any]:
    """Return the "tables" and "sums" of a line, as lean/README.md gives them. Only columns that are read go."""
    columns: dict[str, tuple[dict[str, int], dict[str, int]]] = {}  # by table: the position of each field
    for parts in sums:
        for _, term in parts:
            found = columns.setdefault(term.table, ({}, {}))
            for positions, names in zip(found, _columns(term), strict=True):
                for name in sorted(names):
                    positions.setdefault(name, len(positions))
    tables = []
    for table, (numbers, codes) in columns.items():
        fields = rules.tables[table].fields
        rows = []
        for record in data[table]:
            cells: list[str | bool | None] = []
            for name in numbers:
                if record[name] in fields[name].missing:
                    cells.append(None)
                else:  # False: a text that is no number. It must not pass for missing
                    number = _parse(record[name])
                    cells.append(False if number is None else format_rational(number))
            texts = [None if record[name] in fields[name].missing else record[name] for name in codes]
            rows.append((cells, texts))
        tables.append(rows)

    def bound(number: Fraction | None) -> str | None:
        return None if number is None else format_rational(number)

    def part(factor: Fraction, term: _Term) -> tuple[Any, ...]:
        numbers, codes = columns[term.table]
        # sorted, so that the line does not depend on the order of a set
        filters = sorted(
            (
                ("present", numbers[name])
                if keep is None
                else ("code", codes[name], sorted(keep), sorted(drop))
                for name, keep, drop in term.where
            ),
            key=repr,
        )
        ranges = sorted(
            (
                (numbers[name], numbers[minus] if minus else None, bound(low), bound(high))
                for name, minus, low, high in term.ranges
            ),
            key=repr,
        )
        field = numbers[term.name] if term.kind == "sum" else None
        return format_rational(factor), list(columns).index(term.table), field, filters, ranges

    return {"tables": tables, "sums": [[part(*each) for each in parts] for parts in sums]}


# Deciding.


_NAME_A_CLAIM = "Name a declared claim."
_NAME_A_READING = 'Name a declared claim whose check is "linear", and one of its readings.'


def _not_declared(kind: str, name: str, next_action: str = _NAME_A_READING) -> ValidationError:
    return ValidationError(f"no {kind} {name!r} to decide", code=f"{kind}_unknown", next_action=next_action)


def _claim_of(rules: Rules, claim_id: str) -> _Claim:
    claim = rules.claims.get(claim_id)
    if claim is None or not claim.readings:
        raise _not_declared("claim", claim_id, _NAME_A_CLAIM if claim is None else _NAME_A_READING)
    return claim


def _problem(
    rules: Rules,
    claim: _Claim,
    reading: _Reading,
    data: _Data,
    widen: int,
    seen: dict[str, str],
    sums: list[list[tuple[Fraction, _Term]]] | None = None,
) -> tuple[Problem | str, bool]:
    """Return a reading's Problem, or the reason there is none, and whether "fits" may be said of it.

    seen is _shape's, for this claim and this data: its caller starts with {}. sums is _Numbers'.
    """
    rows = sum(len(data[table]) for table in claim.tables)
    if rows > MAX_CLAIM_ROWS or rows * claim.walks > _MAX_ROW_WALKS:  # before any row is read
        return "problem_too_large", False
    if reason := _shape(rules, claim, reading, data, seen):
        return reason, False
    numbers = _Numbers(rules, reading, data, widen, rows * claim.walks, sums)
    built = numbers.problem()
    tested = not isinstance(built, str) and numbers.tested()
    if "problem_too_large" in numbers.reasons:  # a derivative can be past a limit when the equations are not
        return "problem_too_large", False
    return built, tested


def build_problem(
    rules: Rules,
    claim_id: str,
    reading_id: str,
    rows: Mapping[str, Sequence[Mapping[str, str]]],
    *,
    widen: int = 1,
) -> Problem | str:
    """Return one reading of a claim over one unit's rows as a Problem, or the reason why it is UNKNOWN.

    Params: rows holds each table's rows as raw text, and their order does not matter; widen multiplies every
    radius, but not a field's min and max. A Problem that fits may still be UNKNOWN in decide, as
    value_not_tested.

    Raises ValidationError: claim_unknown, reading_unknown or rows_invalid. No side effects.
    """
    claim = _claim_of(rules, claim_id)
    reading = next((reading for reading in claim.readings if reading.id == reading_id), None)
    if reading is None:
        raise _not_declared("reading", reading_id)
    return _problem(rules, claim, reading, _sorted_rows(rules, rows), widen, {})[0]


def _undecided(reason: str) -> dict[str, Any]:
    return {"result": "undecided", "reason": reason, "certificate": None}


def _cases(problem: Problem) -> int:
    return math.prod(len(extreme.members) for extreme in problem.extremes)


def _pack(certificate: dict[str, Any]) -> dict[str, Any]:
    """Return a certificate as a decision holds it: each distinct tree once, and for every case its number."""
    if "cases" not in certificate:
        return certificate
    trees: list[Any] = []
    numbers: dict[bytes, int] = {}  # by the text of a tree
    seen: dict[int, int] = {}  # by the object, so that a tree used again is written only once
    cases = []
    for tree in certificate["cases"]:
        if id(tree) not in seen:
            seen[id(tree)] = numbers.setdefault(canonical_json_bytes(tree), len(trees))
            if seen[id(tree)] == len(trees):
                trees.append(tree)
        cases.append(seen[id(tree)])
    return {"cases": cases, "trees": trees}


def expand_certificate(certificate: object) -> dict[str, Any] | None:
    """Return a certificate of a decision in the form that bettong.linear and lean/ read, or None for anything else.

    A point stays as it is. {"cases": [number, ...], "trees": [tree, ...]} becomes {"cases": [tree, ...]}: the tree
    of every case. Every number must name a tree, every tree be named, and no tree stand twice. The trees themselves
    are not checked here. No errors and no side effects.
    """
    if not (_within_bytes(certificate) and type(certificate) is dict):
        return None
    if _has_keys(certificate, "point"):
        return certificate
    if not _has_keys(certificate, "cases", "trees"):
        return None
    cases, trees = certificate["cases"], certificate["trees"]
    if not (type(cases) is list and type(trees) is list):
        return None
    if not all(type(i) is int and 0 <= i < len(trees) for i in cases) or len(set(cases)) != len(trees):
        return None
    try:
        texts = {canonical_json_bytes(tree) for tree in trees}
    except ValidationError:  # nested too deeply to write
        return None
    return {"cases": [trees[i] for i in cases]} if len(texts) == len(trees) else None


def _small_denominators(certificate: object) -> bool:
    """Return True when the common denominator of a certificate's numbers stays small, so that no sum over them
    grows without end. Looks at its texts and adds nothing up. certificate must be plain JSON.
    """
    texts = set()
    pending = [certificate]
    while pending:
        node = pending.pop()
        kind = type(node)
        if kind is list or kind is tuple:
            for child in node:  # type: ignore[attr-defined]  # the line above says it is one
                if type(child) is str:
                    texts.add(child)
                else:
                    pending.append(child)
        elif kind is dict:
            pending += node.values()  # type: ignore[attr-defined]
        elif kind is str:
            texts.add(node)  # type: ignore[arg-type]
    common = 1
    for text in texts:  # each once: a certificate repeats the same few multipliers
        _, slash, below = text.partition("/")
        if slash and len(below) <= 1000 and below.isascii() and below.isdigit():
            try:
                part = parse_rational(below).numerator
            except ValidationError:  # more digits than the interpreter reads
                return False
            if part and common % part:
                common = math.lcm(common, part)
                if common.bit_length() > _MAX_CERTIFICATE_BITS:
                    return False
    return True


def _within_bytes(value: object) -> bool:
    """Return True when value is plain JSON of about MAX_DECISION_BYTES at most as canonical JSON, text escapes
    not counted. Looks at no more of it than that.
    """
    pending, size = [value], 0
    while pending:  # every node adds to size, so this ends even when value holds itself
        node = pending.pop()
        if type(node) is str:
            size += len(node) + 2
        elif type(node) is dict:
            if any(type(key) is not str for key in node):
                return False
            size += 1 + sum(len(key) + 4 for key in node) if node else 2
            pending += node.values()
        elif type(node) in (list, tuple):
            size += 1 + len(node) if node else 2  # type: ignore[arg-type]  # the line above says it is one
            pending += node  # type: ignore[arg-type]
        elif node is None or type(node) is bool:
            size += 5 if node is False else 4
        elif type(node) is int and node.bit_length() < 2000:  # no valid one is longer
            size += len(str(node))
        else:
            return False
        if size > MAX_DECISION_BYTES:
            return False
    return True


def _result(built: Problem | str, tested: bool, timeout_seconds: float) -> tuple[dict[str, Any], int]:
    """Return one reading's result, and the work that checking its certificate takes."""
    if isinstance(built, str):
        return _undecided(built), 0
    answer = solve_problem(built, timeout_seconds=timeout_seconds)
    certificate = None if answer.certificate is None else _pack(answer.certificate)
    if certificate is not None and not _small_denominators(certificate):
        return _undecided("certificate_too_large"), 0
    if answer.verdict == Verdict.SAT and not tested:  # a contradiction holds whatever the untested value is
        return {"result": "undecided", "reason": "value_not_tested", "certificate": certificate}, answer.work
    result = {Verdict.SAT: "fits", Verdict.UNSAT: "fails"}.get(answer.verdict, "undecided")
    return {"result": result, "reason": answer.detail, "certificate": certificate}, answer.work


def _overall(readings: list[dict[str, Any]]) -> tuple[str, str]:
    """Return the verdict and reason that the readings' results give."""
    if any(entry["result"] == "fits" for entry in readings):
        return "SAT", ""
    for entry in readings:
        if entry["result"] == "undecided":
            return "UNKNOWN", entry["reason"]
    return "UNSAT", ""


def _headline(readings: list[dict[str, Any]], dropped: Sequence[str]) -> tuple[str, str]:
    if not readings:
        return "UNKNOWN", "declared_late"
    verdict, reason = _overall(readings)
    if verdict == "UNSAT" and dropped:
        return "UNKNOWN", "reading_dropped"
    return verdict, reason


def _review(claim: _Claim, wider: list[str], late: Sequence[str] = ()) -> list[str]:
    """Return what to look at again in an UNSAT decision, sorted, given the results with wider radii."""
    review = (
        ["assumed_exact"]
        if any(reading.assumed_exact for reading in claim.readings if reading.id not in late)
        else []
    )
    if "fits" in wider:
        review.append("fits_wider")
    elif "undecided" in wider:
        review.append("wider_undecided")
    return review


def decide(
    rules: Rules,
    claim_id: str,
    rows: Mapping[str, Sequence[Mapping[str, str]]],
    *,
    timeout_seconds: float,
    late: Sequence[str] = (),
    dropped: Sequence[str] = (),
) -> dict[str, Any]:
    """Decide one claim for one unit: every reading, and after UNSAT every reading again with radii doubled.

    Params: rows as in build_problem; timeout_seconds limits each solve, not the whole call.

    Returns JSON values: verdict ("SAT" when a reading fits, "UNSAT" when all fail, else "UNKNOWN"), reason,
    review and readings, each with id, result ("fits", "fails" or "undecided"), reason, certificate and wider. A
    reading that would fit, but in which some published value has no effect, is undecided (value_not_tested) and
    keeps the point that fits.

    A certificate of an "UNSAT" holds each distinct tree once: {"cases": [number, ...], "trees": [tree, ...]}, which
    expand_certificate turns into the form of bettong.linear.

    Nothing is returned that check_decision would refuse for its size: a unit with too many rows or numbers is
    undecided (problem_too_large), and so is a certificate with numbers too large to check (certificate_too_large).
    When the certificates together are too long or too much work, the wider ones are given up first
    (certificate_too_large there, so that review says wider_undecided), and only then all of them, with the verdict.

    Raises ValidationError (claim_unknown, rows_invalid, invalid_timeout), PreconditionError (solver_missing) and
    BettongError (certificate_invalid, a defect).

    Side effect: when Z3 is used, resets its global parameters to their defaults, in the whole process.
    """
    claim = _claim_of(rules, claim_id)
    data = _sorted_rows(rules, rows)
    seen: dict[str, str] = {}
    readings, work, wider_work = [], 0, 0
    for reading in claim.readings:
        found, used = _result(*_problem(rules, claim, reading, data, 1, seen), timeout_seconds)
        readings.append({"id": reading.id, **found, "wider": None})
        work += used
    timely = [entry for entry in readings if entry["id"] not in late]
    verdict, reason = _headline(timely, dropped)
    review: list[str] = []
    if verdict == "UNSAT":
        for reading, entry in zip(claim.readings, readings, strict=True):
            if reading.id in late:
                continue
            entry["wider"], used = _result(*_problem(rules, claim, reading, data, 2, seen), timeout_seconds)
            wider_work += used
        review = _review(claim, [entry["wider"]["result"] for entry in timely], late)
    decision = {"verdict": verdict, "reason": reason, "review": review, "readings": readings}
    if work + wider_work <= _MAX_CHECK_WORK and _within_bytes(decision):
        return decision
    if verdict == "UNSAT":  # first give up the wider certificates, which only say what to look at again
        for entry in timely:
            if entry["wider"]["certificate"] is not None:
                entry["wider"] = _undecided("certificate_too_large")
        decision["review"] = _review(claim, [entry["wider"]["result"] for entry in timely], late)
        if work <= _MAX_CHECK_WORK and _within_bytes(decision):
            return decision
    for entry in readings:  # no certificate is kept, so no reading can still be said to fit or fail
        if entry["certificate"] is not None:
            entry.update(_undecided("certificate_too_large"))
        entry["wider"] = None
    verdict, reason = _headline(timely, dropped)
    return {"verdict": verdict, "reason": reason, "review": [], "readings": readings}


# Checking a decision: nothing in it is trusted.


def _has_keys(value: object, *keys: str) -> bool:
    # Exact types: a subclass, or a key of another type, runs its own code when compared.
    return type(value) is dict and all(type(key) is str for key in value) and value.keys() == set(keys)


def _is(value: object, expected: str) -> bool:
    return type(value) is str and value == expected


def _holds(built: Problem | str, tested: bool, entry: dict[str, Any], work: list[int]) -> bool:
    """Return True when the data and the certificate allow the entry's result and reason."""
    result, reason, certificate = entry["result"], entry["reason"], entry["certificate"]
    if type(result) is not str or type(reason) is not str:
        return False
    if isinstance(built, str):
        return result == "undecided" and certificate is None and reason == built
    if _cases(built) > _MAX_CASES:
        return result == "undecided" and certificate is None and reason == "too_many_cases"
    if certificate is not None:
        if not _small_denominators(certificate):  # before expanding, so that each tree is looked at once
            return False
        certificate = expand_certificate(certificate)
        if certificate is None:
            return False
    if result == "undecided":
        if reason == "value_not_tested":  # only of a reading that would fit, which its point shows
            return not tested and check_answer(built, Verdict.SAT, certificate, work=work)
        return certificate is None and reason in _SOLVER_REASONS
    if reason:
        return False
    if result == "fails":
        return check_answer(built, Verdict.UNSAT, certificate, work=work)
    return result == "fits" and tested and check_answer(built, Verdict.SAT, certificate, work=work)


def check_decision(
    rules: Rules,
    claim_id: str,
    rows: Mapping[str, Sequence[Mapping[str, str]]],
    decision: object,
    *,
    late: Sequence[str] = (),
    dropped: Sequence[str] = (),
) -> bool:
    """Return True when decision is what rules and rows give, rebuilding every Problem and checking every
    certificate. No solver runs, so an "undecided" for a solver's reason is taken as said.

    A malformed or altered decision gives False, as does one over MAX_DECISION_BYTES or with a certificate too
    large to check, without any of it being checked. Raises ValidationError (claim_unknown, rows_invalid) for a bad
    claim_id or rows. No side effects.
    """
    claim = _claim_of(rules, claim_id)
    data, work = _sorted_rows(rules, rows), [_MAX_CHECK_WORK]
    seen: dict[str, str] = {}
    if not (_within_bytes(decision) and _has_keys(decision, "verdict", "reason", "review", "readings")):
        return False
    assert type(decision) is dict  # _has_keys said so
    entries = decision["readings"]
    if type(entries) is not list or len(entries) != len(claim.readings):
        return False
    for reading, entry in zip(claim.readings, entries, strict=True):
        if not (
            _has_keys(entry, "id", "result", "reason", "certificate", "wider")
            and _is(entry["id"], reading.id)
            and _holds(*_problem(rules, claim, reading, data, 1, seen), entry, work)
        ):
            return False
    if not set(late) <= {reading.id for reading in claim.readings}:
        return False
    timely = [entry for entry in entries if entry["id"] not in late]
    verdict, reason = _headline(timely, dropped)
    review: list[str] = []
    if verdict == "UNSAT":
        for reading, entry in zip(claim.readings, entries, strict=True):
            if reading.id in late:
                if entry["wider"] is not None:
                    return False
                continue
            wider = entry["wider"]
            if not (
                _has_keys(wider, "result", "reason", "certificate")
                and _holds(*_problem(rules, claim, reading, data, 2, seen), wider, work)
            ):
                return False
        review = _review(claim, [entry["wider"]["result"] for entry in timely], late)
    elif any(entry["wider"] is not None for entry in entries):
        return False
    claimed = decision["review"]
    return (
        _is(decision["verdict"], verdict)
        and _is(decision["reason"], reason)
        and type(claimed) is list
        and all(type(item) is str for item in claimed)
        and claimed == review
    )


def checker_questions(
    rules: Rules,
    claim_id: str,
    rows: Mapping[str, Sequence[Mapping[str, str]]],
    decision: Mapping[str, Any],
    *,
    folded: bool = False,
) -> Iterator[bytes]:
    """Yield one line for the checker in lean/ for each certificate of a decision, wider runs included.

    decision is one that check_decision accepts for rows; lean/README.md gives the line's form. Counts and
    unweighted sums of exact cells are sent as rows for the checker to work out. With folded, they are part of the
    constants instead, for callers that seal the lines in their evidence. Raises as build_problem. No side effects.
    """

    def text(number: Fraction | None) -> str | None:
        return None if number is None else format_rational(number)

    def terms(pairs: tuple[tuple[int, Fraction], ...]) -> list[tuple[int, str | None]]:
        return [(number, text(factor)) for number, factor in pairs]

    claim = _claim_of(rules, claim_id)
    data = _sorted_rows(rules, rows)
    readings = {reading.id: reading for reading in claim.readings}
    seen: dict[str, str] = {}
    for entry in decision["readings"]:
        for widen, part in ((1, entry), (2, entry["wider"])):
            if part is None or part["certificate"] is None:
                continue
            if entry["id"] not in readings:
                raise _not_declared("reading", entry["id"])
            sums: list[list[tuple[Fraction, _Term]]] | None = None if folded else []
            built = _problem(rules, claim, readings[entry["id"]], data, widen, seen, sums)[0]
            assert isinstance(built, Problem)  # no certificate stands without one
            problem = {
                "values": [(text(value.low), text(value.high), value.whole) for value in built.values],
                "extremes": [(extreme.kind, extreme.members) for extreme in built.extremes],
                "equations": [
                    (q.relation, terms(q.values), terms(q.extremes), text(q.constant))
                    for q in built.equations
                ],
            }
            yield canonical_json_bytes(
                {
                    "problem": problem,
                    # "undecided" with a certificate is value_not_tested, whose point shows SAT
                    "verdict": "UNSAT" if part["result"] == "fails" else "SAT",
                    "certificate": expand_certificate(part["certificate"]),
                    "max_cases": _MAX_CASES,
                    "max_splits": _MAX_CASES,
                    **(_rows_line(rules, data, sums) if sums and any(sums) else {}),
                }
            )


def claim_rows(
    rules: Rules, claim_id: str, rows: Mapping[str, Sequence[Mapping[str, str]]]
) -> dict[str, list[Mapping[str, str]]]:
    """Return the rows that the claim's decision depends on: every row of each table of the claim.

    Params: rows as in build_problem. The tables come in declared order and each table's rows ordered by key, then
    by all their values, whatever order they are given in. The rows are the very objects given. decide and
    check_decision give the same on the result as on rows.

    Raises ValidationError (claim_unknown, rows_invalid). No side effects.
    """
    claim = _claim_of(rules, claim_id)
    data = _checked_rows(rules, rows)
    ordered = {}
    for table_id in claim.tables:
        table = rules.tables[table_id]
        names = (*table.key, *table.fields)
        ordered[table_id] = sorted(data[table_id], key=lambda record: [record[name] for name in names])
    return ordered


def _solvers_word(result: object, reason: object) -> bool:
    """Return True when a result is undecided for a solver's reason, which no check of the data can show."""
    return result == "undecided" and reason in _SOLVER_REASONS


def rests_on_a_solver(decision: Mapping[str, Any]) -> bool:
    """Return True when some result in a decision that check_decision accepts is only a solver's word."""
    return any(part and _solvers_word(*part) for part in _results(decision))


def _results(decision: Mapping[str, Any]) -> list[tuple[str, str] | None]:
    """Return (result, reason) of every reading and of its wider run, None where there is none."""
    return [
        None if part is None else (part["result"], part["reason"])
        for entry in decision["readings"]
        for part in (entry, entry["wider"])
    ]


def replay_decision(
    rules: Rules,
    claim_id: str,
    rows: Mapping[str, Sequence[Mapping[str, str]]],
    decision: object,
    *,
    timeout_seconds: float | None,
    redone: list[dict[str, Any]] | None = None,
    late: Sequence[str] = (),
    dropped: Sequence[str] = (),
) -> tuple[str, str]:
    """Return what a decision someone else made is worth: (status, reason).

    A result in it, of a reading or of its wider run, that is undecided for a solver's reason is only somebody's
    word. With no such result, or when timeout_seconds is None and nothing is solved (Z3 is not needed):
    ("verified", ""): check_decision accepts it, and it says SAT or UNSAT.
    ("verified", "unproven"): the same, but some result is only somebody's word.
    ("inconclusive", its reason): accepted, and UNKNOWN for reasons of the data, which the check has shown.
    ("inconclusive", "unproven"): accepted, UNKNOWN, and some result is only somebody's word.
    ("mismatch", "not_from_rows"): check_decision refuses it.

    With timeout_seconds, a decision that holds somebody's word is decided again, with that limit on each solve:
    ("mismatch", "decided_otherwise"): some result differs, and not because deciding again ended for a solver's
    reason there.
    ("verified", "unproven"): SAT or UNSAT, but deciding again did not come to the same word.
    ("verified", ""), ("inconclusive", the reason that deciding again gave): otherwise.

    redone, a list, receives the decision that was made anew, when one was.

    Raises ValidationError (claim_unknown, rows_invalid, invalid_timeout), and the errors of decide when it
    decides again. Nothing else in decision or rows raises. Side effects: those of decide, when it decides again.
    """
    if timeout_seconds is not None:
        check_timeout(timeout_seconds)
    if not check_decision(rules, claim_id, rows, decision, late=late, dropped=dropped):
        return "mismatch", "not_from_rows"
    assert type(decision) is dict  # check_decision said so
    status, reason = "verified", ""
    if decision["verdict"] == "UNKNOWN":
        status, reason = "inconclusive", decision["reason"]
    said = _results(decision)
    if not rests_on_a_solver(decision):
        return status, reason
    if timeout_seconds is None:
        return status, "unproven"
    again = decide(rules, claim_id, rows, timeout_seconds=timeout_seconds, late=late, dropped=dropped)
    if redone is not None:
        redone.append(again)
    found = _results(again)
    both = [(a, b) for a, b in zip(said, found, strict=True) if a and b]
    if any(a != b and not _solvers_word(*b) for a, b in both):
        return "mismatch", "decided_otherwise"
    if not any(part and _solvers_word(*part) for part in found):
        if (again["verdict"], again["review"]) != (decision["verdict"], decision["review"]):
            return "mismatch", "decided_otherwise"
    elif status == "verified" and any(
        a and _solvers_word(*a) and a != b for a, b in zip(said, found, strict=True)
    ):
        return status, "unproven"
    return status, again["reason"] if status == "inconclusive" else reason


def reading_forms(
    rules: Rules, claim_id: str, reading_id: str, rows: Mapping[str, Sequence[Mapping[str, str]]]
) -> (
    str
    | tuple[
        list[tuple[Any, Any, list[str]]], tuple[Value, ...], tuple[Extreme, ...], dict[int, Fraction | None]
    ]
):
    """Return the two sides of each equation of a reading over one unit's rows, each side for itself.

    Returns the reason build_problem gives when there is no Problem. Else (equations, values, extremes, printed):
    each equation is (left, right, names of the unknowns left out of both), and each side is (factor of each value,
    factor of each extreme, constant). values holds the limits of every number read that has a radius, extremes
    what each maximum or minimum is over, and printed each value as its text gives it.

    Raises ValidationError as build_problem. No side effects.
    """
    built = build_problem(rules, claim_id, reading_id, rows)
    if isinstance(built, str):
        return built
    claim = rules.claims[claim_id]
    reading = next(reading for reading in claim.readings if reading.id == reading_id)
    data = _sorted_rows(rules, rows)
    numbers = _Numbers(rules, reading, data, 1, sum(len(data[table]) for table in claim.tables) * claim.walks)
    equations = []
    for _, terms in reading.equations:
        left, right = (
            numbers.form(tuple((1, term) for sign, term in terms if sign == side and term.kind != "unknown"))
            for side in (1, -1)
        )
        names = sorted({term.name for _, term in terms if term.kind == "unknown"})
        equations.append((left, right, names))
    printed = {
        index: _parse(data[table][row][name])
        for (table, name, row), index in numbers.cells.items()
        if type(index) is int
    }
    return equations, tuple(numbers.values), tuple(Extreme(*key) for key in numbers.extremes), printed


def only_readings(rules: Rules, claim_id: str, reading_ids: Collection[str]) -> Rules:
    """Return rules in which a "linear" claim has only the named readings, such as those that apply on some dates.

    Raises ValidationError: claim_unknown, and reading_unknown when none of the claim's readings is named. No side
    effects.
    """
    claim = _claim_of(rules, claim_id)
    kept = tuple(reading for reading in claim.readings if reading.id in reading_ids)
    if not kept:  # a claim without readings is a "lab" claim
        raise _not_declared("reading", ", ".join(sorted(reading_ids)))
    return replace(rules, claims={**rules.claims, claim_id: replace(claim, readings=kept)})


def timely_rules(rules: Rules, claim_id: str, late: Collection[str]) -> Rules | None:
    """Return rules restricted to timely readings and their data, or None when all are late."""
    claim = _claim_of(rules, claim_id)
    kept = tuple(reading for reading in claim.readings if reading.id not in late)
    if not kept:
        return None
    tables = {table for reading in kept for table in reading.tables}
    fields = {cell for reading in kept for cell in reading.radius}
    fields.update(
        argument
        for table, (kind, argument) in claim.expect.items()
        if table in tables and kind == "count_field" and argument
    )
    subset = replace(
        claim,
        readings=kept,
        tables=tuple(table for table in claim.tables if table in tables),
        fields=dict.fromkeys(sorted(fields)),
    )
    return replace(rules, claims={**rules.claims, claim_id: subset})


def used_fields(rules: Rules, claim_id: str) -> list[tuple[str, str]]:
    """Return (table, field) of each field a claim uses, those only filtered on or counted by included, sorted.

    Raises ValidationError (claim_unknown). No side effects.
    """
    rules.claim_tables(claim_id)  # claim_unknown
    claim = rules.claims[claim_id]
    filtered = {
        (item.table, name)
        for reading in claim.readings
        for _, terms in reading.equations
        for _, term in terms
        for item in (term, *term.times)
        for name, _, _ in item.where
    }
    counted = {argument for kind, argument in claim.expect.values() if kind == "count_field"}
    return sorted(filtered.union(counted, claim.fields, *(reading.radius for reading in claim.readings)))


def unit_powers(text: str) -> frozenset[tuple[str, int]]:
    """Return a unit of compiled rules as its names with their powers, so that two spellings can be compared.

    No errors and no side effects: text that is no unit, which compile_rules refuses, gives nothing.
    """
    return frozenset((name, power) for name, power in (_dimension(text, "", set()) or {}).items() if power)
