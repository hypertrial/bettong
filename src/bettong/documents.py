"""The documents a contract cites: their files, the quotes from them and the days on which they apply.

Pure functions on parsed input: nothing here knows of the ledger or the pipeline. The text of an exception holds
ids, positions and kinds, never a quote: it reaches a ledger.
"""

import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

from bettong.errors import ValidationError
from bettong.rules import Rules, compile_rules
from bettong.schemas import raise_problems
from bettong.second import path_problem, read_listed

_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_DATE = re.compile(
    r"([0-9]{4})(-?)([0-9]{2})\2([0-9]{2})(?![0-9])"
)  # YYYY-MM-DD or YYYYMMDD: neither reads as the other
_DOCUMENT_KEYS = ("id", "title", "file", "sha256", "text", "text_sha256", "from", "to")
# What may stand against the first and the last word of a quote without being part of it.
_OPENING = re.escape("([{\"'\u201c\u2018\u00ab\u201e")
_CLOSING = re.escape(")]}\"'\u201d\u2019\u00bb.,;:!?")
_MIN_WORDS = 5


def _named(value: object, at: int = 0) -> str:
    """Return an id for the text of an exception, or its position when it does not have the shape of one."""
    return repr(value) if isinstance(value, str) and _ID.fullmatch(value) else f"at position {at}"


def _invalid(detail: str) -> ValidationError:
    return ValidationError(
        f"contract is invalid: {detail}",
        code="contract_invalid",
        next_action="Correct the documents, citations or dates of the contract.",
    )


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
    optional = {name for name in ("restricted", "licence", "disclosure") if name in entry}
    if optional:
        if (
            entry.get("restricted") is not True
            or not isinstance(entry.get("licence"), str)
            or not entry["licence"].strip()
        ):
            return ": restricted documents require a non-empty licence"
        disclosure = entry.get("disclosure")
        if "disclosure" in entry and not (
            isinstance(disclosure, Mapping)
            and disclosure.keys() == {"min_cell"}
            and type(disclosure["min_cell"]) is int
            and disclosure["min_cell"] >= 5
        ):
            return ": invalid disclosure policy"
        keys.update(optional)
    if entry.keys() != keys:
        listed = ", ".join(_DOCUMENT_KEYS)
        return f" does not have exactly {listed}, and open_because when and only when from or to is null"
    texts = [name for name in keys if name not in ("from", "to", "restricted", "disclosure")]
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
        if problem := path_problem(entry[name], paths):
            return f".{name} {problem}"
    for name in ("from", "to"):
        if entry[name] is not None and _day(entry[name]) is None:
            return f".{name} is not a calendar date YYYY-MM-DD"
    if entry["from"] is not None and entry["to"] is not None and entry["from"] > entry["to"]:
        return ".from is after to"
    return ""


def check_listed(documents: Sequence[Mapping[str, Any]]) -> None:
    """Check the shape of a contract's documents, without reading any file.

    Raises ValidationError (contract_invalid) as check_documents does for the shape. No side effects.
    """
    if not isinstance(documents, list | tuple):
        raise _invalid("documents is not a list")
    ids: set[str] = set()
    paths: set[str] = set()
    for at, entry in enumerate(documents):
        if problem := _document_problem(entry, ids, paths):
            raise _invalid(f"documents[{at}]{problem}")


def check_documents(folder: Path, documents: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Check the documents of a contract and their files below folder, and return id -> text of the copy.

    Params: folder is that of the contract; documents are {"id", "title", "file", "sha256", "text", "text_sha256",
    "from", "to"}, with "open_because" when from or to is null. Paths are those bettong.second.program_sha256
    takes, each listed once.
    Raises ValidationError: contract_invalid (another shape or path, an id used twice, no calendar date, from after
    to, a copy that is not UTF-8) and document_changed (a file that is missing, behind a link, not regular,
    unreadable or with another hash). No side effects.
    """
    check_listed(documents)
    texts = {}
    for at, entry in enumerate(documents):
        found = {}
        for name, sha256, keep in (("file", "sha256", False), ("text", "text_sha256", True)):
            data = read_listed(folder, entry[name], entry[sha256], keep=keep)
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


def reading_quotes(claim: Mapping[str, Any], name: str) -> set[str]:
    """Collect placed and nested citations already used for this reading or the whole claim."""
    return {
        " ".join(citation["quote"].split())
        for reading, _, cites, _ in _citations(claim)
        if reading in ("", name)
        for citation in cites or ()
    }


def word_count(text: str) -> int:
    """Count whitespace-separated tokens with at least one letter or digit."""
    return sum(any(map(str.isalnum, word)) for word in text.split())


def check_citation(
    citation: Mapping[str, Any], texts: Mapping[str, str | None], *, minimum_words: int = _MIN_WORDS
) -> None:
    """Check one placed citation against the supplied document texts.

    Raises ValidationError (citation_not_found) if its shape, document or quotation is invalid.
    """
    if (
        not isinstance(citation, Mapping)
        or citation.keys() != {"document", "place", "quote"}
        or not all(isinstance(value, str) and value.strip() for value in citation.values())
        or citation["document"] not in texts
    ):
        raise ValidationError(
            "invalid citation", code="citation_not_found", next_action="Provide a valid citation."
        )
    words = citation["quote"].split()
    text = texts[citation["document"]]
    if word_count(citation["quote"]) < minimum_words or (
        text is not None and not _quoted(" ".join(words), " ".join(text.split()))
    ):
        raise ValidationError(
            "citation not found", code="citation_not_found", next_action="Provide a valid citation."
        )


def check_citations(claims: Sequence[Mapping[str, Any]], texts: Mapping[str, str | None]) -> None:
    """Check that every reading of a "linear" claim and every "lab" claim quotes a document, word for word.

    Params: claims of a contract; texts as check_documents returns them. A reading and a lab claim hold "cites",
    at least one {"document", "quote", "place"}; a use with exact_because, an unstated expectation and a constant
    may hold "cites", each {"document", "quote"}. Each run of white space counts as one space, in quote and text.
    A quote has at least 5 words and begins and ends where a word does. A text of None is one that was not read:
    all is checked but that the quote stands in it.
    Raises ValidationError: contract_invalid (another shape, an unknown document, a document nobody cites) and
    citation_not_found (every missing, short or unfound quote together). No side effects.
    """
    broken: set[str] = set()
    missing: set[str] = set()
    cited: set[str] = set()
    plain = {name: None if text is None else " ".join(text.split()) for name, text in texts.items()}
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
                elif (copy := plain[document]) is not None and not _quoted(" ".join(words), copy):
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
    rules.claim_tables(claim_id)  # claim_unknown
    dated = date_columns(rules, contract_part, claim_id)
    return [_cell_date(rules, table, name, row[name]) for table, name in dated for row in rows.get(table, ())]


def date_columns(rules: Rules, part: Mapping[str, Any], claim_id: str) -> list[tuple[str, str]]:
    """Return date fields used by a checked claim, including fields absent from its arithmetic."""
    claim = next(claim for claim in part["claims"] if claim["id"] == claim_id)
    return [] if "undated_because" in claim else _dated(rules, part, claim_id)


def _dated(rules: Rules, contract_part: Mapping[str, Any], claim_id: str) -> list[tuple[str, str]]:
    """Return (table, date field) of each dated table of a dated claim. Raises ValidationError (contract_invalid)."""
    tables = rules.claim_tables(claim_id)
    dated = []
    for table in contract_part["tables"]:
        name = table.get("date_field")
        if not isinstance(name, str):
            name = None
        if table["id"] not in tables or name is None and "undated_because" in table:
            continue
        field = None if name is None else rules.tables[table["id"]].fields.get(name)
        if name is None or field is None or field.number:
            raise _invalid(
                f"claim {_named(claim_id)}: table {_named(table['id'])} has neither a text field as date_field "
                "nor undated_because"
            )
        dated.append((table["id"], name))
    if not dated:
        raise _invalid(f"claim {_named(claim_id)}: no table has a date, so the claim needs undated_because")
    return dated


def _spans(documents: Sequence[Mapping[str, Any]]) -> dict[str, tuple[date | None, date | None]]:
    """Return id -> the first and the last day of each document."""
    return {
        entry["id"]: (
            date.min if entry["from"] is None else _day(entry["from"]),
            date.max if entry["to"] is None else _day(entry["to"]),
        )
        for entry in documents
    }


def _common(spans: Mapping[str, tuple[date | None, date | None]], names: Iterable[str]) -> tuple[date, date]:
    """Return the first and the last day on which all named documents are valid: first > last when none is."""
    found = [spans[name] for name in names]
    return max((start or date.max for start, _ in found), default=date.max), min(
        (end or date.min for _, end in found), default=date.min
    )


def _valid(
    claim: Mapping[str, Any], spans: Mapping[str, tuple[date | None, date | None]]
) -> dict[str, tuple[date, date]]:
    """Return reading -> the first and the last day on which all its documents are valid.

    Raises ValidationError (contract_invalid): an unknown document, or documents of a reading that share no day.
    """
    claim_id = claim["id"]
    cited, quoted = _cited(claim)
    if any(name not in spans for names in cited.values() for name in names):
        raise _invalid(f"claim {_named(claim_id)}: a citation of an unknown document")
    valid = {}
    for reading, found in cited.items():
        if reading not in quoted:
            continue
        start, end = _common(spans, found)
        if start > end:
            raise _invalid(f"claim {_named(claim_id)}, reading {_named(reading)}: its documents share no day")
        valid[reading] = start, end
    return valid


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
    valid = _valid(claim, _spans(documents))
    if "undated_because" in claim:
        return list(valid)
    days = list(dates)
    if not days or None in days:
        return None
    known = [day for day in days if day is not None]
    return [name for name, (start, end) in valid.items() if all(start <= day <= end for day in known)]


# The one place where a contract's tables and claims are compiled.


def _without(node: object, *names: str) -> Any:
    return {key: value for key, value in node.items() if key not in names} if isinstance(node, dict) else node


def _changed(node: object, key: str, change: Callable[[Any], Any]) -> Any:
    """Return node with change applied to each item, or each value, of node[key]."""
    if not isinstance(node, dict) or key not in node:
        return node
    found = node[key]
    if isinstance(found, list):
        found = [change(item) for item in found]
    elif isinstance(found, dict):
        found = {name: change(value) for name, value in found.items()}
    return {**node, key: found}


def _bare_factor(factor: object) -> Any:
    return _without(factor, "cites")


def _bare_term(term: object) -> Any:
    return _changed(_without(term, "cites"), "times", _bare_factor)


def _bare_equation(equation: object) -> Any:
    return _changed(_changed(equation, "left", _bare_term), "right", _bare_term)


def _bare_reading(reading: object) -> Any:
    bare = _changed(_without(reading, "cites"), "uses", _bare_factor)
    return _changed(bare, "equations", _bare_equation)


def _bare_claim(claim: object) -> Any:
    bare = _changed(_without(claim, "cites", "undated_because", "checker_files"), "expect", _bare_factor)
    return _changed(bare, "readings", _bare_reading)


def rules_of(tables: list[Any], claims: list[Any]) -> Rules:
    """Compile the tables and claims of a contract: what only cites or dates is taken off first.

    Raises as compile_rules. No side effects.
    """
    bare_tables = [_without(table, "date_field", "undated_because") for table in tables]
    return compile_rules(bare_tables, [_bare_claim(claim) for claim in claims])


def calendar(rules: Rules, contract: Mapping[str, Any]) -> Rules:
    """Return rules with the date columns and the days of each dated claim of a contract that has documents.

    Params: contract has checked citations, and rules are rules_of its tables and claims. Without documents there is
    no day to compare with, so no claim is dated.
    Raises ValidationError (contract_invalid: a dated claim without dates, documents that share no day). No side
    effects.
    """
    if not contract.get("documents"):
        return rules
    spans = _spans(contract["documents"])
    dates = {}
    for claim in contract["claims"]:
        columns = () if "undated_because" in claim else tuple(_dated(rules, contract, claim["id"]))
        valid = _valid(claim, spans)  # also for an undated claim: its documents must share a day
        if columns:
            days = tuple((name, start.toordinal(), end.toordinal()) for name, (start, end) in valid.items())
            dates[claim["id"]] = columns, days
    return replace(rules, dates=dates)


def check_sources(rules: Rules, contract: Mapping[str, Any]) -> None:
    """Check what a contract says of its documents, citations and dates, without reading any file.

    Params: contract has passed its schema, and rules are rules_of its tables and claims. A contract that can be
    promoted has documents; with documents, every reading and "lab" claim cites one and each claim is dated or says
    why not; without them nothing cites. "date_field" names a text field of its table, "undated_because" is a text.
    Raises ValidationError (contract_invalid, citation_not_found). No side effects.
    """
    documents = contract["documents"]
    check_listed(documents)
    if documents:
        check_citations(contract["claims"], dict.fromkeys(entry["id"] for entry in documents))
    elif contract["mode"] != "exploratory":
        raise _invalid("documents: a contract that can be promoted needs them")
    elif any(names for claim in contract["claims"] for names in _cited(claim)[0].values()):
        raise _invalid("a citation without any document")
    for at, table in enumerate(contract["tables"]):
        if "date_field" not in table:
            continue
        name, texts = table["date_field"], {item["id"] for item in table["fields"] if item["kind"] == "text"}
        if not isinstance(name, str) or name not in texts or "undated_because" in table:
            raise _invalid(f"tables[{at}].date_field is not a text field, or beside undated_because")
    for part in ("tables", "claims"):
        for at, holder in enumerate(contract[part]):
            why = holder.get("undated_because", "-")
            if not isinstance(why, str) or not why.strip():
                raise _invalid(f"{part}[{at}].undated_because is not a text")
    calendar(rules, contract)


def compile_contract(contract: Mapping[str, Any]) -> Rules:
    """Compile a contract that has passed validate_contract, dates included: what everybody who decides uses.

    Raises as rules_of and calendar. No side effects.
    """
    return calendar(rules_of(contract["tables"], contract["claims"]), contract)


@lru_cache(maxsize=1 << 14)
def _parsed_date(prefix: str) -> date | None:
    return row_date(prefix)


def _cell_date(rules: Rules, table: str, name: str, text: str) -> date | None:
    # A missing code names the whole cell. Cache only the date and a possible extra digit.
    if text in rules.tables[table].fields[name].missing:
        return None
    return _parsed_date(text[:11])


def applying(rules: Rules, claim_id: str, cells: Iterable[tuple[str, str, str]]) -> list[str] | None:
    """Return the readings in force for a unit, or None if any required date is missing or unreadable.

    Each cell gives the table, date field and complete text. The one reading of a lab claim is "lab".
    An empty list means the dates are known but no reading applies. No side effects.
    """
    days = []
    for table, name, text in cells:
        day = _cell_date(rules, table, name, text)
        if day is None:
            return None
        days.append(day.toordinal())
    if not days:
        return None
    first, last = min(days), max(days)
    return [name for name, start, end in rules.dates[claim_id][1] if start <= first and last <= end]
