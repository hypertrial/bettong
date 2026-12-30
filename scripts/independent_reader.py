#!/usr/bin/env python3
"""Independent, bounded reconstruction of source rows for private review.

This produces source observations, not eligibility or completeness claims. DuckDB
reads original CSV and Parquet bytes; Python decodes JSON, archives, and restricted inline XLSX. Keep the resulting reference private and
pin its bytes before comparing with another reader's observations.
"""

import argparse
import csv
import hashlib
import importlib.metadata
import io
import json
import re
import struct
import tempfile
import zipfile
import zlib
from collections import Counter
from pathlib import Path
from xml.dom import minidom

LIMIT = 2 * 1024 * 1024


class Number(str):
    """Original JSON numeric token, distinct from a string."""


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result or len(result) >= 64:
            raise ValueError("duplicate or too many keys")
        result[key] = value
    return result


def _constant(_value):
    raise ValueError("non-finite JSON number")


def _json_value(text):
    try:
        value = json.loads(
            text, parse_int=Number, parse_float=Number, parse_constant=_constant, object_pairs_hook=_pairs
        )
    except RecursionError as exc:
        raise ValueError("JSON depth limit") from exc

    nodes = 0

    def validate(item, depth=0):
        nonlocal nodes
        nodes += 1
        if nodes > 100000:
            raise ValueError("JSON complexity limit")
        if isinstance(item, str):
            if any(ord(c) == 0 or 0xD800 <= ord(c) <= 0xDFFF for c in item):
                raise ValueError("invalid JSON string")
        elif isinstance(item, (list, dict)):
            if depth >= 16:
                raise ValueError("JSON depth limit")
            if isinstance(item, dict):
                for key in item:
                    validate(key, depth + 1)
                children = item.values()
            else:
                children = item
            for child in children:
                validate(child, depth + 1)

    validate(value)
    return value


def _typed(value):
    if isinstance(value, Number):
        return {"type": "number", "value": str(value)}
    if value is None:
        return {"type": "null"}
    if type(value) is str:
        return {"type": "text", "value": value}
    if type(value) is bool:
        return {"type": "boolean", "value": value}
    raise ValueError("selected values must be scalar")


def _json_rows(raw, fmt, path, columns):
    text = raw.decode("utf-8")
    if not text or "\x00" in text or "\ufeff" in text:
        raise ValueError("invalid JSON encoding")
    if fmt == "jsonl":
        if path:
            raise ValueError("JSON Lines cannot have a records path")
        lines = text.removesuffix("\n").split("\n")
        if any(not line.strip() for line in lines):
            raise ValueError("blank JSON line")
        rows = [_json_value(line) for line in lines]
    else:
        rows = _json_value(text)
        for key in path:
            if not isinstance(rows, dict) or key not in rows:
                raise ValueError("invalid records path")
            rows = rows[key]
        if not isinstance(rows, list):
            raise ValueError("records must be an array")
    if len(rows) > 10000 or len(rows) * len(columns) > 100000:
        raise ValueError("projection too large")
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("record must be an object")
        result.append([_typed(row[col]) if col in row else {"type": "missing"} for col in columns])
    return result


def _validate_csv(raw, delimiter):
    text = raw.decode("utf-8")
    # Python's strict CSV reader accepts quotes inside unquoted fields; reject
    # those and any characters following a closing quote ourselves.
    state = "start"
    i = 0
    while i < len(text):
        c = text[i]
        if state == "quoted":
            if c == '"':
                if i + 1 < len(text) and text[i + 1] == '"':
                    i += 1
                else:
                    state = "closed"
        elif c == delimiter or c in "\r\n":
            state = "start"
        elif c == '"' and state == "start":
            state = "quoted"
        elif c == '"' or state == "closed":
            raise ValueError("invalid CSV quoting")
        else:
            state = "plain"
        i += 1
    if state == "quoted":
        raise ValueError("unclosed CSV quote")
    try:
        rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True))
    except csv.Error as exc:
        raise ValueError("invalid CSV") from exc
    if (
        not rows
        or not rows[0]
        or len(rows[0]) > 64
        or any(not x for x in rows[0])
        or len(set(rows[0])) != len(rows[0])
        or len(rows) > 10001
        or sum(len(row) for row in rows) > 100000
        or any(len(row) != len(rows[0]) for row in rows)
        or any(row == rows[0] for row in rows[1:])
        or any(len(cell) > 65536 for row in rows for cell in row)
    ):
        raise ValueError("invalid CSV table")
    return rows


def _duck_rows(raw, fmt, delimiter, columns):
    try:
        import duckdb
    except ImportError as exc:
        raise ValueError("DuckDB is required for CSV and Parquet") from exc
    if fmt == "csv" and (not raw or raw.startswith(b"\xef\xbb\xbf") or b"\x00" in raw):
        raise ValueError("invalid CSV encoding")
    reference = _validate_csv(raw, delimiter) if fmt == "csv" else None
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / ("original." + fmt)
        source.write_bytes(raw)
        db = duckdb.connect(":memory:")
        try:
            db.execute("SET memory_limit='128MB'")
            db.execute("SET threads=1")
            db.execute("SET preserve_insertion_order=true")
            if fmt == "csv":
                query = (
                    "SELECT * FROM read_csv(?, header=true, auto_detect=true, "
                    "all_varchar=true, delim=?, quote='\"', escape='\"', "
                    "nullstr=?, strict_mode=true, parallel=false)"
                )
                cursor = db.execute(query, [str(source), delimiter, "\x00"])
            else:
                cursor = db.execute("SELECT * FROM read_parquet(?)", [str(source)])
            names = [entry[0] for entry in cursor.description]
            types = [str(entry[1]) for entry in cursor.description]
            if (
                not names
                or len(names) > 64
                or len(set(names)) != len(names)
                or any(not name for name in names)
                or any(c not in names for c in columns)
            ):
                raise ValueError("invalid or missing columns")
            if any(kind != "VARCHAR" for kind in types):
                raise ValueError("only text columns are supported")
            records = cursor.fetchmany(10002)
            if len(records) > 10000 or len(records) * len(names) > 100000:
                raise ValueError("projection too large")
            if reference is not None and (
                names != reference[0] or [list(r) for r in records] != reference[1:]
            ):
                raise ValueError("CSV decoders disagree")
            indexes = [names.index(c) for c in columns]
            if any(list(row) == names for row in records):
                raise ValueError("repeated header")
            return [[_typed(row[i]) for i in indexes] for row in records]
        except duckdb.Error as exc:
            raise ValueError("DuckDB could not decode the source") from exc
        finally:
            db.close()


def _archive(raw, member, sheet=False):
    """Accept only bounded flat archives or the minimal workbook part set."""
    if len(raw) > LIMIT:
        raise ValueError("container too large")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if archive.comment or not 1 <= len(entries) <= 32:
                raise ValueError("unsupported ZIP directory")
            if len(raw) < 22:
                raise ValueError("unsupported ZIP ending")
            sig, disk, directory_disk, disk_count, count, size, offset, comment = struct.unpack_from(
                "<4s4H2LH", raw, len(raw) - 22
            )
            if (
                sig != b"PK\x05\x06"
                or disk
                or directory_disk
                or disk_count != count
                or count != len(entries)
                or comment
                or offset != archive.start_dir
                or offset + size != len(raw) - 22
            ):
                raise ValueError("unsupported ZIP ending")
            names = [entry.filename for entry in entries]
            if len({name.casefold() for name in names}) != len(names):
                raise ValueError("duplicate ZIP names")
            allowed = {
                "[Content_Types].xml",
                "_rels/.rels",
                "xl/workbook.xml",
                "xl/_rels/workbook.xml.rels",
                "xl/worksheets/sheet1.xml",
            }
            if sheet and set(names) != allowed:
                raise ValueError("unsupported workbook parts")
            total = 0
            position = 0
            contents = {}
            for entry in sorted(entries, key=lambda x: x.header_offset):
                name = entry.filename
                if not sheet and (
                    not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:csv|tsv|json|jsonl)", name)
                    or ".." in name
                ):
                    raise ValueError("unsafe ZIP member")
                if (
                    entry.header_offset != position
                    or entry.extra
                    or entry.comment
                    or entry.flag_bits & ~0x800
                    or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or entry.is_dir()
                    or (entry.external_attr >> 16) & 0o170000 not in (0, 0o100000)
                ):
                    raise ValueError("unsupported ZIP member")
                if position + 30 > len(raw):
                    raise ValueError("truncated ZIP")
                header = struct.unpack_from("<4s5H3L2H", raw, position)
                sig, _, flags, method, _, _, crc, compressed, size, name_len, extra_len = header
                encoded = name.encode("ascii")
                if (
                    sig != b"PK\x03\x04"
                    or flags != entry.flag_bits
                    or method != entry.compress_type
                    or crc != entry.CRC
                    or compressed != entry.compress_size
                    or size != entry.file_size
                    or extra_len
                    or name_len != len(encoded)
                    or raw[position + 30 : position + 30 + name_len] != encoded
                ):
                    raise ValueError("inconsistent ZIP header")
                position += 30 + name_len + compressed
                total += size
                if total > LIMIT or size > compressed * 100:
                    raise ValueError("ZIP expansion limit")
                content = archive.read(entry)
                if b"\x00" in content or content.startswith((b"PK\x03\x04", b"\x1f\x8b")):
                    raise ValueError("binary or nested member")
                content.decode("utf-8")
                contents[name] = content
            if position != archive.start_dir or (not sheet and member not in contents):
                raise ValueError("invalid ZIP layout or member")
            return contents if sheet else contents[member]
    except (zipfile.BadZipFile, KeyError, UnicodeError, struct.error) as exc:
        raise ValueError("invalid ZIP") from exc


def _unpack(raw, container, member):
    if container is None:
        if member is not None:
            raise ValueError("member requires ZIP")
        return raw
    if container == "zip":
        return _archive(raw, member)
    if container != "gzip" or member is not None:
        raise ValueError("unsupported container")
    try:
        decoder = zlib.decompressobj(31)
        limit = min(LIMIT, 100 * len(raw))
        data = decoder.decompress(raw, limit + 1)
        if (
            len(data) > limit
            or not decoder.eof
            or decoder.unused_data
            or decoder.unconsumed_tail
            or b"\x00" in data
            or data.startswith((b"PK\x03\x04", b"\x1f\x8b"))
        ):
            raise ValueError("invalid gzip content")
        data.decode("utf-8")
        return data
    except (zlib.error, UnicodeError) as exc:
        raise ValueError("invalid gzip") from exc


def _dom(raw):
    if raw.count(b"<") > 40002 or b"<!" in raw or b"&" in raw or b"\r" in raw or b"\x00" in raw:
        raise ValueError("unsupported XML")
    try:
        text = raw.decode("utf-8")
        text = re.sub(
            r'^<\?xml version=["\']1\.0["\'](?: encoding=["\']UTF-8["\'])?\s*\?>', "", text, count=1
        )
        if "<?" in text:
            raise ValueError("unsupported XML instruction")
        doc = minidom.parseString(text)
        if len(doc.childNodes) != 1:
            raise ValueError("unsupported XML document")
        return doc.documentElement
    except Exception as exc:
        raise ValueError("invalid XML") from exc


def _elements(node):
    children = []
    for child in node.childNodes:
        if child.nodeType == child.ELEMENT_NODE:
            children.append(child)
        elif child.nodeType != child.TEXT_NODE or child.data.strip():
            raise ValueError("unsupported XML child")
    return children


def _attrs(node):
    return {
        node.attributes.item(i).name: node.attributes.item(i).value
        for i in range(node.attributes.length)
        if not node.attributes.item(i).name.startswith("xmlns")
    }


def _check(node, name, attrs):
    if node.localName != name or _attrs(node) != attrs:
        raise ValueError("unsupported workbook element")


def _sheet(raw, sheet, area, expanded=None):
    parts = _archive(raw, None, sheet=True)
    if expanded is not None:
        expanded.update({name: hashlib.sha256(data).hexdigest() for name, data in parts.items()})
    documents = {name: _dom(value) for name, value in parts.items()}
    book = documents["xl/workbook.xml"]
    main_ns = book.namespaceURI or ""
    suffix = "spreadsheetml/2006/main"
    if not main_ns.endswith(suffix):
        raise ValueError("unsupported workbook namespace")
    base = main_ns[: -len(suffix)]
    if not re.fullmatch(r"https?://[A-Za-z0-9.-]{1,120}/", base):
        raise ValueError("invalid namespace base")
    expected_ns = {
        "[Content_Types].xml": base + "package/2006/content-types",
        "_rels/.rels": base + "package/2006/relationships",
        "xl/_rels/workbook.xml.rels": base + "package/2006/relationships",
        "xl/workbook.xml": main_ns,
        "xl/worksheets/sheet1.xml": main_ns,
    }
    for name, root in documents.items():
        pending = [(root, 1)]
        while pending:
            node, depth = pending.pop()
            if depth > 8 or node.namespaceURI != expected_ns[name]:
                raise ValueError("unsupported workbook namespace or depth")
            pending.extend(
                (child, depth + 1) for child in node.childNodes if child.nodeType == child.ELEMENT_NODE
            )
    _check(book, "workbook", {})
    (sheets,) = _elements(book)
    _check(sheets, "sheets", {})
    (item,) = _elements(sheets)
    attrs = _attrs(item)
    if (
        set(attrs) != {"name", "sheetId", "r:id"}
        or attrs["name"] != sheet
        or attrs["sheetId"] != "1"
        or _elements(item)
    ):
        raise ValueError("unsupported sheet selection")
    for filename, suffix, target, rid in (
        ("_rels/.rels", "officeDocument", "xl/workbook.xml", None),
        ("xl/_rels/workbook.xml.rels", "worksheet", "worksheets/sheet1.xml", attrs["r:id"]),
    ):
        rels = documents[filename]
        _check(rels, "Relationships", {})
        (relation,) = _elements(rels)
        values = _attrs(relation)
        if (
            relation.localName != "Relationship"
            or set(values) != {"Id", "Type", "Target"}
            or values["Target"] != target
            or values["Type"] != base + "officeDocument/2006/relationships/" + suffix
            or (rid is not None and values["Id"] != rid)
            or _elements(relation)
        ):
            raise ValueError("unsupported relationship")
    types = documents["[Content_Types].xml"]
    _check(types, "Types", {})
    actual = {(e.localName, tuple(sorted(_attrs(e).items()))) for e in _elements(types)}
    expected = {
        (
            "Default",
            tuple(
                sorted(
                    {
                        "Extension": "rels",
                        "ContentType": "application/vnd.openxmlformats-package.relationships+xml",
                    }.items()
                )
            ),
        ),
        ("Default", tuple(sorted({"Extension": "xml", "ContentType": "application/xml"}.items()))),
        (
            "Override",
            tuple(
                sorted(
                    {
                        "PartName": "/xl/workbook.xml",
                        "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
                    }.items()
                )
            ),
        ),
        (
            "Override",
            tuple(
                sorted(
                    {
                        "PartName": "/xl/worksheets/sheet1.xml",
                        "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml",
                    }.items()
                )
            ),
        ),
    }
    if actual != expected or len(_elements(types)) != 4:
        raise ValueError("unsupported content types")
    root = documents["xl/worksheets/sheet1.xml"]
    _check(root, "worksheet", {})
    (data,) = _elements(root)
    _check(data, "sheetData", {})
    result = []
    for n, row in enumerate(_elements(data), 1):
        _check(row, "row", {"r": str(n)})
        values = []
        for col, cell in enumerate(_elements(row), 1):
            if col > 26:
                raise ValueError("too many columns")
            _check(cell, "c", {"r": f"{chr(64 + col)}{n}", "t": "inlineStr"})
            (inline,) = _elements(cell)
            _check(inline, "is", {})
            (text,) = _elements(inline)
            _check(text, "t", {})
            if any(child.nodeType != child.TEXT_NODE for child in text.childNodes):
                raise ValueError("unsupported text")
            value = "".join(child.data for child in text.childNodes)
            if value != value.strip() or re.search(r"_x[0-9a-f]{4}_", value, re.I):
                raise ValueError("ambiguous spreadsheet text")
            values.append(value)
        if not values or (result and len(values) != len(result[0])):
            raise ValueError("non-rectangular sheet")
        result.append(values)
        if len(result) * len(values) > 10000:
            raise ValueError("sheet too large")
    if not result or any(not v for v in result[0]) or len(set(result[0])) != len(result[0]):
        raise ValueError("invalid sheet header")
    expected_area = f"A1:{chr(64 + len(result[0]))}{len(result)}"
    if area != expected_area:
        raise ValueError("worksheet range mismatch")
    return result


def _tree(value):
    if isinstance(value, dict):
        return {key: _tree(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_tree(child) for child in value]
    return _typed(value)


def _read(source):
    with Path(source).open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("source too large")
    return raw


def reconstruct_tree(source):
    raw = _read(source)
    if len(raw) > LIMIT or not raw or b"\x00" in raw or b"\xef\xbb\xbf" in raw:
        raise ValueError("invalid JSON source")
    return {
        "schema": "independent-tree/1",
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "tree": _tree(_json_value(raw.decode("utf-8"))),
        "limitations": ["Typed source tree does not determine eligibility, interpretation, or completeness."],
    }


def classify_csv(source, groups, ids, group_column, id_column, amount_column, delimiter=","):
    if (
        not groups
        or not ids
        or len(groups) > 32
        or len(ids) > 256
        or len(set(groups)) != len(groups)
        or len(set(ids)) != len(ids)
        or any(type(x) is not str or not x for x in groups + ids)
    ):
        raise ValueError("invalid declared population")
    observation = reconstruct(source, "csv", [group_column, id_column, amount_column], id_column, delimiter)
    occurrences = Counter()
    classified = []
    for row in observation["rows"]:
        group, identifier, amount = (v["value"] for v in row["values"])
        issues = []
        if group not in groups:
            issues.append("extra_group")
        if identifier not in ids:
            issues.append("extra_id")
        if not re.fullmatch(r"-?[0-9]+", amount):
            issues.append("invalid_operand")
        occurrences[(group, identifier)] += 1
        classified.append(
            {
                "position": row["position"],
                "group": group,
                "id": identifier,
                "operand": amount,
                "issues": issues,
            }
        )
    duplicates = [{"group": g, "id": i, "count": n} for (g, i), n in sorted(occurrences.items()) if n > 1]
    missing = [{"group": g, "id": i} for g in groups for i in ids if not occurrences[(g, i)]]
    return {
        "schema": "independent-membership/1",
        "observation": observation,
        "declared_groups": groups,
        "declared_ids": ids,
        "rows": classified,
        "duplicates": duplicates,
        "missing": missing,
        "limitations": [
            "Membership checks do not authorize a population or establish upstream completeness."
        ],
    }


def reconstruct(
    source,
    fmt,
    columns,
    id_column,
    delimiter=",",
    path=(),
    container=None,
    member=None,
    sheet=None,
    area=None,
    *,
    bind_members=False,
):
    """Reconstruct ordered, typed observations from a bounded original file."""
    if (
        fmt not in {"csv", "json", "jsonl", "parquet", "xlsx"}
        or delimiter not in {",", "\t"}
        or not columns
        or len(columns) > 64
        or len(set(columns)) != len(columns)
        or any(not isinstance(c, str) or not c for c in columns)
        or id_column not in columns
        or len(path) > 8
        or any(not isinstance(p, str) or not p for p in path)
        or (path and fmt != "json")
        or (fmt == "xlsx" and (not sheet or not area or container is not None))
        or (fmt != "xlsx" and (sheet is not None or area is not None))
        or (container is not None and fmt not in {"csv", "json", "jsonl"})
    ):
        raise ValueError("invalid format or projection")
    raw = _read(source)
    payload = _unpack(raw, container, member)
    expanded = {}
    if bind_members and container:
        expanded[member or "payload"] = hashlib.sha256(payload).hexdigest()
    if fmt == "xlsx":
        table = _sheet(payload, sheet, area, expanded if bind_members else None)
        if any(c not in table[0] for c in columns):
            raise ValueError("missing sheet column")
        indexes = [table[0].index(c) for c in columns]
        rows = [[_typed(row[i]) for i in indexes] for row in table[1:]]
    elif fmt in {"json", "jsonl"}:
        rows = _json_rows(payload, fmt, path, columns)
    else:
        rows = _duck_rows(payload, fmt, delimiter, columns)
    index = columns.index(id_column)
    ids = [json.dumps(row[index], sort_keys=True, separators=(",", ":"), ensure_ascii=False) for row in rows]
    counts = Counter(ids)
    return {
        "schema": "independent-source/2" if bind_members else "independent-source/1",
        **({"expanded": expanded} if bind_members else {}),
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "format": fmt,
        "columns": columns,
        "id_column": id_column,
        "dialect": {"delimiter": delimiter, "empty_fields": "text"} if fmt == "csv" else None,
        "records_path": list(path),
        "container": container,
        "member": member,
        "sheet": sheet,
        "area": area,
        "rows": [
            {"position": i + (2 if fmt in {"csv", "xlsx"} else 1 if fmt == "jsonl" else 0), "values": row}
            for i, row in enumerate(rows)
        ],
        "id_counts": [{"id": json.loads(key), "count": count} for key, count in sorted(counts.items())],
        "limitations": [
            "Source observations do not establish eligibility, interpretation, or population completeness.",
            "XLSX is limited to dense inline-text worksheets; archives are limited to bounded text members.",
            "This observation is not certification that a file meets the production format restrictions.",
        ],
        "dependencies": {
            "csv": "DuckDB and Python csv validation",
            "parquet": "DuckDB",
            "json": "Python json",
            "jsonl": "Python json",
            "xlsx": "Python zipfile and minidom",
            "containers": "Python zipfile and gzip",
            "duckdb_version": importlib.metadata.version("duckdb") if fmt in {"csv", "parquet"} else None,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--format", choices=("csv", "parquet", "json", "jsonl", "xlsx"))
    parser.add_argument("--column", action="append")
    parser.add_argument("--id-column")
    parser.add_argument("--delimiter", choices=("comma", "tab"), default="comma")
    parser.add_argument("--path", action="append", default=[])
    parser.add_argument("--tree", action="store_true", help="reconstruct a complete nested JSON tree")
    parser.add_argument("--group", action="append", help="declared group for CSV membership")
    parser.add_argument("--id", action="append", help="declared ID for CSV membership")
    parser.add_argument("--group-column")
    parser.add_argument("--amount-column")
    parser.add_argument("--container", choices=("zip", "gzip"))
    parser.add_argument("--member")
    parser.add_argument("--sheet")
    parser.add_argument("--area")
    parser.add_argument("--compare", type=Path, help="compare observations to a pinned reference")
    args = parser.parse_args()
    try:
        if args.tree:
            if any(
                (
                    args.format,
                    args.column,
                    args.id_column,
                    args.group,
                    args.id,
                    args.path,
                    args.group_column,
                    args.amount_column,
                    args.container,
                    args.member,
                    args.sheet,
                    args.area,
                )
            ):
                raise ValueError("tree mode does not accept a projection")
            result = reconstruct_tree(args.source)
        elif args.group or args.id or args.group_column or args.amount_column:
            if (
                args.format != "csv"
                or not all((args.group, args.id, args.group_column, args.amount_column, args.id_column))
                or args.column
                or args.container
                or args.member
                or args.sheet
                or args.area
                or args.path
            ):
                raise ValueError("membership mode requires a CSV and a complete declared population")
            result = classify_csv(
                args.source,
                args.group,
                args.id,
                args.group_column,
                args.id_column,
                args.amount_column,
                "," if args.delimiter == "comma" else "\t",
            )
        else:
            if not args.format or not args.column or not args.id_column:
                raise ValueError("format, columns and ID column are required")
            result = reconstruct(
                args.source,
                args.format,
                args.column,
                args.id_column,
                "," if args.delimiter == "comma" else "\t",
                args.path,
                args.container,
                args.member,
                args.sheet,
                args.area,
            )
        if args.compare:
            expected = json.loads(args.compare.read_text(encoding="utf-8"))
            if result != expected:
                raise ValueError("reference mismatch")
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False))
    except (ValueError, OSError, UnicodeError) as exc:
        parser.exit(1, f"independent reader: {exc}\n")


if __name__ == "__main__":
    main()
