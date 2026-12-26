"""The checks made before a contract is frozen: documents, quotes, dates, the two sides of each equation, a
worked example, what it does not cover, and the contract in words. Each mistake of a misread rule is made here in
invented form and must be found. All data is invented.
"""

import copy
import hashlib
import json
import math
import os
import random
import re
import subprocess
import sys
from collections import Counter
from datetime import date
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from bettong.errors import ValidationError
from bettong.example import (
    Mismatch,
    check_citations,
    check_documents,
    check_example,
    effective,
    in_words,
    missing_cases,
    places,
    row_date,
    sides,
)
from bettong.rules import Rules, build_problem, compile_rules, decide


def refused(code: str | tuple[str, ...], call: Any, *args: Any) -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        call(*args)
    assert caught.value.code in ((code,) if isinstance(code, str) else code), str(caught.value)
    return caught.value


def shown(error: BaseException | None) -> str:
    """Everything a traceback or a log could print of an exception and those behind it."""
    out = []
    while error is not None:
        out += [str(error), repr(error), str(getattr(error, "next_action", ""))]
        out += getattr(error, "__notes__", [])
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return "\n".join(out)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- documents --------------------------------------------------------------------------------------------


def document(folder: Path, name: str, text: str = "Words of the manual.\n", **changes: Any) -> dict:
    original = f"original of {name}".encode()
    (folder / "docs").mkdir(exist_ok=True)
    (folder / "docs" / f"{name}.pdf").write_bytes(original)
    (folder / "docs" / f"{name}.txt").write_bytes(text.encode())
    entry = {
        "id": name,
        "title": f"Manual {name}",
        "file": f"docs/{name}.pdf",
        "sha256": sha(original),
        "text": f"docs/{name}.txt",
        "text_sha256": sha(text.encode()),
        "from": "2024-01-01",
        "to": "2024-12-31",
    }
    return entry | changes


def test_documents_give_the_text_of_each_copy(tmp_path: Path) -> None:
    first = document(tmp_path, "tank", "Fill \u2013 then \u00bd wait.\n")
    second = document(tmp_path, "pump", to=None, open_because="still in force")
    third = document(tmp_path, "one_day", **{"from": "2024-02-29", "to": "2024-02-29"})
    texts = check_documents(tmp_path, [first, second, third])
    assert texts == {
        "tank": "Fill \u2013 then \u00bd wait.\n",
        "pump": "Words of the manual.\n",
        "one_day": "Words of the manual.\n",
    }
    both = {"from": None, "to": None, "open_because": "undated sheet"}
    assert check_documents(tmp_path, [document(tmp_path, "open", **both)])


@pytest.mark.parametrize("which", ["pdf", "txt"])
@pytest.mark.parametrize("fault", ["missing", "changed", "link", "folder_link", "directory"])
def test_a_document_that_is_not_the_listed_one(tmp_path: Path, which: str, fault: str) -> None:
    folder = tmp_path / "contract"
    folder.mkdir()
    entry = document(folder, "tank")
    path = folder / "docs" / f"tank.{which}"
    if fault == "missing":
        path.unlink()
    elif fault == "changed":
        path.write_bytes(path.read_bytes() + b"SECRETWORD")
    elif fault == "link":
        path.rename(tmp_path / "moved")
        path.symlink_to(tmp_path / "moved")
    elif fault == "folder_link":
        (folder / "docs").rename(tmp_path / "moved")
        (folder / "docs").symlink_to(tmp_path / "moved")
    else:
        path.unlink()
        path.mkdir()
    error = refused("document_changed", check_documents, folder, [entry])
    assert "docs/tank." in str(error)
    assert "SECRETWORD" not in shown(error)
    assert "Words of the manual" not in shown(error)


@pytest.mark.parametrize(
    "changes",
    [
        {"from": "2024-02-30"},
        {"to": "2023-02-29"},
        {"from": "2024-13-01"},
        {"from": "20240101"},
        {"from": "2024-1-1"},
        {"from": "2024-01-01T00:00"},
        {"to": "2024-12-31\n"},
        {"from": 20240101},
        {"from": "2025-01-01"},
        {"from": None},
        {"to": None},
        {"to": None, "open_because": ""},
        {"sha256": "0" * 63},
        {"text_sha256": "not a hash"},
        {"title": 5},
        {"extra": "x"},
    ],
    ids=repr,
)
def test_a_document_of_a_wrong_shape(tmp_path: Path, changes: dict) -> None:
    refused("contract_invalid", check_documents, tmp_path, [document(tmp_path, "tank", **changes)])


@pytest.mark.parametrize("key", ["id", "title", "file", "sha256", "text", "text_sha256", "from", "to"])
def test_a_document_without_a_key(tmp_path: Path, key: str) -> None:
    entry = document(tmp_path, "tank")
    del entry[key]
    refused("contract_invalid", check_documents, tmp_path, [entry])


@pytest.mark.parametrize("key", ["file", "text"])
@pytest.mark.parametrize(
    "path",
    [
        "{root}/docs/tank.pdf",
        "docs/./tank.pdf",
        "docs/../docs/tank.pdf",
        "docs//tank.pdf",
        "docs/tank.pdf/",
        "",
        "docs/ta\0nk.pdf",
    ],
)
def test_a_document_path_that_is_not_plain(tmp_path: Path, key: str, path: str) -> None:
    entry = document(tmp_path, "tank")
    entry[key] = path.format(root=tmp_path)
    refused("contract_invalid", check_documents, tmp_path, [entry])


def test_no_document_id_and_no_path_twice(tmp_path: Path) -> None:
    first = document(tmp_path, "tank")
    again = document(tmp_path, "pump", id="tank")
    refused("contract_invalid", check_documents, tmp_path, [first, again])
    second = document(tmp_path, "pump")
    for path in ("docs/tank.pdf", "docs/TANK.pdf"):
        refused(
            "contract_invalid",
            check_documents,
            tmp_path,
            [first, second | {"file": path, "sha256": first["sha256"]}],
        )


def test_a_copy_that_is_not_utf8(tmp_path: Path) -> None:
    entry = document(tmp_path, "tank")
    data = "A caf\u00e9 table.".encode("latin-1")
    (tmp_path / entry["text"]).write_bytes(data)
    refused("contract_invalid", check_documents, tmp_path, [entry | {"text_sha256": sha(data)}])


# --- quotes -----------------------------------------------------------------------------------------------

MANUAL = (
    "Section 3. The half-hour values are added (see the table) and then halved.\n"
    "The bulk tank shall be filled every morning. Add 0.5 kg of the standard mass\n"
    "before reading. The limit is 2.5 percent of the span. Keep it below -5 degrees\n"
    "at night. Close the non-return valve shall be done first. \u201cValid\u201d marks count only once.\n"
)
QUOTE = "The bulk tank shall be filled every morning."


def cite(quote: str = QUOTE, document: str = "tank", **extra: Any) -> dict:
    return {"document": document, "quote": quote, "place": "section 3"} | extra


def linear_claim(*cites: list, **expect: Any) -> dict:
    """A claim with one reading for each list of citations, ids "r0", "r1", ..."""
    readings = [{"id": f"r{i}", "uses": {}, "equations": [], "cites": list(c)} for i, c in enumerate(cites)]
    return {"id": "total", "check": "linear", "expect": expect, "readings": readings}


def quoted(quote: str, text: str = MANUAL) -> None:
    check_citations([linear_claim([cite(quote)])], {"tank": text})


@pytest.mark.parametrize(
    "space",
    [" ", "\n", "\r\n", "  \t ", "\f", "\v", "\u00a0", "\u2003", "\u2009", "\u202f", "\u3000", "\u2028"],
    ids=ascii,
)
def test_a_quote_is_found_over_any_white_space(space: str) -> None:
    broken = "The bulk tank shall be filled"
    quoted(broken, f"Note. {space.join(broken.split())}.\n")
    quoted(space.join(broken.split()), f"Note. {broken}.\n")


@pytest.mark.parametrize(
    "quote",
    [
        QUOTE,
        "tank shall be filled every",
        "see the table) and then halved",  # a bracket or a full stop against a word is not part of it
        "added (see the table) and then",
        "bulk tank shall be filled every morning",
    ],
)
def test_a_quote_of_whole_words_is_found(quote: str) -> None:
    quoted(quote)


@pytest.mark.parametrize(
    "quote",
    [
        "the bulk tank shall be filled every morning.",  # other case
        "The bulk tank shall be filled every morning!",
        "The bulk tank must be filled every morning.",  # not in the manual
        "The half hour values are added",  # hyphen dropped
        "The half\u2013hour values are added",  # hyphen against a dash
        "values are added and then halved",  # words left out
        "Valid marks count only once.",  # quotation marks are not folded away
        '"Valid" marks count only once.',
        "bulk tank shall be",  # four words
        "he bulk tank shall be filled",  # half a word at the start
        "The bulk tank shall be fill",  # half a word at the end
        "hour values are added (see",  # half of a hyphenated word
        "return valve shall be done",
        "5 kg of the standard mass",  # 0.5 read as 5
        "5 percent of the span.",  # 2.5 read as 5
        "The limit is 2 .5 percent",
        "The limit is 2.5 percent of the spa",
        "5 degrees at night. Close",  # the sign left out
    ],
)
def test_a_quote_that_is_not_in_the_manual(quote: str) -> None:
    refused("citation_not_found", quoted, quote)


def test_a_quote_that_ends_inside_a_number() -> None:
    refused("citation_not_found", quoted, "Add to it exactly 2", "Add to it exactly 2.5 kg.")
    refused("citation_not_found", quoted, "no more than 1 000", "Take no more than 1 0000 units.")
    quoted("Add to it exactly 2.5", "Add to it exactly 2.5.")


def test_every_citation_that_fails_is_listed_and_no_quote() -> None:
    claims = [
        linear_claim([cite(), cite("Zyxmarker one two three four")], [cite("Zyxmarker five six", "pump")]),
        {"id": "seal", "check": "lab", "cites": [cite("The half-hour values are Zyxmarker", "pump")]},
    ]
    # the last quote is in "tank" only: a quote in another document is not found
    claims[1]["cites"].append(cite(QUOTE, "pump"))
    error = refused("citation_not_found", check_citations, claims, {"tank": MANUAL, "pump": "Nothing here."})
    for word in ("total", "r0", "r1", "seal", "tank", "pump"):
        assert word in str(error)
    for quote in ("Zyxmarker", "half-hour", "bulk tank"):
        assert quote not in shown(error)


MARK = "Zyxmarker must never be printed here"


@pytest.mark.parametrize(
    "claim",
    [
        linear_claim([cite(MARK, "nowhere")]),
        linear_claim([cite(MARK) | {"extra": MARK}]),
        linear_claim([{"document": "tank", "quote": MARK}]),  # a reading without a place
        linear_claim([cite(MARK) | {"document": 5}]),
        linear_claim([cite(MARK) | {"quote": [MARK]}]),
        linear_claim([cite(MARK) | {"place": ""}]),
        {"id": "total", "check": "lab", "cites": cite(MARK)},
        {"id": "total", "check": "lab", "cites": MARK},
        {"id": "total", "check": "lab", "cites": [MARK]},
        linear_claim([cite()], logs={"count": 2, "cites": [{"document": "tank", "quote": MARK}]}),
        {"id": "total", "check": "linear", "expect": {}, "readings": [], "cites": [cite(MARK)]},
    ],
)
def test_a_citation_of_a_wrong_shape_shows_no_quote(claim: dict) -> None:
    codes = ("contract_invalid", "citation_not_found")
    error = refused(codes, check_citations, [claim], {"tank": MANUAL})
    assert "Zyxmarker" not in shown(error)


@pytest.mark.parametrize("cites", [None, []])
def test_a_reading_and_a_lab_claim_need_a_citation(cites: Any) -> None:
    codes = ("contract_invalid", "citation_not_found")
    linear = linear_claim([cite()], [cite()])
    lab = {"id": "seal", "check": "lab", "cites": [cite()]}
    check_citations([linear, lab], {"tank": MANUAL})
    for part in (linear["readings"][1], lab):
        if cites is None:
            del part["cites"]
        else:
            part["cites"] = cites
        refused(codes, check_citations, [linear, lab], {"tank": MANUAL})
        part["cites"] = [cite()]


def optional(quote: str, document: str, where: str) -> dict:
    """A claim whose one other citation stands beside a reason, a silence, a constant or a factor."""
    claim = linear_claim([cite()], logs={"unstated": "not given"})
    found = [{"document": document, "quote": quote}]
    reading = claim["readings"][0]
    reading["uses"] = {"tank.total": {"radius": {"constant": "0"}, "exact_because": "a count"}}
    factor = {"constant": "1/2", "unit": "1"}
    term = {"constant": "3", "unit": "kg"}
    reading["equations"] = [
        {"left": [{"field": "tank.total"}], "is": "=", "right": [{"sum": "logs.x", "times": [factor]}, term]}
    ]
    target = {
        "exact": reading["uses"]["tank.total"],
        "unstated": claim["expect"]["logs"],
        "constant": term,
        "factor": factor,
    }[where]
    target["cites"] = found
    return claim


WHERE = ["exact", "unstated", "constant", "factor"]


@pytest.mark.parametrize("where", WHERE)
def test_an_optional_citation_is_checked_and_uses_its_document(where: str) -> None:
    texts = {"tank": MANUAL, "pump": "The pump runs for two hours each day."}
    check_citations([optional("The pump runs for two hours", "pump", where)], texts)
    for bad in ("The pump runs for one hour", "runs for two hours"):  # not there; four words
        refused("citation_not_found", check_citations, [optional(bad, "pump", where)], texts)
    refused("contract_invalid", check_citations, [optional(QUOTE, "gone", where)], texts)


def test_a_document_nobody_cites_and_an_unknown_one() -> None:
    texts = {"tank": MANUAL, "pump": MANUAL}
    refused("contract_invalid", check_citations, [linear_claim([cite()])], texts)
    refused("contract_invalid", check_citations, [linear_claim([cite(document="valve")])], {"tank": MANUAL})


# --- dates ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "format", "day"),
    [
        ("2024-03-05", "YYYY-MM-DD", date(2024, 3, 5)),
        ("2024-03-05T23:30:00", "YYYY-MM-DD", date(2024, 3, 5)),
        ("20240305", "YYYYMMDD", date(2024, 3, 5)),
        ("20240305 23:30", "YYYYMMDD", date(2024, 3, 5)),
        ("2024-02-29", "YYYY-MM-DD", date(2024, 2, 29)),
        ("2023-02-29", "YYYY-MM-DD", None),
        ("2024-02-30", "YYYY-MM-DD", None),
        ("20240230", "YYYYMMDD", None),
        ("20241301", "YYYYMMDD", None),
        ("2024-00-01", "YYYY-MM-DD", None),
        ("0000-01-01", "YYYY-MM-DD", None),
        ("20240305", "YYYY-MM-DD", None),
        ("2024-03-05", "YYYYMMDD", None),
        ("2024-3-5", "YYYY-MM-DD", None),
        ("05-03-2024", "YYYY-MM-DD", None),
        (" 2024-03-05", "YYYY-MM-DD", None),
        ("\u0662\u0660\u0662\u0664-03-05", "YYYY-MM-DD", None),
        ("", "YYYYMMDD", None),
    ],
)
def test_a_date_of_a_row(text: str, format: str, day: date | None) -> None:
    assert row_date(text, format) == day


DOCUMENTS = [
    {"id": "old", "from": "2024-03-01", "to": "2024-03-31"},
    {"id": "new", "from": "2024-03-15", "to": None},
    {"id": "early", "from": None, "to": "2024-03-20"},
]


def applies(claim: dict, *days: Any) -> list[str]:
    return effective([claim], DOCUMENTS, "total", list(days))


@pytest.mark.parametrize(
    ("days", "readings"),
    [
        (["2024-02-29"], ["r2"]),  # the day before "old"
        (["2024-03-01"], ["r0", "r2"]),
        (["2024-03-14"], ["r0", "r2"]),
        (["2024-03-15"], ["r0", "r1", "r2", "r3"]),
        (["2024-03-20"], ["r0", "r1", "r2", "r3"]),  # the last day of "early"
        (["2024-03-21"], ["r0", "r1", "r3"]),
        (["2024-03-31"], ["r0", "r1", "r3"]),
        (["2024-04-01"], ["r1"]),
        (["2124-04-01"], ["r1"]),
        (["1900-01-01"], ["r2"]),
        (["2024-03-16", "2024-04-01"], ["r1"]),  # every row, not some row
        (["2024-02-29", "2024-03-16"], ["r2"]),
        (["2024-03-16", None], []),
        ([None], []),
    ],
)
def test_the_readings_that_apply(days: list, readings: list) -> None:
    claim = linear_claim(
        [cite(document="old")],
        [cite(document="new")],
        [cite(document="early")],
        [cite(document="old"), cite(document="new")],  # both at once
    )
    assert applies(claim, *(day and date.fromisoformat(day) for day in days)) == readings


@pytest.mark.parametrize("where", ["exact", "constant", "factor"])
def test_an_optional_citation_limits_the_dates(where: str) -> None:
    claim = optional(QUOTE, "new", where)
    claim["readings"][0]["cites"] = [cite(document="old")]
    assert applies(claim, date(2024, 3, 15)) == ["r0"]
    assert applies(claim, date(2024, 3, 14)) == []


def test_a_citation_of_a_silence_does_not_limit_the_dates() -> None:
    claim = optional(QUOTE, "new", "unstated")
    claim["readings"][0]["cites"] = [cite(document="old")]
    assert applies(claim, date(2024, 3, 14)) == ["r0"]


def test_dates_of_an_unknown_claim_or_document() -> None:
    claim = linear_claim([cite(document="old")])
    refused("claim_unknown", effective, [claim], DOCUMENTS, "other", [date(2024, 3, 5)])
    refused("contract_invalid", applies, linear_claim([cite(document="gone")]), date(2024, 3, 5))


# --- the two sides ----------------------------------------------------------------------------------------


def num(id: str, unit: str = "kg", whole: bool = False, missing: tuple = ("",), **extra: str) -> dict:
    head = {"id": id, "kind": "number", "meaning": id, "unit": unit, "whole": whole}
    return head | {"missing": list(missing)} | extra


def word(id: str, *missing: str) -> dict:
    return {"id": id, "kind": "text", "meaning": id, "missing": list(missing)}


def constant(radius: str) -> dict:
    return {"radius": {"constant": radius}}


def table(id: str, *fields: dict, rows: str = "") -> dict:
    """A reported table, or with rows a record table with the key field "n"."""
    head = {"id": id, "role": "record" if rows else "reported", "description": f"the {id} table"}
    if not rows:
        return head | {"key": [], "fields": list(fields)}
    return head | {"row_unit": rows, "key": ["n"], "fields": [word("n"), *fields]}


def reading(id: str, uses: dict, *equations: dict, unknowns: dict | None = None) -> dict:
    head = {"id": id, "description": f"the {id} reading", "uses": uses}
    return head | {"unknowns": unknowns or {}, "equations": list(equations)}


def eq(left: Any, right: Any, relation: str = "=") -> dict:
    ends = [end if isinstance(end, list) else [end] for end in (left, right)]
    return {"left": ends[0], "is": relation, "right": ends[1]}


def linear(
    *readings: dict, records: tuple = ("logs",), id: str = "total", expect: dict | None = None
) -> dict:
    head = {"id": id, "description": f"the {id} claim", "population_id": "units", "check": "linear"}
    silent = {name: {"unstated": "not given"} for name in records}
    return head | {"expect": expect or silent, "readings": list(readings)}


def log_rows(*values: str, **columns: list) -> list[dict]:
    return [
        {"n": str(i), "x": value} | {name: column[i] for name, column in columns.items()}
        for i, value in enumerate(values)
    ]


def one_side(
    term: dict, field: dict, uses: dict, values: list, unit: str = "kg", columns: dict | None = None
) -> tuple[str, str, str]:
    """(value, low, high) of the side that holds term, over logs.x = values."""
    log = table("logs", field, *(num(name, "1") for name in columns or {}), rows="rows")
    tables = [table("tank", num("total", unit)), log]
    if "count" not in term:
        uses = uses | {"logs.x": uses.get("logs.x", constant("1/2"))}
    uses = {"tank.total": constant("0")} | uses
    claim = linear(reading("r", uses, eq({"field": "tank.total"}, term)))
    rows = {"tank": [{"total": "7"}], "logs": log_rows(*values, **(columns or {}))}
    found = sides(compile_rules(tables, [claim]), "total", rows)["r"][0]
    assert found["left"] == {"value": "7", "low": "7", "high": "7"}
    return tuple(found["right"][name] for name in ("value", "low", "high"))


HALF = {"constant": "1/2", "unit": "1"}


@pytest.mark.parametrize(
    ("term", "found"),
    [
        ({"sum": "logs.x"}, ("30", "29", "31")),
        ({"sum": "logs.x", "times": [HALF]}, ("15", "29/2", "31/2")),
        ({"mean": "logs.x"}, ("15", "29/2", "31/2")),
        ({"mean": "logs.x", "times": [HALF]}, ("15/2", "29/4", "31/4")),
        ({"max": "logs.x"}, ("20", "39/2", "41/2")),
        ({"min": "logs.x"}, ("10", "19/2", "21/2")),
        ({"sum": "logs.x", "times": [{"constant": "-1", "unit": "1"}]}, ("-30", "-31", "-29")),
        ({"max": "logs.x", "times": [{"constant": "-2", "unit": "1"}]}, ("-40", "-41", "-39")),
        ({"min": "logs.x", "times": [{"constant": "-1", "unit": "1"}]}, ("-10", "-21/2", "-19/2")),
        ({"max": "logs.x", "times": [HALF, HALF]}, ("5", "39/8", "41/8")),
    ],
)
def test_a_side_by_hand(term: dict, found: tuple) -> None:
    assert one_side(term, num("x"), {}, ["10", "20"]) == found


@pytest.mark.parametrize(
    ("limits", "radius", "values", "found"),
    [
        ({"min": "0", "max": "100"}, "1/2", ["0", "100"], ("100", "199/2", "201/2")),
        ({"min": "0"}, "1/2", ["0", "3"], ("3", "5/2", "4")),
        ({"max": "3"}, "1/2", ["0", "3"], ("3", "2", "7/2")),
        ({"whole": True}, "1/2", ["3", "4"], ("7", "7", "7")),  # whole numbers move by whole steps
        ({"whole": True}, "3/2", ["3", "4"], ("7", "5", "9")),
        ({"whole": True, "min": "3"}, "1", ["3", "4"], ("7", "6", "9")),
    ],
)
def test_each_number_stays_within_its_limits(limits: dict, radius: str, values: list, found: tuple) -> None:
    field = num("x", whole=limits.pop("whole", False), **limits)
    term = {"sum": "logs.x"}
    assert one_side(term, field, {"logs.x": constant(radius)}, values) == found


def test_weights_filters_and_counts_by_hand() -> None:
    weighted = {"sum": "logs.x", "weight": "logs.w"}
    assert one_side(
        weighted, num("x"), {"logs.w": constant("0")}, ["10", "20"], columns={"w": ["2", "-3"]}
    ) == ("-40", "-85/2", "-75/2")
    count = {"count": "logs", "times": [{"constant": "3", "unit": "kg/rows"}]}
    assert one_side(count, num("x"), {}, ["10", "20"]) == ("6", "6", "6")


def filtered(where: list, flags: list, values: list, kind: str = "sum") -> Any:
    log = table("logs", num("x"), word("flag", ""), num("z", missing=("", "-9")), rows="rows")
    tables = [table("tank", num("total")), log]
    uses = {"tank.total": constant("0"), "logs.x": constant("0")}
    claim = linear(reading("r", uses, eq({"field": "tank.total"}, {kind: "logs.x", "where": where})))
    rows = log_rows(*values, flag=flags, z=["1", "-9", "1"][: len(values)])
    found = sides(compile_rules(tables, [claim]), "total", {"tank": [{"total": "0"}], "logs": rows})["r"]
    return found["reason"] if isinstance(found, dict) else found[0]["right"]["value"]


KEEP = [{"field": "logs.flag", "keep": ["ok"], "drop": ["no"]}]


def test_filters_by_hand() -> None:
    values = ["1", "2", "4"]
    assert filtered(KEEP, ["ok", "no", "ok"], values) == "5"
    assert filtered(KEEP, ["ok", "no", "other"], values) == "unlisted_code"
    assert filtered(KEEP, ["ok", "no", ""], values) == "missing_value"  # a missing code is not dropped
    assert filtered([{"field": "logs.z", "present": True}], ["a", "b", "c"], values) == "5"
    assert filtered(KEEP, ["no", "no", "no"], values) == "nothing_selected"


def test_a_missing_code_is_never_read_as_a_number() -> None:
    log = table("logs", num("x", missing=("-999",)), rows="rows")
    claim = linear(
        reading(
            "r",
            {"tank.total": constant("0"), "logs.x": constant("1/2")},
            eq({"field": "tank.total"}, {"sum": "logs.x"}),
        )
    )
    rules = compile_rules([table("tank", num("total", missing=("0",))), log], [claim])
    for total, values, reason in (
        ("5", ["5", "-999"], "missing_value"),
        ("0", ["5"], "missing_value"),
        ("5", ["5", "n/a"], "not_a_number"),
        ("5", [], "no_records"),
    ):
        rows = {"tank": [{"total": total}], "logs": log_rows(*values)}
        assert sides(rules, "total", rows) == {"r": {"reason": reason}}
        assert decide(rules, "total", rows, timeout_seconds=30)["readings"][0]["reason"] == reason
    two = {"tank": [{"total": "5"}, {"total": "5"}], "logs": log_rows("5")}
    assert sides(rules, "total", two) == {"r": {"reason": "repeated_row"}}
    refused("claim_unknown", sides, rules, "other", two)
    refused("rows_invalid", sides, rules, "total", {"tank": [{}]})


def mixed(right: list) -> Any:
    tables = [table("tank", num("total")), table("logs", num("x"), rows="rows")]
    claim = linear(
        reading(
            "r",
            {"tank.total": constant("1/2"), "logs.x": constant("1/2")},
            eq({"field": "tank.total"}, right),
        )
    )
    rows = {"tank": [{"total": "10"}], "logs": log_rows("10", "20")}
    return sides(compile_rules(tables, [claim]), "total", rows)["r"]


def test_a_number_that_raises_and_lowers_a_side() -> None:
    minus = [{"constant": "-1", "unit": "1"}]
    assert mixed([{"max": "logs.x"}, {"min": "logs.x", "times": minus}]) == {"reason": "sides_not_exact"}
    assert mixed([{"sum": "logs.x"}, {"max": "logs.x", "times": minus}]) == {"reason": "sides_not_exact"}
    # raised through both terms: exact
    both = mixed([{"sum": "logs.x"}, {"max": "logs.x"}])[0]["right"]
    assert both == {"value": "50", "low": "97/2", "high": "103/2"}


def test_terms_with_an_unknown_are_left_out_and_named() -> None:
    tables = [table("tank", num("total")), table("logs", num("x"), rows="rows")]
    unknowns = {name: {"meaning": name, "unit": "kg", "whole": False} for name in ("loss", "gain")}
    equation = eq([{"field": "tank.total"}, {"unknown": "loss"}], [{"sum": "logs.x"}, {"unknown": "gain"}])
    uses = {"tank.total": constant("0"), "logs.x": constant("0")}
    claim = linear(
        reading("r", uses, equation, eq({"field": "tank.total"}, {"sum": "logs.x"}, ">="), unknowns=unknowns)
    )
    rows = {"tank": [{"total": "7"}], "logs": log_rows("1", "2")}
    first, second = sides(compile_rules(tables, [claim]), "total", rows)["r"]
    assert first["left"]["value"] == "7"
    assert first["right"] == {"value": "3", "low": "3", "high": "3"}
    assert sorted(first["unknowns"]) == ["gain", "loss"]
    assert "unknowns" not in second


# --- the two sides against a second reckoning, on random units --------------------------------------------

# Radius of each number field, and its limits, as declared in random_tables.
RADII: dict[str, tuple[Any, ...]] = {
    "tank.total": ("printed", "text"),
    "tank.cap": ("printed", 1),
    "tank.lvl": ("constant", 1),
    "tank.coef": ("constant", 0),
    "logs.x": ("constant", Fraction(1, 2)),
    "logs.y": ("field", "err"),
    "logs.err": ("constant", 0),
    "logs.w": ("constant", 0),
    "logs.k": ("constant", 1),
    "logs.z": ("printed", "text"),
}
LIMITS = {"tank.cap": (0, None), "logs.x": (0, 100), "logs.k": (0, None)}
WHOLE = {"tank.lvl", "logs.k"}
MISSING = {"tank.total": {"", "-9"}, "logs.x": {""}, "logs.flag": {"", "?"}}


def random_tables() -> list:
    def field(ref: str, **extra: Any) -> dict:
        table_id, name = ref.split(".")
        low, high = LIMITS.get(ref, (None, None))
        limits = {key: str(value) for key, value in (("min", low), ("max", high)) if value is not None}
        unit = {"logs.w": "1", "tank.coef": "1"}.get(ref, "kg")
        missing = tuple(sorted(MISSING.get(ref, {""})))
        return num(name, unit, ref in WHOLE, missing, **limits, **extra)

    tank = [field(ref) for ref in RADII if ref.startswith("tank.")]
    logs = [field(ref) for ref in RADII if ref.startswith("logs.")]
    logs.append(word("flag", "", "?"))
    return [table("tank", *tank), table("logs", *logs, rows="rows")]


def random_factor(r: random.Random) -> dict:
    if r.random() < 0.3:
        return {"field": "tank.coef"}
    return {"constant": r.choice(["-1", "-1/2", "-2", "1/2", "3/2", "2", "1/4"]), "unit": "1"}


def random_term(r: random.Random, used: set[str]) -> dict:
    kind = r.choice(["sum", "sum", "mean", "min", "max", "count", "constant", "field"])
    if kind == "constant":
        return {"constant": r.choice(["-3", "1/2", "7", "20"]), "unit": "kg"}
    if kind == "field":
        return {"field": r.choice([ref for ref in ("tank.cap", "tank.lvl", "tank.total") if ref not in used])}
    if kind == "count":
        term: dict = {"count": "logs", "times": [{"constant": r.choice(["3", "-2"]), "unit": "kg/rows"}]}
    else:
        term = {kind: "logs." + r.choice("xxyzk")}
        if kind == "sum" and r.random() < 0.25:
            term["weight"] = "logs.w"
    if r.random() < 0.3:
        term["where"] = [{"field": "logs.flag", "keep": ["a", "b"], "drop": ["d"]}]
    elif r.random() < 0.15:
        term["where"] = [{"field": "logs.z", "present": True}]
    if kind != "count" and r.random() < 0.4:
        term["times"] = [random_factor(r) for _ in range(r.choice([1, 1, 2]))]
    return term


def refs_of(equation: dict) -> set[str]:
    found = set()
    for term in (*equation["left"], *equation["right"]):
        for item in (term, *term.get("times", ())):
            found.update(item[kind] for kind in ("field", "sum", "mean", "min", "max") if kind in item)
            found.update(where["field"] for where in item.get("where", ()))
            if "weight" in item:
                found.add(item["weight"])
    return found


def random_reading(r: random.Random) -> dict:
    equations = []
    for _ in range(1 if r.random() < 0.85 else 2):
        first = r.choice(["tank.total", "tank.total", "tank.cap", "tank.lvl"])
        left = [{"field": first}]
        if r.random() < 0.15:
            left[0]["times"] = [random_factor(r)]
        right = [random_term(r, {first}) for _ in range(r.choice([1, 1, 2, 3]))]
        equations.append(eq(left, right, r.choice(["=", "=", "<=", ">="])))
    unknowns = {}
    if r.random() < 0.08:
        unknowns["loss"] = {"meaning": "loss", "unit": "kg", "whole": False}
        equations[0]["right"].append({"unknown": "loss"})
    refs = set().union(*(refs_of(equation) for equation in equations))
    if "logs.y" in refs:
        refs.add("logs.err")
    uses = {}
    for ref in sorted(refs - {"logs.flag"}):
        kind, argument = RADII[ref]
        uses[ref] = {"radius": {kind: f"logs.{argument}" if kind == "field" else argument}}
        if kind == "constant":
            uses[ref] = constant(str(argument))
    return reading("r", uses, *equations, unknowns=unknowns)


def random_text(r: random.Random, ref: str) -> str:
    chance = r.random()
    if chance < 0.008:
        return r.choice(sorted(MISSING.get(ref, {""})))
    if chance < 0.01:
        return "n/a"
    if ref == "logs.err":
        return r.choice(["0", "1/1" if chance < 0.02 else "1", "0.5", "2", "-1" if chance < 0.06 else "0.25"])
    if ref in ("logs.w", "tank.coef"):
        return r.choice(["1", "2", "0.5", "-1", "3"] if ref == "tank.coef" else ["0", "1", "2", "0.5"])
    if ref in WHOLE:
        return "-4" if chance < 0.02 else str(r.randrange(1, 30))
    if chance < 0.02:
        return r.choice(["-7.5", "120.5"])
    places = 1 if ref == "tank.cap" and chance > 0.04 else r.choice([0, 1, 2])
    return f"{r.randrange(0, 90) + r.random():.{places}f}"


def random_rows(r: random.Random) -> dict:
    def row(prefix: str) -> dict:
        return {ref.split(".")[1]: random_text(r, ref) for ref in RADII if ref.startswith(prefix)}

    tank = [row("tank.") for _ in range(r.choices([1, 0, 2], [97, 1, 2])[0])]
    logs = []
    for i in range(r.choices([0, 1, 2, 3, 4], [2, 22, 30, 28, 18])[0]):
        flag = r.choices(["a", "b", "d", "q", ""], [50, 25, 20, 2, 2])[0]
        key = "0" if r.random() < 0.005 else str(i)
        logs.append({"n": key, "flag": flag} | row("logs."))
    return {"tank": tank, "logs": logs}


class Bad(Exception):
    pass


PLAIN = re.compile(r"-?[0-9]+(?:\.([0-9]+))?")


def own_number(ref: str, text: str) -> Fraction:
    if text in MISSING.get(ref, {""}):
        raise Bad("missing_value")
    if not re.fullmatch(r"-?[0-9]+(\.[0-9]+|/[0-9]+)?", text):
        raise Bad("not_a_number")
    return Fraction(text)


def own_interval(ref: str, row: dict) -> tuple[Fraction, Fraction, Fraction, Fraction]:
    """(value, low, high, radius) of one number."""
    value = own_number(ref, row[ref.split(".")[1]])
    kind, radius = RADII[ref]
    if kind == "field":
        radius = own_number("logs.err", row[radius])
        if radius < 0:
            raise Bad("negative_radius")
    elif kind == "printed":
        match = PLAIN.fullmatch(row[ref.split(".")[1]])
        places = len(match[1] or "") if match else None
        text = row[ref.split(".")[1]]
        unclear = places is None or (
            places == 0 and text.endswith("0") if radius == "text" else places != radius
        )
        if unclear:
            raise Bad("decimals_unclear")
        radius = Fraction(1, 2 * 10**places)
    low, high = value - radius, value + radius
    if ref in WHOLE:
        if math.ceil(low) > math.floor(high):
            raise Bad("not_whole")
    least, most = LIMITS.get(ref, (None, None))
    low = low if least is None else max(low, Fraction(least))
    high = high if most is None else min(high, Fraction(most))
    if ref in WHOLE:
        low, high = Fraction(math.ceil(low)), Fraction(math.floor(high))
    if low > high:
        raise Bad("outside_range")
    return value, low, high, Fraction(radius)


def own_rows(term: dict, logs: list) -> list[int]:
    chosen = []
    for at, row in enumerate(logs):
        keep = True
        for where in term.get("where", ()):
            name = where["field"].split(".")[1]
            missing = row[name] in MISSING.get(where["field"], {""})
            if where.get("present"):
                if not missing:
                    own_number(where["field"], row[name])
                keep = keep and not missing
            elif row[name] in where["drop"] and not missing:
                keep = False
            elif missing:
                raise Bad("missing_value")
            elif row[name] not in where["keep"]:
                raise Bad("unlisted_code")
        if keep:
            chosen.append(at)
    return chosen


class Side:
    """A side as a constant, numbers with their factors, and factors of the largest or smallest of numbers."""

    def __init__(self, terms: list, rows: dict) -> None:
        self.rows, self.fixed = rows, Fraction()
        self.numbers: dict[tuple, tuple] = {}  # key: interval
        self.linear: dict[tuple, list] = {}
        self.extremes: dict[tuple, Fraction] = {}
        for term in terms:
            if "unknown" not in term:
                self.add(term)

    def number(self, ref: str, at: int) -> tuple:
        key = ref, at
        self.numbers[key] = own_interval(ref, self.rows[ref.split(".")[0]][at])
        return key

    def add(self, term: dict) -> None:
        scale = Fraction(1)
        for factor in term.get("times", ()):
            if "constant" in factor:
                scale *= Fraction(factor["constant"])
            else:
                scale *= own_number(factor["field"], self.rows["tank"][0]["coef"])
        if "constant" in term:
            self.fixed += scale * Fraction(term["constant"])
            return
        if "field" in term:
            self.linear.setdefault(self.number(term["field"], 0), []).append(scale)
            return
        chosen = own_rows(term, self.rows["logs"])
        if "count" in term:
            self.fixed += scale * len(chosen)
            return
        if not chosen:
            raise Bad("nothing_selected")
        kind = next(kind for kind in ("sum", "mean", "min", "max") if kind in term)
        keys = [self.number(term[kind], at) for at in chosen]
        if kind in ("min", "max") and len(keys) > 1:
            found = kind, tuple(keys)
            self.extremes[found] = self.extremes.get(found, Fraction()) + scale
            return
        if kind == "mean":
            scale /= len(keys)
        for at, key in zip(chosen, keys, strict=True):
            row = self.rows["logs"][at]
            weight = own_number("logs.w", row["w"]) if "weight" in term else 1
            self.linear.setdefault(key, []).append(scale * weight)

    def directions(self) -> tuple[dict, bool, bool]:
        """Way of each number (1 raises the side, -1 lowers), whether some number does both, and whether that
        is only so before its terms are added up."""
        ways: dict[tuple, int] = {}
        conflict = unclear = False
        for key in self.numbers:
            net = sum(self.linear.get(key, []), Fraction())
            found = {1 if net > 0 else -1} if net else set()
            found |= {
                1 if scale > 0 else -1 for (_, keys), scale in self.extremes.items() if key in keys and scale
            }
            value, low, high, radius = self.numbers[key]
            both = len({scale > 0 for scale in self.linear.get(key, []) if scale}) == 2
            if len(found) == 2 and low < high:
                conflict = True
            elif radius and (both or len(found) == 2):
                unclear = True
            ways[key] = -1 if -1 in found else 1
        return ways, conflict, unclear

    def at(self, pick: Any) -> Fraction:
        total = self.fixed
        total += sum(sum(scales) * pick(key) for key, scales in self.linear.items())
        for (kind, keys), scale in self.extremes.items():
            total += scale * (max if kind == "max" else min)(pick(key) for key in keys)
        return total

    def three(self, ways: dict) -> dict[str, Fraction]:
        number = self.numbers
        return {
            "value": self.at(lambda key: number[key][0]),
            "low": self.at(lambda key: number[key][1 if ways[key] > 0 else 2]),
            "high": self.at(lambda key: number[key][2 if ways[key] > 0 else 1]),
        }


def table_faults(rows: dict) -> set[str]:
    faults = set()
    if len(rows["tank"]) != 1:
        faults.add("repeated_row" if rows["tank"] else "no_row")
    if not rows["logs"]:
        faults.add("no_records")
    if len({row["n"] for row in rows["logs"]}) != len(rows["logs"]):
        faults.add("repeated_key")
    return faults


def own_sides(reading: dict, rows: dict) -> tuple[set[str], list | None, bool]:
    """(data faults, sides or None when a number raises and lowers, whether netting decides that)."""
    faults = table_faults(rows)
    if faults:
        return faults, None, False
    found, conflict, unclear = [], False, False
    for equation in reading["equations"]:
        entry = {}
        for name in ("left", "right"):
            try:
                side = Side(equation[name], rows)
            except Bad as fault:
                faults.add(str(fault))
                continue
            ways, both, doubtful = side.directions()
            conflict, unclear = conflict or both, unclear or doubtful
            entry[name] = side.three(ways)
        found.append(entry)
    return faults, None if conflict else found, unclear


def meet(relation: str, left: dict, right: dict) -> bool:
    low, high = Fraction(left["low"]), Fraction(left["high"])
    other_low, other_high = Fraction(right["low"]), Fraction(right["high"])
    if relation == "<=":
        return low <= other_high
    if relation == ">=":
        return high >= other_low
    return low <= other_high and other_low <= high


def test_sides_agree_with_a_second_reckoning_and_with_decide() -> None:
    r = random.Random(20261226)
    tables, seen = random_tables(), Counter()
    while seen["units"] < 3000:
        declared = random_reading(r)
        try:
            rules = compile_rules(tables, [linear(declared)])
        except ValidationError as error:
            assert error.code == "rules_invalid", str(error)
            continue
        for _ in range(5):
            rows = random_rows(r)
            seen["units"] += 1
            found = sides(rules, "total", rows)["r"]
            faults, expected, unclear = own_sides(declared, rows)
            unit = json.dumps([declared["equations"], rows])
            if faults:
                seen["reason"] += 1
                built = build_problem(rules, "total", "r", rows)
                assert isinstance(built, str), unit
                assert found == {"reason": built}, unit
                continue
            if expected is None or unclear and isinstance(found, dict):
                seen["not_exact"] += 1
                assert found == {"reason": "sides_not_exact"}, unit
                continue
            seen["compared"] += 1
            assert isinstance(found, list) and len(found) == len(expected), unit
            for entry, own, equation in zip(found, expected, declared["equations"], strict=True):
                for name in ("left", "right"):
                    assert {key: Fraction(text) for key, text in entry[name].items()} == own[name], unit
                unknown = [term["unknown"] for term in equation["right"] if "unknown" in term]
                assert entry.get("unknowns", []) == unknown, unit
            if len(found) != 1 or declared["unknowns"]:
                continue
            result = decide(rules, "total", rows, timeout_seconds=30)["readings"][0]["result"]
            meets = meet(declared["equations"][0]["is"], found[0]["left"], found[0]["right"])
            if refs_of(declared["equations"][0]) & WHOLE:  # necessary, not enough
                seen["decided_whole"] += 1
                assert meets or result != "fits", unit
            elif result != "undecided":
                seen[f"decided_{result}"] += 1
                assert meets == (result == "fits"), unit
    assert seen["compared"] > 1500 and seen["reason"] > 200 and seen["not_exact"] > 30, seen
    assert min(seen["decided_fits"], seen["decided_fails"], seen["decided_whole"]) > 100, seen


# --- the worked example -----------------------------------------------------------------------------------

STATUS = [{"field": "half.status", "keep": ["A"], "drop": ["B"]}]
HOURS = {"constant": "1/2", "unit": "h"}


def meter_tables() -> list:
    return [
        table(
            "meter",
            num("energy", "MW*h", missing=("", "n/a")),
            num("peak", "MW", missing=("-999",)),
        ),
        table(
            "half",
            num("power", "MW", missing=("", "-999"), min="0"),
            word("status", "", "X"),
            rows="half hours",
        ),
    ]


def meter_claim() -> dict:
    total = {"sum": "half.power", "where": STATUS, "times": [HOURS]}
    return linear(
        reading(
            "energy",
            {"meter.energy": {"radius": {"printed": 1}}, "half.power": constant("1/2")},
            eq({"field": "meter.energy"}, total),
        ),
        reading(
            "peak",
            {"meter.peak": constant("0"), "half.power": constant("1/2")},
            eq({"field": "meter.peak"}, {"max": "half.power"}),
        ),
        id="day",
        expect={"half": {"count": 2}},
    )


def meter_rules() -> Rules:
    return compile_rules(meter_tables(), [meter_claim()])


def numbers(value: str, low: str, high: str) -> dict:
    return {"value": value, "low": low, "high": high}


def both(left: dict, right: dict) -> list:
    return [{"left": left, "right": right}]


def judged(outcome: str, equations: list | None = None) -> dict:
    return {"outcome": outcome, "equations": copy.deepcopy(equations or [])}


ENERGY = both(numbers("15", "299/20", "301/20"), numbers("15", "29/2", "31/2"))
ENERGY_16 = both(numbers("16", "319/20", "321/20"), numbers("15", "29/2", "31/2"))
PEAK = both(numbers("20", "20", "20"), numbers("20", "39/2", "41/2"))
PEAK_21 = both(numbers("21", "21", "21"), numbers("20", "39/2", "41/2"))


def case(
    id: str,
    verdict: str,
    readings: dict | None,
    energy: str = "15.0",
    peak: str = "20",
    power: tuple = ("10", "20"),
    status: tuple = ("A", "A"),
) -> dict:
    halves = [{"n": str(i), "power": p, "status": status[i]} for i, p in enumerate(power)]
    found = {
        "id": id,
        "claim": "day",
        "unit_ref": f"unit-{id}",
        "files": [f"{id}.csv"],
        "rows": {"meter": [{"energy": energy, "peak": peak}], "half": halves},
        "verdict": verdict,
    }
    return found | ({} if readings is None else {"readings": readings})


def fits_case() -> dict:
    return case("fits", "SAT", {"energy": judged("fits", ENERGY), "peak": judged("fits", PEAK)})


def near_case() -> dict:
    readings = {"energy": judged("contradicts", ENERGY_16), "peak": judged("contradicts", PEAK_21)}
    return case("near", "UNSAT", readings, energy="16.0", peak="21")


def gap_cases() -> list[dict]:
    """One case for each missing code of each number field, and of the status field."""
    peak = judged("fits", PEAK)
    cases = [
        case(f"energy{i}", "UNAVAILABLE", {"energy": judged("unknown"), "peak": peak}, energy=code)
        for i, code in enumerate(("", "n/a"))
    ]
    energy = judged("fits", ENERGY)
    cases.append(case("peak0", "UNAVAILABLE", {"energy": energy, "peak": judged("unknown")}, peak="-999"))
    for i, code in enumerate(("", "-999")):
        readings = {"energy": judged("unknown"), "peak": judged("unknown")}
        cases.append(case(f"power{i}", "UNKNOWN", readings, power=("10", code)))
    for i, code in enumerate(("", "X")):
        readings = {"energy": judged("unknown"), "peak": peak}
        cases.append(case(f"status{i}", "SAT", readings, status=("A", code)))
    return cases


def example(*cases: dict) -> dict:
    return {
        "schema": "bettong.example/1",
        "made_from": ["a" * 64, "b" * 64],
        "copies_confirmed": ["pump", "tank"],
        "cases": list(cases),
    }


SHEETS = [{"id": "tank", "text_sha256": "a" * 64}, {"id": "pump", "text_sha256": "b" * 64}]


def check(*cases: dict) -> list[Mismatch]:
    return check_example(meter_rules(), example(*cases), SHEETS)


def test_a_right_example_has_no_mismatch() -> None:
    assert check(fits_case(), near_case(), *gap_cases()) == []


def test_numbers_are_compared_by_value() -> None:
    other = fits_case()
    left = other["readings"]["energy"]["equations"][0]["left"]
    left.update(value="30/2", low="14.950", high="1505/100")
    other["readings"]["peak"]["equations"][0]["right"].update(value="20.0", low="19.5", high="0041/2")
    assert check(other) == []


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("name", ["value", "low", "high"])
def test_each_wrong_number_is_named(name: str, side: str) -> None:
    wrong = fits_case()
    wrong["readings"]["peak"]["equations"][0][side] = dict(PEAK[0][side], **{name: "1234/7"})
    (found,) = check(near_case(), wrong)  # the outcome and verdict are right: only the number differs
    where = (found.case, found.position, found.reading, found.equation, found.side, found.name)
    assert where == ("fits", 1, "peak", 0, side, name)
    assert Fraction(found.expected) == Fraction("1234/7")
    assert Fraction(found.found) == Fraction(PEAK[0][side][name])


@pytest.mark.parametrize(
    "right",
    [
        numbers("30", "29", "31"),  # the half hour was forgotten
        numbers("15", "14", "16"),  # a limit too generous
        numbers("15", "59/4", "61/4"),  # too tight
        numbers("30", "29", "31") | {"value": "15"},
    ],
)
def test_a_wrong_factor_or_limit_is_found_although_the_outcome_is_right(right: dict) -> None:
    wrong = fits_case()
    wrong["readings"]["energy"]["equations"][0]["right"] = right
    found = check(wrong)
    assert found and {(item.reading, item.side) for item in found} == {("energy", "right")}


def test_a_wrong_outcome_and_a_wrong_verdict() -> None:
    wrong = near_case()
    wrong["readings"]["energy"]["outcome"] = "fits"
    (found,) = check(wrong)
    assert (found.reading, found.name, found.expected, found.found) == (
        "energy",
        "outcome",
        "fits",
        "contradicts",
    )
    for verdict in ("SAT", "UNKNOWN", "UNAVAILABLE"):
        (found,) = check(near_case() | {"verdict": verdict})
        assert (found.name, found.expected, found.found) == ("verdict", verdict, "UNSAT")
    (found,) = check(gap_cases()[0] | {"verdict": "SAT"})
    assert (found.name, found.found) == ("verdict", "UNAVAILABLE")


def test_a_reading_missing_or_too_many() -> None:
    short = fits_case()
    del short["readings"]["peak"]
    assert [item.reading for item in check(short)] == ["peak"]
    none = fits_case()
    del none["readings"]
    assert {item.reading for item in check(none)} == {"energy", "peak"}
    long = fits_case()
    long["readings"]["mean"] = judged("fits", PEAK)
    (found,) = check(long)
    assert (found.name, found.expected) == ("readings", "mean")


def test_equations_missing_too_many_or_given_for_a_reason() -> None:
    short = fits_case()
    short["readings"]["peak"]["equations"] = []
    long = fits_case()
    long["readings"]["peak"]["equations"] = PEAK * 2
    reasoned = gap_cases()[0]
    reasoned["readings"]["energy"]["equations"] = ENERGY
    for wrong in (short, long, reasoned):
        assert check(wrong)
    named = fits_case()
    named["readings"]["peak"]["equations"] = [PEAK[0] | {"unknowns": ["loss"]}]
    assert [item.name for item in check(named)] == ["unknowns"]


@pytest.mark.parametrize(
    "damage",
    [
        lambda rows: rows.pop("meter"),
        lambda rows: rows.update(other=[{"n": "0"}]),
        lambda rows: rows["half"][0].pop("status"),
        lambda rows: rows["half"][0].update(extra="1"),
    ],
)
def test_rows_that_are_not_of_the_claim(damage: Any) -> None:
    wrong = fits_case()
    damage(wrong["rows"])
    found = check(near_case(), wrong)
    assert found and {item.case for item in found} == {"fits"}


def test_rows_of_a_table_of_another_claim() -> None:
    other = {
        "id": "other",
        "description": "another claim",
        "population_id": "units",
        "check": "lab",
        "fields": ["spare.x"],
    }
    rules = compile_rules([*meter_tables(), table("spare", num("x"))], [meter_claim(), other])
    wrong = fits_case()
    wrong["rows"]["spare"] = [{"x": "1"}]
    assert [item.name for item in check_example(rules, example(wrong), SHEETS)] == ["rows"]


def test_a_case_of_an_unknown_claim() -> None:
    assert check(fits_case() | {"claim": "other"})


def test_all_mismatches_come_in_one_fixed_order() -> None:
    first, second = fits_case() | {"verdict": "UNSAT"}, near_case() | {"verdict": "SAT"}
    first["readings"]["energy"]["outcome"] = "unknown"
    second["readings"]["peak"]["equations"][0]["right"] = numbers("1", "2", "3")
    found = check(first, second)
    assert [item.position for item in found] == sorted(item.position for item in found)
    assert Counter(item.name for item in found) == Counter(
        {"verdict": 2, "outcome": 1, "value": 1, "low": 1, "high": 1}
    )
    first["readings"] = dict(reversed(first["readings"].items()))
    second["readings"] = dict(reversed(second["readings"].items()))
    assert check(first, second) == found


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("made_from", ["a" * 64]),
        ("made_from", []),
        ("made_from", ["a" * 64, "c" * 64]),
        ("made_from", ["a" * 64, "b" * 64, "c" * 64]),
        ("copies_confirmed", ["tank"]),
        ("copies_confirmed", []),
        ("copies_confirmed", ["pump", "tank", "valve"]),
    ],
)
def test_made_from_and_copies_confirmed_name_all_documents(key: str, value: list) -> None:
    (found,) = check_example(meter_rules(), example(fits_case()) | {key: value}, SHEETS)
    assert (found.name, found.position, found.case) == (key, None, "")


@pytest.mark.parametrize(
    "damage",
    [
        lambda e: e.update(schema="bettong.example/2"),
        lambda e: e.update(extra=1),
        lambda e: e.pop("made_from"),
        lambda e: e["cases"][0].update(extra=1),
        lambda e: e["cases"][0].update(verdict="TIMEOUT"),
        lambda e: e["cases"][0].pop("files"),
        lambda e: e["cases"][0].update(files=[]),
        lambda e: e["cases"][0].update(files=["sub/x.csv"]),
        lambda e: e["cases"][0]["rows"]["half"][0].update(power=10),
        lambda e: e["cases"][0]["readings"]["peak"].update(outcome="fails"),
        lambda e: e["cases"][0]["readings"]["peak"].update(extra=1),
        lambda e: e["cases"][0]["readings"]["peak"]["equations"][0]["left"].pop("low"),
        lambda e: e["cases"][0]["readings"]["peak"]["equations"][0]["left"].update(value=20),
        lambda e: e["cases"][0]["readings"]["peak"]["equations"][0]["left"].update(value="2e1"),
        lambda e: e["cases"][0]["readings"]["peak"]["equations"][0]["left"].update(value="1/0"),
        lambda e: e["cases"][0]["readings"]["peak"]["equations"][0]["left"].update(value="20\n"),
        lambda e: e["cases"].append(e["cases"][0]),
    ],
)
def test_an_example_of_a_wrong_shape(damage: Any) -> None:
    wrong = example(fits_case())
    wrong["cases"] = copy.deepcopy(wrong["cases"])
    damage(wrong)
    refused("schema_invalid", check_example, meter_rules(), wrong, SHEETS)


def test_places_hold_no_data() -> None:
    wrong = near_case() | {"id": "zyxid", "unit_ref": "zyxunit", "verdict": "SAT"}
    wrong["readings"]["peak"]["equations"][0]["left"] = numbers("98761", "98762", "98763")
    wrong["rows"]["meter"][0]["energy"] = "98764.5"
    found = check_example(
        meter_rules(), example(fits_case(), wrong) | {"copies_confirmed": ["zyxcopy"]}, SHEETS
    )
    text = places(found)
    assert len(text) == len(found) > 4
    joined = "\n".join(text)
    for datum in ("9876", "319", "zyx", "UNSAT", "SAT", "contradicts", "fits"):
        assert datum not in joined
    assert any("1" in line and "peak" in line and "left" in line and "low" in line for line in text)


def test_a_reading_without_exact_sides_is_refused_with_advice() -> None:
    declared = meter_claim()
    minus = [{"constant": "-1", "unit": "1"}]
    spread = [{"max": "half.power"}, {"min": "half.power", "times": minus}]
    declared["readings"] = [
        reading(
            "spread",
            {"meter.peak": constant("0"), "half.power": constant("1/2")},
            eq({"field": "meter.peak"}, spread),
        )
    ]
    rules = compile_rules(meter_tables(), [declared])
    wrong = case("spread", "SAT", {"spread": judged("fits")}, peak="10")
    found = check_example(rules, example(wrong), SHEETS)
    assert [(item.reading, item.found) for item in found if item.name == "equations"] == [
        ("spread", "sides_not_exact")
    ]
    # The text of part A: the reading is refused with the advice to move the term across the equation.
    assert "across" in repr(found), "no message says to move the term across the equation"


# --- what the cases do not cover --------------------------------------------------------------------------


def gaps(*cases: dict) -> list[str]:
    return missing_cases(meter_rules(), example(*cases))


def full() -> list[dict]:
    return [fits_case(), near_case(), *gap_cases()]


def test_full_cases_leave_nothing_missing() -> None:
    assert gaps(*full()) == []


def test_without_cases_every_gap_is_listed() -> None:
    found = gaps()
    # two readings, each fits and just outside; codes: energy 2, peak 1, power 2 (status is not a number)
    numbers_only = 4 + 5
    assert len(found) == numbers_only, found
    assert len(set(found)) == len(found)
    for code in ("-999", "n/a"):
        assert code not in "\n".join(found)


@pytest.mark.parametrize(
    "left_out", [f"{name}{i}" for name in ("energy", "power") for i in (0, 1)] + ["peak0"]
)
def test_each_missing_code_is_needed(left_out: str) -> None:
    (found,) = gaps(*(item for item in full() if item["id"] != left_out))
    assert f"{'meter' if left_out[0] != 'p' or left_out == 'peak0' else 'half'}." in found
    assert left_out[:-1] in found
    assert "day" in found


def test_a_reading_needs_one_that_fits() -> None:
    cases = [near_case()] + [item for item in gap_cases() if item["id"].startswith(("energy", "power"))]
    # peak fits in the energy cases, energy in none of these; peak's own missing code is left out too
    found = gaps(*cases)
    assert len(found) == 2 and any("'energy'" in item and "fits" in item for item in found), found


def outside(energy: str, sides_of: list, outcome: str, verdict: str) -> dict:
    readings = {"energy": judged(outcome, sides_of), "peak": judged("fits", PEAK)}
    return case("out", verdict, readings, energy=energy)


def energy_sides(value: str, low: str, high: str) -> list:
    return both(numbers(value, low, high), ENERGY[0]["right"])


@pytest.mark.parametrize(
    ("energy", "ends", "covers"),
    [
        ("30.0", ("30", "599/20", "601/20"), False),  # contradicts even with limits twice as wide
        ("16.2", ("81/5", "323/20", "65/4"), False),  # 16.1 against at most 16
        ("16.1", ("161/10", "321/20", "323/20"), True),  # 16.0 meets 16: the edge of twice as wide
        ("13.9", ("139/10", "277/20", "279/20"), True),
        ("13.8", ("69/5", "55/4", "277/20"), False),
    ],
)
def test_a_reading_needs_one_just_outside(energy: str, ends: tuple, covers: bool) -> None:
    near = near_case()
    del near["readings"]["energy"]  # leaves "near" with a mismatch, so it covers nothing
    peak_near = case(
        "peak_near",
        "SAT",
        {"energy": judged("fits", ENERGY), "peak": judged("contradicts", PEAK_21)},
        peak="21",
    )
    cases = [fits_case(), peak_near, outside(energy, energy_sides(*ends), "contradicts", "SAT"), *gap_cases()]
    assert check(*cases) == []
    assert len(gaps(*cases)) == (0 if covers else 1), gaps(*cases)


@pytest.mark.parametrize("position", range(9))
def test_a_case_with_a_mismatch_does_not_count(position: int) -> None:
    cases = full()
    cases[position] = cases[position] | {
        "verdict": "UNKNOWN" if cases[position]["verdict"] != "UNKNOWN" else "SAT"
    }
    # Without "fits" each reading still has a case that fits; without "near" neither is just outside; the status
    # field is text, so its codes are no gap. Every other case is the only one with its code.
    assert len(gaps(*cases)) == [0, 2, 1, 1, 1, 1, 1, 0, 0][position], gaps(*cases)


def test_a_reading_with_no_limit_needs_only_a_contradiction() -> None:
    tables = [table("tank", num("total")), table("logs", num("x"), rows="rows")]
    claim = linear(
        reading(
            "r",
            {"tank.total": constant("0"), "logs.x": constant("0")},
            eq({"field": "tank.total"}, {"sum": "logs.x"}),
        )
    )
    rules = compile_rules(tables, [claim])

    def exact(id: str, total: str, verdict: str) -> dict:
        outcome = "fits" if verdict == "SAT" else "contradicts"
        sides_of = both(numbers(total, total, total), numbers("3", "3", "3"))
        return {
            "id": id,
            "claim": "total",
            "unit_ref": id,
            "files": ["a.csv"],
            "rows": {"tank": [{"total": total}], "logs": log_rows("1", "2")},
            "readings": {"r": judged(outcome, sides_of)},
            "verdict": verdict,
        }

    codes = 2  # "" of tank.total and of logs.x
    assert len(missing_cases(rules, example(exact("a", "3", "SAT")))) == codes + 1
    assert len(missing_cases(rules, example(exact("a", "3", "SAT"), exact("b", "900", "UNSAT")))) == codes
    assert len(missing_cases(rules, example(exact("b", "900", "UNSAT")))) == codes + 1


def test_a_field_only_tested_for_being_there_needs_its_missing_code() -> None:
    log = table("logs", num("x"), num("z", missing=("-9",)), rows="rows")
    total = {"sum": "logs.x", "where": [{"field": "logs.z", "present": True}]}
    uses = {"tank.total": constant("0"), "logs.x": constant("0")}
    claim = linear(reading("r", uses, eq({"field": "tank.total"}, total)))
    rules = compile_rules([table("tank", num("total")), log], [claim])
    found = missing_cases(rules, example())
    assert len(found) == 5, found  # fits, contradicts, and a code of total, x and z
    assert any("logs.z" in item for item in found)


def test_the_same_code_in_two_fields_counts_for_each() -> None:
    tables = [
        table(
            "pit",
            num("depth", "m", missing=("-1",)),
            num("width", "m", missing=("-1", "")),
            word("note", "?"),
        )
    ]
    claim = {
        "id": "seal",
        "description": "the pit is sealed",
        "population_id": "units",
        "check": "lab",
        "fields": ["pit.depth", "pit.width", "pit.note"],
    }
    rules = compile_rules(tables, [claim])

    def pit(id: str, verdict: str, depth: str = "2", width: str = "3", **extra: Any) -> dict:
        row = {"depth": depth, "width": width, "note": "x"}
        head = {"id": id, "claim": "seal", "unit_ref": id, "files": ["a.csv"]}
        return head | {"rows": {"pit": [row]}, "verdict": verdict} | extra

    cases = [
        pit("a", "SAT"),
        pit("b", "UNSAT"),
        pit("c", "UNAVAILABLE", depth="-1"),
        pit("d", "UNAVAILABLE", width="-1"),
        pit("e", "UNAVAILABLE", width=""),
    ]
    assert check_example(rules, example(*cases), SHEETS) == []
    assert missing_cases(rules, example(*cases)) == []
    assert len(missing_cases(rules, example())) == 2 + 3  # SAT, UNSAT, and the codes of the number fields
    for left_out in range(5):
        assert len(missing_cases(rules, example(*cases[:left_out], *cases[left_out + 1 :]))) == 1
    broken = pit("a", "SAT")
    del broken["rows"]["pit"][0]["note"]
    judged_by_reading = pit("b", "UNSAT", readings={"r": judged("contradicts")})
    for at, wrong in enumerate((broken, judged_by_reading)):
        assert check_example(rules, example(wrong), SHEETS)
        assert len(missing_cases(rules, example(*cases[:at], wrong, *cases[at + 1 :]))) == 1


# --- the contract in words --------------------------------------------------------------------------------


def words_contract() -> dict:
    tables = [
        {
            "id": "plant",
            "role": "reported",
            "description": "the monthly plant sheet",
            "key": [],
            "fields": [
                num("energy", "MW*h") | {"meaning": "energy sent out in the day"},
                num("share", "1") | {"meaning": "share of the plant that is ours"},
                num("depth", "m") | {"meaning": "depth of the sump", "max": "6007"},
            ],
        },
        {
            "id": "half",
            "role": "record",
            "description": "the dispatch log",
            "row_unit": "half hours",
            "key": ["n"],
            "fields": [
                word("n"),
                num("power", "MW", missing=("-999",), min="7919") | {"meaning": "power at the gate"},
                num("err", "MW") | {"meaning": "stated error of the meter"},
                num("avail", "1") | {"meaning": "availability weight"},
                num("temp", "degC") | {"meaning": "temperature of the air"},
                word("status", "") | {"meaning": "state of the unit"},
            ],
        },
    ]
    where = [{"field": "half.status", "keep": ["Qa", "Qb", "Qc", "Qd"], "drop": ["Zd", "Ze", "Zf"]}]
    total = {
        "sum": "half.power",
        "weight": "half.avail",
        "where": [*where, {"field": "half.temp", "present": True}],
        "times": [
            {"constant": "1/2", "unit": "h", "cites": [cited("Half hours count as half")]},
            {"field": "plant.share"},
        ],
    }
    base = {"constant": "8191", "unit": "MW*h"}
    uses = {
        "plant.energy": {"radius": {"printed": 1}},
        "plant.share": {
            "radius": {"constant": "0"},
            "exact_because": "fixed by the deed",
            "cites": [cited("The deed fixes the share")],
        },
        "half.power": {"radius": {"field": "half.err"}},
        "half.err": {"radius": {"constant": "0"}},
        "half.avail": {"radius": {"constant": "0"}},
    }
    first = reading("r", uses, eq({"field": "plant.energy"}, [total, base]))
    first["cites"] = [cite("Add the half hour values of the day", "sheet", place="clause 4.2")]
    largest = {"max": "half.power", "times": [{"constant": "1", "unit": "h"}]}
    second = reading(
        "s",
        {"plant.energy": {"radius": {"printed": "text"}}, "half.power": constant("3/7")},
        eq({"field": "plant.energy"}, largest, ">="),
    )
    second["cites"] = [cite("Add the half hour values of the day", "sheet")]
    claim = linear(
        first,
        second,
        records=("half",),
        expect={
            "half": {"unstated": "the guide gives no number", "cites": [cited("Rows may be any number")]}
        },
    )
    seal = {
        "id": "seal",
        "description": "the sump holds",
        "population_id": "units",
        "check": "lab",
        "fields": ["plant.depth"],
        "cites": [cite("The sump shall hold all water", "sheet", place="annex B")],
    }
    sheet = {
        "id": "sheet",
        "title": "Gate Metering Guide",
        "from": "2024-01-01",
        "to": None,
        "open_because": "not withdrawn",
    }
    return {"tables": tables, "claims": [claim, seal], "documents": [sheet]}


def cited(quote: str) -> dict:
    return {"document": "sheet", "quote": quote}


def bare(value: Any) -> Any:
    """The claims without their citations, which compile_rules does not take."""
    if isinstance(value, dict):
        return {key: bare(item) for key, item in value.items() if key != "cites"}
    return [bare(item) for item in value] if isinstance(value, list) else value


def told(contract: dict) -> str:
    return in_words(contract, compile_rules(contract["tables"], bare(contract["claims"])))


def test_the_words_hold_everything_the_contract_says() -> None:
    text = told(words_contract())
    for part in (
        "energy sent out in the day",
        "share of the plant that is ours",
        "depth of the sump",
        "power at the gate",
        "stated error of the meter",
        "availability weight",
        "temperature of the air",
        "state of the unit",
        "the monthly plant sheet",
        "the dispatch log",
        "half hours",
        "MW*h",
        "degC",
        "1/2",
        "8191",
        "7919",
        "6007",
        "3/7",
        "1/20",  # printed to 1 decimal
        "-999",
        *("Qa", "Qb", "Qc", "Qd", "Zd", "Ze", "Zf"),
        "fixed by the deed",
        "the guide gives no number",
        "Add the half hour values of the day",
        "Half hours count as half",
        "The deed fixes the share",
        "Rows may be any number",
        "The sump shall hold all water",
        "Gate Metering Guide",
        "clause 4.2",
        "annex B",
        "2024-01-01",
        "not withdrawn",
        "the total claim",
        "the r reading",
        "the sump holds",
    ):
        assert part in text, part
    assert re.search(r"\bsum\b", text, re.IGNORECASE)


def term_of(contract: dict) -> dict:
    return contract["claims"][0]["readings"][0]["equations"][0]["right"][0]


def field_of(contract: dict, at: int, name: str) -> dict:
    return next(field for field in contract["tables"][at]["fields"] if field["id"] == name)


def as_mean(contract: dict) -> None:
    term = term_of(contract)
    term["mean"] = term.pop("sum")
    as_unweighted(contract)


def as_unweighted(contract: dict) -> None:
    del term_of(contract)["weight"]
    del contract["claims"][0]["readings"][0]["uses"]["half.avail"]


def use_of(contract: dict, ref: str) -> dict:
    return contract["claims"][0]["readings"][0]["uses"][ref]


def as_constant_radius(contract: dict) -> None:
    use_of(contract, "half.power").update(radius={"constant": "0"})
    del contract["claims"][0]["readings"][0]["uses"]["half.err"]


CHANGES = {
    "factor": lambda c: term_of(c)["times"][0].update(constant="1/4"),
    "factor twice": lambda c: term_of(c)["times"].append(dict(term_of(c)["times"][1])),
    "mean": as_mean,
    "weight": as_unweighted,
    "relation": lambda c: c["claims"][0]["readings"][0]["equations"][0].update({"is": "<="}),
    "row unit": lambda c: c["tables"][1].update(row_unit="quarter hours"),
    "lab unit": lambda c: field_of(c, 0, "depth").update(unit="cm"),
    "temp unit": lambda c: field_of(c, 1, "temp").update(unit="degF"),
    "keep code": lambda c: term_of(c)["where"][0]["keep"].pop(),
    "drop code": lambda c: term_of(c)["where"][0]["drop"].pop(),
    "other code": lambda c: term_of(c)["where"][0]["keep"].__setitem__(0, "Qz"),
    "kept or dropped": lambda c: term_of(c)["where"][0].update(keep=["Zd"], drop=["Qa"]),
    "no present": lambda c: term_of(c)["where"].pop(),
    "constant radius": lambda c: c["claims"][0]["readings"][1]["uses"]["half.power"]["radius"].update(
        constant="3/8"
    ),
    "printed": lambda c: use_of(c, "plant.energy")["radius"].update(printed=2),
    "printed text": lambda c: use_of(c, "plant.energy")["radius"].update(printed="text"),
    "field radius": as_constant_radius,
    "min": lambda c: field_of(c, 1, "power").update(min="7918"),
    "max": lambda c: field_of(c, 0, "depth").update(max="6008"),
    "no max": lambda c: field_of(c, 0, "depth").pop("max"),
    "whole": lambda c: field_of(c, 1, "power").update(whole=True),
    "missing code": lambda c: field_of(c, 1, "power").update(missing=["-998"]),
    "beside": lambda c: c["claims"][0]["readings"][0]["equations"][0]["right"][1].update(constant="8192"),
}


def test_contracts_that_differ_never_give_the_same_words() -> None:
    texts = {"as declared": told(words_contract())}
    for name, change in CHANGES.items():
        contract = words_contract()
        change(contract)
        texts[name] = told(contract)
    same = [name for name, text in texts.items() if list(texts.values()).count(text) > 1]
    assert not same
    assert re.search(r"\b(mean|average)\b", texts["mean"], re.IGNORECASE)


def test_the_same_contract_gives_the_same_words() -> None:
    contract = words_contract()
    text = told(contract)
    assert told(copy.deepcopy(contract)) == text
    # sets of texts are walked in another order under another hash seed
    program = (
        "import json,sys;from bettong.example import in_words;from bettong.rules import compile_rules;"
        "c,b=json.loads(sys.argv[1]);sys.stdout.write(in_words(c,compile_rules(c['tables'],b)))"
    )
    argument = json.dumps([contract, bare(contract["claims"])])
    for seed in ("1", "2"):
        other = subprocess.run(
            [sys.executable, "-c", program, argument],
            env=os.environ | {"PYTHONHASHSEED": seed, "PYTHONIOENCODING": "utf-8"},
            capture_output=True,
            check=True,
        ).stdout
        assert other.decode() == text
