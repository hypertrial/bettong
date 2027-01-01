"""A contract in words: all of it for reviewers, and for the author of a worked example only its outline.

Pure functions on parsed input. in_words quotes the documents, so its text is as restricted as they are.
"""

from collections.abc import Iterable, Iterator, Mapping, Sequence
from fractions import Fraction
from typing import Any

from bettong import __version__
from bettong.documents import _citations
from bettong.exact import format_rational, parse_rational
from bettong.rules import Rules, used_fields

_AGGREGATES = {
    "sum": "SUM (all the values added up, NOT divided by the number of rows)",
    "mean": "MEAN (the values added up and DIVIDED by the number of rows)",
    "min": "SMALLEST value",
    "max": "LARGEST value",
}
_RELATIONS = {"=": "MUST EQUAL", "<=": "MUST BE AT MOST", ">=": "MUST BE AT LEAST"}


def _line(text: str) -> str:
    return " ".join(text.split())  # a description cannot start a line of its own


def _codes(codes: Iterable[str]) -> str:
    return ", ".join(map(repr, codes))


def _bounds(holder: Mapping[str, Any]) -> str:
    words = [f"at least {holder['min']}" if "min" in holder else ""]
    words.append(f"at most {holder['max']}" if "max" in holder else "")
    words.append("a whole number" if holder["whole"] else "")
    return "".join(f"; {word}" for word in words if word)


class _Words:
    """The tables of a contract, and how a claim's parts over them read."""

    def __init__(self, tables: Sequence[Mapping[str, Any]]) -> None:
        self.tables = {table["id"]: table for table in tables}
        self.fields = {f"{table['id']}.{field['id']}": field for table in tables for field in table["fields"]}

    def number(self, ref: str) -> str:
        field = self.fields[ref]
        unit = f" (unit: {_line(field['unit'])})" if "unit" in field else ""
        return f"{_line(field['meaning'])} [{ref}]{unit}"

    def rows(self, table: str) -> str:
        return f"table {table} (one row is: {_line(self.tables[table]['row_unit'])})"

    def units(self, term: Mapping[str, Any], unknowns: Mapping[str, Any]) -> list[str]:
        """Return the units that multiply to the unit of a term."""
        if "constant" in term:
            found = [term["unit"]]
        elif "count" in term:
            found = [self.tables[term["count"]]["row_unit"]]
        elif "unknown" in term:
            found = [unknowns[term["unknown"]]["unit"]]
        else:
            ref = next(term[kind] for kind in ("field", *_AGGREGATES) if kind in term)
            found = [self.fields[ref]["unit"]]
        if "weight" in term:
            found.append(self.fields[term["weight"]]["unit"])
        for factor in term.get("times", ()):
            found += self.units(factor, unknowns)
        return [_line(unit) for unit in found]

    def term(
        self, term: Mapping[str, Any], unknowns: Mapping[str, Any], *, factor: bool = False
    ) -> list[str]:
        """Return a term or factor as lines: what it is, then what narrows and multiplies it."""
        many = True
        if "constant" in term:
            head, many = f"the constant {term['constant']} (unit: {_line(term['unit'])})", False
        elif "unknown" in term:
            unknown = unknowns[term["unknown"]]
            head, many = (
                f"the unpublished number {term['unknown']}: {_line(unknown['meaning'])} "
                f"(unit: {_line(unknown['unit'])})",
                False,
            )
        elif "field" in term:
            head, many = f"the published {self.number(term['field'])}", False
        elif "count" in term:
            head = f"the NUMBER of rows of {self.rows(term['count'])}"
        else:
            kind = next(kind for kind in _AGGREGATES if kind in term)
            table = term[kind].partition(".")[0]
            head = f"the {_AGGREGATES[kind]} over the rows of {self.rows(table)} of {self.number(term[kind])}"
        lines = [head]
        for rule in term.get("where", ()):
            field = self.fields[rule["field"]]
            if "at_least" in rule or "at_most" in rule:
                value = self.number(rule["field"])
                if "minus" in rule:
                    value += f" less {self.number(rule['minus'])}"
                ends = [
                    f"{end.replace('_', ' ')} {rule[end]}" for end in ("at_least", "at_most") if end in rule
                ]
                lines.append(
                    f"  only the rows where {value} is {' and '.join(ends)}, ends included; in a row the other "
                    "filters pass, a missing code or a text that is no number there makes the reading UNKNOWN"
                )
                continue
            if "present" in rule:
                lines.append(
                    f"  only the rows where {self.number(rule['field'])} has a value; a row with a missing code "
                    f"({_codes(field['missing'])}) is left out"
                )
                continue
            line = f"  only the rows where {self.number(rule['field'])} is one of {_codes(rule['keep'])}"
            if dropped := [code for code in rule.get("drop", ()) if code not in field["missing"]]:
                line += f"; a row where it is one of {_codes(dropped)} is left out"
            line += "; any other text there makes the reading UNKNOWN"
            if field["missing"]:
                line += (
                    f"; a missing code there ({_codes(field['missing'])}) makes the reading UNKNOWN too, even "
                    "one listed as kept, unless the row is left out for a text named as left out"
                )
            lines.append(line)
        if "weight" in term:
            lines.append(f"  each row's value multiplied by that row's {self.number(term['weight'])}")
        for item in term.get("times", ()):
            first, *rest = self.term(item, unknowns, factor=True)
            lines += [f"  TIMES {first}", *(f"  {line}" for line in rest)]
        if not factor:
            if many and not term.get("times"):
                lines.append("  with no factor")
            lines.append(f"  unit of the whole term: {' times '.join(self.units(term, unknowns))}")
        return lines

    def limit(self, ref: str, use: Mapping[str, Any]) -> str:
        field = self.fields[ref]
        unit = _line(field["unit"])
        ((kind, argument),) = use["radius"].items()
        if kind == "printed" and argument == "text":
            words = f"within half a unit of the last decimal place each text prints, in {unit}"
        elif kind == "printed":
            radius = format_rational(Fraction(1, 2 * 10**argument))
            places = "decimal" if argument == 1 else "decimals"
            words = f"printed to {argument} {places}, so within {radius} {unit}"
        elif kind == "field":
            words = f"within the number that {self.number(argument)} of the same row gives"
        elif parse_rational(argument):
            words = f"within {argument} {unit}"
        else:
            why = _line(use["exact_because"]) if "exact_because" in use else "no reason is given"
            words = f"taken as exact: {why}"
        return f"{self.number(ref)}: {words}{_bounds(field)}"

    def quotes(
        self,
        cites: Sequence[tuple[str, str, Any, bool]],
        documents: Mapping[str, Mapping[str, Any]],
        reading: str,
    ) -> list[str]:
        lines = []
        for name, what, found, placed in cites:
            if name != reading:
                continue
            for cite in found:
                where = f", {_line(cite['place'])}" if placed else f", for {what}"
                title = _line(documents[cite["document"]]["title"])
                lines.append(f'- {title} ({cite["document"]}){where}: "{_line(cite["quote"])}"')
        return lines

    def expected(self, table: str, expect: Mapping[str, Any]) -> str:
        ((kind, argument),) = ((key, value) for key, value in expect.items() if key != "cites")
        if kind == "keys":
            listed = ", ".join(f"({_codes(key)})" for key in argument)
            return f"exactly {len(argument)} rows, with these keys: {listed}"
        if kind == "count":
            return f"exactly {argument} rows"
        if kind == "count_field":
            return f"as many rows as the published {self.number(argument)} says"
        return f"the source does not say how many rows: {_line(argument)}"


# For the author of a worked example.

_ASKED = """
WHAT YOU STATE, in example.json. Start from the frame; null means that nothing is stated.
Work everything out from the documents, also where you believe that the contract says otherwise. By naming yourself
as the author you state that you wrote no table, claim or citation of this contract; Bettong cannot check that.
The operator also gives you one raw file as a sample of the format, and says how a unit is named. Both hold no rule.

documents: "from" (the day in force, else the day of issue) and "to" (the day before the successor starts, else
null) of each. copies_confirmed: the documents whose text copy you compared with the original.

rule, in the contract's own format:
- each table: role ("reported" for the published row, else "record"), key (the fields that tell rows apart, [] for a
  published row), row_unit (what one row is, as a unit), date_field (the field that dates a row) or undated_because,
  and tested_by, for a record table only: the claim whose units each test one of its rows, as their published row;
- each field: kind ("number" or "text"), unit (a spelling from the list above), whole, min and max (only if a
  document states them), missing (the texts that mean no value, asked for text fields too: "" unless a document says
  that it is never empty);
- each claim: check ("linear", or "lab" with the fields the lab's checker is given), undated_because if no date
  applies, and in expect for each record table: "keys" if the documents name every row, else "count_field", else
  "count", else "unstated";
- each reading: uses (how far each number may be from what is read: "printed" n for n decimals, "constant" for plus
  or minus x, "field" when a field of the row says, "constant" "0" when exact, "printed" "text" when the documents
  say nothing about rounding), unknowns (unit, whole, min, max) and
  equations: {"left": [term, ...], "is": "=" or "<=" or ">=", "right": [term, ...]}.
  A term is one of "field", "sum", "mean", "min", "max", "count", "unknown" or "constant" (with "unit"), and may
  hold "where" (filters: "keep" and "drop", "present", or "at_least" and "at_most" with an optional "minus"),
  "weight" and "times" (factors). Every code that the documents name goes into "keep" or "drop".
  Write a number that the documents state as a constant, and "count" only where the number of rows varies. An average
  is "mean", not a sum divided by a count. Over exactly one row write "sum".

rests_on: for each claim and reading ("lab" for a lab claim) where the documents say it: "reading", each of your
equations in their order under "equations" and each unknown under "unknowns", each a list of {"document", "place"},
or "not_found".
objections: what in the documents changes a claim and cannot be said with these tables and fields, each
{"document", "place", "text"}; else [].

cases, worked out by hand from your own rule: for each reading one that fits and one that contradicts it but would
fit at twice the limits (any contradiction where there are no limits, or say why under "no_near_miss"); for each
missing code of a field used, including dates, one with it; for each filter a row with each code that it keeps or drops and
one with a text that it does not name; for each "at_least" and "at_most" filter a row inside it and one outside it;
for each min or max of a field with a limit, one number within its limit of
it. For a "lab" claim: one SAT and one UNSAT with the same records whose published numbers differ by one unit in the
last printed place, and the codes as above.

A case is {"id", "claim", "unit_ref", "files", "rows", "readings", "verdict"}:
- files: {"name", "sha256", "origin"} of each raw file that holds its rows, in the source's format, beside
  example.json; origin is "invented" or "cut from a source";
- rows: {table: [{field: text as printed}]}, for exactly the claim's tables;
- readings (none for a "lab" claim): {reading: {"outcome", "equations": [{"left": {"value", "low", "high"},
  "right": the same, "unknowns": [the names of those whose terms are left out]}]}}; outcome is "fits",
  "contradicts", "unknown" (equations []) or "not_effective" (equations []);
- verdict: "SAT", "UNSAT", "UNKNOWN" or "UNAVAILABLE" (a published number is missing).
"""


def _descriptions(contract_part: Mapping[str, Any]) -> Iterator[str]:
    """Yield the outline of the tables and claims: names and descriptions, and what is published or unknown."""
    yield "TABLES"
    for table in contract_part["tables"]:
        yield f"Table {table['id']}, {table['role']}: {_line(table['description'])}"
        for field in table["fields"]:
            yield f"- {table['id']}.{field['id']}, {field['kind']}: {_line(field['meaning'])}"
    for claim in contract_part["claims"]:
        yield ""
        yield f"CLAIM {claim['id']}: {_line(claim['description'])}"
        for reading in claim.get("readings", ()):
            yield f"Reading {reading['id']}: {_line(reading['description'])}"
            for name, unknown in reading["unknowns"].items():
                yield f"- unpublished number {name}: {_line(unknown['meaning'])}"
            for number, equation in enumerate(reading["equations"], 1):
                terms = [*equation["left"], *equation["right"]]
                parts = [item for term in terms for item in (term, *term.get("times", ()))]
                named = sorted(
                    {item[kind] for item in parts for kind in ("field", "unknown") if kind in item}
                )
                yield f"Equation {number} is about: {', '.join(named)}"


def _units(part: object) -> Iterator[str]:
    if isinstance(part, Mapping):
        yield from (
            value for key, value in part.items() if key in ("unit", "row_unit") and isinstance(value, str)
        )
        part = list(part.values())
    if isinstance(part, list | tuple):
        for item in part:
            yield from _units(item)


def for_author(contract_part: Mapping[str, Any]) -> str:
    """Return what the author of a worked example is told: an outline of the contract, and what to state.

    Params: as in_words. Of the contract it holds only the documents' ids, titles and files; ids, roles, kinds,
    meanings and descriptions; per equation its published fields and unknowns; and all unit spellings as one sorted
    list. Titles, file names, descriptions and meanings are shown as they are, whatever they say. No side effects.
    """
    out = ["DOCUMENTS"]
    for entry in contract_part["documents"]:
        files = f" (original: {entry['file']}; text copy: {entry['text']})" if "text" in entry else ""
        out.append(f"- {entry['id']}: {_line(entry['title'])}{files}")
    unknowns = [
        reading["unknowns"] for claim in contract_part["claims"] for reading in claim.get("readings", ())
    ]  # never a constant's unit: it can show a hidden factor
    units = sorted({_line(unit) for unit in _units([contract_part["tables"], unknowns])})
    out += ["", f"UNITS used somewhere: {', '.join(units)}", "", *_descriptions(contract_part)]
    return (
        "\n".join(out)
        + "\n"
        + _ASKED
        + f"\nWorked example guide: https://github.com/hypertrial/bettong/blob/v{__version__}/docs/EXAMPLE.md\n"
    )


def frame(contract_part: Mapping[str, Any]) -> dict[str, Any]:
    """Return an example.json with every id of the contract in place and null wherever the author states something.

    Params: as in_words. It holds one case with every key, to copy. Its shape says nothing of the rule beyond the ids
    and which claims have no reading. No side effects.
    """

    def blank(names: str, **more: Any) -> dict[str, Any]:
        return {**more, **dict.fromkeys(names.split())}

    tables = [
        blank(
            "role key row_unit date_field undated_because tested_by",
            id=table["id"],
            fields=[blank("kind unit whole min max missing", id=field["id"]) for field in table["fields"]],
        )
        for table in contract_part["tables"]
    ]
    claims, rests_on = [], {}
    for claim in contract_part["claims"]:
        readings = [
            blank(
                "uses equations",
                id=reading["id"],
                unknowns={name: blank("unit whole min max") for name in reading["unknowns"]},
            )
            for reading in claim.get("readings", ())
        ]
        claims.append(blank("check fields expect undated_because", id=claim["id"], readings=readings or None))
        rests_on[claim["id"]] = {
            reading["id"]: blank("reading equations", unknowns=dict.fromkeys(reading["unknowns"]))
            for reading in readings
        } or {"lab": blank("reading")}
    return {
        "schema": "bettong.example/1",
        "author": blank("agent_id session_id"),
        "documents": {entry["id"]: blank("from to") for entry in contract_part["documents"]},
        "copies_confirmed": None,
        "rule": {"tables": tables, "claims": claims},
        "rests_on": rests_on,
        "objections": None,
        "cases": [
            {
                **blank("id claim unit_ref"),
                "files": [blank("name sha256 origin")],
                **blank("rows readings verdict"),
            }
        ],
    }


def in_words(contract_part: Mapping[str, Any], rules: Rules) -> str:
    """Return the documents and claims of a contract in words, for reviewers; the author gets for_author.

    Params: contract_part holds the "tables", "claims" and "documents" of a checked contract; rules are compiled
    from the same tables and claims. The same input gives the same text. It quotes the documents, so it is as
    restricted as they are. No side effects.
    """
    words = _Words(contract_part["tables"])
    documents = {entry["id"]: entry for entry in contract_part["documents"]}
    out = ["DOCUMENTS"]
    for name, entry in documents.items():
        start = "no first day" if entry["from"] is None else f"from {entry['from']}"
        end = "no last day" if entry["to"] is None else f"to {entry['to']}"
        why = f" (open because: {_line(entry['open_because'])})" if "open_because" in entry else ""
        out.append(f"- {name}: {_line(entry['title'])}; valid {start}, {end}{why}")
    for claim in contract_part["claims"]:
        compiled = rules.claims[claim["id"]]
        cites = list(_citations(claim))

        by = (
            "Bettong, from the equations declared below"
            if compiled.readings
            else "the lab's own checker; Bettong does not do the arithmetic"
        )
        out += [
            "",
            f"CLAIM {claim['id']}: {_line(claim['description'])}",
            f"Whose word the verdict is: {by}.",
        ]
        out.append(f"Population: {_line(claim['population_id'])}")
        if "undated_because" in claim:
            out.append(f"Undated, so every reading applies: {_line(claim['undated_because'])}")
        out.append("Records:")
        for table in rules.claim_tables(claim["id"]):
            raw = words.tables[table]
            dated = f"; dated by {raw['date_field']}" if "date_field" in raw else ""
            if "undated_because" in raw:
                dated += f"; undated because: {_line(raw['undated_because'])}"
            if raw["role"] == "reported":
                line = f"- table {table}, the published row, exactly one: {_line(raw['description'])}"
                out.append(line + dated)
                continue
            line = f"- {words.rows(table)}: {_line(raw['description'])}; rows are told apart by {', '.join(raw['key'])}"
            line += dated
            if table in claim.get("expect", {}):
                line += f". Expected: {words.expected(table, claim['expect'][table])}"
            if "tested_by" in raw:
                line += (
                    f". Its rows, over all units of this claim, must be exactly the published rows that claim "
                    f"{raw['tested_by']} tested, one for each of its units. A unit of that claim belongs to the unit "
                    "of this one whose name, followed by /, starts its name"
                )
                if not rules.claims[raw["tested_by"]].readings:
                    line += (
                        f". The checker of the study decides the units of {raw['tested_by']}: the rows summed hold "
                        "exactly the numbers that it tested, how a published total relates to their sum is what this "
                        "claim's relations and tolerances say, it rests on their lab verdicts, and the Lean checker "
                        "covers only this claim's arithmetic"
                    )
            out.append(line)
        out.append("Missing codes of the fields used:")
        dates = [
            (table, words.tables[table]["date_field"])
            for table in compiled.tables
            if "undated_because" not in claim and "date_field" in words.tables[table]
        ]
        for table, name in sorted(set(used_fields(rules, claim["id"])).union(dates)):
            missing = sorted(words.fields[f"{table}.{name}"]["missing"])
            codes = "; ".join(f"{at}) {code!r}" for at, code in enumerate(missing, 1))
            out.append(f"- {table}.{name}: {codes or 'none'}")
        if not compiled.readings:
            out.append("The checker is given:")
            for ref in claim["fields"]:
                field = words.fields[ref]
                bounds = _bounds(field) if field["kind"] == "number" else ""
                out.append(f"- {words.number(ref)}{bounds}")
        if found := words.quotes(cites, documents, ""):
            out += ["Quoted:", *found]
        for reading, checked in zip(claim.get("readings", ()), compiled.readings, strict=True):
            out += ["", f"Reading {reading['id']} of claim {claim['id']}: {_line(reading['description'])}"]
            out.append("All its equations must hold together.")
            for number, equation in enumerate(reading["equations"], 1):
                out.append(f"Equation {number}:")
                for side in ("left", "right"):
                    if side == "right":
                        out.append(f"  {_RELATIONS[equation['is']]}")
                    for at, term in enumerate(equation[side]):
                        first, *rest = words.term(term, reading["unknowns"])
                        out.append(f"  {'PLUS ' if at else ''}{first}")
                        out += [f"  {line}" for line in rest]
            out.append("Limits (how far a number may be from what is read):")
            out += [f"- {words.limit(ref, use)}" for ref, use in sorted(reading["uses"].items())]
            out += [
                f"- {words.number(f'{table}.{name}')}: taken as exact: it is a key field"
                for table, name in sorted(checked.radius)
                if f"{table}.{name}" not in reading["uses"]
            ]
            for name, unknown in sorted(reading["unknowns"].items()):
                meaning, unit = _line(unknown["meaning"]), _line(unknown["unit"])
                out.append(f"- unpublished {name}: {meaning} (unit: {unit}){_bounds(unknown)}")
            out += ["Quoted:", *words.quotes(cites, documents, reading["id"])]
    return "\n".join(out) + "\n"
