"""The second reader of the synthetic widgets example: it reads widgets.csv again, with no code of lab.py.

Bettong runs it with the path of job.json as its argument. job.json holds "sources" (each with its "sha256" and the
"path" of a copy), "tables" and "claims" of the contract, "verdicts" (whether verdicts are requested), and
"output", the file to write, one JSON object per line:

  {"rows": [unit_ref, table, source_sha256, [{field: text}]]}   every field of the table, "" for a blank cell
  {"pairs": [claim_id, [unit_ref, ...]]}                        every unit the claim covers, with or without data
  {"verdicts": [claim_id, {unit_ref: word}]}                    only when "verdicts" is true, for claims with check "lab"
"""

import csv
import json
import sys
from decimal import Decimal

UNITS = ["widget-a", "widget-b", "widget-c"]  # the frame, stated here again


def extremes(published, readings):
    """The verdict of the claim "extremes": are the published min and max those of the readings?"""
    said = [published.get("min", ""), published.get("max", "")]
    if not readings or "" in said:
        return "UNAVAILABLE"
    if "" in readings:
        return "UNKNOWN"
    values = [Decimal(text) for text in readings]
    return "SAT" if [Decimal(text) for text in said] == [min(values), max(values)] else "UNSAT"


def main(job_path):
    with open(job_path, encoding="utf-8") as handle:
        job = json.load(handle)
    published, readings = {}, {}
    with open(job["output"], "w", encoding="utf-8") as output:

        def write(kind, *body):
            output.write(json.dumps({kind: list(body)}) + "\n")

        for source in job["sources"]:
            with open(source["path"], newline="", encoding="utf-8") as handle:
                lines = csv.reader(handle)
                header = next(lines)
                for line in lines:
                    cell = dict(zip(header, line, strict=True))
                    unit, table = cell["unit"], cell["kind"]
                    names = ["count", "min", "mean", "max"] if table == "published" else ["n", "reading"]
                    values = {name: cell[name].strip() for name in names}
                    write("rows", unit, table, source["sha256"], [values])
                    if table == "published":
                        published[unit] = values
                    else:
                        readings.setdefault(unit, []).append(values["reading"])
        for claim in job["claims"]:
            write("pairs", claim["id"], UNITS)
            if job["verdicts"] and claim["check"] == "lab":  # "extremes" is the only one
                words = {unit: extremes(published.get(unit, {}), readings.get(unit, [])) for unit in UNITS}
                write("verdicts", claim["id"], words)


if __name__ == "__main__":
    main(sys.argv[-1])
