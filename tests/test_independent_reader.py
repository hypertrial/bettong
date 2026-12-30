"""Synthetic controls for independent source observations."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

path = Path(__file__).resolve().parents[1] / "scripts" / "independent_reader.py"
spec = importlib.util.spec_from_file_location("independent_reader", path)
reader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reader)
reconstruct = reader.reconstruct
classify_csv = reader.classify_csv
reconstruct_tree = reader.reconstruct_tree


def test_csv_preserves_order_text_and_duplicate_ids(tmp_path):
    source = tmp_path / "rows.csv"
    source.write_text('id,value\n001,\n001,é\n 2 ,"a,b"\n9007199254740993,x\n', encoding="utf-8")
    result = reconstruct(source, "csv", ["id", "value"], "id")
    assert [r["values"] for r in result["rows"]] == [
        [{"type": "text", "value": "001"}, {"type": "text", "value": ""}],
        [{"type": "text", "value": "001"}, {"type": "text", "value": "é"}],
        [{"type": "text", "value": " 2 "}, {"type": "text", "value": "a,b"}],
        [{"type": "text", "value": "9007199254740993"}, {"type": "text", "value": "x"}],
    ]
    assert next(item["count"] for item in result["id_counts"] if item["id"].get("value") == "001") == 2
    assert [r["position"] for r in result["rows"]] == [2, 3, 4, 5]


def test_parquet_original_multiple_groups(tmp_path):
    source = tmp_path / "rows.parquet"
    db = duckdb.connect()
    db.execute(
        "CREATE TABLE t AS SELECT i::VARCHAR AS id, ('v' || i)::VARCHAR AS value FROM range(5000) t(i)"
    )
    db.execute("COPY t TO ? (FORMAT PARQUET, ROW_GROUP_SIZE 2048)", [str(source)])
    db.close()
    result = reconstruct(source, "parquet", ["id", "value"], "id")
    assert len(result["rows"]) == 5000
    assert result["rows"][2048]["values"][0] == {"type": "text", "value": "2048"}


def test_json_types_missing_and_duplicates(tmp_path):
    source = tmp_path / "rows.json"
    source.write_text('{"data":[{"id":"01","v":1e2},{"id":"01","v":null},{"id":"2"}]}')
    result = reconstruct(source, "json", ["id", "v"], "id", path=["data"])
    assert [r["values"][1] for r in result["rows"]] == [
        {"type": "number", "value": "1e2"},
        {"type": "null"},
        {"type": "missing"},
    ]
    assert result["id_counts"][0]["count"] == 2
    source.write_text('[{"id":"a","id":"b"}]')
    with pytest.raises(ValueError):
        reconstruct(source, "json", ["id"], "id")


def test_pinned_comparison_detects_change(tmp_path):
    source = tmp_path / "rows.jsonl"
    source.write_text('{"id":"01"}\n{"id":"01"}\n')
    ref = tmp_path / "reference.json"
    ref.write_text(json.dumps(reconstruct(source, "jsonl", ["id"], "id")))
    script = Path(__file__).resolve().parents[1] / "scripts" / "independent_reader.py"
    command = [
        sys.executable,
        str(script),
        str(source),
        "--format",
        "jsonl",
        "--column",
        "id",
        "--id-column",
        "id",
        "--compare",
        str(ref),
    ]
    assert subprocess.run(command, capture_output=True, check=False).returncode == 0
    source.write_text('{"id":"1"}\n{"id":"01"}\n')
    assert subprocess.run(command, capture_output=True, check=False).returncode == 1


def test_unsupported_format_and_invalid_projection_fail_closed(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"data")
    with pytest.raises(ValueError):
        reconstruct(source, "xlsx", ["id"], "id")
    with pytest.raises(ValueError):
        reconstruct(source, "json", ["id", "id"], "id")


@pytest.mark.parametrize(
    "content",
    [
        "id,id\na,b\n",
        "id,value\na,b\n\n",
        'id,value\na,ab"cd\n',
        "id,value\nid,value\n",
        "id,value\na,b,c\n",
    ],
)
def test_invalid_csv_is_rejected(tmp_path, content):
    source = tmp_path / "rows.csv"
    source.write_text(content)
    with pytest.raises(ValueError):
        reconstruct(source, "csv", ["id"], "id")


def _zip(parts):
    import io
    import zipfile

    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return data.getvalue()


def test_archives_check_all_members_and_expansion(tmp_path):
    import gzip

    source = tmp_path / "source"
    source.write_bytes(gzip.compress(b"id,value\n01,x\n"))
    assert (
        reconstruct(source, "csv", ["id", "value"], "id", container="gzip")["rows"][0]["values"][0]["value"]
        == "01"
    )
    source.write_bytes(gzip.compress(b"id\n01\n") + gzip.compress(b"id\n02\n"))
    with pytest.raises(ValueError):
        reconstruct(source, "csv", ["id"], "id", container="gzip")
    source.write_bytes(_zip({"valid.csv": "id\n01\n", "other.json": "[]"}))
    assert reconstruct(source, "csv", ["id"], "id", container="zip", member="valid.csv")["rows"]
    source.write_bytes(_zip({"valid.csv": "id\n01\n", "unsafe/path.json": "[]"}))
    with pytest.raises(ValueError):
        reconstruct(source, "csv", ["id"], "id", container="zip", member="valid.csv")


def test_inline_sheet_independent_reconstruction(tmp_path):
    base = "http://schemas.example/"
    rel = base + "officeDocument/2006/relationships"
    parts = {
        "[Content_Types].xml": f'''<Types xmlns="{base}package/2006/content-types">
        <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
        <Default Extension="xml" ContentType="application/xml"/>
        <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
        <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
        </Types>''',
        "_rels/.rels": f'<Relationships xmlns="{base}package/2006/relationships"><Relationship Id="r1" Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{base}package/2006/relationships"><Relationship Id="r2" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/workbook.xml": f'<workbook xmlns="{base}spreadsheetml/2006/main" xmlns:r="{rel}"><sheets><sheet name="Widgets" sheetId="1" r:id="r2"/></sheets></workbook>',
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{base}spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>id</t></is></c><c r="B1" t="inlineStr"><is><t>value</t></is></c></row><row r="2"><c r="A2" t="inlineStr"><is><t>01</t></is></c><c r="B2" t="inlineStr"><is><t/></is></c></row></sheetData></worksheet>',
    }
    source = tmp_path / "source.xlsx"
    source.write_bytes(_zip(parts))
    result = reconstruct(source, "xlsx", ["id", "value"], "id", sheet="Widgets", area="A1:B2")
    assert result["rows"][0]["values"] == [{"type": "text", "value": "01"}, {"type": "text", "value": ""}]
    parts["xl/worksheets/sheet1.xml"] = parts["xl/worksheets/sheet1.xml"].replace(
        "<t>01</t>", "<f>1</f><t>01</t>"
    )
    source.write_bytes(_zip(parts))
    with pytest.raises(ValueError):
        reconstruct(source, "xlsx", ["id"], "id", sheet="Widgets", area="A1:B2")


def test_nested_tree_preserves_types_and_structure(tmp_path):

    source = tmp_path / "nested.json"
    source.write_text('{"periods":[{"items":[{"id":"01","n":12345678901234567890},null]}]}')
    tree = reconstruct_tree(source)["tree"]
    assert tree["periods"][0]["items"][0]["n"] == {"type": "number", "value": "12345678901234567890"}
    assert tree["periods"][0]["items"][1] == {"type": "null"}


def test_declared_csv_membership_is_explicit_and_never_drops_rows(tmp_path):

    source = tmp_path / "rows.csv"
    source.write_text("group,id,amount\nA,01,10\nA,01,broken\nB,03,12\nC,01,0\n")
    result = classify_csv(source, ["A", "B"], ["01", "02"], "group", "id", "amount")
    assert len(result["rows"]) == 4
    assert result["rows"][1]["issues"] == ["invalid_operand"]
    assert result["rows"][2]["issues"] == ["extra_id"]
    assert result["rows"][3]["issues"] == ["extra_group"]
    assert result["duplicates"] == [{"group": "A", "id": "01", "count": 2}]
    assert result["missing"] == [
        {"group": "A", "id": "02"},
        {"group": "B", "id": "01"},
        {"group": "B", "id": "02"},
    ]


def test_cli_tree_and_membership_modes(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "independent_reader.py"
    source = tmp_path / "rows.csv"
    source.write_text("group,id,amount\nA,01,2\n")
    command = [
        sys.executable,
        str(script),
        str(source),
        "--format",
        "csv",
        "--group",
        "A",
        "--id",
        "01",
        "--group-column",
        "group",
        "--id-column",
        "id",
        "--amount-column",
        "amount",
    ]
    run = subprocess.run(command, capture_output=True, check=False)
    assert run.returncode == 0
    assert json.loads(run.stdout)["missing"] == []
    source.write_text('{"nested":[1,null]}')
    run = subprocess.run(
        [sys.executable, str(script), str(source), "--tree"], capture_output=True, check=False
    )
    assert run.returncode == 0
    assert json.loads(run.stdout)["tree"]["nested"][0] == {"type": "number", "value": "1"}


def test_integer_signs(tmp_path):

    source = tmp_path / "rows.csv"
    source.write_text("group,id,amount\nA,01,+1\nA,02,-1\n")
    result = classify_csv(source, ["A"], ["01", "02"], "group", "id", "amount")
    assert [r["issues"] for r in result["rows"]] == [["invalid_operand"], []]
