"""Before freezing: the documents a contract cites, and the worked example made from them.

Pure functions on parsed input: nothing here knows of the ledger or the pipeline. The text of an exception holds
ids, positions and kinds, never a quote, a value or a unit name: it reaches a ledger.
"""

import math
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from fractions import Fraction
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from bettong.errors import ValidationError
from bettong.exact import format_rational, parse_rational
from bettong.linear import solve_problem
from bettong.rules import Rules, build_problem, decide, read_unit, reading_forms
from bettong.schemas import load_schema, raise_problems
from bettong.second import _path_problem, _read_listed
from bettong.solver import Verdict

_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_DATES = {
    "YYYY-MM-DD": re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})"),
    "YYYYMMDD": re.compile(r"([0-9]{4})([0-9]{2})([0-9]{2})"),
}
_DOCUMENT_KEYS = ("id", "title", "file", "sha256", "text", "text_sha256", "from", "to")
# What may stand against the first and the last word of a quote without being part of it.
_OPENING = re.escape("([{\"'\u201c\u2018\u00ab\u201e")
_CLOSING = re.escape(")]}\"'\u201d\u2019\u00bb.,;:!?")
_MIN_WORDS = 5
_TIMEOUT_SECONDS = 60  # for each solve; a case of an example is small
_OUTCOMES = {"fits": "fits", "fails": "contradicts", "undecided": "unknown"}
_NOT_EXACT = "sides_not_exact"
_ADVICE = "move one of the two terms across the equation"
# The keys the example schema names: only these go into the path of a problem, any other key may be data.
_EXAMPLE_KEYS = frozenset(
    "schema made_from copies_confirmed cases id claim unit_ref files rows readings verdict outcome equations "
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


def row_date(text: str, format: str) -> date | None:
    """Return the date a value begins with, or None when it does not begin with a calendar date in this format.

    format is "YYYY-MM-DD" or "YYYYMMDD". Raises ValidationError (contract_invalid) for any other. No side effects.
    """
    pattern = _DATES.get(format)
    if pattern is None:
        raise _invalid("a date format is neither YYYY-MM-DD nor YYYYMMDD")
    if match := pattern.match(text):
        try:
            return date(*map(int, match.groups()))
        except ValueError:
            return None
    return None


def _day(value: object) -> date | None:
    return row_date(value, "YYYY-MM-DD") if isinstance(value, str) and len(value) == 10 else None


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


def effective(
    claims: Sequence[Mapping[str, Any]],
    documents: Sequence[Mapping[str, Any]],
    claim_id: str,
    dates: Iterable[date | None],
) -> list[str]:
    """Return the ids of the readings of a claim that apply to a unit, in declared order.

    Params: claims and documents of a checked contract; dates holds row_date of every row of the unit. A reading
    applies when every date lies inside every document it cites, ends included. None among the dates, or no date
    at all, and no reading applies. A "lab" claim counts as one reading, "lab", that cites what the claim cites.
    Raises ValidationError: claim_unknown (no such claim) and contract_invalid. No side effects.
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
    lab = claim["check"] == "lab"
    names = ["lab"] if lab else [reading["id"] for reading in claim["readings"]]
    cited: dict[str, set[str]] = {name: set() for name in names}
    quoted: set[str] = set()  # readings that cite for themselves
    for reading, _, cites, placed in _citations(claim):
        if lab:
            reading = "lab"
        if reading and cites:
            cited[reading].update(cite["document"] for cite in cites)
            if placed:
                quoted.add(reading)
    if any(name not in spans for names in cited.values() for name in names):
        raise _invalid(f"claim {_named(claim_id)}: a citation of an unknown document")
    days = list(dates)

    def inside(day: date | None, name: str) -> bool:
        start, end = spans[name]
        return day is not None and start is not None and end is not None and start <= day <= end

    return [
        reading
        for reading, names in cited.items()
        if reading in quoted and days and all(inside(day, name) for day in days for name in names)
    ]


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

    expected is what the example says and found what Bettong finds; both may hold data. case is the case's id and
    position its place in "cases", "" and None for the example as a whole; reading and equation are "" and None
    where none is meant; side is "left", "right" or "". advice says what the author can do, without data.
    """

    case: str
    position: int | None
    reading: str
    equation: int | None
    side: str
    name: str
    expected: str | None
    found: str | None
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
    """Raise ValidationError (schema_invalid) unless example has the shape of bettong.example/1."""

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
        for at, case in enumerate(example["cases"]):  # type: ignore[index]  # the schema said so
            if case["id"] in ids:
                problems.add(f"$.cases[{at}].id: used twice")
            ids.add(case["id"])
    raise_problems(
        "example",
        problems,
        code="schema_invalid",
        next_action="Correct the listed places to match the bettong.example/1 schema.",
    )


def _wrong_numbers(
    given: Sequence[Mapping[str, Any]], computed: list[dict[str, Any]] | dict[str, str]
) -> Iterator[tuple[int | None, str, str, str, str]]:
    """Yield (equation, side, name, expected, found) for each number of a reading that differs."""
    if isinstance(computed, dict):  # no numbers: the example then has none either, unless they cannot be told
        if given or computed["reason"] == _NOT_EXACT:
            yield None, "", "equations", str(len(given)), computed["reason"]
        return
    if len(given) != len(computed):
        yield None, "", "equations", str(len(given)), str(len(computed))
        return
    for at, (expected, found) in enumerate(zip(given, computed, strict=True)):
        for side in ("left", "right"):
            for name in ("value", "low", "high"):
                if parse_rational(expected[side][name]) != parse_rational(found[side][name]):
                    yield at, side, name, expected[side][name], found[side][name]
        names, unknowns = sorted(expected.get("unknowns", [])), found.get("unknowns", [])
        if names != unknowns:
            yield at, "", "unknowns", ", ".join(names), ", ".join(unknowns)


def _case(rules: Rules, position: int, case: Mapping[str, Any]) -> Iterator[Mismatch]:
    def wrong(
        name: str,
        expected: str | None,
        found: str | None,
        reading: str = "",
        equation: int | None = None,
        side: str = "",
    ) -> Mismatch:
        advice = _ADVICE if found == _NOT_EXACT else ""
        return Mismatch(case["id"], position, reading, equation, side, name, expected, found, advice)

    claim_id, rows = case["claim"], case["rows"]
    claim = rules.claims.get(claim_id)
    if claim is None:
        yield wrong("claim", claim_id, None)
        return
    if set(rows) != set(claim.tables):
        yield wrong("rows", ", ".join(sorted(rows)), ", ".join(claim.tables))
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
        yield wrong("rows", None, error.code)
        return
    given = case.get("readings")
    if not claim.readings:  # the lab's checker gives the verdict, which only qualification can run
        if given is not None:
            yield wrong("readings", ", ".join(sorted(given)), None)
        return
    given = given or {}
    computed = sides(rules, claim_id, rows)
    decision = decide(rules, claim_id, rows, timeout_seconds=_TIMEOUT_SECONDS)
    for entry in decision["readings"]:
        name = entry["id"]
        if name not in given:
            yield wrong("reading", None, "declared", name)
            continue
        for equation, side, what, expected, found in _wrong_numbers(given[name]["equations"], computed[name]):
            yield wrong(what, expected, found, name, equation, side)
        outcome = _OUTCOMES[entry["result"]]
        if given[name]["outcome"] != outcome:
            yield wrong("outcome", given[name]["outcome"], outcome, name)
    if extra := sorted(given.keys() - computed.keys()):
        yield wrong("readings", ", ".join(extra), None)
    verdict = "UNAVAILABLE" if data.unavailable else decision["verdict"]  # as evidence.declared_verdict
    if case["verdict"] != verdict:
        yield wrong("verdict", case["verdict"], verdict)


def check_example(
    rules: Rules, example: Mapping[str, Any], documents: Sequence[Mapping[str, Any]]
) -> list[Mismatch]:
    """Return every point on which a worked example and Bettong differ: none when they agree.

    Params: example is the parsed example.json; documents those of the contract, already checked.
    made_from must hold the text hashes of all documents and copies_confirmed all their ids. Each case must give
    rows for exactly its claim's tables, and for a "linear" claim every reading, each number of each side (compared
    by value; no equations where sides gives a reason), each outcome and the verdict. Of a "lab" claim only the
    shape of the rows is checked. The order is fixed: the example as a whole, then case by case.
    Raises ValidationError (schema_invalid) and, from deciding, PreconditionError (solver_missing).
    """
    _check_shape(example)
    found = []
    for name, expected, wanted in (
        ("made_from", example["made_from"], {entry["text_sha256"] for entry in documents}),
        ("copies_confirmed", example["copies_confirmed"], {entry["id"] for entry in documents}),
    ):
        if set(expected) != wanted:
            said, true = ", ".join(sorted(expected)), ", ".join(sorted(wanted))
            found.append(Mismatch("", None, "", None, "", name, said, true))
    for position, case in enumerate(example["cases"]):
        found.extend(_case(rules, position, case))
    return found


def _used_fields(rules: Rules, claim_id: str) -> list[tuple[str, str]]:
    """Return (table, field) of each field a claim uses, those only filtered on included, sorted."""
    claim = rules.claims[claim_id]
    filtered = {
        (item.table, name)
        for reading in claim.readings
        for _, terms in reading.equations
        for _, term in terms
        for item in (term, *term.times)
        for name, _, _ in item.where
    }
    return sorted(filtered.union(claim.fields, *(reading.radius for reading in claim.readings)))


def _fits_wider(
    rules: Rules, claim_id: str, reading_id: str, rows: Mapping[str, Sequence[Mapping[str, str]]]
) -> bool:
    built = build_problem(rules, claim_id, reading_id, rows, widen=2)
    if isinstance(built, str):
        return False
    return solve_problem(built, timeout_seconds=_TIMEOUT_SECONDS).verdict == Verdict.SAT


def missing_cases(rules: Rules, example: Mapping[str, Any]) -> list[str]:
    """Return what the cases of a worked example do not cover: nothing when they are enough.

    Only cases on which check_example finds nothing count. Each reading of a "linear" claim needs a case that fits
    it and one that contradicts it but fits with every radius doubled; with every radius zero, one that
    contradicts it. A "lab" claim needs a case of verdict SAT and one of UNSAT. Each claim needs every missing
    code of every number field it uses, numbered by the sorted order of the field's codes, as in_words lists them.
    Raises ValidationError (schema_invalid) and, from deciding, PreconditionError (solver_missing).
    """
    _check_shape(example)
    agreed = [case for at, case in enumerate(example["cases"]) if next(_case(rules, at, case), None) is None]
    missing = []
    for claim_id, claim in rules.claims.items():
        cases = [case for case in agreed if case["claim"] == claim_id]
        head = f"claim {_named(claim_id)}"
        for reading in claim.readings:
            at = f"{head}, reading {_named(reading.id)}"
            found: dict[str, list[Any]] = {"fits": [], "contradicts": [], "unknown": []}
            for case in cases:
                found[case["readings"][reading.id]["outcome"]].append(case["rows"])
            if not found["fits"]:
                missing.append(f"{at}: no case that fits")
            if all(radius == ("constant", Fraction()) for radius in reading.radius.values()):
                if not found["contradicts"]:
                    missing.append(f"{at}: no case that contradicts it")
            elif not any(_fits_wider(rules, claim_id, reading.id, rows) for rows in found["contradicts"]):
                missing.append(f"{at}: no case that contradicts it and fits with every radius doubled")
        if not claim.readings:
            verdicts = {case["verdict"] for case in cases}
            missing += [
                f"{head}: no case of verdict {word}" for word in ("SAT", "UNSAT") if word not in verdicts
            ]
        for table, name in _used_fields(rules, claim_id):
            field = rules.tables[table].fields[name]
            if not field.number:
                continue
            for number, code in enumerate(sorted(field.missing), 1):
                if not any(row[name] == code for case in cases for row in case["rows"][table]):
                    missing.append(f"{head}: no case with missing code {number} of {table}.{name}")
    return missing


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


def in_words(contract_part: Mapping[str, Any], rules: Rules) -> str:
    """Return the documents and claims of a contract in words, for the author of an example and for reviewers.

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
        out.append("Records:")
        for table in rules.claim_tables(claim["id"]):
            raw = words.tables[table]
            if raw["role"] == "reported":
                out.append(f"- table {table}, the published row, exactly one: {_line(raw['description'])}")
                continue
            line = f"- {words.rows(table)}: {_line(raw['description'])}; rows are told apart by {', '.join(raw['key'])}"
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
