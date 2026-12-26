"""The checks made before a contract is frozen: documents, quotes, dates, the two sides of each equation, a
worked example, what it does not cover, and the contract in words. Each mistake of a misread rule is made here in
invented form and must be found. All data is invented.
"""

import copy
import dataclasses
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
    example_files,
    exemptions,
    for_author,
    in_words,
    missing_cases,
    places,
    row_date,
    row_dates,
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
    ("text", "day"),
    [
        ("2024-03-05", date(2024, 3, 5)),
        ("2024-03-05T23:30:00", date(2024, 3, 5)),
        ("20240305", date(2024, 3, 5)),
        ("20240305 23:30", date(2024, 3, 5)),
        ("2024-02-29", date(2024, 2, 29)),
        ("2023-02-29", None),
        ("2024-02-30", None),
        ("20240230", None),
        ("20241301", None),
        ("2024-00-01", None),
        ("0000-01-01", None),
        ("2024-0305", None),
        ("202403-05", None),
        ("2024-3-5", None),
        ("05-03-2024", None),
        (" 2024-03-05", None),
        ("\u0662\u0660\u0662\u0664-03-05", None),
        ("", None),
    ],
)
def test_a_date_of_a_row(text: str, day: date | None) -> None:
    assert row_date(text) == day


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
        (["2024-03-16", None], None),  # "no_date", which is not "no reading applies"
        ([None], None),
        ([], None),
        (["1900-01-01", "2124-04-01"], []),
    ],
)
def test_the_readings_that_apply(days: list, readings: list | None) -> None:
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


def test_an_undated_claim_has_all_its_readings() -> None:
    claim = linear_claim([cite(document="old")], [cite(document="new")]) | {"undated_because": "a plate"}
    assert applies(claim) == applies(claim, None) == applies(claim, date(1900, 1, 1)) == ["r0", "r1"]


def test_documents_of_a_reading_that_share_no_day() -> None:
    documents = [*DOCUMENTS, {"id": "late", "from": "2024-04-01", "to": None}]
    claim = linear_claim([cite(document="old"), cite(document="late")])
    for undated in ({}, {"undated_because": "a plate"}):
        refused("contract_invalid", effective, [claim | undated], documents, "total", [date(2024, 3, 5)])


def test_the_dates_of_a_units_rows() -> None:
    claim = linear(reading("r", {}, eq({"field": "tank.total"}, {"sum": "logs.x"})))
    tables = [table("tank", num("total")), table("logs", num("x"), word("day"), rows="rows")]
    rules = compile_rules(
        tables,
        [
            linear(
                reading(
                    "r",
                    {"tank.total": constant("0"), "logs.x": constant("0")},
                    eq({"field": "tank.total"}, {"sum": "logs.x"}),
                )
            )
        ],
    )
    rows = {"tank": [{"total": "1"}], "logs": [{"day": "20240305"}, {"day": "2024-03-06"}, {"day": "soon"}]}

    def dates(tank: dict, logs: dict, **extra: str) -> list:
        both = [tables[0] | tank, tables[1] | logs]
        return row_dates(rules, {"tables": both, "claims": [claim | extra]}, "total", rows)

    plate, dated = {"undated_because": "a plate"}, {"date_field": "day"}
    assert dates(plate, dated) == [date(2024, 3, 5), date(2024, 3, 6), None]
    assert dates({}, {}, undated_because="a plate") == []
    refused("contract_invalid", dates, {}, dated)  # a table with neither
    refused("contract_invalid", dates, plate, plate)  # a dated claim without a date
    refused("contract_invalid", dates, plate, {"date_field": "x"})  # not a text field
    refused("contract_invalid", dates, plate, {"date_field": "gone"})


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


def raw_file(name: str, origin: str = "cut from a source") -> dict:
    return {"name": name, "sha256": "c" * 64, "origin": origin}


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
        "files": [raw_file(f"{id}.csv")],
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


def dropped_case(energy: str = "5.0", sides_of: list | None = None, outcome: str = "fits") -> dict:
    """The filter keeps the first half hour and leaves the second out."""
    sides_of = sides_of or both(numbers("5", "99/20", "101/20"), numbers("5", "19/4", "21/4"))
    readings = {"energy": judged(outcome, sides_of), "peak": judged("fits", PEAK)}
    return case("dropped", "SAT", readings, energy=energy, status=("A", "B"))


SHEETS = [
    {"id": "tank", "from": "2024-01-01", "to": "2024-12-31"},
    {"id": "pump", "from": None, "to": None},
]


def part(tables: list, claims: list, documents: list = SHEETS, *, dated: bool = False) -> dict:
    """A contract as check_example takes it: claims that cite the sheet "tank" and are, unless dated, undated."""
    claims = copy.deepcopy(claims)
    for claim in claims:
        if not dated:
            claim["undated_because"] = "the sheets give no dates"
        for item in claim.get("readings", [claim]):
            item.setdefault("cites", [cite()])
    return {"tables": tables, "claims": claims, "documents": documents}


def meter_part() -> dict:
    return part(meter_tables(), [meter_claim()])


def rules_of(contract: dict) -> Rules:
    return compile_rules(bare(contract["tables"]), bare(contract["claims"]))


def example(*cases: dict, of: dict | None = None) -> dict:
    """An example whose author read the documents, codes and readings as the contract "of" has them."""
    of = of or meter_part()

    def place(item: dict) -> dict:
        return {"document": item.get("cites", [{"document": "tank"}])[0]["document"], "place": "section 3"}

    return {
        "schema": "bettong.example/1",
        "author": {"agent_id": "author", "session_id": "one"},
        "documents": {entry["id"]: {"from": entry["from"], "to": entry["to"]} for entry in of["documents"]},
        "copies_confirmed": ["pump", "tank"],
        "missing_codes": {
            f"{found['id']}.{field['id']}": list(field["missing"])
            for found in of["tables"]
            for field in found["fields"]
            if field["kind"] == "number"
        },
        "text_codes": text_codes(of),
        "readings_confirmed": {
            claim["id"]: {item["id"]: place(item) for item in claim.get("readings", [claim | {"id": "lab"}])}
            for claim in of["claims"]
        },
        "cases": list(cases),
    }


def text_codes(of: dict) -> dict:
    """The codes of each text field that is neither key nor date, as the filters of the contract name them."""
    filters = [
        item
        for claim in of["claims"]
        for read in claim.get("readings", ())
        for equation in read["equations"]
        for term in (*equation["left"], *equation["right"])
        for item in term.get("where", ())
        if "keep" in item
    ]
    found = {}
    for part_ in of["tables"]:
        for field in part_["fields"]:
            ref = f"{part_['id']}.{field['id']}"
            if (
                field["kind"] == "text"
                and field["id"] not in part_["key"]
                and field["id"] != part_.get("date_field")
            ):
                codes = {
                    code
                    for item in filters
                    if item["field"] == ref
                    for code in item["keep"] + item.get("drop", [])
                }
                found[ref] = sorted(codes - set(field["missing"])) or "free text"
    return found


def checked(of: dict, *cases: dict) -> list[Mismatch]:
    return check_example(rules_of(of), example(*cases, of=of), of)


def uncovered(of: dict, *cases: dict) -> list[str]:
    return missing_cases(rules_of(of), example(*cases, of=of), of)


def check(*cases: dict) -> list[Mismatch]:
    return checked(meter_part(), *cases)


def test_a_right_example_has_no_mismatch() -> None:
    assert check(fits_case(), near_case(), *gap_cases(), dropped_case()) == []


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
    # Nothing that Bettong worked out is kept, so nothing can print it.
    kept = {"case", "position", "reading", "equation", "side", "name", "expected", "advice"}
    assert {item.name for item in dataclasses.fields(found)} == kept
    assert PEAK[0][side][name] not in (found.expected, found.advice)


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
    assert (found.reading, found.name, found.expected) == ("energy", "outcome", "fits")
    for verdict in ("SAT", "UNKNOWN", "UNAVAILABLE"):
        (found,) = check(near_case() | {"verdict": verdict})
        assert (found.name, found.expected) == ("verdict", verdict)
    (found,) = check(gap_cases()[0] | {"verdict": "SAT"})
    assert (found.name, found.expected) == ("verdict", "SAT")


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
    of = part([*meter_tables(), table("spare", num("x"))], [meter_claim(), other])
    wrong = fits_case()
    wrong["rows"]["spare"] = [{"x": "1"}]
    assert [item.name for item in checked(of, wrong)] == ["rows"]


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
    ("key", "value", "name"),
    [
        ("copies_confirmed", ["tank"], "copies_confirmed"),
        ("copies_confirmed", [], "copies_confirmed"),
        ("copies_confirmed", ["pump", "tank", "valve"], "copies_confirmed"),
        ("documents", {"pump": {"from": None, "to": None}}, "document 'tank'"),
        ("documents", {"tank": {"from": "2024-01-01", "to": "2024-12-31"}}, "document 'pump'"),
        ("documents.valve", {"from": None, "to": None}, "unknown document at position 2"),
        ("documents.tank", {"from": "2024-01-02", "to": "2024-12-31"}, "document 'tank' from"),
        ("documents.tank", {"from": None, "to": "2024-12-31"}, "document 'tank' from"),
        ("documents.tank", {"from": "2024-01-01", "to": None}, "document 'tank' to"),
        ("documents.pump", {"from": None, "to": "2024-12-31"}, "document 'pump' to"),
    ],
)
def test_the_documents_and_their_copies_are_all_confirmed(key: str, value: Any, name: str) -> None:
    given = example(fits_case())
    top, _, inner = key.partition(".")
    if inner:
        given[top][inner] = value
    else:
        given[top] = value
    (found,) = check_example(meter_rules(), given, meter_part())
    assert (found.name, found.position, found.case) == (name, None, "")


@pytest.mark.parametrize(
    "damage",
    [
        lambda e: e.update(schema="bettong.example/2"),
        lambda e: e.update(extra=1),
        lambda e: e.update(made_from=[]),
        lambda e: e.pop("author"),
        lambda e: e.pop("documents"),
        lambda e: e.pop("copies_confirmed"),
        lambda e: e.pop("missing_codes"),
        lambda e: e.pop("readings_confirmed"),
        lambda e: e["author"].pop("session_id"),
        lambda e: e["author"].update(agent_id=""),
        lambda e: e["author"].update(role="author"),
        lambda e: e["documents"]["tank"].pop("to"),
        lambda e: e["documents"]["tank"].update({"from": "20240101"}),
        lambda e: e["missing_codes"].update(energy=[]),
        lambda e: e["missing_codes"].update({"meter.energy": [-999]}),
        lambda e: e["readings_confirmed"]["day"].update(peak="found"),
        lambda e: e["readings_confirmed"]["day"]["peak"].pop("place"),
        lambda e: e["cases"][0].update(extra=1),
        lambda e: e["cases"][0].update(verdict="TIMEOUT"),
        lambda e: e["cases"][0].pop("files"),
        lambda e: e["cases"][0].update(files=[]),
        lambda e: e["cases"][0].update(files=["x.csv"]),
        lambda e: e["cases"][0]["files"][0].update(name="sub/x.csv"),
        lambda e: e["cases"][0]["files"][0].update(origin="found"),
        lambda e: e["cases"][0]["files"][0].pop("sha256"),
        lambda e: e["cases"][0]["files"].append(raw_file("FITS.csv", "invented")),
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
    refused("schema_invalid", check_example, meter_rules(), wrong, meter_part())
    refused("schema_invalid", example_files, wrong)


def test_places_hold_no_data() -> None:
    wrong = near_case() | {"id": "zyxid", "unit_ref": "zyxunit", "verdict": "SAT"}
    wrong["readings"]["peak"]["equations"][0]["left"] = numbers("98761", "98762", "98763")
    wrong["rows"]["meter"][0]["energy"] = "98764.5"
    found = check_example(
        meter_rules(), example(fits_case(), wrong) | {"copies_confirmed": ["zyxcopy"]}, meter_part()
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
    wrong = case("spread", "SAT", {"spread": judged("fits")}, peak="10")
    found = checked(part(meter_tables(), [declared]), wrong)
    assert [(item.reading, "across" in item.advice) for item in found if item.name == "equations"] == [
        ("spread", True)
    ]
    # The text of part A: the reading is refused with the advice to move the term across the equation.
    assert "across" in repr(found), "no message says to move the term across the equation"


# --- what the cases do not cover --------------------------------------------------------------------------


def gaps(*cases: dict) -> list[str]:
    return uncovered(meter_part(), *cases)


def more_cases() -> list[dict]:
    """Each side below the other, one row fewer, and other printed forms."""
    energy, peak = judged("fits", ENERGY), judged("fits", PEAK)
    below = judged("contradicts", both(numbers("13", "259/20", "261/20"), ENERGY[0]["right"]))
    under = judged("contradicts", both(numbers("19", "19", "19"), PEAK[0]["right"]))
    short = case("short", "UNKNOWN", {"energy": judged("unknown"), "peak": judged("unknown")})
    del short["rows"]["half"][1]
    return [
        case("low", "SAT", {"energy": below, "peak": peak}, energy="13.0"),
        case("low_peak", "SAT", {"energy": energy, "peak": under}, peak="19"),
        short,
        case("printed", "SAT", {"energy": judged("unknown"), "peak": peak}, energy="15.00"),
        case("printed_peak", "SAT", {"energy": energy, "peak": peak}, peak="20.0"),
        # "fits" with every half hour left out by the energy reading
        case("only_b", "SAT", {"energy": judged("unknown"), "peak": peak}, status=("B", "B")),
    ]


def full() -> list[dict]:
    return [fits_case(), near_case(), *gap_cases(), dropped_case(), *more_cases()]


def test_full_cases_leave_nothing_missing() -> None:
    assert gaps(*full()) == []


def test_without_cases_every_gap_is_listed() -> None:
    found = gaps()
    # two readings, each fits and just outside; codes: energy 2, peak 1, power 2 (status is not a number); for each
    # reading a side below the other and above it, and both codes of status alone; each code holding the maximum (one
    # row fewer and the printed forms come with a case that fits)
    assert len(found) == 4 + 5 + 4 + 4 + 2, found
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
    cases = [near_case()] + [
        item for item in gap_cases() if item["id"].startswith(("energy", "power", "status"))
    ]
    six = both(numbers("6", "119/20", "121/20"), numbers("5", "19/4", "21/4"))
    cases.append(dropped_case("6.0", six, "contradicts"))  # for the second code of status
    cases += [item for item in more_cases() if item["id"] not in ("low_peak", "printed_peak")]
    under = judged("contradicts", both(numbers("19", "19", "19"), PEAK[0]["right"]))
    sixteen = judged("contradicts", ENERGY_16)
    cases.append(case("low_peak", "UNSAT", {"energy": sixteen, "peak": under}, energy="16.0", peak="19"))
    # peak fits in the energy cases, energy in none of these; peak's own missing code is left out too. Without the
    # case that the reprinted ones repeat, they say nothing.
    found = [item for item in gaps(*cases) if "fits with only" not in item]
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
    cases += [dropped_case(), *more_cases()]
    far = both(numbers("30", "599/20", "601/20"), ENERGY[0]["right"])  # above, but not just outside
    cases.append(outside("30.0", far, "contradicts", "SAT") | {"id": "far"})
    assert check(*cases) == []
    assert len(gaps(*cases)) == (0 if covers else 1), gaps(*cases)


@pytest.mark.parametrize("position", range(16))
def test_a_case_with_a_mismatch_does_not_count(position: int) -> None:
    cases = full()
    cases[position] = cases[position] | {
        "verdict": "UNKNOWN" if cases[position]["verdict"] != "UNKNOWN" else "SAT"
    }
    # Without "fits" each reading still has a case that fits. "near" is the only one just outside and the only one
    # above; the status field is text, so its codes are no gap. "fits" is what the two reprinted cases and the one with
    # every row dropped are compared with. "only_b" alone shows the second code, each other case its own thing.
    expected = [3, 3, 1, 1, 1, 1, 1, 0, 0, 0, 1, 1, 1, 1, 1, 2]
    assert len(gaps(*cases)) == expected[position], gaps(*cases)


def test_a_reading_with_no_limit_needs_only_a_contradiction() -> None:
    tables = [table("tank", num("total")), table("logs", num("x"), rows="rows")]
    claim = linear(
        reading(
            "r",
            {"tank.total": constant("0"), "logs.x": constant("0")},
            eq({"field": "tank.total"}, {"sum": "logs.x"}),
        )
    )
    of = part(tables, [claim])

    def exact(id: str, total: str, verdict: str) -> dict:
        outcome = "fits" if verdict == "SAT" else "contradicts"
        sides_of = both(numbers(total, total, total), numbers("3", "3", "3"))
        return {
            "id": id,
            "claim": "total",
            "unit_ref": id,
            "files": [raw_file("a.csv")],
            "rows": {"tank": [{"total": total}], "logs": log_rows("1", "2")},
            "readings": {"r": judged(outcome, sides_of)},
            "verdict": verdict,
        }

    head = "claim 'total', reading 'r': no case that"

    def lacking(*cases: dict) -> list[str]:
        asked = (f"{head} contradicts it", f"{head} fits")
        return [gap for gap in uncovered(of, *cases) if gap in asked or "doubled" in gap]

    assert lacking(exact("a", "3", "SAT")) == [f"{head} contradicts it"]
    assert lacking(exact("a", "3", "SAT"), exact("b", "900", "UNSAT")) == []
    assert lacking(exact("b", "900", "UNSAT")) == [f"{head} fits"]


def test_a_field_only_tested_for_being_there_needs_its_missing_code() -> None:
    log = table("logs", num("x"), num("z", missing=("-9",)), rows="rows")
    total = {"sum": "logs.x", "where": [{"field": "logs.z", "present": True}]}
    uses = {"tank.total": constant("0"), "logs.x": constant("0")}
    claim = linear(reading("r", uses, eq({"field": "tank.total"}, total)))
    found = uncovered(part([table("tank", num("total")), log], [claim]))
    # fits, contradicts, below, above, and a code of total, x and z
    assert len(found) == 7, found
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
    of = part(tables, [claim])

    def pit(id: str, verdict: str, depth: str = "2", width: str = "3", **extra: Any) -> dict:
        row = {"depth": depth, "width": width, "note": "x"}
        head = {"id": id, "claim": "seal", "unit_ref": id, "files": [raw_file("a.csv")]}
        return head | {"rows": {"pit": [row]}, "verdict": verdict} | extra

    cases = [
        pit("a", "SAT"),
        pit("b", "UNSAT", depth="3"),
        pit("c", "UNAVAILABLE", depth="-1"),
        pit("d", "UNAVAILABLE", width="-1"),
        pit("e", "UNAVAILABLE", width=""),
        pit("f", "UNKNOWN", depth="2.0"),  # other printed forms of the two published numbers
        pit("g", "UNKNOWN", width="3.0"),
    ]
    assert checked(of, *cases) == []
    assert uncovered(of, *cases) == []
    assert len(uncovered(of)) == 2 + 3  # SAT, UNSAT, and the codes of the number fields
    for left_out in range(7):
        assert len(uncovered(of, *cases[:left_out], *cases[left_out + 1 :])) == 1
    broken = pit("a", "SAT")
    del broken["rows"]["pit"][0]["note"]
    judged_by_reading = pit("b", "UNSAT", readings={"r": judged("contradicts")})
    for at, wrong in enumerate((broken, judged_by_reading)):
        assert checked(of, wrong)
        assert len(uncovered(of, *cases[:at], wrong, *cases[at + 1 :])) == 1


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
    """Tables or claims without their citations and dates, which compile_rules does not take."""
    if isinstance(value, dict):
        skipped = ("cites", "date_field", "undated_because")
        return {key: bare(item) for key, item in value.items() if key not in skipped}
    return [bare(item) for item in value] if isinstance(value, list) else value


def told(contract: dict) -> str:
    return in_words(contract, rules_of(contract))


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


# --- what the author is told ------------------------------------------------------------------------------


def told_author(contract: dict) -> str:
    return for_author(contract, rules_of(contract))


def test_the_author_is_told_the_structure() -> None:
    contract = words_contract()
    contract["documents"][0] |= {"file": "docs/guide.pdf", "text": "docs/guide.txt"}
    text = told_author(contract)
    for shown_part in (
        *("Gate Metering Guide", "docs/guide.pdf", "docs/guide.txt"),
        *("the monthly plant sheet", "the dispatch log", "one row is: half hours", "told apart by: n"),
        *("plant.energy", "half.power", "unit MW*h", "power at the gate", "state of the unit"),
        *("the total claim", "the r reading", "the s reading", "the sump holds", "plant.depth"),
        "work this out from the documents",
    ):
        assert shown_part in text, shown_part


SHOWN = {"row unit", "lab unit", "temp unit"}  # units of fields and of rows are structure


def test_the_text_for_the_author_is_the_same_whatever_the_rule_is() -> None:
    text = told_author(words_contract())
    for name, change in CHANGES.items():
        contract = words_contract()
        change(contract)
        assert (told_author(contract) == text) != (name in SHOWN), name


def test_nothing_of_a_rule_reaches_the_author() -> None:
    unit = "zyxunit*zyxunit^-1"
    total = {
        "sum": "half.power",
        "weight": "half.w",
        "where": [{"field": "half.flag", "keep": ["zyxkeep"], "drop": ["zyxdrop"]}],
        "times": [{"constant": "90001", "unit": unit}],
    }
    added = {"constant": "90002", "unit": "kg"}
    equation = eq({"field": "tank.total"}, [total, added, {"unknown": "loss"}], "<=")
    uses = {
        "tank.total": {"radius": {"printed": 3}},
        "half.power": constant("90003"),
        "half.w": {"radius": {"constant": "0"}, "exact_because": "zyxbecause", "cites": [cited("zyxsecond")]},
    }
    loss = {"meaning": "what is lost", "unit": "kg", "whole": False, "min": "90004", "max": "90005"}
    first = reading("r", uses, equation, unknowns={"loss": loss})
    first["cites"] = [cite("zyxquote", "sheet", place="zyxplace")]
    claim = linear(first, expect={"half": {"keys": [["zyxrow"]]}}) | {"undated_because": "zyxundated"}
    claim["population_id"] = "zyxpopulation"
    seal = {"id": "seal", "description": "sealed", "population_id": "zyxother", "check": "lab"}
    seal |= {"fields": ["tank.total"], "cites": [cite("zyxlab", "sheet", place="zyxannex")]}
    missing = ("zyxmissing",)
    tables = [
        table("tank", num("total", missing=missing, min="90006", max="90007")),
        table("half", num("power", missing=missing), num("w", "1"), word("flag", "zyxblank"), rows="rows")
        | {"undated_because": "zyxtable"},
    ]
    sheet = {"id": "sheet", "title": "Guide", "file": "a.pdf", "text": "a.txt", "from": "1901-02-03"}
    sheet |= {"to": None, "open_because": "zyxopen", "sha256": "d" * 64, "text_sha256": "e" * 64}
    contract = {"tables": tables, "claims": [claim, seal], "documents": [sheet]}
    for silent in ({"unstated": "zyxunstated", "cites": [cited("zyxthird")]}, {"count": 90008}):
        claim["expect"] = {"half": silent}
        out = told_author(contract)
        for marker in ("zyx", "9000", "1901", "dddd", "eeee", "1/2000", "<="):
            assert marker not in out, marker
    assert "what is lost" in out


def test_dates_are_said_to_the_reviewers() -> None:
    contract = words_contract()
    contract["tables"][1]["date_field"] = "status"
    contract["tables"][0]["undated_because"] = "one sheet a month"
    contract["claims"][1]["undated_because"] = "a sump has no days"
    words = told(contract)
    assert "dated by status" in words and "one sheet a month" in words and "a sump has no days" in words
    assert "Rows are dated by: status" in told_author(contract)


# --- contracts with a wrong rule that agree with a careless example ---------------------------------------


def gauge(*, rate_missing: tuple = ("",)) -> dict:
    """A contract whose total is the sum of the half-hour rates: no half-hour factor and no filter."""
    tables = [
        table("tank", num("total", "mm", missing=())),
        table("logs", num("x", "mm", missing=rate_missing, min="0"), word("q"), rows="half hours"),
    ]
    uses = {"tank.total": constant("1/20"), "logs.x": constant("0") | {"exact_because": "as printed"}}
    return part(tables, [linear(reading("r", uses, eq({"field": "tank.total"}, {"sum": "logs.x"})))])


def gauged(id: str, total: str, rates: list, verdict: str, sides_of: list | None, flags: tuple = ()) -> dict:
    outcome = {"SAT": "fits", "UNSAT": "contradicts"}.get(verdict, "unknown")
    return {
        "id": id,
        "claim": "total",
        "unit_ref": id,
        "files": [raw_file("a.csv")],
        "rows": {"tank": [{"total": total}], "logs": log_rows(*rates, q=list(flags) or ["G"] * len(rates))},
        "readings": {"r": judged(outcome, sides_of)},
        "verdict": verdict,
    }


def measured(total: str, low: str, high: str, sum_of_rates: str) -> list:
    return both(numbers(total, low, high), numbers(sum_of_rates, sum_of_rates, sum_of_rates))


def test_a_missing_factor_is_not_hidden_by_zeros() -> None:
    cases = [
        gauged("a", "0.0", ["0", "0"], "SAT", measured("0", "-1/20", "1/20", "0")),
        gauged("b", "0.1", ["0", "0"], "UNSAT", measured("1/10", "1/20", "3/20", "0")),
    ]
    assert checked(gauge(), *cases) == []
    assert any("other than zero" in gap for gap in uncovered(gauge(), *cases))


@pytest.mark.parametrize(
    ("rates", "total", "ends", "shows"),
    [
        (["1", "2"], "3.0", ("3", "59/20", "61/20"), True),
        (["2", "2"], "4.0", ("4", "79/20", "81/20"), False),  # not two different values
        (["3", "0"], "3.0", ("3", "59/20", "61/20"), False),  # not two other than zero
        (["3"], "3.0", ("3", "59/20", "61/20"), False),
    ],
)
def test_a_sum_needs_two_different_numbers(rates: list, total: str, ends: tuple, shows: bool) -> None:
    fits = gauged("a", total, rates, "SAT", measured(*ends, str(sum(map(int, rates)))))
    assert checked(gauge(), fits) == []
    assert any("other than zero" in gap for gap in uncovered(gauge(), fits)) is not shows


def test_a_forgotten_filter_is_not_hidden_by_rows_that_are_alike() -> None:
    three = measured("3", "59/20", "61/20", "3")
    alike = [gauged("a", "3.0", ["1", "2"], "SAT", three)]
    assert checked(gauge(), *alike) == []
    # The author, who leaves out the rows marked "B", lists that code and owes a case with it alone.
    given = example(*alike, of=gauge()) | {"text_codes": {"logs.q": ["B", "G"]}}
    assert any("code 1 of logs.q" in gap for gap in missing_cases(rules_of(gauge()), given, gauge()))
    # With both codes the author no longer agrees.
    mixed_rows = gauged("a", "1.0", ["1", "2"], "SAT", measured("1", "19/20", "21/20", "1"), ("G", "B"))
    assert checked(gauge(), mixed_rows)


def test_a_missing_code_that_is_not_declared_is_refused() -> None:
    given = example(of=gauge())
    assert check_example(rules_of(gauge()), given, gauge()) == []
    given["missing_codes"]["logs.x"] = ["", "9999"]  # as the manual has it
    (found,) = check_example(rules_of(gauge()), given, gauge())
    assert (found.name, found.expected) == ("missing_codes logs.x", None)
    assert "9999" not in repr(found)


@pytest.mark.parametrize(
    ("ref", "codes"),
    [("meter.energy", [""]), ("meter.peak", ["-999", "x"]), ("meter.peak", None), ("half.status", ["", "X"])],
)
def test_the_missing_codes_of_every_number_field_are_compared(ref: str, codes: list | None) -> None:
    given = example()
    given["missing_codes"].pop(ref, None)
    if codes is not None:
        given["missing_codes"][ref] = codes
    (found,) = check_example(meter_rules(), given, meter_part())
    assert found.name == f"missing_codes {ref}"


# --- readings, dates, lab pairs and files -----------------------------------------------------------------


def test_a_reading_the_author_does_not_find() -> None:
    given = example()
    given["readings_confirmed"]["day"]["peak"] = "not_found"
    error = refused("reading_not_supported", check_example, meter_rules(), given, meter_part())
    assert "peak" in str(error) and "energy" not in str(error)


@pytest.mark.parametrize(
    "damage",
    [
        lambda found: found["day"].pop("peak"),
        lambda found: found.pop("day"),
        lambda found: found["day"].update(mean={"document": "tank", "place": "p"}),
        lambda found: found.update(other={"r": {"document": "tank", "place": "p"}}),
        lambda found: found["day"]["peak"].update(document="valve"),
    ],
)
def test_every_reading_is_confirmed_in_a_document(damage: Any) -> None:
    given = example()
    damage(given["readings_confirmed"])
    found = check_example(meter_rules(), given, meter_part())
    assert found and all(item.name.startswith("readings_confirmed") for item in found)


def dated_gauge(**extra: Any) -> dict:
    """Two readings of the same sum, one of a sheet of 2024 and one of the sheet that follows it."""
    tables = [
        table("tank", num("total")) | {"undated_because": "one total a day"},
        table("logs", num("x"), word("day", ""), rows="rows") | {"date_field": "day"},
    ]
    uses = {"tank.total": constant("0"), "logs.x": constant("0")}
    old = reading("old", uses, eq({"field": "tank.total"}, {"sum": "logs.x"}))
    new = reading("new", uses, eq({"field": "tank.total"}, {"max": "logs.x"}))
    old["cites"], new["cites"] = [cite(document="tank")], [cite(document="pump")]
    documents = [SHEETS[0], {"id": "pump", "from": "2025-01-01", "to": None}]
    return part(tables, [linear(old, new) | extra], documents, dated=True)


def dated_case(days: tuple, verdict: str, old: dict, new: dict, x: tuple = ("1", "2")) -> dict:
    return {
        "id": "d",
        "claim": "total",
        "unit_ref": "d",
        "files": [raw_file("a.csv")],
        "rows": {"tank": [{"total": "3"}], "logs": log_rows(*x, day=list(days))},
        "readings": {"old": old, "new": new},
        "verdict": verdict,
    }


THREE = both(numbers("3", "3", "3"), numbers("3", "3", "3"))
LARGEST = both(numbers("3", "3", "3"), numbers("2", "2", "2"))


def test_only_the_readings_in_force_are_decided() -> None:
    aside = judged("not_effective")
    in_2024 = dated_case(("2024-05-01", "20240502"), "SAT", judged("fits", THREE), aside)
    in_2025 = dated_case(("2025-05-01", "2025-05-02"), "UNSAT", aside, judged("contradicts", LARGEST))
    for right in (in_2024, in_2025):
        assert checked(dated_gauge(), right) == []
    wrong = dated_case(
        ("2024-05-01", "2024-05-02"), "SAT", judged("fits", THREE), judged("contradicts", LARGEST)
    )
    assert {(item.reading, item.name) for item in checked(dated_gauge(), wrong)} == {
        ("new", "equations"),
        ("new", "outcome"),
    }
    # A reading that is not in force covers nothing.
    gaps_of_new = [gap for gap in uncovered(dated_gauge(), in_2024) if "'new'" in gap]
    assert len(gaps_of_new) == 4, gaps_of_new  # no case that fits, that contradicts, that is below, above


@pytest.mark.parametrize("days", [("2024-05-01", ""), ("2024-05-01", "soon")])
def test_a_row_without_a_date_leaves_every_reading_unknown(days: tuple) -> None:
    unknown = judged("unknown")
    assert checked(dated_gauge(), dated_case(days, "UNKNOWN", unknown, unknown)) == []
    assert checked(dated_gauge(), dated_case(days, "SAT", judged("fits", THREE), unknown))
    assert checked(dated_gauge(), dated_case(days, "UNAVAILABLE", unknown, unknown, ("", ""))) == []
    assert checked(dated_gauge(), dated_case(days, "UNKNOWN", unknown, unknown, ("", "")))


def test_a_case_with_dates_outside_every_reading() -> None:
    aside = judged("not_effective")
    early = dated_case(("2023-05-01", "2023-05-02"), "UNKNOWN", aside, aside)
    assert [item.name for item in checked(dated_gauge(), early)] == ["rule_not_effective"]


def seal_part(**extra: Any) -> dict:
    tables = [
        table("pit", num("depth", "m", missing=()), num("width", "m", missing=())),
        table("logs", num("x", "m", missing=()), rows="rows"),
    ]
    claim = {"id": "seal", "description": "sealed", "population_id": "units", "check": "lab"}
    return part(tables, [claim | {"fields": ["pit.depth", "pit.width", "logs.x"]} | extra])


def sealed(id: str, verdict: str, depth: str, width: str = "4", x: tuple = ("1", "2")) -> dict:
    rows = {"pit": [{"depth": depth, "width": width}], "logs": log_rows(*x)}
    return {
        "id": id,
        "claim": "seal",
        "unit_ref": id,
        "files": [raw_file("a.csv")],
        "rows": rows,
        "verdict": verdict,
    }


@pytest.mark.parametrize(
    ("first", "second", "pair"),
    [
        ({"depth": "10.0"}, {"depth": "10.1"}, True),
        ({"depth": "10.0"}, {"depth": "9.9"}, True),
        ({"depth": "19"}, {"depth": "20"}, True),
        ({"depth": "10.0"}, {"depth": "10.2"}, False),  # two units
        ({"depth": "10.00"}, {"depth": "10.1"}, False),  # not the same last place
        ({"depth": "10"}, {"depth": "10"}, False),
        ({"depth": "10"}, {"depth": "11", "width": "5"}, False),  # two numbers differ
        ({"depth": "10"}, {"depth": "11", "x": ("1", "3")}, False),  # other records
        ({"depth": "10"}, {"depth": "11", "x": ("2", "1")}, False),  # the same keys with other numbers
    ],
)
def test_a_lab_claim_needs_two_units_one_step_apart(first: dict, second: dict, pair: bool) -> None:
    cases = [sealed("a", "SAT", **first), sealed("b", "UNSAT", **second)]
    assert checked(seal_part(), *cases) == []
    assert any("last printed place" in gap for gap in uncovered(seal_part(), *cases)) is not pair


def test_the_verdict_of_a_lab_case_without_a_date() -> None:
    of = seal_part()
    del of["claims"][0]["undated_because"]
    of["tables"][0]["undated_because"] = "a plate"
    of["tables"][1] = table("logs", num("x", "m", missing=()), word("day"), rows="rows") | {
        "date_field": "day"
    }
    one = sealed("a", "UNKNOWN", "1")
    for row in one["rows"]["logs"]:
        row["day"] = "soon"
    assert checked(of, one) == []
    assert [item.name for item in checked(of, one | {"verdict": "SAT"})] == ["verdict"]


def test_one_file_of_each_format_is_cut_from_a_source() -> None:
    invented = [case | {"files": [raw_file(f"{case['id']}.csv", "invented")]} for case in full()]
    assert check(*invented) == []
    assert len(gaps(*invented)) == 1 and ".csv" in gaps(*invented)[0]
    one_cut = [fits_case(), *invented[1:]]
    assert gaps(*one_cut) == []
    other = invented[-1] | {"files": [raw_file("x.bin", "invented")]}
    (found,) = gaps(*one_cut[:-1], other)
    assert ".bin" in found


def test_the_files_of_an_example() -> None:
    assert example_files(example(fits_case(), near_case())) == {"fits.csv": "c" * 64, "near.csv": "c" * 64}
    twice = near_case() | {"files": [raw_file("fits.csv") | {"sha256": "d" * 64}]}
    refused("schema_invalid", example_files, example(fits_case(), twice))


# --- honest examples of different contracts, worked out by hand --------------------------------------------


def worked(id: str, claim: str, rows: dict, verdict: str, **readings: str) -> dict:
    """A case; a reading is "outcome v lo hi | v lo hi ; ..." with value, lowest and highest of each side."""
    found: dict = {"id": id, "claim": claim, "unit_ref": id, "files": [raw_file(f"{id}.csv")], "rows": rows}
    for name, text in readings.items():
        outcome, _, rest = text.partition(" ")
        equations = []
        for equation in filter(None, rest.split(";")):
            left, right = equation.split("|")
            equations.append({"left": numbers(*left.split()), "right": numbers(*right.split())})
        found.setdefault("readings", {})[name] = judged(outcome, equations)
    return found | {"verdict": verdict}


def logs_of(*rows: str, columns: str = "x") -> list:
    """Rows of the table "logs": one text for each row, its values apart by blanks, "-" for an empty one."""
    names = columns.split()
    return [
        {"n": str(i)}
        | {name: "" if value == "-" else value for name, value in zip(names, row.split(), strict=True)}
        for i, row in enumerate(rows)
    ]


def one_reading(tank: list, logs: list, uses: dict, *equations: dict, **more: Any) -> dict:
    """A contract of one claim "total" with one reading "r" over the tables "tank" and "logs"."""
    expect, unknowns = more.pop("expect", None), more.pop("unknowns", None)
    tables = [table("tank", *tank), table("logs", *logs, rows="rows")]
    return part(tables, [linear(reading("r", uses, *equations, unknowns=unknowns), expect=expect)], **more)


EXACT = constant("0")
SUM = {"sum": "logs.x"}
TOTAL = {"field": "tank.total"}
TENTH = {"radius": {"printed": 1}}


def with_unknown() -> tuple[dict, list]:
    loss = {"loss": {"meaning": "loss", "unit": "kg", "whole": False, "min": "0"}}
    contract = one_reading(
        [num("total")],
        [num("x")],
        {"tank.total": TENTH, "logs.x": EXACT},
        eq(TOTAL, [SUM, {"unknown": "loss"}]),
        unknowns=loss,
    )
    two = logs_of("1", "2")
    cases = [
        worked("a", "total", {"tank": [{"total": "5.0"}], "logs": two}, "SAT", r="fits 5 99/20 101/20|3 3 3"),
        worked(
            "b",
            "total",
            {"tank": [{"total": "2.9"}], "logs": two},
            "UNSAT",
            r="contradicts 29/10 57/20 59/20 | 3 3 3",
        ),
        worked("c", "total", {"tank": [{"total": ""}], "logs": two}, "UNAVAILABLE", r="unknown"),
        worked("d", "total", {"tank": [{"total": "1.0"}], "logs": logs_of("1", "-")}, "UNKNOWN", r="unknown"),
    ]
    five = logs_of("2", "3")
    cases += [
        worked(
            "e", "total", {"tank": [{"total": "7.0"}], "logs": five}, "SAT", r="fits 7 139/20 141/20|5 5 5"
        ),
        worked(
            "f",
            "total",
            {"tank": [{"total": "7.0"}], "logs": logs_of("2")},
            "SAT",
            r="fits 7 139/20 141/20 | 2 2 2",
        ),
        worked("g", "total", {"tank": [{"total": "7.00"}], "logs": five}, "UNKNOWN", r="unknown"),
    ]
    for found in (*cases[:2], *cases[4:6]):
        found["readings"]["r"]["equations"][0]["unknowns"] = ["loss"]
    return contract, cases


def with_weights() -> tuple[dict, list]:
    contract = one_reading(
        [num("total")],
        [num("x"), num("w", "1")],
        {"tank.total": TENTH, "logs.x": EXACT, "logs.w": EXACT},
        eq(TOTAL, SUM | {"weight": "logs.w"}),
    )
    rows = logs_of("2 3", "5 1", columns="x w")
    cases = [
        worked(
            "a",
            "total",
            {"tank": [{"total": "11.0"}], "logs": rows},
            "SAT",
            r="fits 11 219/20 221/20|11 11 11",
        ),
        worked(
            "b",
            "total",
            {"tank": [{"total": "11.1"}], "logs": rows},
            "UNSAT",
            r="contradicts 111/10 221/20 223/20 | 11 11 11",
        ),
        worked("c", "total", {"tank": [{"total": ""}], "logs": rows}, "UNAVAILABLE", r="unknown"),
        worked(
            "d",
            "total",
            {"tank": [{"total": "1.0"}], "logs": logs_of("- 1", "5 -", columns="x w")},
            "UNKNOWN",
            r="unknown",
        ),
    ]

    def more(id: str, total: str, verdict: str, r: str, *logs: str) -> dict:
        return worked(
            id, "total", {"tank": [{"total": total}], "logs": logs_of(*logs, columns="x w")}, verdict, r=r
        )

    cases += [
        more("e", "16.0", "SAT", "fits 16 319/20 321/20 | 16 16 16", "2 3", "5 2"),
        more("f", "10.0", "UNSAT", "contradicts 10 199/20 201/20 | 16 16 16", "2 3", "5 2"),
        more("g", "16.0", "UNSAT", "contradicts 16 319/20 321/20 | 6 6 6", "2 3"),
        more("h", "16.00", "UNKNOWN", "unknown", "2 3", "5 2"),
        more("i", "16.0", "UNKNOWN", "unknown", "- 3", "5 2"),
        more("j", "16.0", "UNKNOWN", "unknown", "2 -", "5 2"),
    ]
    return contract, cases


def with_whole_numbers(radius: str = "0") -> tuple[dict, list]:
    contract = one_reading(
        [num("total", whole=True)],
        [num("x", whole=True)],
        {"tank.total": constant(radius), "logs.x": EXACT},
        eq(TOTAL, SUM),
    )
    rows = logs_of("2", "3")
    off = "7" if radius == "0" else "6"  # with half a unit, doubled, one too many is just outside
    cases = [
        worked("a", "total", {"tank": [{"total": "5"}], "logs": rows}, "SAT", r="fits 5 5 5 | 5 5 5"),
        worked(
            "b",
            "total",
            {"tank": [{"total": off}], "logs": rows},
            "UNSAT",
            r=f"contradicts {off} {off} {off} | 5 5 5",
        ),
        worked("c", "total", {"tank": [{"total": ""}], "logs": rows}, "UNAVAILABLE", r="unknown"),
        worked("d", "total", {"tank": [{"total": "5"}], "logs": logs_of("2", "-")}, "UNKNOWN", r="unknown"),
        worked(
            "e", "total", {"tank": [{"total": "4"}], "logs": rows}, "UNSAT", r="contradicts 4 4 4 | 5 5 5"
        ),
        worked(
            "f",
            "total",
            {"tank": [{"total": "5"}], "logs": logs_of("2")},
            "UNSAT",
            r="contradicts 5 5 5 | 2 2 2",
        ),
        worked("g", "total", {"tank": [{"total": "5.0"}], "logs": rows}, "SAT", r="fits 5 5 5 | 5 5 5"),
    ]
    return contract, cases


def with_extremes() -> tuple[dict, list]:
    contract = one_reading(
        [num("total"), num("low")],
        [num("x")],
        {"tank.total": EXACT, "tank.low": EXACT, "logs.x": constant("1/2")},
        eq(TOTAL, {"max": "logs.x"}),
        eq({"field": "tank.low"}, {"min": "logs.x"}),
    )

    def rows(total: str, low: str, *x: str) -> dict:
        return {"tank": [{"total": total, "low": low}], "logs": logs_of(*x)}

    cases = [
        worked("a", "total", rows("5", "2", "2", "5"), "SAT", r="fits 5 5 5|5 9/2 11/2 ; 2 2 2|2 3/2 5/2"),
        worked(
            "b",
            "total",
            rows("6", "2", "2", "5"),
            "UNSAT",
            r="contradicts 6 6 6|5 9/2 11/2 ; 2 2 2|2 3/2 5/2",
        ),
        worked("c", "total", rows("", "2", "2", "5"), "UNAVAILABLE", r="unknown"),
        worked("d", "total", rows("5", "", "2", "5"), "UNAVAILABLE", r="unknown"),
        worked("e", "total", rows("5", "2", "2", "-"), "UNKNOWN", r="unknown"),
    ]
    ends = "5 9/2 11/2 ; {} {} {}|2 3/2 5/2"
    cases += [
        worked(
            "f", "total", rows("3", "2", "2", "5"), "UNSAT", r=f"contradicts 3 3 3|{ends.format(2, 2, 2)}"
        ),
        worked(
            "g", "total", rows("5", "1", "2", "5"), "UNSAT", r=f"contradicts 5 5 5|{ends.format(1, 1, 1)}"
        ),
        worked(
            "h", "total", rows("5", "3", "2", "5"), "UNSAT", r=f"contradicts 5 5 5|{ends.format(3, 3, 3)}"
        ),
        worked("i", "total", rows("5", "2", "2"), "UNSAT", r="contradicts 5 5 5|2 3/2 5/2 ; 2 2 2|2 3/2 5/2"),
        worked("j", "total", rows("5.0", "2", "2", "5"), "SAT", r=f"fits 5 5 5|{ends.format(2, 2, 2)}"),
        worked("k", "total", rows("5", "2.0", "2", "5"), "SAT", r=f"fits 5 5 5|{ends.format(2, 2, 2)}"),
    ]
    return contract, cases


def with_a_factor_from_the_sheet() -> tuple[dict, list]:
    contract = one_reading(
        [num("total"), num("share", "1")],
        [num("x")],
        {"tank.total": TENTH, "tank.share": EXACT, "logs.x": EXACT},
        eq(TOTAL, {"mean": "logs.x", "times": [{"field": "tank.share"}]}),
    )

    def rows(total: str, share: str, *x: str) -> dict:
        return {"tank": [{"total": total, "share": share}], "logs": logs_of(*x)}

    cases = [
        worked("a", "total", rows("2.0", "0.5", "2", "6"), "SAT", r="fits 2 39/20 41/20 | 2 2 2"),
        worked(
            "b",
            "total",
            rows("2.1", "0.5", "2", "6"),
            "UNSAT",
            r="contradicts 21/10 41/20 43/20 | 2 2 2",
        ),
        worked("c", "total", rows("", "0.5", "2", "6"), "UNAVAILABLE", r="unknown"),
        worked("d", "total", rows("2.0", "", "2", "6"), "UNAVAILABLE", r="unknown"),
        worked("e", "total", rows("2.0", "1", "2", "-"), "UNKNOWN", r="unknown"),
        worked(
            "f", "total", rows("1.9", "0.5", "2", "6"), "UNSAT", r="contradicts 19/10 37/20 39/20 | 2 2 2"
        ),
        worked("g", "total", rows("2.0", "0.5", "2"), "UNSAT", r="contradicts 2 39/20 41/20 | 1 1 1"),
        worked("h", "total", rows("2.00", "0.5", "2", "6"), "UNKNOWN", r="unknown"),
        worked("i", "total", rows("2.0", "0.50", "2", "6"), "SAT", r="fits 2 39/20 41/20 | 2 2 2"),
    ]
    return contract, cases


def with_a_limit_in_each_row() -> tuple[dict, list]:
    contract = one_reading(
        [num("total")],
        [num("x"), num("err")],
        {"tank.total": EXACT, "logs.x": {"radius": {"field": "logs.err"}}, "logs.err": EXACT},
        eq(TOTAL, SUM),
    )

    def rows(total: str, *logs: str) -> dict:
        return {"tank": [{"total": total}], "logs": logs_of(*logs, columns="x err")}

    cases = [
        worked("a", "total", rows("7", "2 1", "4 0.5"), "SAT", r="fits 7 7 7 | 6 9/2 15/2"),
        worked("b", "total", rows("8", "2 1", "4 0.5"), "UNSAT", r="contradicts 8 8 8 | 6 9/2 15/2"),
        worked("c", "total", rows("", "2 1", "4 0.5"), "UNAVAILABLE", r="unknown"),
        worked("d", "total", rows("7", "- 1", "4 -"), "UNKNOWN", r="unknown"),
        worked("e", "total", rows("7", "2 2", "4 0.5"), "SAT", r="fits 7 7 7 | 6 7/2 17/2"),
        worked("f", "total", rows("3", "2 1", "4 0.5"), "UNSAT", r="contradicts 3 3 3 | 6 9/2 15/2"),
        worked("g", "total", rows("7", "2 1"), "UNSAT", r="contradicts 7 7 7 | 2 1 3"),
        worked("h", "total", rows("7.0", "2 2", "4 0.5"), "SAT", r="fits 7 7 7 | 6 7/2 17/2"),
        worked("i", "total", rows("7", "2 -", "4 0.5"), "UNKNOWN", r="unknown"),
        worked("j", "total", rows("7", "- 1", "4 0.5"), "UNKNOWN", r="unknown"),
    ]
    return contract, cases


def with_a_count() -> tuple[dict, list]:
    on = [{"field": "logs.flag", "keep": ["on"], "drop": ["off"]}]
    contract = one_reading(
        [num("total", "rows", True), num("all", "rows", True)],
        [word("flag")],
        {"tank.total": EXACT},
        eq(TOTAL, {"count": "logs", "where": on}),
        expect={"logs": {"count_field": "tank.all"}},
    )

    def rows(total: str, all_: str, *flags: str) -> dict:
        return {
            "tank": [{"total": total, "all": all_}],
            "logs": logs_of(*(flags or ("on", "on", "off")), columns="flag"),
        }

    cases = [
        worked("a", "total", rows("2", "3"), "SAT", r="fits 2 2 2 | 2 2 2"),
        worked("b", "total", rows("3", "3"), "UNSAT", r="contradicts 3 3 3 | 2 2 2"),
        worked("c", "total", rows("", "3"), "UNAVAILABLE", r="unknown"),
        worked("d", "total", rows("2", ""), "UNAVAILABLE", r="unknown"),
        worked("e", "total", rows("1", "3"), "UNSAT", r="contradicts 1 1 1 | 2 2 2"),
        worked("f", "total", rows("2", "3", "on", "on"), "UNKNOWN", r="unknown"),
        worked("g", "total", rows("2.0", "3"), "SAT", r="fits 2 2 2 | 2 2 2"),
        worked("h", "total", rows("2", "3.0"), "SAT", r="fits 2 2 2 | 2 2 2"),
        worked("i", "total", rows("2", "3", "off", "off", "off"), "UNSAT", r="contradicts 2 2 2 | 0 0 0"),
        worked("j", "total", rows("3", "3", "on", "on", "on"), "SAT", r="fits 3 3 3 | 3 3 3"),
    ]
    return contract, cases


def with_an_upper_bound(relation: str = "<=", radius: Any = 1) -> tuple[dict, list]:
    contract = one_reading(
        [num("total")],
        [num("x")],
        {"tank.total": {"radius": {"printed": radius}}, "logs.x": EXACT},
        eq(TOTAL, SUM, relation),
    )
    inside, outside = ("2.0", "3.1") if relation == "<=" else ("4.0", "2.9")
    left = {"2.0": "2 39/20 41/20", "3.1": "31/10 61/20 63/20"}
    left |= {"4.0": "4 79/20 81/20", "2.9": "29/10 57/20 59/20"}

    def rows(total: str, *x: str) -> dict:
        return {"tank": [{"total": total}], "logs": logs_of(*x)}

    cases = [
        worked("a", "total", rows(inside, "1", "2"), "SAT", r=f"fits {left[inside]} | 3 3 3"),
        worked("b", "total", rows(outside, "1", "2"), "UNSAT", r=f"contradicts {left[outside]} | 3 3 3"),
        worked("c", "total", rows("", "1", "2"), "UNAVAILABLE", r="unknown"),
        worked("d", "total", rows(inside, "1", "-"), "UNKNOWN", r="unknown"),
    ]
    if relation == "<=":  # printed to one decimal: another count is unclear
        six = "4 79/20 81/20"
        cases += [
            worked("e", "total", rows("4.0", "2", "3"), "SAT", r=f"fits {six} | 5 5 5"),
            worked("f", "total", rows("4.0", "2"), "UNSAT", r=f"contradicts {six} | 2 2 2"),
            worked("g", "total", rows("4.00", "2", "3"), "UNKNOWN", r="unknown"),
        ]
    else:  # printed "text": another count only narrows the limit
        six = "6 119/20 121/20"
        cases += [
            worked("e", "total", rows("6.0", "2", "3"), "SAT", r=f"fits {six} | 5 5 5"),
            worked("f", "total", rows("6.0", "2"), "SAT", r=f"fits {six} | 2 2 2"),
            worked("g", "total", rows("6.00", "2", "3"), "SAT", r="fits 6 1199/200 1201/200 | 5 5 5"),
        ]
    return contract, cases


def with_two_periods() -> tuple[dict, list]:
    days_2024, days_2025 = ("2024-05-01", "20240502"), ("2025-05-01", "2025-05-02")

    def rows(total: str, days: tuple, x: tuple = ("1", "2")) -> dict:
        return {"tank": [{"total": total}], "logs": log_rows(*x, day=list(days))}

    aside = "not_effective"
    cases = [
        worked("a", "total", rows("3", days_2024), "SAT", old="fits 3 3 3|3 3 3", new=aside),
        worked("b", "total", rows("9", days_2024), "UNSAT", old="contradicts 9 9 9|3 3 3", new=aside),
        worked("c", "total", rows("2", days_2025), "SAT", old=aside, new="fits 2 2 2|2 2 2"),
        worked("d", "total", rows("9", days_2025), "UNSAT", old=aside, new="contradicts 9 9 9|2 2 2"),
        worked("e", "total", rows("", days_2025), "UNAVAILABLE", old=aside, new="unknown"),
        worked("f", "total", rows("3", days_2024, ("1", "")), "UNKNOWN", old="unknown", new=aside),
        worked("g", "total", rows("1", days_2024), "UNSAT", old="contradicts 1 1 1|3 3 3", new=aside),
        worked("h", "total", rows("1", days_2025), "UNSAT", old=aside, new="contradicts 1 1 1|2 2 2"),
        worked("i", "total", rows("5", days_2024, ("2", "3")), "SAT", old="fits 5 5 5|5 5 5", new=aside),
        worked("j", "total", rows("3", days_2025, ("2", "3")), "SAT", old=aside, new="fits 3 3 3|3 3 3"),
        worked(
            "k", "total", rows("5", days_2024[:1], ("2",)), "UNSAT", old="contradicts 5 5 5|2 2 2", new=aside
        ),
        worked("l", "total", rows("5.0", days_2024, ("2", "3")), "SAT", old="fits 5 5 5|5 5 5", new=aside),
    ]
    return dated_gauge(), cases


def with_a_lab_claim() -> tuple[dict, list]:
    tables = [table("pit", num("depth", "m", missing=())), table("logs", word("kind"), rows="rows")]
    claim = {"id": "seal", "description": "sealed", "population_id": "units", "check": "lab"}
    contract = part(tables, [claim | {"fields": ["pit.depth", "logs.kind"]}])
    records = [{"n": "0", "kind": "wall"}, {"n": "1", "kind": "floor"}]
    cases = [
        worked("a", "seal", {"pit": [{"depth": "9.9"}], "logs": records}, "SAT"),
        worked("b", "seal", {"pit": [{"depth": "10.0"}], "logs": records[::-1]}, "UNSAT"),
        worked("c", "seal", {"pit": [{"depth": "9.90"}], "logs": records}, "UNKNOWN"),
        worked("d", "seal", {"pit": [{"depth": "9.9"}], "logs": records[:1]}, "UNKNOWN"),
    ]
    return contract, cases


HONEST = {
    "unknown": with_unknown,
    "weights": with_weights,
    "whole": with_whole_numbers,
    "whole_half_unit": lambda: with_whole_numbers("1/2"),
    "extremes": with_extremes,
    "factor_field": with_a_factor_from_the_sheet,
    "limit_per_row": with_a_limit_in_each_row,
    "count": with_a_count,
    "at_most": with_an_upper_bound,
    "at_least_printed_text": lambda: with_an_upper_bound(">=", "text"),
    "two_periods": with_two_periods,
    "lab": with_a_lab_claim,
}


@pytest.mark.parametrize("name", HONEST)
def test_an_honest_example_passes(name: str) -> None:
    contract, cases = HONEST[name]()
    assert checked(contract, *cases) == []
    assert uncovered(contract, *cases) == []


# Contracts that are honest, with examples that cannot be completed although nothing is wrong.


def refused_balance() -> tuple[dict, list]:
    """in - out - change = 0, all whole: the left side is zero in every case that fits."""
    minus = [{"constant": "-1", "unit": "1"}]
    contract = one_reading(
        [num("total", whole=True), num("out", whole=True)],
        [num("x", whole=True)],
        {"tank.total": EXACT, "tank.out": EXACT, "logs.x": EXACT},
        eq(
            [TOTAL, {"field": "tank.out", "times": minus}, SUM | {"times": minus}],
            {"constant": "0", "unit": "kg"},
        ),
    )
    rows = {"tank": [{"total": "8", "out": "3"}], "logs": logs_of("2", "3")}
    return contract, [worked("a", "total", rows, "SAT", r="fits 0 0 0 | 0 0 0")]


def refused_indicator() -> tuple[dict, list]:
    """Hours of running: the sum of a column that holds 0 or 1."""
    contract = one_reading(
        [num("total", whole=True)],
        [num("x", whole=True, min="0", max="1")],
        {"tank.total": EXACT, "logs.x": EXACT},
        eq(TOTAL, SUM),
    )
    rows = {"tank": [{"total": "2"}], "logs": logs_of("1", "1", "0")}
    return contract, [worked("a", "total", rows, "SAT", r="fits 2 2 2 | 2 2 2")]


def refused_one_row() -> tuple[dict, list]:
    """The reading at the end of the day: the one row of that kind."""
    end = [{"field": "logs.kind", "keep": ["end"], "drop": ["start"]}]
    contract = one_reading(
        [num("total")],
        [num("x"), word("kind")],
        {"tank.total": EXACT, "logs.x": EXACT},
        eq(TOTAL, {"max": "logs.x", "where": end}),
        expect={"logs": {"count": 2}},
    )
    rows = {"tank": [{"total": "9"}], "logs": logs_of("4 start", "9 end", columns="x kind")}
    return contract, [worked("a", "total", rows, "SAT", r="fits 9 9 9 | 9 9 9")]


def refused_unit_column() -> tuple[dict, list]:
    """A column that must say "kg" in every row, as a filter that keeps that and drops nothing."""
    contract = one_reading(
        [num("total")],
        [num("x"), word("unit")],
        {"tank.total": EXACT, "logs.x": EXACT},
        eq(TOTAL, SUM | {"where": [{"field": "logs.unit", "keep": ["kg"]}]}),
    )
    rows = {"tank": [{"total": "3"}], "logs": logs_of("1 kg", "2 kg", columns="x unit")}
    return contract, [worked("a", "total", rows, "SAT", r="fits 3 3 3 | 3 3 3")]


REFUSED = {
    "balance": (refused_balance, "other than zero"),
    "indicator": (refused_indicator, "other than zero"),
    "one_row": (refused_one_row, "other than zero"),
    "unit_column": (refused_unit_column, "two values"),
}


@pytest.mark.parametrize("name", REFUSED)
def test_the_fitting_case_of_a_contract_that_cannot_be_completed_is_right(name: str) -> None:
    contract, cases = REFUSED[name][0]()
    assert checked(contract, *cases) == []


@pytest.mark.parametrize("name", ["balance", "indicator"])
def test_an_honest_contract_is_not_asked_for_the_impossible(name: str) -> None:
    make, words = REFUSED[name]
    contract, cases = make()
    assert not [gap for gap in uncovered(contract, *cases) if words in gap]


def test_a_filter_that_keeps_one_row_by_nature_is_completed_with_invented_cases() -> None:
    # A real day has one "end" row. The author invents days with two: the rule still says what comes of them.
    contract, cases = refused_one_row()

    def day(id: str, total: str, verdict: str, r: str, *logs: str) -> dict:
        rows = {"tank": [{"total": total}], "logs": logs_of(*logs, columns="x kind")}
        return worked(id, "total", rows, verdict, r=r)

    cases += [
        day("b", "9", "SAT", "fits 9 9 9 | 9 9 9", "4 end", "9 end"),
        day("c", "7", "UNSAT", "contradicts 7 7 7 | 9 9 9", "4 start", "9 end"),
        day("d", "10", "UNSAT", "contradicts 10 10 10 | 9 9 9", "4 start", "9 end"),
        day("e", "9", "UNKNOWN", "unknown", "4 start", "9 start"),
        day("f", "9", "SAT", "fits 9 9 9 | 9 9 9", "12 start", "9 end"),
        day("g", "9.0", "SAT", "fits 9 9 9 | 9 9 9", "4 start", "9 end"),
        day("h", "9", "UNKNOWN", "unknown", "4 end"),  # one row fewer than "b"
        day("i", "", "UNAVAILABLE", "unknown", "4 start", "9 end"),
        day("j", "9", "UNKNOWN", "unknown", "- end", "9 end"),
    ]
    assert checked(contract, *cases) == []
    assert uncovered(contract, *cases) == []


# --- contracts with one mistake each, against examples that follow the manual ------------------------------


def depot() -> dict:
    """Energy is half the sum of the half-hour powers of the rows marked "A", the peak the largest of them."""
    used = [{"field": "logs.flag", "keep": ["A"], "drop": ["B"]}]
    return one_reading(
        [num("total"), num("peak")],
        [num("x", missing=("", "-999")), word("flag")],
        {"tank.total": TENTH, "tank.peak": EXACT, "logs.x": constant("1/2")},
        eq(TOTAL, SUM | {"where": used, "times": [{"constant": "1/2", "unit": "1"}]}),
        eq({"field": "tank.peak"}, {"max": "logs.x", "where": used}),
    )


def depot_cases() -> list:
    def rows(total: str, peak: str, *logs: str) -> dict:
        logs = logs or ("2 A", "4 A", "9 B")
        return {"tank": [{"total": total, "peak": peak}], "logs": logs_of(*logs, columns="x flag")}

    first = "3 59/20 61/20 | 3 5/2 7/2"
    return [
        worked("a", "total", rows("3.0", "4"), "SAT", r=f"fits {first} ; 4 4 4 | 4 7/2 9/2"),
        worked("b", "total", rows("3.0", "5"), "UNSAT", r=f"contradicts {first} ; 5 5 5 | 4 7/2 9/2"),
        worked("c", "total", rows("", "4"), "UNAVAILABLE", r="unknown"),
        worked("d", "total", rows("3.0", ""), "UNAVAILABLE", r="unknown"),
        worked("e", "total", rows("3.0", "4", "2 A", "- A"), "UNKNOWN", r="unknown"),
        worked("f", "total", rows("3.0", "4", "2 A", "-999 A"), "UNKNOWN", r="unknown"),
        worked(
            "g",
            "total",
            rows("2.0", "4"),
            "UNSAT",
            r="contradicts 2 39/20 41/20 | 3 5/2 7/2 ; 4 4 4 | 4 7/2 9/2",
        ),
        worked(
            "h",
            "total",
            rows("4.0", "4"),
            "UNSAT",
            r="contradicts 4 79/20 81/20 | 3 5/2 7/2 ; 4 4 4 | 4 7/2 9/2",
        ),
        worked("i", "total", rows("3.0", "3"), "UNSAT", r=f"contradicts {first} ; 3 3 3 | 4 7/2 9/2"),
        worked(
            "j", "total", rows("3.0", "4", "2 A", "4 A", "3 B"), "SAT", r=f"fits {first} ; 4 4 4 | 4 7/2 9/2"
        ),
        worked("k", "total", rows("3.0", "4", "2 A", "4 A"), "SAT", r=f"fits {first} ; 4 4 4 | 4 7/2 9/2"),
        worked("l", "total", rows("3.00", "4"), "UNKNOWN", r="unknown"),
        worked("m", "total", rows("3.0", "4.0"), "SAT", r=f"fits {first} ; 4 4 4 | 4 7/2 9/2"),
        worked("n", "total", rows("3.0", "4", "2 B", "4 B", "9 B"), "UNKNOWN", r="unknown"),
    ]


def authored(manual: dict, contract: dict, *cases: dict) -> list[Mismatch]:
    """What an author who follows "manual", and confirms every reading the contract shows, is told."""
    given = example(*cases, of=manual)
    given["readings_confirmed"] = example(of=contract)["readings_confirmed"]
    return check_example(rules_of(contract), given, contract)


def of_term(contract: dict) -> dict:
    return contract["claims"][0]["readings"][0]["equations"][0]["right"][0]


def of_uses(contract: dict) -> dict:
    return contract["claims"][0]["readings"][0]["uses"]


def renamed(contract: dict, old: str, new: str) -> None:
    term = of_term(contract)
    term[new] = term.pop(old)


def swapped(contract: dict) -> None:
    first, second = contract["claims"][0]["readings"][0]["equations"]
    first["left"], second["left"] = second["left"], first["left"]


def redated(contract: dict, at: int, ends: dict) -> None:
    documents = list(contract["documents"])  # the list itself is shared between the contracts
    documents[at] = documents[at] | ends
    contract["documents"] = documents


def looser_second(contract: dict) -> None:
    second = copy.deepcopy(contract["claims"][0]["readings"][0]) | {"id": "s"}
    second["uses"]["logs.x"] = constant("1")
    contract["claims"][0]["readings"].append(second)


MISTAKES = {
    "factor_missing": lambda c: of_term(c).pop("times"),
    "factor_inverted": lambda c: of_term(c)["times"][0].update(constant="2"),
    "limit_twice_too_wide": lambda c: of_uses(c).update({"logs.x": constant("1")}),
    "limit_twice_too_tight": lambda c: of_uses(c).update({"logs.x": constant("1/4")}),
    "kept_and_dropped_swapped": lambda c: of_term(c)["where"][0].update(keep=["B"], drop=["A"]),
    "missing_code_not_declared": lambda c: c["tables"][1]["fields"][1].update(missing=[""]),
    "missing_code_too_many": lambda c: c["tables"][1]["fields"][1].update(missing=["", "-999", "-1"]),
    "mean_for_sum": lambda c: renamed(c, "sum", "mean"),
    "max_for_sum": lambda c: renamed(c, "sum", "max"),
    "wrong_decimals": lambda c: of_uses(c).update({"tank.total": {"radius": {"printed": 2}}}),
    "published_quantities_swapped": swapped,
    "looser_second_reading": looser_second,
    "wrong_first_day": lambda c: redated(c, 0, {"from": "2024-02-01"}),
    "end_left_open": lambda c: redated(c, 0, {"to": None}),
    "end_where_it_is_open": lambda c: redated(c, 1, {"to": "2030-01-01"}),
}


def test_the_depot_example_is_complete() -> None:
    assert checked(depot(), *depot_cases()) == []
    assert uncovered(depot(), *depot_cases()) == []


@pytest.mark.parametrize("name", MISTAKES)
def test_a_contract_with_one_mistake_is_a_mismatch(name: str) -> None:
    wrong = depot()
    MISTAKES[name](wrong)
    cases = depot_cases()
    if name == "looser_second_reading":  # the author computes it by the manual too
        for found in cases:
            found["readings"]["s"] = found["readings"]["r"]
    assert authored(depot(), wrong, *cases)


def test_the_largest_for_the_mean_is_a_mismatch() -> None:
    manual = one_reading(
        [num("total")], [num("x")], {"tank.total": TENTH, "logs.x": EXACT}, eq(TOTAL, {"mean": "logs.x"})
    )
    wrong = copy.deepcopy(manual)
    renamed(wrong, "mean", "max")
    rows = {"tank": [{"total": "1.5"}], "logs": logs_of("1", "2")}
    fits = worked("a", "total", rows, "SAT", r="fits 3/2 29/20 31/20 | 3/2 3/2 3/2")
    assert checked(manual, fits) == []
    assert checked(wrong, fits)


# Mistakes for which a complete example without a single mismatch exists.

PLAIN_ROWS = ("1 1 A", "2 1 A", "5 1 B")  # x, w, flag
USED = [{"field": "logs.flag", "keep": ["A"], "drop": ["B"]}]
TEN = {"field": "tank.other", "times": [{"constant": "10", "unit": "1"}]}


def plain(manual: Any = None) -> dict:
    contract = one_reading(
        [num("total"), num("share", "1"), num("other")],
        [num("x"), num("w", "1"), word("flag")],
        {"tank.total": TENTH, "logs.x": EXACT},
        eq(TOTAL, SUM | {"where": copy.deepcopy(USED)}),
    )
    if manual:
        manual(contract)
    return contract


def plain_cases(
    right: int = 3,
    rows: tuple = PLAIN_ROWS,
    *,
    near: int = 1,
    share: str = "1",
    other: str = "0",
    ids: str = "r",
) -> list:
    """Four cases: fits, a tenth off (near = 1 above, -1 below), no published number, and a row without x."""

    def unit(total: str, logs: tuple, **tank: str) -> dict:
        published = {"total": total, "share": share, "other": other} | tank
        return {"tank": [published], "logs": logs_of(*logs, columns="x w flag")}

    def left(tenths: int) -> str:
        value = Fraction(tenths, 10)
        return f"{value} {value - Fraction(1, 20)} {value + Fraction(1, 20)}"

    side = f"{right} {right} {right}"
    off = 10 * right + near
    blank = (*rows[:-1], f"{rows[-1].split()[0]} - B")  # the dropped row has no weight
    gap = (f"- {rows[0].split()[1]} A", *rows[1:])
    found = [
        ("a", unit(f"{right}.0", rows), "SAT", f"fits {left(10 * right)} | {side}"),
        ("b", unit(f"{off // 10}.{off % 10}", rows), "UNSAT", f"contradicts {left(off)} | {side}"),
        ("c", unit("", blank, share="", other=""), "UNAVAILABLE", "unknown"),
        ("d", unit(f"{right}.0", gap), "UNKNOWN", "unknown"),
    ]
    return [worked(id, "total", u, verdict, **{name: r for name in ids}) for id, u, verdict, r in found]


def keep(codes: list, drop: list) -> Any:
    return lambda c: of_term(c)["where"][0].update(keep=codes, drop=drop)


def relation(sign: str) -> Any:
    return lambda c: c["claims"][0]["readings"][0]["equations"][0].update({"is": sign})


def weighted(c: dict) -> None:
    of_term(c)["weight"] = "logs.w"
    of_uses(c)["logs.w"] = EXACT


def shared(c: dict) -> None:
    of_term(c)["times"] = [{"field": "tank.share"}]
    of_uses(c)["tank.share"] = EXACT


def also(term: dict) -> Any:
    def change(c: dict) -> None:
        c["claims"][0]["readings"][0]["equations"][0]["right"].append(copy.deepcopy(term))
        of_uses(c)["tank.other"] = EXACT

    return change


def halved_and_more(c: dict) -> None:
    also({"field": "tank.other"})(c)
    of_term(c)["times"] = [{"constant": "1/2", "unit": "1"}]


def and_at_most(c: dict) -> None:
    second = copy.deepcopy(c["claims"][0]["readings"][0]) | {"id": "s"}
    second["equations"][0]["is"] = "<="
    c["claims"][0]["readings"].append(second)


# name: (the manual's rule, the contract's mistake, the cases as the manual has them)
HIDDEN = {
    "at_most_for_equal": (None, relation("<="), {}),
    "at_least_for_equal": (None, relation(">="), {"near": -1}),
    "looser_second_reading": (None, and_at_most, {"ids": "rs"}),
    "a_code_too_many": (None, keep(["A", "E"], ["B"]), {}),
    "a_kept_code_dropped": (keep(["A", "C"], ["B"]), keep(["A"], ["B", "C"]), {}),
    "a_dropped_code_kept": (keep(["A"], ["B", "C"]), keep(["A", "C"], ["B"]), {}),
    "filter_missing": (None, lambda c: of_term(c).pop("where"), {"rows": ("1 1 A", "2 1 A", "0 1 B")}),
    "printed_text_for_one_decimal": (
        None,
        lambda c: of_uses(c).update({"tank.total": {"radius": {"printed": "text"}}}),
        {},
    ),
    "a_weight_too_many": (None, weighted, {}),
    "a_weight_missing": (weighted, None, {}),
    "a_factor_of_the_sheet_too_many": (None, shared, {}),
    "a_factor_of_the_sheet_missing": (shared, None, {}),
    "a_factor_of_a_published_number_missing": (also(TEN), also({"field": "tank.other"}), {}),
    "factor_missing_on_a_sum_of_zero": (
        halved_and_more,
        also({"field": "tank.other"}),
        {"rows": ("1 1 A", "-1 1 A", "5 1 B"), "other": "3"},
    ),
    "largest_for_sum": (
        None,
        lambda c: renamed(c, "sum", "max"),
        {"right": 5, "rows": ("5 1 A", "2 1 A", "-2 1 A", "7 1 B")},
    ),
    "number_of_rows_not_declared": (
        lambda c: c["claims"][0].update(expect={"logs": {"count": 3}}),
        None,
        {},
    ),
}


def hidden(name: str) -> tuple[dict, dict, list]:
    manual, mistake, shape = HIDDEN[name]
    contract = plain(manual if mistake is None else None)
    if mistake is None:  # the manual says more than the contract: "contract" is the plain one
        return plain(manual), plain(), plain_cases(**shape)
    contract = plain(mistake)
    return plain(manual), contract, plain_cases(**shape)


@pytest.mark.parametrize("name", HIDDEN)
def test_the_cases_of_a_hidden_mistake_follow_the_manual(name: str) -> None:
    manual, _, cases = hidden(name)
    for found in cases:  # a reading that the manual does not have is not asked of the manual
        found["readings"] = {"r": found["readings"]["r"]}
    assert authored(manual, manual, *cases) == []


@pytest.mark.parametrize("name", HIDDEN)
def test_a_mistake_is_a_mismatch_or_a_gap(name: str) -> None:
    manual, contract, cases = hidden(name)
    given = example(*cases, of=manual)
    given["readings_confirmed"] = example(of=contract)["readings_confirmed"]
    rules = rules_of(contract)
    assert check_example(rules, given, contract) or missing_cases(rules, given, contract)


def test_a_missing_filter_under_a_maximum_is_found() -> None:
    manual = plain(lambda c: renamed(c, "sum", "max"))
    wrong = copy.deepcopy(manual)
    del of_term(wrong)["where"]
    cases = plain_cases(3, ("1 1 A", "3 1 A", "2 1 B"))
    assert checked(manual, *cases) == []
    assert checked(wrong, *cases) or uncovered(wrong, *cases)


def test_a_reading_cited_to_another_document_than_the_author_found_it_in() -> None:
    given = example(fits_case())
    given["readings_confirmed"]["day"]["peak"]["document"] = "pump"  # the reading cites "tank" only
    assert check_example(meter_rules(), given, meter_part())


# --- what the author is told, whatever else the contract says ----------------------------------------------


def secret_contract() -> dict:
    unknowns = {"loss": {"meaning": "what is lost", "unit": "kg", "whole": False}}
    contract = one_reading(
        [num("total"), num("other")],
        [num("x"), num("w", "1"), word("flag", "")],
        {"tank.total": TENTH, "logs.x": constant("1/2")},
        eq(TOTAL, [SUM, {"unknown": "loss"}, {"constant": "4", "unit": "kg"}]),
        unknowns=unknowns,
    )
    contract["documents"] = [
        {"id": "tank", "title": "Guide", "from": "2024-01-01", "to": None, "open_because": "a"}
    ]
    return contract


def claim_of(c: dict) -> dict:
    return c["claims"][0]


def unknown_of(c: dict) -> dict:
    return claim_of(c)["readings"][0]["unknowns"]["loss"]


UNSHOWN = {
    "smallest": lambda c: renamed(c, "sum", "min"),
    "largest": lambda c: renamed(c, "sum", "max"),
    "filter": lambda c: of_term(c).update(where=copy.deepcopy(USED)),
    "presence_filter": lambda c: of_term(c).update(where=[{"field": "logs.w", "present": True}]),
    "factor": lambda c: of_term(c).update(times=[{"constant": "7", "unit": "1"}]),
    "weight": weighted,
    "constant_term": lambda c: claim_of(c)["readings"][0]["equations"][0]["right"].pop(),
    "at_least": relation(">="),
    "text_missing_code": lambda c: c["tables"][1]["fields"][3].update(missing=["zyx"]),
    "unknown_bounds": lambda c: unknown_of(c).update(min="9001", max="9002", whole=True),
    "rows_by_key": lambda c: claim_of(c).update(expect={"logs": {"keys": [["zyx"], ["zyy"]]}}),
    "rows_by_number": lambda c: claim_of(c).update(expect={"logs": {"count": 9003}}),
    "no_end": lambda c: c["documents"][0].update({"from": None, "to": "1901-02-03", "open_because": "zyx"}),
    "hashes": lambda c: c["documents"][0].update(sha256="d" * 64, text_sha256="e" * 64),
    "population": lambda c: claim_of(c).update(population_id="zyx"),
    "why_undated": lambda c: claim_of(c).update(undated_because="zyx"),
    "why_table_undated": lambda c: c["tables"][0].update(undated_because="zyx"),
    "the_same_quantity_twice": lambda c: claim_of(c)["readings"][0]["equations"][0]["right"].append(
        {"max": "logs.x"}
    ),
    "more_citations": lambda c: claim_of(c)["readings"][0]["cites"].append(cite("zyx", place="zyxplace")),
}


@pytest.mark.parametrize("name", UNSHOWN)
def test_the_text_for_the_author_does_not_move_with_what_is_hidden(name: str) -> None:
    changed = secret_contract()
    UNSHOWN[name](changed)
    assert told_author(changed) == told_author(secret_contract())


def seal_of(ref: str) -> dict:
    claim = {"id": "seal", "description": "sealed", "population_id": "units", "check": "lab"}
    return claim | {"fields": [ref], "cites": [cite()], "undated_because": "a plate"}


@pytest.mark.parametrize("where", ["expected_rows", "factor"])
def test_a_table_that_only_a_hidden_rule_uses_moves_only_the_list_of_tables(where: str) -> None:
    head = secret_contract()
    head["tables"].append(table("meta", num("n", "rows", True), num("k", "1")))
    head["claims"].append(seal_of("meta.n"))  # so that the table is one of the contract's
    changed = copy.deepcopy(head)
    if where == "expected_rows":
        claim_of(changed)["expect"] = {"logs": {"count_field": "meta.n"}}
    else:
        of_term(changed)["times"] = [{"field": "meta.k"}]
        of_uses(changed)["meta.k"] = EXACT
    listed = told_author(head).replace("Its tables: tank, logs", "Its tables: tank, logs, meta", 1)
    assert listed != told_author(head)
    assert told_author(changed) == listed  # the author needs the rows of "meta"


# --- edges and hostile shapes -----------------------------------------------------------------------------


@pytest.mark.parametrize("shape", [None, 5, "zyxexample", [], ["zyxexample"], {}, {"zyxkey": "zyxvalue"}])
def test_what_is_not_an_example_at_all(shape: Any) -> None:
    for call, args in (
        (example_files, (shape,)),
        (check_example, (meter_rules(), shape, meter_part())),
        (missing_cases, (meter_rules(), shape, meter_part())),
    ):
        assert "zyx" not in shown(refused("schema_invalid", call, *args))


def test_a_deeply_nested_or_wrongly_keyed_example_shows_nothing_of_itself() -> None:
    deep: Any = "zyxdeep"
    for _ in range(5000):
        deep = [deep]
    given = example(fits_case())
    given["cases"][0]["rows"]["half"] = deep
    assert "zyx" not in shown(refused("schema_invalid", example_files, given))
    given = example(fits_case())
    given["cases"][0]["rows"]["half"][0]["zyxcolumn"] = 98765
    error = refused("schema_invalid", example_files, given)
    assert "zyx" not in shown(error) and "98765" not in shown(error)


@pytest.mark.parametrize("name", ["a.csv\n", ".hidden", "..", "a/b", "a b", "\u00e4.csv", "a" * 256, ""])
def test_a_file_name_that_is_not_plain(name: str) -> None:
    refused("schema_invalid", example_files, example(fits_case() | {"files": [raw_file(name)]}))


def test_one_file_name_is_one_file_in_every_case() -> None:
    shared_file = [raw_file("a.csv")]
    both_cases = example(fits_case() | {"files": shared_file}, near_case() | {"files": shared_file})
    assert example_files(both_cases) == {"a.csv": "c" * 64}
    for other in (raw_file("a.csv", "invented"), raw_file("A.csv")):
        twice = example(fits_case() | {"files": shared_file}, near_case() | {"files": [other]})
        refused("schema_invalid", example_files, twice)


@pytest.mark.parametrize("documents", [None, {}, "zyx", [None], ["zyx"], [[]]])
def test_documents_that_are_no_list_of_objects(tmp_path: Path, documents: Any) -> None:
    assert "zyx" not in shown(refused("contract_invalid", check_documents, tmp_path, documents))


def test_an_open_end_needs_its_reason_only_when_open(tmp_path: Path) -> None:
    refused("contract_invalid", check_documents, tmp_path, [document(tmp_path, "tank", open_because="zyx")])
    assert check_documents(tmp_path, []) == {}


def test_ids_that_are_no_ids_are_named_by_position() -> None:
    claim = linear_claim([cite(document="zyx gone")]) | {"id": "zyx claim"}
    error = refused("contract_invalid", check_citations, [claim], {"tank": MANUAL})
    assert "zyx" not in shown(error) and "position" in str(error)
    error = refused("claim_unknown", effective, [], [], "zyx claim", [])
    assert "zyx" not in shown(error)


def test_dates_given_once_are_enough() -> None:
    claim = linear_claim([cite(document="old")], [cite(document="new")])
    days = (date(2024, 3, day) for day in (16, 17))
    assert effective([claim], DOCUMENTS, "total", days) == ["r0", "r1"]


def test_only_the_tables_of_the_claim_are_dated() -> None:
    contract, _ = with_two_periods()
    contract["tables"].append(table("spare", num("x")))  # neither a date nor a reason
    contract["claims"].append(seal_of("spare.x"))
    rows = {"tank": [{"total": "3"}], "logs": log_rows("1", day=["2024-05-01"])}
    assert row_dates(rules_of(contract), contract, "total", rows) == [date(2024, 5, 1)]


def test_places_name_every_part_of_where_it_is() -> None:
    wrong = fits_case()
    wrong["readings"]["peak"]["equations"][0]["right"] = numbers("20", "39/2", "98765")
    given = example(near_case(), wrong) | {"copies_confirmed": []}
    found = places(check_example(meter_rules(), given, meter_part()))
    assert found == ["copies_confirmed", "cases[1] reading 'peak' equations[0] right high"]


def test_places_hold_no_name_that_is_only_the_authors() -> None:
    given = example()
    place = {"document": "tank", "place": "p"}
    given["documents"]["zyxdocument"] = {"from": None, "to": None}
    given["missing_codes"]["zyxtable.zyxfield"] = []
    given["readings_confirmed"]["zyxclaim"] = {"zyxreading": place}
    found = places(check_example(meter_rules(), given, meter_part()))
    assert len(found) == 3 and "zyx" not in "\n".join(found), found


def test_a_lab_number_of_any_length_does_not_stop_the_count_of_cases() -> None:
    cases = [sealed("a", "SAT", "1" * 5000), sealed("b", "UNSAT", "1" * 4999 + "2")]
    assert isinstance(uncovered(seal_part(), *cases), list)


def test_a_dash_is_not_one_of_the_five_words() -> None:
    refused("citation_not_found", quoted, "Fill the tank \u2013 then", "Fill the tank \u2013 then wait.")


def test_a_row_that_a_filter_does_not_keep_is_not_one_of_the_two_numbers() -> None:
    fits = plain_cases(3, ("3 1 A", "5 1 B"))[0]
    assert checked(plain(), fits) == []
    assert any("other than zero" in gap for gap in uncovered(plain(), fits))


def test_the_case_of_a_suffix_does_not_make_another_format() -> None:
    cases = full()
    cases[1] = cases[1] | {"files": [raw_file("near.CSV", "invented")]}
    assert gaps(*cases) == []


# What only a possible contract is asked (D23), and the codes of text fields (D16).


def asked(of: dict) -> list[str]:
    return exemptions(rules_of(of), of)


def one_total(equation: dict, *logs: dict, total: dict | None = None, **more: Any) -> dict:
    total = total or num("total")
    fields = logs or (num("x"),)
    named = json.dumps(equation)
    uses = {"tank.total": EXACT} | {
        f"logs.{item['id']}": EXACT for item in fields if f'"logs.{item["id"]}"' in named
    }
    return one_reading([total], list(fields), uses, equation, **more)


@pytest.mark.parametrize(
    ("of", "exemption"),
    [
        (lambda: refused_balance()[0], "may be 0, as the other is only constants"),
        (lambda: refused_indicator()[0], "allow 1 number(s) other than zero"),
        (lambda: one_total(eq(TOTAL, SUM), expect={"logs": {"count": 1}}), "one row of logs is expected"),
        (lambda: one_total(eq(TOTAL, SUM), num("x", "kg", True, min="1", max="1")), "allow one number only"),
        (
            lambda: one_total(eq(TOTAL, {"max": "logs.x"}), num("x", max="5"), total=num("total", min="10")),
            "left side below the right: the declared limits exclude it",
        ),
    ],
)
def test_exemptions_are_worked_out_from_the_contract(of: Any, exemption: str) -> None:
    contract = of()
    listed = asked(contract)
    assert any(exemption in item for item in listed), listed
    assert not set(listed) & set(uncovered(contract))


def test_the_meter_claim_is_exempt_only_for_its_dropped_code_and_excluded_sides_are_not_asked() -> None:
    (only,) = asked(meter_part())
    assert "reading 'energy'" in only and "code 2 of half.status" in only
    contract = one_total(eq(TOTAL, {"max": "logs.x"}), num("x", max="5"), total=num("total", min="10"))
    found = uncovered(contract)
    assert not any("below the right" in item for item in found), found
    assert any("above the right" in item for item in found), found


@pytest.mark.parametrize("weighted_by_hand", [True, False])
def test_a_weight_that_is_0_or_1_does_not_hide(weighted_by_hand: bool) -> None:
    # "on" marks the rows that count. With every row on, the weighted and the plain sum agree.
    on = num("on", "1", True, min="0", max="1")
    plain_sum = one_total(eq(TOTAL, SUM), num("x"), on)
    weighed = one_total(eq(TOTAL, SUM | {"weight": "logs.on"}), num("x"), on)
    manual, contract = (weighed, plain_sum) if weighted_by_hand else (plain_sum, weighed)

    def case(total: str, verdict: str, outcome: str, *logs: str) -> dict:
        rows = {"tank": [{"total": total}], "logs": logs_of(*logs, columns="x on")}
        side = f"{total} {total} {total}"
        return worked("a", "total", rows, verdict, r=f"{outcome} {side} | {side}")

    every_on = case("5", "SAT", "fits", "2 1", "3 1")
    assert authored(manual, contract, every_on) == []
    assert any("logs.on 0" in item for item in uncovered(contract, every_on))
    one_off = (
        case("2", "SAT", "fits", "2 1", "3 0") if weighted_by_hand else case("5", "SAT", "fits", "2 1", "3 0")
    )
    assert authored(manual, contract, one_off)


@pytest.mark.parametrize(
    ("codes", "name"),
    [
        ({}, "text_codes half.status"),
        ({"half.status": ["A"]}, "text_codes half.status"),
        ({"half.status": "free text"}, "text_codes half.status"),
        ({"half.status": ["A", "B"], "half.zyx": ["A"]}, "text_codes of unknown field at position 1"),
    ],
)
def test_the_codes_of_a_text_field_are_compared(codes: dict, name: str) -> None:
    given = example(fits_case()) | {"text_codes": codes}
    (found,) = check_example(meter_rules(), given, meter_part())
    assert (found.name, found.position, found.case) == (name, None, "")


def test_a_code_that_only_the_author_lists_needs_a_case() -> None:
    given = example(*full()) | {"text_codes": {"half.status": ["A", "B", "C"]}}
    assert check_example(meter_rules(), given, meter_part()) == []
    found = missing_cases(meter_rules(), given, meter_part())
    assert found and all("half.status" in item and "code 3" in item for item in found), found


def test_two_numbers_printed_otherwise_in_one_case_show_neither() -> None:
    cases = full()
    cases[13]["rows"]["meter"][0]["peak"] = "20.0"  # beside energy "15.00"
    del cases[14]
    assert check(*cases) == []
    found = gaps(*cases)
    assert [
        name for name in ("meter.energy", "meter.peak") if any(f"only {name} " in item for item in found)
    ] == [
        "meter.energy",
        "meter.peak",
    ], found


@pytest.mark.parametrize("energy", ["15.00", "15"])  # undecided for its printed form, whatever the filter is
def test_a_dropped_code_alone_in_a_case_undecided_for_another_reason_does_not_count(energy: str) -> None:
    other = case("other", "SAT", {"energy": judged("unknown"), "peak": judged("fits", PEAK)}, energy=energy)
    for row in other["rows"]["half"]:
        row["status"] = "B"
    cases = [item for item in full() if item["id"] != "only_b"] + [other]
    assert check(*cases) == []
    (found,) = gaps(*cases)
    assert "set to code 2" in found


def test_one_row_fewer_that_leaves_a_filtered_sum_without_a_row_does_not_count() -> None:
    lone = dropped_case() | {"id": "lone", "unit_ref": "unit-lone"}
    del lone["rows"]["half"][0]  # the row that the energy reading keeps
    lone["readings"] = {"energy": judged("unknown"), "peak": judged("unknown")}  # two rows are expected
    lone["verdict"] = "UNKNOWN"
    cases = [item for item in full() if item["id"] != "short"] + [lone]
    assert check(*cases) == []
    (found,) = gaps(*cases)
    assert "one row of half fewer" in found
