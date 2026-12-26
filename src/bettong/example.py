"""Before freezing: the documents a contract cites, and the worked example made from them.

Pure functions on parsed input: nothing here knows of the ledger or the pipeline. The text of an exception holds
ids, positions and kinds, never a quote, a value or a unit name: it reaches a ledger.
"""

import math
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from fractions import Fraction
from pathlib import Path, PurePosixPath
from typing import Any

from jsonschema import Draft202012Validator

from bettong.errors import ValidationError
from bettong.exact import format_rational, parse_rational
from bettong.linear import solve_problem
from bettong.rules import Rules, build_problem, decide, only_readings, read_unit, reading_forms
from bettong.schemas import load_schema, raise_problems
from bettong.second import _path_problem, _read_listed
from bettong.solver import Verdict

_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_DATE = re.compile(
    r"([0-9]{4})(-?)([0-9]{2})\2([0-9]{2})"
)  # YYYY-MM-DD or YYYYMMDD: neither reads as the other
_PRINTED = re.compile(r"[+-]?[0-9]+(?:\.([0-9]+))?")
_DOCUMENT_KEYS = ("id", "title", "file", "sha256", "text", "text_sha256", "from", "to")
# What may stand against the first and the last word of a quote without being part of it.
_OPENING = re.escape("([{\"'\u201c\u2018\u00ab\u201e")
_CLOSING = re.escape(")]}\"'\u201d\u2019\u00bb.,;:!?")
_MIN_WORDS = 5
_TIMEOUT_SECONDS = 60  # for each solve; a case of an example is small
_OUTCOMES = {"fits": "fits", "fails": "contradicts", "undecided": "unknown"}
_NOT_EXACT = "sides_not_exact"
_ADVICE = "move one of the two terms across the equation"
_AGGREGATE_KINDS = ("sum", "mean", "min", "max")
_CUT = "cut from a source"
_FREE = "free text"
_WORK = "work this out from the documents"
# The keys the example schema names: only these go into the path of a problem, any other key may be data.
_EXAMPLE_KEYS = frozenset(
    "schema author agent_id session_id documents from to copies_confirmed missing_codes text_codes "
    "readings_confirmed "
    "document place cases id claim unit_ref files name sha256 origin rows readings verdict outcome equations "
    "left right value low high unknowns".split()
)


def _named(value: object, at: int = 0) -> str:
    """Return an id for the text of an exception, or its position when it does not have the shape of one."""
    return repr(value) if isinstance(value, str) and _ID.fullmatch(value) else f"at position {at}"


def _invalid(detail: str) -> ValidationError:
    return ValidationError(
        f"contract is invalid: {detail}",
        code="contract_invalid",
        next_action="Correct the documents, citations or dates of the contract.",
    )


# Documents and citations.


def row_date(text: str) -> date | None:
    """Return the date a value begins with as YYYY-MM-DD or YYYYMMDD, or None when it begins with neither.

    No errors and no side effects.
    """
    if match := _DATE.match(text):
        try:
            return date(int(match[1]), int(match[3]), int(match[4]))
        except ValueError:
            return None
    return None


def _day(value: object) -> date | None:
    """Return the date of a document's from or to, which is written YYYY-MM-DD only."""
    return row_date(value) if isinstance(value, str) and len(value) == 10 and value[4] == "-" else None


def _document_problem(entry: object, ids: set[str], paths: set[str]) -> str:
    """Return what is wrong with the shape of one document, or "" and note its id and paths."""
    if not isinstance(entry, Mapping):
        return " is not an object"
    keys = set(_DOCUMENT_KEYS)
    if any(name in entry and entry[name] is None for name in ("from", "to")):
        keys.add("open_because")
    if entry.keys() != keys:
        listed = ", ".join(_DOCUMENT_KEYS)
        return f" does not have exactly {listed}, and open_because when and only when from or to is null"
    texts = [name for name in keys if name not in ("from", "to")]
    if not all(isinstance(entry[name], str) and entry[name].strip() for name in texts):
        return ": a field that is not a text"
    if not _ID.fullmatch(entry["id"]):
        return ".id is not an id"
    if entry["id"] in ids:
        return ".id is used twice"
    ids.add(entry["id"])
    for name in ("sha256", "text_sha256"):
        if not _SHA256.fullmatch(entry[name]):
            return f".{name} is not a lowercase SHA-256"
    for name in ("file", "text"):
        if problem := _path_problem(entry[name], paths):
            return f".{name} {problem}"
    for name in ("from", "to"):
        if entry[name] is not None and _day(entry[name]) is None:
            return f".{name} is not a calendar date YYYY-MM-DD"
    if entry["from"] is not None and entry["to"] is not None and entry["from"] > entry["to"]:
        return ".from is after to"
    return ""


def check_documents(folder: Path, documents: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Check the documents of a contract and their files below folder, and return id -> text of the copy.

    Params: folder is that of the contract; documents are {"id", "title", "file", "sha256", "text", "text_sha256",
    "from", "to"}, with "open_because" when from or to is null. Paths are those bettong.second.program_sha256
    takes, each listed once.
    Raises ValidationError: contract_invalid (another shape or path, an id used twice, no calendar date, from after
    to, a copy that is not UTF-8) and document_changed (a file that is missing, behind a link, not regular,
    unreadable or with another hash). No side effects.
    """
    if not isinstance(documents, list | tuple):
        raise _invalid("documents is not a list")
    ids: set[str] = set()
    paths: set[str] = set()
    for at, entry in enumerate(documents):
        if problem := _document_problem(entry, ids, paths):
            raise _invalid(f"documents[{at}]{problem}")
    texts = {}
    for at, entry in enumerate(documents):
        found = {}
        for name, sha256, keep in (("file", "sha256", False), ("text", "text_sha256", True)):
            data = _read_listed(folder, entry[name], entry[sha256], keep=keep)
            if data is None:
                raise ValidationError(
                    f"a file of a document is missing or changed: {entry[name]}",
                    code="document_changed",
                    next_action="Restore the file, or list its new hash in a new contract version.",
                )
            found[name] = data
        try:
            texts[entry["id"]] = found["text"].decode("utf-8")
        except UnicodeDecodeError:  # its text holds the bytes, so it is not chained
            raise _invalid(f"documents[{at}].text is not UTF-8") from None
    return texts


def _citations(claim: Mapping[str, Any]) -> Iterator[tuple[str, str, Any, bool]]:
    """Yield (reading id, what, cites, placed) for every part of a claim that must cite, or does.

    placed: a reading or a "lab" claim, which must cite and says where. Else "what" names the text the optional
    citation stands beside: a source's silence, a reason for exactness, or a constant.
    Raises ValidationError (contract_invalid) for "cites" anywhere else in those parts.
    """

    def beside(part: Mapping[str, Any], needed: str, what: str) -> None:
        if needed not in part:
            raise _invalid(f"claim {_named(claim.get('id'))}: {what}: cites without {needed}")

    if claim.get("check") == "lab":
        yield "", "", claim.get("cites"), True
        return
    if claim.get("check") != "linear" or "cites" in claim:
        raise _invalid(f"claim {_named(claim.get('id'))}: not a lab claim, nor a linear one without cites")
    for table, expected in sorted(claim["expect"].items()):
        if "cites" in expected:
            beside(expected, "unstated", f"expect.{table}")
            yield "", f"expect.{table}", expected["cites"], False
    for reading in claim["readings"]:
        name = reading["id"]
        yield name, "", reading.get("cites"), True
        for ref, use in sorted(reading["uses"].items()):
            if "cites" in use:
                beside(use, "exact_because", f"uses.{ref}")
                yield name, f"uses.{ref}", use["cites"], False
        for number, equation in enumerate(reading["equations"]):
            for side in ("left", "right"):
                for at, term in enumerate(equation[side]):
                    for factor, item in enumerate((term, *term.get("times", ()))):
                        if "cites" in item:
                            where = f"equations[{number}].{side}[{at}]"
                            where += f".times[{factor - 1}]" if factor else ""
                            beside(item, "constant", where)
                            yield name, where, item["cites"], False


def _quoted(quote: str, text: str) -> bool:
    """Return True when text holds quote as whole words; both with single spaces. Nothing else is folded."""
    return re.search(rf"(?<!\S)[{_OPENING}]*{re.escape(quote)}[{_CLOSING}]*(?!\S)", text) is not None


def check_citations(claims: Sequence[Mapping[str, Any]], texts: Mapping[str, str]) -> None:
    """Check that every reading of a "linear" claim and every "lab" claim quotes a document, word for word.

    Params: claims of a contract; texts as check_documents returns them. A reading and a lab claim hold "cites",
    at least one {"document", "quote", "place"}; a use with exact_because, an unstated expectation and a constant
    may hold "cites", each {"document", "quote"}. Each run of white space counts as one space, in quote and text.
    A quote has at least 5 words and begins and ends where a word does.
    Raises ValidationError: contract_invalid (another shape, an unknown document, a document nobody cites) and
    citation_not_found (every missing, short or unfound quote together). No side effects.
    """
    broken: set[str] = set()
    missing: set[str] = set()
    cited: set[str] = set()
    plain = {name: " ".join(text.split()) for name, text in texts.items()}
    for index, claim in enumerate(claims):
        for reading, what, cites, placed in _citations(claim):
            parts = (
                f"claim {_named(claim.get('id'), index)}",
                reading and f"reading {_named(reading)}",
                what,
            )
            at = ", ".join(part for part in parts if part)
            if placed and (cites is None or cites == []):
                missing.add(f"{at}: no citation")
                continue
            if not isinstance(cites, list) or not cites:
                broken.add(f"{at}: cites is not a list of at least one citation")
                continue
            keys = {"document", "quote", "place"} if placed else {"document", "quote"}
            for number, cite in enumerate(cites):
                here = f"{at}, cites[{number}]"
                if not (
                    isinstance(cite, Mapping)
                    and cite.keys() == keys
                    and all(isinstance(value, str) and value.strip() for value in cite.values())
                ):
                    broken.add(f"{here}: not exactly {', '.join(sorted(keys))}, each a text")
                    continue
                document = cite["document"]
                if document not in plain:
                    broken.add(f"{here}: unknown document {_named(document, number)}")
                    continue
                cited.add(document)
                here = f"{here}, document {_named(document, number)}"
                words = cite["quote"].split()
                if sum(any(map(str.isalnum, word)) for word in words) < _MIN_WORDS:
                    missing.add(f"{here}: fewer than {_MIN_WORDS} words")
                elif not _quoted(" ".join(words), plain[document]):
                    missing.add(f"{here}: the quote is not in the text copy")
    correct = "Correct the listed citations."
    raise_problems("contract", broken, code="contract_invalid", next_action=correct)
    raise_problems(
        "citations",
        missing,
        code="citation_not_found",
        next_action="Quote at least 5 words as they stand in the text copy of the cited document.",
    )
    unused = {
        f"document {_named(name, at)}: nobody cites it" for at, name in enumerate(plain) if name not in cited
    }
    raise_problems("contract", unused, code="contract_invalid", next_action=correct)


def _cited(claim: Mapping[str, Any]) -> tuple[dict[str, set[str]], set[str]]:
    """Return reading -> the documents it cites, and the readings that cite for themselves. "lab" claim: "lab"."""
    lab = claim["check"] == "lab"
    cited: dict[str, set[str]] = {
        name: set() for name in (["lab"] if lab else [reading["id"] for reading in claim["readings"]])
    }
    quoted: set[str] = set()
    for reading, _, cites, placed in _citations(claim):
        if lab:
            reading = "lab"
        if reading and cites:
            cited[reading].update(cite["document"] for cite in cites)
            if placed:
                quoted.add(reading)
    return cited, quoted


def row_dates(
    rules: Rules,
    contract_part: Mapping[str, Any],
    claim_id: str,
    rows: Mapping[str, Sequence[Mapping[str, str]]],
) -> list[date | None]:
    """Return the dates of one unit's rows, as effective takes them: none for a claim with "undated_because".

    Params: contract_part holds the "tables" and "claims" of a checked contract, rules compiled from them; rows are
    those of the claim's tables. Each table of a dated claim names "date_field", a text field, or has its own
    "undated_because"; its rows then give no date.
    Raises ValidationError: claim_unknown, and contract_invalid (a table with neither, a date_field that is no text
    field, a dated claim without any dated table). No side effects.
    """
    tables = rules.claim_tables(claim_id)
    claim = next(claim for claim in contract_part["claims"] if claim["id"] == claim_id)
    if "undated_because" in claim:
        return []
    dated = []
    for table in contract_part["tables"]:
        name = table.get("date_field")
        if table["id"] not in tables or name is None and "undated_because" in table:
            continue
        field = rules.tables[table["id"]].fields.get(name)
        if field is None or field.number:
            raise _invalid(
                f"claim {_named(claim_id)}: table {_named(table['id'])} has neither a text field as date_field "
                "nor undated_because"
            )
        dated.append((table["id"], name))
    if not dated:
        raise _invalid(f"claim {_named(claim_id)}: no table has a date, so the claim needs undated_because")
    return [row_date(row[name]) for table, name in dated for row in rows.get(table, ())]


def effective(
    claims: Sequence[Mapping[str, Any]],
    documents: Sequence[Mapping[str, Any]],
    claim_id: str,
    dates: Iterable[date | None],
) -> list[str] | None:
    """Return the ids of the readings of a claim that apply to a unit, in declared order, or None for "no_date".

    Params: claims and documents of a checked contract; dates as row_dates returns them. A reading applies when
    every date lies inside every document it cites, ends included. All readings of a claim with "undated_because"
    apply. None means that it cannot be told: no date at all, or a row without a readable one. An empty list means
    that every date is readable and no reading applies. A "lab" claim counts as one reading, "lab", that cites
    what the claim cites.
    Raises ValidationError: claim_unknown (no such claim) and contract_invalid (also a reading whose documents
    share no day). No side effects.
    """
    claim = next((claim for claim in claims if claim["id"] == claim_id), None)
    if claim is None:
        raise ValidationError(
            f"no claim {_named(claim_id)}", code="claim_unknown", next_action="Name a declared claim."
        )
    spans = {
        entry["id"]: (
            date.min if entry["from"] is None else _day(entry["from"]),
            date.max if entry["to"] is None else _day(entry["to"]),
        )
        for entry in documents
    }
    cited, quoted = _cited(claim)
    if any(name not in spans for names in cited.values() for name in names):
        raise _invalid(f"claim {_named(claim_id)}: a citation of an unknown document")
    valid = {}  # reading: the first and the last day on which all its documents are valid
    for reading, found in cited.items():
        if reading not in quoted:
            continue
        start = max(spans[name][0] or date.max for name in found)
        end = min(spans[name][1] or date.min for name in found)
        if start > end:
            raise _invalid(f"claim {_named(claim_id)}, reading {_named(reading)}: its documents share no day")
        valid[reading] = start, end
    if "undated_because" in claim:
        return list(valid)
    days = list(dates)
    if not days or None in days:
        return None
    known = [day for day in days if day is not None]
    return [name for name, (start, end) in valid.items() if all(start <= day <= end for day in known)]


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


def _used_fields(rules: Rules, claim_id: str) -> list[tuple[str, str]]:
    """Return (table, field) of each field a claim uses, those only filtered on or counted by included, sorted."""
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


def _reading_names(rules: Rules) -> dict[str, list[str]]:
    return {
        claim_id: [reading.id for reading in claim.readings] or ["lab"]
        for claim_id, claim in rules.claims.items()
    }


def _items(reading: Any) -> list[Any]:
    """Return every term and factor of a reading."""
    return [item for _, terms in reading.equations for _, term in terms for item in (term, *term.times)]


def _text_fields(rules: Rules, contract_part: Mapping[str, Any]) -> dict[tuple[str, str], set[str]]:
    """Return (table, field) -> the codes the contract's filters name, for each text field of the claims' tables
    that is neither key nor date.
    """
    used = {table for claim in rules.claims.values() for table in claim.tables}
    dates = {(table["id"], table.get("date_field")) for table in contract_part["tables"]}
    found: dict[tuple[str, str], set[str]] = {
        (table_id, name): set()
        for table_id, table in rules.tables.items()
        if table_id in used
        for name, field in table.fields.items()
        if not field.number and name not in table.key and (table_id, name) not in dates
    }
    for claim in rules.claims.values():
        for item in (item for reading in claim.readings for item in _items(reading)):
            for name, keep, drop in item.where:
                if (item.table, name) in found:
                    missing = rules.tables[item.table].fields[name].missing
                    found[item.table, name] |= ((keep or frozenset()) | drop) - missing
    return found


def _whole(rules: Rules, example: Mapping[str, Any], contract_part: Mapping[str, Any]) -> Iterator[Mismatch]:
    """Yield what the author says of the documents, the codes and the readings that is not so.

    A name that only the example has is not repeated: it is "unknown", with its position in the example.
    """

    def wrong(name: str, expected: str | None, reading: str = "") -> Mismatch:
        return Mismatch("", None, reading, None, "", name, expected)

    spans = {entry["id"]: entry for entry in contract_part["documents"]}
    given = example["documents"]
    for name in spans:
        if name not in given:
            yield wrong(f"document {_named(name)}", None)
            continue
        for end in ("from", "to"):
            if given[name][end] != spans[name][end]:
                yield wrong(f"document {_named(name)} {end}", given[name][end])
    for at, name in enumerate(given):
        if name not in spans:
            yield wrong(f"unknown document at position {at}", None)
    if set(example["copies_confirmed"]) != spans.keys():
        yield wrong("copies_confirmed", ", ".join(sorted(example["copies_confirmed"])))

    declared = {
        f"{table_id}.{name}": field
        for table_id, table in rules.tables.items()
        for name, field in table.fields.items()
    }
    used = {f"{table}.{name}" for claim_id in rules.claims for table, name in _used_fields(rules, claim_id)}
    codes = example["missing_codes"]
    for ref in sorted({ref for ref in used if declared[ref].number} - codes.keys()):
        yield wrong(f"missing_codes {ref}", None)
    for at, (ref, found) in enumerate(codes.items()):
        if ref not in declared:
            yield wrong(f"missing_codes of unknown field at position {at}", None)
        elif not declared[ref].number or set(found) != declared[ref].missing:
            yield wrong(f"missing_codes {ref}", None)

    named = {f"{table}.{name}": found for (table, name), found in _text_fields(rules, contract_part).items()}
    codes = example["text_codes"]
    for ref, filtered in named.items():
        if ref not in codes or not filtered <= set(() if codes[ref] == _FREE else codes[ref]):
            yield wrong(f"text_codes {ref}", None)
    for at, ref in enumerate(codes):
        if ref not in declared:
            yield wrong(f"text_codes of unknown field at position {at}", None)

    readings = _reading_names(rules)
    cited = {claim["id"]: _cited(claim)[0] for claim in contract_part["claims"]}
    confirmed = example["readings_confirmed"]
    for claim_id, names in readings.items():
        for name in names:
            found = confirmed.get(claim_id, {}).get(name)
            if found is None or found["document"] not in cited[claim_id][name]:
                expected = None if found is None else found["document"]
                yield wrong(f"readings_confirmed of claim {_named(claim_id)}", expected, name)
    for at, (claim_id, found) in enumerate(confirmed.items()):
        if claim_id not in readings:
            yield wrong(f"readings_confirmed of unknown claim at position {at}", None)
            continue
        for number, name in enumerate(found):
            if name not in readings[claim_id]:
                head = f"readings_confirmed of claim {_named(claim_id)}"
                yield wrong(f"{head}, unknown reading at position {number}", None)


def check_example(
    rules: Rules, example: Mapping[str, Any], contract_part: Mapping[str, Any]
) -> list[Mismatch]:
    """Return every point on which a worked example and Bettong differ: none when they agree.

    Params: example is the parsed example.json; contract_part holds the "tables", "claims" and "documents" of a
    checked contract, the documents already checked; rules are compiled from the same tables and claims.
    The example gives every document's from and to, confirms every copy, gives the missing codes of every number
    field the claims use, the codes of every text field of their tables that is neither key nor date (all that a
    filter of the contract names, or "free text" when there is none) and where it found every reading (a "lab"
    claim is the reading "lab"), in a document that the reading cites. Each case gives
    rows for exactly its claim's tables, and for a "linear" claim every reading, each number of each side (compared
    by value), each outcome and the verdict. Only the readings that effective names are decided: the others are
    "not_effective" without equations; with no_date every reading is "unknown" without equations. A case in which
    no reading applies is a mismatch. Of a "lab" claim only the shape of the rows, and the verdict of a case with
    no_date, are checked. No file of the example is opened, and its author is not compared with anyone.
    The order is fixed: the example as a whole, then case by case.
    Raises ValidationError: schema_invalid, reading_not_supported (a reading the author did not find),
    contract_invalid (dates, as row_dates and effective) and, from deciding, PreconditionError (solver_missing).
    """
    _check_shape(example)
    confirmed = example["readings_confirmed"]
    unsupported = [
        f"claim {_named(claim_id)}, reading {_named(name)}"
        for claim_id, names in _reading_names(rules).items()
        for name in names
        if confirmed.get(claim_id, {}).get(name) == "not_found"
    ]
    raise_problems(
        "readings",
        unsupported,
        code="reading_not_supported",
        next_action="Correct the reading, or cite the document that states it, in a new contract version.",
    )
    found = list(_whole(rules, example, contract_part))
    for position, case in enumerate(example["cases"]):
        found.extend(_case(rules, contract_part, position, case))
    return found


def _fits_wider(
    rules: Rules, claim_id: str, reading_id: str, rows: Mapping[str, Sequence[Mapping[str, str]]]
) -> bool:
    built = build_problem(rules, claim_id, reading_id, rows, widen=2)
    if isinstance(built, str):
        return False
    return solve_problem(built, timeout_seconds=_TIMEOUT_SECONDS).verdict == Verdict.SAT


def _passing(rules: Rules, term: Any, rows: Sequence[Mapping[str, str]]) -> Iterator[Mapping[str, str]]:
    """Yield the rows that every filter of a term keeps."""
    fields = rules.tables[term.table].fields
    for row in rows:
        if all(
            row[name] not in drop
            and row[name] not in fields[name].missing
            and (keep is None or row[name] in keep)
            for name, keep, drop in term.where
        ):
            yield row


def _number(text: str) -> Fraction | None:
    try:
        return parse_rational(text)
    except ValidationError:
        return None


def _nonzero(field: Any, text: str) -> bool:
    return text not in field.missing and bool(_number(text))


def _nonzero_numbers(field: Any) -> int:
    """Return how many different numbers other than zero a field's limits allow: 0, 1, or 2 for two and more."""
    if field.low is None or field.high is None:
        return 2
    if not field.whole:
        return 2 if field.low < field.high else int(field.low != 0)
    low, high = math.ceil(field.low), math.floor(field.high)
    return min(2, high - low + 1 - (low <= 0 <= high))


def _zero_or_one(field: Any) -> bool:
    """Return True when a field's limits allow no other number than 0 and 1."""
    if field.low is None or field.high is None:
        return False
    if field.whole:
        return math.ceil(field.low) >= 0 and math.floor(field.high) <= 1
    return field.low == field.high and field.low in (0, 1)


def _value(rules: Rules, term: Any, rows: Mapping[str, Sequence[Mapping[str, str]]]) -> Fraction:
    """Return the value of a term over one unit's printed numbers, 0 also when a number cannot be read."""
    if term.kind == "constant":
        value = term.number
    elif term.kind == "field":
        value = _number(rows[term.table][0][term.name]) or Fraction()
    else:
        chosen = list(_passing(rules, term, rows[term.table]))
        numbers = [
            Fraction(1)
            if term.kind == "count"
            else (_number(row[term.name]) or Fraction())
            * (_number(row[term.weight]) or Fraction() if term.weight else 1)
            for row in chosen
        ]
        if term.kind in ("min", "max"):
            value = (min if term.kind == "min" else max)(numbers, default=Fraction())
        else:
            value = sum(numbers, Fraction()) / (len(numbers) if term.kind == "mean" and numbers else 1)
    for factor in term.times:
        value *= _value(rules, factor, rows)
    return value


def _bound(rules: Rules, terms: Sequence[Any], end: int) -> Fraction | None:
    """Return a number that a side cannot pass, by the declared limits: end 0 from below, 1 from above.

    None when the limits set none, or it takes more than constant factors to tell.
    """
    total = Fraction()
    for term in terms:
        if term.weight or any(factor.kind != "constant" for factor in term.times):
            return None
        scale = math.prod((factor.number for factor in term.times), start=Fraction(1))
        if term.kind == "constant":
            ends: tuple[Fraction | None, Fraction | None] = (term.number, term.number)
        elif term.kind == "count":
            ends = (Fraction(), None)
        else:
            field = rules.tables[term.table].fields[term.name]
            ends = (field.low, field.high)
            if term.kind == "sum":  # over any number of rows
                ends = (
                    Fraction() if field.low is not None and field.low >= 0 else None,
                    Fraction() if field.high is not None and field.high <= 0 else None,
                )
        limit = ends[end if scale >= 0 else 1 - end]
        if limit is None:
            return None
        total += scale * limit
    return total


def _ranges(entry: Mapping[str, Any]) -> tuple[Fraction, Fraction, Fraction, Fraction]:
    return tuple(parse_rational(entry[side][end]) for side in ("left", "right") for end in ("low", "high"))  # type: ignore[return-value]


def _meets(relation: str, entry: Mapping[str, Any]) -> bool:
    low, high, other_low, other_high = _ranges(entry)
    return (relation == ">=" or low <= other_high) and (relation == "<=" or high >= other_low)


def _wholly(word: str, entry: Mapping[str, Any]) -> bool:
    low, high, other_low, other_high = _ranges(entry)
    return high < other_low if word == "below" else low > other_high


_Unit = Mapping[str, Sequence[Mapping[str, str]]]
_Need = tuple[str, bool | None]  # what is asked and whether the cases have it, or an exemption and None


def _equation_needs(
    rules: Rules,
    claim_id: str,
    reading: Any,
    at: str,
    fits: list[_Unit],
    counting: list[_Unit],
    single: set[str],
) -> Iterator[_Need]:
    """Yield what the cases of one "linear" reading must show of its equations and terms."""
    computed = [sides(rules, claim_id, rows)[reading.id] for rows in counting]
    asked_nonzero: list[tuple[int, str]] = []  # (equation, side)
    aggregates: list[tuple[Any, int, bool]] = []  # (term, rows other than zero, and they differ)
    for number, (_, terms) in enumerate(reading.equations):
        by_side = [
            [term for sign, term in terms if sign == way and term.kind != "unknown"] for way in (1, -1)
        ]
        where = f"{at}, equation {number + 1}"
        for side, mine, other in zip(("left", "right"), by_side, by_side[::-1], strict=True):
            if all(item.kind == "constant" for term in mine for item in (term, *term.times)):
                continue
            if all(item.kind == "constant" for term in other for item in (term, *term.times)):
                yield f"{where}: the {side} side may be 0, as the other is only constants", None
            else:
                asked_nonzero.append((number, side))
        for word, end in (("below", 0), ("above", 1)):
            limit = _bound(rules, by_side[0], end), _bound(rules, by_side[1], 1 - end)
            if None not in limit and (limit[0] >= limit[1] if word == "below" else limit[0] <= limit[1]):  # type: ignore[operator]
                yield (
                    f"{where}: no case with the left side {word} the right: the declared limits exclude it",
                    None,
                )
                continue
            yield (
                f"{where}: no case it fits or contradicts with the left side wholly {word} the right and every "
                "other equation met",
                any(
                    _wholly(word, found[number])
                    and all(
                        _meets(relation, found[at_])
                        for at_, (relation, _) in enumerate(reading.equations)
                        if at_ != number
                    )
                    for found in computed
                    if isinstance(found, list)
                ),
            )
    for term in _items(reading):
        if term.kind not in _AGGREGATE_KINDS:
            continue
        field = rules.tables[term.table].fields[term.name]
        allowed = _nonzero_numbers(field)
        if term.table in single:
            yield f"{at}: one row of {term.table} is expected, so no two numbers under a sum or such", None
        elif allowed < 2:
            yield (
                f"{at}: the limits of {term.table}.{term.name} allow {allowed} number(s) other than zero",
                None,
            )
        if term.table not in single and allowed:
            aggregates.append((term, 2, allowed > 1))

    def shows(rows: _Unit) -> bool:
        found = sides(rules, claim_id, rows)[reading.id]
        if not all(parse_rational(found[number][side]["value"]) for number, side in asked_nonzero):
            return False
        for term, least, differ in aggregates:
            numbers = [_number(row[term.name]) for row in _passing(rules, term, rows[term.table])]
            nonzero = [number for number in numbers if number]
            if len(set(nonzero) if differ else nonzero) < least:
                return False
        return True

    # D18: no factor can hide behind a 0 or a 1.
    fields = []
    for table_id in rules.claims[claim_id].tables:
        for name, field in rules.tables[table_id].fields.items():
            if field.number and not _zero_or_one(field):
                fields.append((table_id, name, field))
            elif field.number and (not _nonzero_numbers(field) or (field.low or 0) > 0):
                yield f"{at}: {table_id}.{name} may be 0 or 1, as its limits allow one number only", None
            elif field.number:
                # A weight or factor that is 0 or 1 shows only in a row where it is 0 and the rest is not.
                yield (
                    f"{at}: no case it fits or contradicts with {table_id}.{name} 0 in a row whose other numbers "
                    "are not 0",
                    any(
                        _number(row[name]) == 0
                        and all(
                            _nonzero(other, row[key])
                            for key, other in rules.tables[table_id].fields.items()
                            if other.number and not _zero_or_one(other)
                        )
                        for rows in counting
                        for row in rows[table_id]
                    ),
                )
    terms = []
    for term in (term for _, found in reading.equations for _, term in found if term.kind != "unknown"):
        limited = (
            term.table and term.name and not _nonzero_numbers(rules.tables[term.table].fields[term.name])
        )
        if term.kind == "constant" and not term.number or limited:
            yield f"{at}: a term that can only be 0 may be 0", None
        else:
            terms.append(term)

    def bare(rows: _Unit) -> bool:
        return all(
            row[name] not in field.missing and _number(row[name]) not in (None, 0, 1)
            for table_id, name, field in fields
            for row in rows[table_id]
        ) and all(_value(rules, term, rows) for term in terms)

    if fits:
        yield (
            f"{at}: no case that fits with a value other than zero on both sides of each equation, and two "
            "different values other than zero under each sum, mean, maximum or minimum",
            any(map(shows, fits)),
        )
        yield (
            f"{at}: no case that fits in which no number of the claim's tables is 0 or 1 and no term is 0",
            any(map(bare, fits)),
        )


def _code_needs(
    rules: Rules,
    reading: Any,
    at: str,
    tables: Iterable[str],
    listed: Mapping[tuple[str, str], set[str]],
    fits: list[_Unit],
    counting: list[_Unit],
    any_case: list[_Unit],
    single: set[str],
) -> Iterator[_Need]:
    """Yield what the cases of one reading ("lab": reading None) must show of the codes of text fields."""
    items = _items(reading) if reading else []
    for (table_id, name), codes in listed.items():
        if table_id not in tables:
            continue
        table = rules.tables[table_id]
        ref = f"{table_id}.{name}"

        # shortcut: of the claim's numbers, one that can only be 0 counts as there when it is 0.
        def full(rows: _Unit, tables: Iterable[str] = tables) -> bool:
            return all(
                row[key] not in field.missing and (not _nonzero_numbers(field) or _number(row[key]) != 0)
                for at_ in tables
                for row in rows[at_]
                for key, field in rules.tables[at_].fields.items()
                if field.number
            )

        filters = [
            (keep, drop)
            for item in items
            if item.table == table_id
            for key, keep, drop in item.where
            if key == name
        ]
        for number, code in enumerate(sorted(codes), 1):
            missing = code in table.fields[name].missing
            read = not missing and all(
                code not in drop and (keep is None or code in keep) for keep, drop in filters
            )
            alone = [
                rows
                for rows in (counting if read else any_case)
                if rows[table_id] and all(row[name] == code for row in rows[table_id]) and full(rows)
            ]
            if read:
                yield (
                    f"{at}: no case it fits or contradicts in which every row of {table_id} has code {number} of "
                    f"{ref}, with every number there and none 0",
                    bool(alone),
                )
                continue
            # No decided case may be possible. A fitting case recoded leaves only the code to decide the outcome.
            yield (
                f"{at}: not every term reads a row with code {number} of {ref}, so no decided case is asked",
                None,
            )
            yield (
                f"{at}: no case that is one that fits with only {ref} set to code {number} in every row of "
                f"{table_id}",
                any(
                    all(
                        _bag(one[at_])
                        == _bag([{**row, name: code} for row in fit[at_]] if at_ == table_id else fit[at_])
                        for at_ in tables
                    )
                    for one in alone
                    for fit in fits
                ),
            )
        # D19: every code once holds each maximum and minimum, so that a filter nobody declared shows.
        for term in items:
            if term.table != table_id or term.kind not in ("min", "max"):
                continue
            field = table.fields[term.name]
            sign = 1 if term.kind == "max" else -1
            for number, code in enumerate(sorted(codes), 1):
                dropped = any(code in drop for _, drop in filters)
                unlisted = any(
                    keep is not None and code not in keep and code not in drop for keep, drop in filters
                )
                if (
                    code in table.fields[name].missing
                    or unlisted
                    or dropped
                    and table_id in single
                    or field.low is not None
                    and field.low == field.high
                ):
                    yield f"{at}: code {number} of {ref} need not hold the {term.kind} of {term.name}", None
                    continue
                held = False
                for rows in counting:
                    mine: list[Fraction] = []
                    others: list[Fraction] = []
                    for row in rows[table_id]:
                        if (value := _number(row[term.name])) is not None and row[
                            term.name
                        ] not in field.missing:
                            (mine if row[name] == code else others).append(sign * value)
                    held = held or bool(mine) and (not others or max(mine) > max(others))
                yield (
                    f"{at}: no case it fits or contradicts in which a row with code {number} of {ref} alone holds "
                    f"the {term.kind} of {term.name} over all rows",
                    held,
                )


def _bag(rows: Sequence[Mapping[str, str]]) -> Counter[tuple[tuple[str, str], ...]]:
    return Counter(tuple(sorted(row.items())) for row in rows)


def _decimals(field: Any, text: str) -> int | None:
    match = None if text in field.missing else _PRINTED.fullmatch(text)
    return None if match is None else len(match[1] or "")


def _reprinted(rules: Rules, tables: Sequence[str], cell: tuple[str, str], one: _Unit, other: _Unit) -> bool:
    """Return True when the units differ only in how the number of the record's cell is printed."""
    table_id, name = cell
    if not one[table_id] or not other[table_id]:
        return False
    first, second = one[table_id][0][name], other[table_id][0][name]
    field = rules.tables[table_id].fields[name]
    places = _decimals(field, first), _decimals(field, second)
    if None in places or places[0] == places[1] or _number(first) != _number(second):
        return False
    same = {table_id: [{**other[table_id][0], name: first}]}
    return all(_bag(one[at]) == _bag(same.get(at, other[at])) for at in tables)


def _claim_needs(rules: Rules, claim_id: str, cases: list[Mapping[str, Any]]) -> Iterator[_Need]:
    """Yield what the cases of one claim must show beside its readings: rows, printed forms, missing codes."""
    claim = rules.claims[claim_id]
    head = f"claim {_named(claim_id)}"
    fits = [case["rows"] for case in cases if case["verdict"] == "SAT"]
    used = [(at, name) for at, name in _used_fields(rules, claim_id) if rules.tables[at].fields[name].number]
    terms = [item for reading in claim.readings for item in _items(reading)]
    for table_id in claim.tables:
        table = rules.tables[table_id]
        if not fits:  # "no case that fits" says it
            continue
        if not table.reported:
            read = [term for term in terms if term.table == table_id and term.kind in _AGGREGATE_KINDS]
            kind, argument = claim.expect.get(table_id, ("", None))
            expected = argument if kind == "count" else len(argument) if kind == "keys" else None
            if (
                read
                and expected is not None
                and expected <= max(1, len({term.where for term in read if term.where}))
            ):
                yield (
                    f"{head}: one row of {table_id} fewer than expected may leave a sum or such no row",
                    None,
                )
                read = []
            yield (
                f"{head}: no case that fits beside one that has one row of {table_id} fewer and is otherwise the "
                "same",
                any(
                    len(one[table_id]) == len(other["rows"][table_id]) + 1
                    and not _bag(other["rows"][table_id]) - _bag(one[table_id])
                    and all(
                        _bag(one[name]) == _bag(other["rows"][name])
                        for name in claim.tables
                        if name != table_id
                    )
                    and all(list(_passing(rules, term, other["rows"][table_id])) for term in read)
                    for one in fits
                    for other in cases
                ),
            )
            continue
        for name, field in table.fields.items():
            if field.number:
                yield (
                    f"{head}: no case that is one that fits with only {table_id}.{name} printed with another count of "
                    "decimals",
                    any(
                        _reprinted(rules, claim.tables, (table_id, name), one, other["rows"])
                        for one in fits
                        for other in cases
                    ),
                )

    for table_id, name in used:
        for number, code in enumerate(sorted(rules.tables[table_id].fields[name].missing), 1):
            yield (
                f"{head}: no case with missing code {number} of {table_id}.{name}",
                any(row[name] == code for case in cases for row in case["rows"][table_id]),
            )


def _needs(
    rules: Rules, cases: list[Mapping[str, Any]], listed: Mapping[tuple[str, str], set[str]]
) -> Iterator[_Need]:
    """Yield every requirement of the cases of a worked example, and every exemption from one.

    An exemption is worked out from the rules alone, and only where they make the thing impossible; where that is in
    doubt, the requirement stays. cases are those Bettong agrees with; listed holds the codes of the text fields.
    """
    for claim_id, claim in rules.claims.items():
        own = [case for case in cases if case["claim"] == claim_id]
        every = [case["rows"] for case in own]
        head = f"claim {_named(claim_id)}"
        single = {
            table
            for table, (kind, argument) in claim.expect.items()
            if kind == "count" and argument == 1 or kind == "keys" and len(argument) == 1
        }
        for reading in claim.readings:
            at = f"{head}, reading {_named(reading.id)}"
            found: dict[str, list[_Unit]] = {
                "fits": [],
                "contradicts": [],
                "unknown": [],
                "not_effective": [],
            }
            for case in own:
                found[case["readings"][reading.id]["outcome"]].append(case["rows"])
            fits, counting = found["fits"], found["fits"] + found["contradicts"]
            yield f"{at}: no case that fits", bool(fits)
            # A radius that, doubled, still moves no whole number is none.
            if all(
                kind == "constant"
                and (not radius or rules.tables[table].fields[name].whole and 2 * radius < 1)
                for (table, name), (kind, radius) in reading.radius.items()
            ):
                yield f"{at}: no case that contradicts it", bool(found["contradicts"])
            else:
                yield (
                    f"{at}: no case that contradicts it and fits with every radius doubled",
                    any(_fits_wider(rules, claim_id, reading.id, rows) for rows in found["contradicts"]),
                )
            yield from _equation_needs(rules, claim_id, reading, at, fits, counting, single)
            yield from _code_needs(rules, reading, at, reading.tables, listed, fits, counting, every, single)
        if not claim.readings:
            verdicts = {case["verdict"] for case in own}
            for word in ("SAT", "UNSAT"):
                yield f"{head}: no case of verdict {word}", word in verdicts
            if {"SAT", "UNSAT"} <= verdicts:
                yield (
                    f"{head}: no SAT and UNSAT case with the same records whose published number differs by one unit "
                    "in its last printed place",
                    any(
                        _one_step(rules, claim_id, one["rows"], other["rows"])
                        for one in own
                        if one["verdict"] == "SAT"
                        for other in own
                        if other["verdict"] == "UNSAT"
                    ),
                )
            fits = [case["rows"] for case in own if case["verdict"] == "SAT"]
            counting = [case["rows"] for case in own if case["verdict"] in ("SAT", "UNSAT")]
            numbers = [
                (table, name, field)
                for table in claim.tables
                for name, field in rules.tables[table].fields.items()
                if field.number and not _zero_or_one(field)
            ]
            if fits:
                yield (
                    f"{head}: no case that fits in which no number of the claim's tables is 0 or 1",
                    any(
                        all(
                            row[name] not in field.missing and _number(row[name]) not in (None, 0, 1)
                            for table, name, field in numbers
                            for row in rows[table]
                        )
                        for rows in fits
                    ),
                )
            yield from _code_needs(rules, None, head, claim.tables, listed, fits, counting, every, single)
        yield from _claim_needs(rules, claim_id, own)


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


def missing_cases(rules: Rules, example: Mapping[str, Any], contract_part: Mapping[str, Any]) -> list[str]:
    """Return what the cases of a worked example do not cover: nothing when they are enough.

    Params: as check_example. Only cases on which it finds nothing count; a case counts for a reading that it fits or
    contradicts. exemptions says what is not asked, because the contract makes it impossible.
    Each reading of a "linear" claim needs: a case that fits it; a case that contradicts it but fits with every radius
    doubled (where no radius moves a number, one that contradicts it); for each equation a case with the left side
    wholly below the right and one with it wholly above, every other equation met; a case that fits with no side 0
    and two different numbers other than zero under each sum, mean, maximum and minimum; a case that fits with no
    number of the claim's tables 0 or 1 and no term 0, and for a number limited to 0 or 1 a case where it is 0. Each
    code of a text field (the example's and the contract's) stands in every row of a case with no number missing or
    0: a case that fits or contradicts, or, where not every term reads such a row, a fitting case with only that code
    set. Each code alone once holds each maximum and minimum.
    A "lab" claim needs a case of verdict SAT and one of UNSAT, two such with the same records and a published number
    one unit of its last printed place apart, a SAT case without a number 0 or 1, and the codes as above.
    Each claim needs, for each record table, a case that fits beside one with one row fewer, in which every filtered
    sum, mean, maximum or minimum still reads a row; for each published number a case that fits beside one with only
    that number printed with another count of decimals; and every missing code of every number field it uses in a
    case, numbered by the sorted order of the field's codes. For each suffix of the example's files, one file is "cut
    from a source".
    Raises ValidationError as check_example, but never reading_not_supported.
    """
    _check_shape(example)
    agreed = [
        case
        for at, case in enumerate(example["cases"])
        if next(_case(rules, contract_part, at, case), None) is None
    ]
    listed = _text_fields(rules, contract_part)
    for (table, name), codes in listed.items():
        given = example["text_codes"].get(f"{table}.{name}", _FREE)
        codes.update(() if given == _FREE else given)
    missing = [line for line, met in _needs(rules, agreed, listed) if met is False]
    files = [file for case in agreed for file in case["files"]]
    formats = {(PurePosixPath(file["name"]).suffix.lower(), file["origin"] == _CUT) for file in files}
    missing += [
        f"files: none of suffix {suffix!r} is {_CUT}"
        for suffix, cut in sorted(formats)
        if not cut and (suffix, True) not in formats
    ]
    return list(dict.fromkeys(missing))


def exemptions(rules: Rules, contract_part: Mapping[str, Any]) -> list[str]:
    """Return what missing_cases does not ask of any example of this contract, and why, for audit and reviewers.

    Params: as check_example. Each line comes from the contract alone, never from an example. No side effects.
    """
    listed = _text_fields(rules, contract_part)
    return list(dict.fromkeys(line for line, met in _needs(rules, [], listed) if met is None))


# The contract in words.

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


def _quantities(terms: Sequence[Mapping[str, Any]], unknowns: Mapping[str, Any]) -> str:
    """Return which quantities stand on one side: no constant, factor, weight, filter or way of combining rows."""
    found: dict[str, None] = {}
    for term in terms:
        if "constant" in term:
            continue
        if "unknown" in term:
            unknown = unknowns[term["unknown"]]
            meaning, unit = _line(unknown["meaning"]), _line(unknown["unit"])
            found[f"the unpublished number {term['unknown']}: {meaning} (unit: {unit})"] = None
        elif "field" in term:
            found[term["field"]] = None
        elif "count" in term:
            found[f"the number of rows of table {term['count']}"] = None
        else:
            ref = next(term[kind] for kind in _AGGREGATE_KINDS if kind in term)
            found[f"{ref}, over the rows of its table"] = None
    return "; ".join(found) or "none"


def for_author(contract_part: Mapping[str, Any], rules: Rules) -> str:
    """Return what the author of a worked example is told: the structure and descriptions of a contract, no answer.

    Params: as in_words. It holds no constant, limit, filter, missing code, expected row, factor, date or quote.
    It names the tables a claim uses, those used only to count rows or as a factor included, since the author needs
    their rows; else it is the same whatever those are. Titles, file names, descriptions, meanings and the units of fields and of
    unpublished numbers are the contract's own texts and are shown as they are, whatever they say. No side effects.
    """
    out = [
        f'Work every number, code, date and rule out from the documents. Where this says "{_WORK}",',
        "give what the documents say, also where you believe that the contract says otherwise.",
        "For each text field that is neither a key nor a date, give the codes that the documents name, or say",
        f'that it holds "{_FREE}".',
        "By naming yourself as the author you state that you wrote no table, claim or citation of this contract.",
        "Bettong cannot check that.",
        "",
        "DOCUMENTS",
    ]
    for entry in contract_part["documents"]:
        files = f" (original: {entry['file']}; text copy: {entry['text']})" if "text" in entry else ""
        out.append(f"- {entry['id']}: {_line(entry['title'])}{files}")
    out += [f"The first and the last day on which each is valid: {_WORK}.", "", "TABLES"]
    out.append(f"The missing codes of each field: {_WORK}.")
    for table in contract_part["tables"]:
        name = table["id"]
        if table["role"] == "reported":
            out.append(f"Table {name}, the published row, exactly one: {_line(table['description'])}")
        else:
            out.append(
                f"Table {name} (one row is: {_line(table['row_unit'])}): {_line(table['description'])}"
            )
            out.append(f"Rows are told apart by: {', '.join(table['key'])}")
        if "date_field" in table:
            out.append(f"Rows are dated by: {table['date_field']}")
        for field in table["fields"]:
            unit = f", unit {_line(field['unit'])}" if "unit" in field else ""
            out.append(f"- {name}.{field['id']}, {field['kind']}{unit}: {_line(field['meaning'])}")
    for claim in contract_part["claims"]:
        compiled = rules.claims[claim["id"]]
        by = "Bettong" if compiled.readings else "the lab's own checker"
        out += [
            "",
            f"CLAIM {claim['id']}: {_line(claim['description'])}",
            f"Whose word the verdict is: {by}.",
        ]
        out.append(f"Its tables: {', '.join(compiled.tables)}")
        out.append(f"How many rows are expected, and which: {_WORK}.")
        if not compiled.readings:
            out.append(f"Reading lab. The checker is given: {', '.join(claim['fields'])}")
            out.append(f"How it is checked: {_WORK}.")
        for reading in claim.get("readings", ()):
            out.append(f"Reading {reading['id']}: {_line(reading['description'])}")
            for number, equation in enumerate(reading["equations"], 1):
                out.append(f"Equation {number}:")
                for side in ("left", "right"):
                    out.append(f"  {side}: {_quantities(equation[side], reading['unknowns'])}")
                out.append(
                    "  How the sides compare, how rows are combined, and every constant, factor, weight and "
                    f"filter: {_WORK}."
                )
            out.append(f"How far each number may be from what is read, and why: {_WORK}.")
    return "\n".join(out) + "\n"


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
            out.append(line)
        out.append("Missing codes of the fields used:")
        for table, name in _used_fields(rules, claim["id"]):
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
