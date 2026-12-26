"""The second reader of the test labs: it reads their JSON sources again, in its own way, with no code of theirs.

A source maps each unit to [published, readings], or to [total, rates] where the contract has a "tank" table; or it
is a list of rows, each with "unit_ref", "table" and "values".
The one optional argument before job.json is JSON: "units" that every claim expects (default widget-1 to widget-4;
"read": every unit of the sources, but those "without" names by claim), or the expected "pairs" themselves, and
"verdicts" by claim and unit (default: the true ones, decided here from the published value and the readings).
"skip" names units that are not read at all. "many", [units, [published, readings]], stands for an empty source.
"damage" names a file that it appends to, as a program that can write the store might. "sleep" is in seconds. "more" names a file that, while it exists, adds options: a test sets it to make the program
answer differently.
"""

import json
import os
import sys
import time
from fractions import Fraction

options = json.loads(sys.argv[1]) if len(sys.argv) > 2 else {}
with open(sys.argv[-1], encoding="utf-8") as handle:
    job = json.load(handle)
if os.path.exists(options.get("more", "")):
    with open(options["more"], encoding="utf-8") as handle:
        options |= json.load(handle)
time.sleep(options.get("sleep", 0))
if "damage" in options:
    os.chmod(options["damage"], 0o600)
    with open(options["damage"], "ab") as handle:
        handle.write(b" ")
tables = {table["id"]: [field["id"] for field in table["fields"]] for table in job["tables"]}


def rows(entry):
    first, items = entry
    if "tank" in tables:
        yield "tank", {"total": first}
        if "tag" in tables:
            yield "tag", {"level": "1"}
        for at, item in enumerate(items):
            n, rate = item if isinstance(item, list) else (str(at), item)
            yield "logs", {"n": n, "rate": rate}
        return
    if isinstance(first, dict):
        yield "published", {name: value or "" for name, value in first.items()}
    elif len(tables["published"]) == 1:
        yield "published", {"mean": first or ""}
    for at, reading in enumerate(items, 1):
        yield "readings", {"n": str(at), "reading": reading}


def decide(claim, tables_of_unit):
    """The verdict of a "lab" claim: is the published mean, or max, that of the readings? Or, for a tank, is the
    total the mean of the rates?
    """
    table, value, parts, part = ("published", None, "readings", "reading")
    if "tank.total" in claim["fields"]:
        table, value, parts, part = ("tank", "total", "logs", "rate")
    names = [name for of, name in (field.split(".") for field in claim["fields"]) if of == table]
    published = tables_of_unit.get(table, [])
    if len(names) != 1 or len(published) > 1:
        return "UNKNOWN"
    said = (published or [{}])[0].get(value or names[0], "").strip()
    readings = [row[part].strip() for row in tables_of_unit.get(parts, [])]
    try:
        values = [Fraction(text) for text in readings if text]
        if not said or not values:
            return "UNAVAILABLE"
        found = max(values) if names[0] == "max" else sum(values) / len(values)
        return "SAT" if Fraction(said) == found else "UNSAT"
    except ValueError:
        return "UNKNOWN"


found = set()
read = {}  # unit: {table: [values]}

with open(job["output"], "w", encoding="utf-8") as output:

    def write(kind, *body):
        output.write(json.dumps({kind: list(body)}) + "\n")

    def row(unit, table, sha256, values):
        read.setdefault(unit, {}).setdefault(table, []).append(values)
        write("rows", unit, table, sha256, [values])

    for source in job["sources"]:
        with open(source["path"], encoding="utf-8") as handle:
            entries = json.load(handle)
        if not entries and "many" in options:
            number, case = options["many"]
            entries = {f"u{n:07d}": case for n in range(number)}
        if isinstance(entries, list):
            for item in entries:
                found.add(item["unit_ref"])
                row(item["unit_ref"], item["table"], source["sha256"], item["values"])
            continue
        for unit, entry in entries.items():
            if unit not in options.get("skip", []):
                found.add(unit)
                for table, values in rows(entry):
                    row(unit, table, source["sha256"], values)
    units = options.get("units", [f"widget-{number}" for number in range(1, 5)])
    units = sorted(found) if units == "read" else units
    for claim in job["claims"]:
        if "pairs" in options:
            expected = [unit for claim_id, unit in options["pairs"] if claim_id == claim["id"]]
        else:
            left_out = set(options.get("without", {}).get(claim["id"], []))
            expected = [unit for unit in units if unit not in left_out]
        said = options.get("verdicts", {}).get(claim["id"], {})
        # A thousand units a line: Bettong parses a line whole, so one line for all would hold them all.
        for at in range(0, len(expected), 1000):
            units_of_line = expected[at : at + 1000]
            write("pairs", claim["id"], units_of_line)
            if job["verdicts"] and claim["check"] == "lab":
                words = {unit: said.get(unit) or decide(claim, read.get(unit, {})) for unit in units_of_line}
                write("verdicts", claim["id"], words)
