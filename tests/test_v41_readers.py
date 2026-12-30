"""Compare independent observations with production extraction from synthetic originals."""

import gzip
import io
import json
import zipfile

import pytest
from test_independent_reader import reader
from test_reconcile_parquet import export
from test_reconcile_sheet import workbook

from bettong import reconcile
from bettong.errors import ValidationError

COLUMNS = ["group", "id", "amount"]
ROWS = [["A", "01", ""], ["A", "01", "é"], ["B", " 2 ", "9007199254740993"]]


def archive(parts):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as target:
        for name, data in parts.items():
            target.writestr(name, data)
    return out.getvalue()


def sheet(rows):
    parts = workbook()
    cells = [COLUMNS, *rows]
    body = "".join(
        f'<row r="{n}">'
        + "".join(
            f'<c r="{chr(65 + col)}{n}" t="inlineStr"><is><t>{value}</t></is></c>'
            for col, value in enumerate(row)
        )
        + "</row>"
        for n, row in enumerate(cells, 1)
    )
    parts["xl/worksheets/sheet1.xml"] = (
        '<worksheet xmlns="http://schemas.example/spreadsheetml/2006/main"><sheetData>'
        + body
        + "</sheetData></worksheet>"
    ).encode()
    return archive(parts)


def original(fmt, rows):
    if fmt in {"csv", "tsv", "zip", "gzip"}:
        delimiter = "\t" if fmt == "tsv" else ","
        text = io.StringIO(newline="")
        import csv

        writer = csv.writer(text, delimiter=delimiter, lineterminator="\n")
        writer.writerows([COLUMNS, *rows])
        raw = text.getvalue().encode()
        if fmt == "zip":
            return archive({"rows.csv": raw})
        if fmt == "gzip":
            return gzip.compress(raw, mtime=0)
        return raw
    if fmt in {"json", "jsonl", "nested"}:
        objects = [dict(zip(COLUMNS, row, strict=True)) for row in rows]
        if fmt == "jsonl":
            return ("\n".join(json.dumps(row, ensure_ascii=False) for row in objects) + "\n").encode()
        return json.dumps({"data": objects} if fmt == "nested" else objects, ensure_ascii=False).encode()
    if fmt == "xlsx":
        return sheet(rows)
    return export(COLUMNS, rows, group_size=2)


def compare(tmp_path, fmt, rows):
    raw = original(fmt, rows)
    suffix = {"zip": "zip", "gzip": "csv.gz", "nested": "json"}.get(fmt, fmt)
    source = tmp_path / f"rows.{suffix}"
    source.write_bytes(raw)
    spec = {
        "records": source.name,
        "members": {"records": "rows.csv"} if fmt == "zip" else {},
        "delimiter": "\t" if fmt == "tsv" else ",",
        "columns": dict(zip(COLUMNS, COLUMNS, strict=True)),
        "paths": {"records": ["data"]} if fmt == "nested" else {},
        "sheets": {
            "records": {
                "name": "Widgets",
                "range": f"A1:C{len(rows) + 1}",
                "namespace": "http://schemas.example/",
            }
        },
        "exports": {"records": {"group_size": 2}},
    }
    csv_reference = original("csv", rows)
    primary = reconcile._read_rows(
        spec, "records", reconcile._content(spec, "records", raw), {"records": csv_reference}
    )
    independent_format = {"tsv": "csv", "zip": "csv", "gzip": "csv", "nested": "json"}.get(fmt, fmt)
    observation = reader.reconstruct(
        source,
        independent_format,
        COLUMNS,
        "id",
        delimiter=spec["delimiter"],
        path=spec["paths"].get("records", []),
        container={"zip": "zip", "gzip": "gzip"}.get(fmt),
        member="rows.csv" if fmt == "zip" else None,
        sheet="Widgets" if fmt == "xlsx" else None,
        area=f"A1:C{len(rows) + 1}" if fmt == "xlsx" else None,
    )
    return primary, observation


@pytest.mark.parametrize("fmt", ["csv", "tsv", "json", "jsonl", "nested", "zip", "gzip", "xlsx", "parquet"])
@pytest.mark.parametrize("reverse", [False, True])
def test_originals_match_production_in_order_and_exact_text(tmp_path, fmt, reverse):
    rows = list(reversed(ROWS)) if reverse else ROWS
    if fmt == "xlsx":
        rows = [[value.strip() for value in row] for row in rows]
    primary, observation = compare(tmp_path, fmt, rows)
    assert primary == [COLUMNS, *rows]
    assert [row["values"] for row in observation["rows"]] == [
        [{"type": "text", "value": value} for value in row] for row in primary[1:]
    ]
    first = 2 if fmt in {"csv", "tsv", "zip", "gzip", "xlsx"} else 1 if fmt == "jsonl" else 0
    assert [row["position"] for row in observation["rows"]] == list(range(first, first + len(rows)))
    assert next(item["count"] for item in observation["id_counts"] if item["id"]["value"] == "01") == 2


@pytest.mark.parametrize("value", [None, "missing"])
def test_null_or_missing_is_observed_but_production_refuses(tmp_path, value):
    row = {"group": "A", "id": "01"}
    if value is None:
        row["amount"] = None
    source = tmp_path / "rows.json"
    source.write_text(json.dumps([row]))
    result = reader.reconstruct(source, "json", COLUMNS, "id")
    assert result["rows"][0]["values"][-1] == {"type": "null" if value is None else "missing"}
    with pytest.raises(ValidationError) as error:
        reconcile._json_rows(source.read_bytes(), False, [], COLUMNS)
    assert error.value.code == "reconciliation_invalid"


def test_shared_json_decoder_loss_is_not_accepted(tmp_path, monkeypatch):
    source = tmp_path / "rows.json"
    source.write_text('[{"group":"A","id":"01","amount":"2"}]')
    real_loads = json.loads

    def lossy(*args, **kwargs):
        result = real_loads(*args, **kwargs)
        if isinstance(result, list) and result and isinstance(result[0], dict):
            result[0]["id"] = "1"
        return result

    monkeypatch.setattr(json, "loads", lossy)
    observed = reader.reconstruct(source, "json", COLUMNS, "id")
    assert observed["rows"][0]["values"][1] == {"type": "text", "value": "1"}
    with pytest.raises(ValidationError) as error:
        reconcile._json_rows(source.read_bytes(), False, [], COLUMNS)
    assert error.value.code == "reconciliation_mismatch"


def test_padded_xlsx_is_unverified_when_production_refuses(tmp_path):
    raw = sheet(ROWS)
    source = tmp_path / "rows.xlsx"
    source.write_bytes(raw)
    with pytest.raises(ValidationError) as error:
        compare(tmp_path, "xlsx", ROWS)
    assert error.value.code == "reconciliation_invalid"


def test_json_numeric_lexeme_is_distinguished_from_text(tmp_path):
    source = tmp_path / "rows.json"
    source.write_bytes(b'[{"group":"A","id":"01","amount":1e2}]')
    primary = reconcile._json_rows(source.read_bytes(), False, [], COLUMNS)
    observed = reader.reconstruct(source, "json", COLUMNS, "id")
    assert primary[1] == ["A", "01", "1e2"]
    assert observed["rows"][0]["values"] == [
        {"type": "text", "value": "A"},
        {"type": "text", "value": "01"},
        {"type": "number", "value": primary[1][2]},
    ]
