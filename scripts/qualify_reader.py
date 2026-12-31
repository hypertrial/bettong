"""Offline verifier controls. The supervisor authenticates this launcher before use."""

import argparse
import gzip
import hashlib
import importlib.util
import io
import json
import re
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

SHARED = {
    "csv": ["csv"],
    "tsv": ["csv"],
    "json": ["json"],
    "jsonl": ["json"],
    "parquet": [],
    "zip_csv": ["csv", "zipfile", "zlib"],
    "gzip_csv": ["csv", "zlib"],
    "xlsx": ["xml", "zipfile", "zlib"],
}


def _require(ok):
    if not ok:
        raise ValueError("reader_unqualified")


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _seal(value):
    return _hash(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    )


def _archive(parts):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, value in parts.items():
            archive.writestr(zipfile.ZipInfo(name), value, compress_type=zipfile.ZIP_DEFLATED)
    return data.getvalue()


def _sheet_parts(changed):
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
    if changed:
        key = "xl/worksheets/sheet1.xml"
        parts[key] = parts[key].replace("<t/>", "<t>0</t>")
    return parts


def _control(path, shape, changed):
    fmt = shape
    options = {}
    if shape in ("csv", "tsv", "zip_csv", "gzip_csv"):
        fmt = "csv"
        raw = b"id,value\n01,0\n01,x\n" if changed else b"id,value\n01,\n01,x\n"
        if shape == "tsv":
            raw = raw.replace(b",", b"\t")
            options["delimiter"] = "\t"
        elif shape == "zip_csv":
            options.update(container="zip", member="widgets.csv")
            raw = _archive({"widgets.csv": raw})
        elif shape == "gzip_csv":
            options["container"] = "gzip"
            raw = gzip.compress(raw, mtime=0)
        path.write_bytes(raw)
    elif shape in ("json", "jsonl"):
        rows = ['{"id":"01","value":1e2}', '{"id":"01","value":null}', '{"id":"02"}']
        if changed:
            rows[0] = '{"id":"01","value":"1e2"}'
        if shape == "json":
            options["path"] = ["widgets"]
            path.write_text('{"widgets":[' + ",".join(rows) + "]}", encoding="utf-8")
        else:
            path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    elif shape == "xlsx":
        options.update(sheet="Widgets", area="A1:B2")
        path.write_bytes(_archive(_sheet_parts(changed)))
    elif shape == "parquet":
        import duckdb

        with duckdb.connect(":memory:") as db:
            db.execute("CREATE TABLE widgets(id VARCHAR, v VARCHAR)")
            db.executemany("INSERT INTO widgets VALUES (?,?)", [("01", "" if changed else None), ("01", "x")])
            db.execute(
                'COPY (SELECT id,v AS "value" FROM widgets ORDER BY rowid) TO ? (FORMAT PARQUET)', [str(path)]
            )
    else:
        raise ValueError("reader_unqualified")
    return fmt, options


def _expected(shape, changed):
    def text(token):
        return {"type": "text", "value": token}

    values = [text("0" if changed else ""), text("x")]
    offset = 2
    if shape == "parquet":
        values[0] = text("") if changed else {"type": "null"}
        offset = 0
    if shape == "xlsx":
        values = values[:1]
    if shape in ("json", "jsonl"):
        values = [
            text("1e2") if changed else {"type": "number", "value": "1e2"},
            {"type": "null"},
            {"type": "missing"},
        ]
        offset = int(shape == "jsonl")
    return [
        {"position": offset + i, "values": [text("02" if i == 2 else "01"), v]} for i, v in enumerate(values)
    ]


def _expanded(shape, changed):
    if shape == "xlsx":
        return {key: _hash(text.encode()) for key, text in _sheet_parts(changed).items()}
    if shape in ("zip_csv", "gzip_csv"):
        content = b"id,value\n01,0\n01,x\n" if changed else b"id,value\n01,\n01,x\n"
        return {"widgets.csv" if shape == "zip_csv" else "payload": _hash(content)}
    return {}


def controls(reader, root):
    results = {}
    for shape, shared in SHARED.items():
        records = []
        for changed in (False, True):
            path = root / f"{shape}-{int(changed)}"
            fmt, options = _control(path, shape, changed)
            result = reader.reconstruct(path, fmt, ["id", "value"], "id", bind_members=True, **options)
            _require(
                result["schema"] == "independent-source/2" and result["expanded"] == _expanded(shape, changed)
            )
            rows = result["rows"]
            _require(_seal(rows) == _seal(_expected(shape, changed)))
            _require(result["source_sha256"] == _hash(path.read_bytes()))
            _require(
                result["format"] == fmt
                and result["columns"] == ["id", "value"]
                and result["id_column"] == "id"
            )
            for key in ("member", "container", "sheet", "area"):
                _require(result[key] == options.get(key))
            _require(result["records_path"] == options.get("path", []))
            if fmt == "csv":
                _require(
                    result["dialect"] == {"delimiter": options.get("delimiter", ","), "empty_fields": "text"}
                )
            records.append(
                dict(source=result["source_sha256"], observations=_seal(rows), expanded=result["expanded"])
            )
        clean, negative = records
        _require(clean["observations"] != negative["observations"])
        results[shape] = dict(clean=clean, negative=negative, shared=shared)
    return results


def _install(pins, checkout, wheel, target):
    # The supervisor exports exactly the verified files at the attested commit.
    # No git invocation, package index, site initialization or installer hooks.
    _require(sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode)
    _require(sys.version_info[:2] == (3, 12) and "duckdb" not in sys.modules and "_duckdb" not in sys.modules)
    _require(pins.keys() == {"commit", "reader", "launcher", "lock", "interpreter", "version", "wheel"})
    _require(re.fullmatch("[0-9a-f]{40}", pins["commit"]) and pins["version"] == sys.version.split()[0])
    _require((checkout / "REVISION").read_bytes() == (pins["commit"] + "\n").encode())
    _require(_hash(Path(sys.executable).read_bytes()) == pins["interpreter"])
    _require(_hash(Path(__file__).read_bytes()) == pins["launcher"])
    source = checkout / "scripts" / "independent_reader.py"
    raw = source.read_bytes()
    lock = (checkout / "uv.lock").read_bytes()
    _require(_hash(raw) == pins["reader"] and _hash(lock) == pins["lock"])
    packages = [p for p in tomllib.loads(lock.decode())["package"] if p["name"] == "duckdb"]
    _require(len(packages) == 1)
    artifacts = [w for w in packages[0]["wheels"] if w["url"].split("/")[-1] == wheel.name]
    _require(len(artifacts) == 1 and artifacts[0]["hash"] == "sha256:" + pins["wheel"])
    _require(wheel.stat().st_size == artifacts[0]["size"])
    data = wheel.read_bytes()
    _require(_hash(data) == pins["wheel"])
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        archive.extractall(target)
    # Copy the exact bytes into a fresh private module path, excluding stale bytecode.
    program = target / "independent_reader.py"
    program.write_bytes(raw)
    sys.path.insert(0, str(target))
    spec = importlib.util.spec_from_file_location("independent_reader", program)
    reader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reader)
    return reader, packages[0]["version"]


def run(pins, checkout, wheel):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        target = root / "packages"
        reader, version = _install(pins, checkout, wheel, target)
        try:
            import _duckdb
            import duckdb

            _require(duckdb.__version__ == version)
            for module in (duckdb, _duckdb):
                _require(Path(module.__file__).resolve().is_relative_to(target.resolve()))
            return dict(
                schema="bettong.reader-controls/1",
                installation=pins,
                duckdb=version,
                controls=controls(reader, root),
            )
        finally:
            sys.path.remove(str(target))


def check_scope(receipt, *, expected, observation, challenge):
    """Check a supervisor-authenticated reader result against pinned controls.

    The host supplies the exact result directly from the isolated reader and
    independently verifies each challenge for this subject. A self-reported
    dependency list or a successful synthetic control grants no authority.
    """
    try:
        _require(_seal(receipt) == expected and receipt["schema"] == "bettong.reader-controls/1")
        _require(observation["schema"] == "independent-source/2")
        _require(re.fullmatch("[0-9a-f]{64}", observation["source_sha256"]))
        fmt = observation["format"]
        container = observation["container"]
        _require(fmt in ("csv", "json", "jsonl", "parquet", "xlsx"))
        shape = fmt
        if fmt in ("csv", "parquet"):
            _require(observation["dependencies"]["duckdb_version"] == receipt["duckdb"])
        if fmt == "csv":
            dialect = observation["dialect"]
            _require(dialect["delimiter"] in (",", "\t") and dialect["empty_fields"] == "text")
            if dialect["delimiter"] == "\t":
                shape = "tsv"
        if container is not None:
            _require(container in ("zip", "gzip") and shape == "csv")
            shape = container + "_csv"
        members = observation["expanded"]
        expected_names = set(_expanded(shape, False))
        if shape == "zip_csv":
            _require(isinstance(observation["member"], str) and observation["member"])
            expected_names = {observation["member"]}
        _require(isinstance(members, dict) and members.keys() == expected_names)
        _require(all(re.fullmatch("[0-9a-f]{64}", value) for value in members.values()))
        control = receipt["controls"][shape]
        _require(control["shared"] == SHARED[shape])
        for key, changed in (("clean", False), ("negative", True)):
            _require(control[key]["expanded"] == _expanded(shape, changed))
            _require(control[key]["observations"] == _seal(_expected(shape, changed)))
        subject = _seal(dict(controls=expected, observation=observation, shape=shape))
        challenges = {}
        for dep in SHARED[shape]:
            checked = challenge(dep, subject)
            _require(isinstance(checked, str) and re.fullmatch("[0-9a-f]{64}", checked))
            challenges[dep] = checked
        return dict(shape=shape, subject=subject, challenges=challenges)
    except Exception:
        raise ValueError("reader_unqualified") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("pins", type=Path)
    parser.add_argument("expected")
    args = parser.parse_args()
    try:
        raw = args.pins.read_bytes()
        _require(_hash(raw) == args.expected)
        result = run(json.loads(raw), args.checkout, args.wheel)
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    except Exception:
        raise SystemExit("reader_unqualified") from None


if __name__ == "__main__":
    main()
