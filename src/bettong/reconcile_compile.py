"""Compile explicit reconciliation intent using bounded local metadata.

This module never supplies population, mapping, authority or scientific choices.
"""

import copy
import csv
import io
import os
import re
import stat
import zipfile
from typing import Any

from bettong import reconcile, reconcile_declaration, reconcile_suite
from bettong.canonical import canonical_json_bytes, digest_of, sha256_hex
from bettong.errors import BettongError

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\Z")
_LIMIT = 2 << 20


def _invalid() -> BettongError:
    return reconcile._invalid()


def _directory(name: str | None) -> int:
    if name is not None and (not isinstance(name, str) or not _NAME.fullmatch(name) or name in (".", "..")):
        raise _invalid()
    reconcile._authorize_access()
    try:
        return os.open(name or ".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise _invalid() from None


def _read(fd: int, name: str) -> bytes:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise _invalid()
    reconcile._authorize_access()
    try:
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd), "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > _LIMIT:
                raise _invalid()
            raw = stream.read(_LIMIT + 1)
            after = os.fstat(stream.fileno())
            current = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (
                len(raw) != before.st_size
                or before.st_ctime_ns != after.st_ctime_ns
                or not os.path.samestat(after, current)
            ):
                raise reconcile._mismatch()
            reconcile._authorize_access()
            return raw
    except OSError:
        raise _invalid() from None


def _sheet(raw: bytes, *, with_headers: bool = False) -> dict[str, Any]:
    from bettong.reconcile_archive import sheet_parts
    from bettong.reconcile_sheet import _parse, read_sheet

    parts = sheet_parts(raw)
    book = _parse(parts["xl/workbook.xml"])
    suffix = "spreadsheetml/2006/main}workbook"
    if not book.tag.startswith("{") or not book.tag.endswith(suffix):
        raise ValueError
    base = book.tag[1 : -len(suffix)]
    sheets = [n.get("name") for n in book.iter() if n.tag == "{" + base + "spreadsheetml/2006/main}sheet"]
    root = _parse(parts["xl/worksheets/sheet1.xml"])
    if len(sheets) != 1 or not sheets[0] or len(root) != 1:
        raise ValueError
    data = root[0]
    rows = len(data)
    cols = len(data[0]) if rows else 0
    if not 1 <= cols <= 26 or not rows or rows * cols > 10000:
        raise ValueError
    sheet_name = sheets[0]
    assert sheet_name is not None
    area = f"A1:{chr(64 + cols)}{rows}"
    result = {"name": sheet_name, "range": area, "header": 1, "namespace": base}
    projected = read_sheet(parts, sheet_name, area, base)
    if not reconcile._names(projected[0], 64) or any(row == projected[0] for row in projected[1:]):
        raise ValueError
    reconcile._check_sheet(parts["xl/worksheets/sheet1.xml"], projected)
    if with_headers:
        result["_headers"] = projected[0]
    return result


def _parents(spec: dict[str, Any], fd: int, job: int | None, provenance: list[dict[str, Any]]) -> None:
    """Expand a declared all-eligible array in the already authorized projection."""
    from bettong.reconcile_balance import _decode, _get

    selector = spec["parents"]
    path = selector.get("each_authorized")
    groups = selector.get("groups")
    source = spec.get("source")
    base = {"each_authorized", "groups"}
    if (
        set(selector) not in (base, base | {"id_field", "ids"})
        or "document_groups" in spec
        or not isinstance(source, str)
        or not source.endswith(".json")
        or not isinstance(path, list)
        or len(path) > 7
        or any(type(k) is not str or not k.strip() or len(k) > 128 for k in path)
        or not reconcile._names(groups, 32)
    ):
        raise reconcile_declaration.DeclarationError("reconciliation_invalid", field="parents", job_index=job)
    raw = _read(fd, source)
    pin = sha256_hex(raw)
    if spec.get("source_sha256", pin) != pin:
        raise reconcile._mismatch()
    items = _get(_decode(raw), path)
    if (
        not isinstance(items, list)
        or not 1 <= len(items) <= 32
        or not all(isinstance(v, dict) for v in items)
    ):
        raise reconcile_declaration.DeclarationError("reconciliation_invalid", field="parents", job_index=job)
    indices = list(range(len(items)))
    if "ids" in selector:
        key, expected = selector["id_field"], selector["ids"]
        if not reconcile._names([key], 1) or not reconcile._names(expected, 32):
            raise reconcile._invalid()
        found = [entry.get(key) for entry in items]
        if (
            any(type(v) is not str for v in found)
            or not reconcile._names(found, 32)
            or set(expected) != set(found)
        ):
            raise reconcile_declaration.DeclarationError(
                "declaration_invalid_ids", field="parents", job_index=job
            )
        indices = [found.index(value) for value in expected]
    spec["parents"] = [{"path": [*path, i], "groups": groups.copy()} for i in indices]
    spec["source_sha256"] = pin
    provenance.append({"job": job, "field": "parents", "source_sha256": pin, "indices": indices})


def _mechanical(
    spec: dict[str, Any],
    fd: int,
    decisions: list[dict[str, Any]],
    provenance: list[dict[str, Any]],
    job: int | None,
) -> None:
    if spec.get("profile") == "nested-balance":
        parents = spec.get("parents")
        if isinstance(parents, dict):
            _parents(spec, fd, job, provenance)
        elif isinstance(parents, list) and any(
            isinstance(entry, dict) and "each_authorized" in entry for entry in parents
        ):
            raise reconcile_declaration.DeclarationError(
                "reconciliation_invalid", field="parents", job_index=job
            )
    if spec.get("profile", "tables") != "tables":
        return
    delimiters = set()
    headers: dict[str, dict[str, Any]] = {}
    json_inputs: dict[str, tuple[bytes, bool, list[str]]] = {}
    for role in ("records", "reports"):
        name = spec.get(role)
        if not isinstance(name, str):
            continue
        raw = _read(fd, name)
        logical = name
        if name.endswith(".gz"):
            from bettong.reconcile_archive import unpack

            raw = unpack(raw, "gz", None)
            logical = name[:-3]
        if logical.endswith(".zip"):
            from bettong.reconcile_archive import unpack

            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                names = archive.namelist()
            if not names or len(names) > 32:
                raise ValueError
            unpack(raw, "zip", names[0])
            member = spec.get("members", {}).get(role)
            if member is None:
                candidates = [n for n in names if n.endswith((".csv", ".tsv", ".json", ".jsonl"))]
                if len(candidates) != 1:
                    decisions.append(
                        {"job": job, "field": f"members.{role}", "reason": "archive member ambiguous"}
                    )
                    continue
                member = candidates[0]
                spec.setdefault("members", {})[role] = member
                provenance.append({"job": job, "field": f"members.{role}", "source": "archive structure"})
            if not isinstance(member, str):
                raise ValueError
            raw = unpack(raw, "zip", member)
            logical = member
        if logical.endswith((".csv", ".tsv")):
            delimiter = "\t" if logical.endswith(".tsv") else ","
            rows = reconcile._table(raw, delimiter)
            delimiters.add(delimiter)
            headers[role] = {
                "schema": "bettong.metadata/1",
                "format": "tsv" if delimiter == "\t" else "csv",
                "delimiter": delimiter,
                "headers": rows[0],
            }
        elif logical.endswith(".xlsx"):
            selection = _sheet(raw, with_headers=True)
            headers[role] = {"headers": selection.pop("_headers")}
            supplied = spec.setdefault("sheets", {}).get(role, {})
            if isinstance(supplied, str):
                supplied = {"name": supplied}
            if not isinstance(supplied, dict) or any(
                k not in selection or selection[k] != v for k, v in supplied.items()
            ):
                raise reconcile_declaration.DeclarationError(
                    "reconciliation_invalid", field="sheets", job_index=job
                )
            spec["sheets"][role] = selection
            provenance.append({"job": job, "field": f"sheets.{role}", "source": "workbook metadata"})
        elif logical.endswith(".json"):
            from bettong.reconcile_declaration import _json_metadata

            metadata = _json_metadata(raw, False)["paths"]
            candidates = [
                p["path"]
                for p in metadata
                if p["types"] in (["array"], ["empty_array"])
                and all(isinstance(k, str) for k in p["path"])
                and len(p["path"]) <= 8
            ]
            paths = spec.setdefault("paths", {})
            if role not in paths:
                if len(candidates) == 1:
                    paths[role] = candidates[0]
                    provenance.append({"job": job, "field": f"paths.{role}", "source": "JSON structure"})
                else:
                    decisions.append({"job": job, "field": f"paths.{role}", "reason": "array path ambiguous"})
            elif paths[role] not in candidates:
                raise _invalid()
            if role in paths:
                row_path = [*paths[role], None]
                json_inputs[role] = (raw, False, paths[role])
                is_empty = any(
                    item["path"] == paths[role] and item["types"] == ["empty_array"] for item in metadata
                )
                if is_empty:
                    continue
                headers[role] = {
                    "headers": [
                        item["path"][-1]
                        for item in metadata
                        if len(item["path"]) == len(row_path) + 1
                        and item["path"][:-1] == row_path
                        and isinstance(item["path"][-1], str)
                    ]
                }
        elif logical.endswith(".jsonl"):
            from bettong.reconcile_declaration import _json_metadata

            metadata = _json_metadata(raw, True)["paths"]
            json_inputs[role] = (raw, True, [])
            headers[role] = {
                "headers": [
                    item["path"][-1]
                    for item in metadata
                    if len(item["path"]) == 2
                    and item["path"][0] is None
                    and isinstance(item["path"][-1], str)
                ]
            }
        elif logical.endswith(".parquet"):
            exports = spec.setdefault("exports", {})
            config = exports.get(role)
            if not isinstance(config, dict) or not isinstance(config.get("file"), str):
                decisions.append(
                    {"job": job, "field": f"exports.{role}.file", "reason": "reference export required"}
                )
                continue
            import pyarrow as pa
            import pyarrow.parquet as pq

            reader = pq.ParquetFile(
                pa.BufferReader(raw),
                pre_buffer=False,
                thrift_string_size_limit=_LIMIT,
                thrift_container_size_limit=10000,
            )
            groups = [reader.metadata.row_group(i).num_rows for i in range(reader.num_row_groups)]
            if (
                not groups
                or len(groups) > 256
                or not groups[0]
                or any(n != groups[0] for n in groups[:-1])
                or groups[-1] > groups[0]
                or groups[0] > 10000
            ):
                raise ValueError
            size = config.get("group_size", groups[0])
            if (
                type(size) is not int
                or (len(groups) > 1 and size != groups[0])
                or size < groups[0]
                or size > 10000
            ):
                raise ValueError
            from bettong.reconcile_parquet import read_rows

            rows = reconcile._table(_read(fd, config["file"]), ",")
            headers[role] = {"headers": rows[0]}
            read_rows(raw, rows[0], rows[1:], size)
            config["group_size"] = size
            provenance.append(
                {"job": job, "field": f"exports.{role}.group_size", "source": "canonical parquet"}
            )
        else:
            raise ValueError
    if len(delimiters) > 1:
        raise _invalid()
    if delimiters:
        delimiter = delimiters.pop()
        if "delimiter" in spec and spec["delimiter"] != delimiter:
            raise _invalid()
        spec["delimiter"] = delimiter
        provenance.append({"job": job, "field": "delimiter", "source": "source format"})
    header_selection = spec.get("columns")
    if isinstance(header_selection, dict) and header_selection.get("schema") == "bettong.header-selection/1":
        if set(headers) != {"records", "reports"}:
            raise _invalid()
        for role in ("records", "reports"):
            packet = header_selection.get(role)
            if not isinstance(packet, dict) or packet.get("metadata") != headers[role]:
                raise _invalid()
        columns = reconcile_declaration._header_selection(header_selection, spec["delimiter"])
        provenance.append(
            {
                "job": job,
                "field": "columns",
                "source": "explicit header selection",
                "selection": copy.deepcopy(header_selection),
            }
        )
        spec["columns"] = columns
    columns = spec.get("columns", reconcile._DEFAULT_COLUMNS)
    if isinstance(columns, dict):
        for role, metadata in headers.items():
            for field in reconcile._FIELDS[role]:
                selected = columns.get(field)
                if isinstance(selected, str) and selected not in metadata["headers"]:
                    decisions.append(
                        {
                            "job": job,
                            "field": f"columns.{field}",
                            "source": role,
                            "reason": "selected column absent from source metadata",
                        }
                    )
        for role, (raw, lines, path) in json_inputs.items():
            fields = reconcile._FIELDS[role]
            if all(isinstance(columns.get(field), str) for field in fields) and not any(
                d.get("source") == role and d.get("field", "").startswith("columns.") for d in decisions
            ):
                reconcile._json_rows(raw, lines, path, [columns[field] for field in fields])


def compile_intent(
    intent: dict[str, Any], *, template: dict[str, Any] | None = None, pin: str | None = None
) -> dict[str, Any]:
    """Compile an explicit declaration or pinned template overrides without writing files."""
    if not isinstance(intent, dict):
        raise _invalid()
    provenance: list[dict[str, Any]] = []
    if template is not None:
        if (
            not isinstance(template, dict)
            or set(template) != {"schema", "declaration", "overrides"}
            or template.get("schema") != "bettong.declaration-template/1"
            or not isinstance(template.get("declaration"), dict)
            or not isinstance(template.get("overrides"), list)
        ):
            raise _invalid()
        allowed = template["overrides"]
        if (
            any(type(k) is not str or k not in template["declaration"] for k in allowed)
            or len(set(allowed)) != len(allowed)
            or set(intent) - set(allowed)
        ):
            raise _invalid()
        if digest_of(template) != pin:
            raise reconcile._mismatch()
        declaration = copy.deepcopy(template["declaration"])
        declaration.update(copy.deepcopy(intent))
        provenance.append({"template": pin, "overrides": copy.deepcopy(intent)})
    elif pin is not None:
        raise _invalid()
    else:
        declaration = copy.deepcopy(intent)
    if len(canonical_json_bytes(declaration)) > 65536:
        raise _invalid()
    decisions: list[dict[str, Any]] = []
    try:
        targets: list[tuple[int | None, str | None, dict[str, Any]]]
        if declaration.get("profile") == "suite":
            jobs = reconcile_suite._jobs(declaration)
            declaration = {
                "profile": "suite",
                "jobs": [{"dir": folder, "spec": spec} for folder, spec in jobs],
            }
            targets = [(i, folder, spec) for i, (folder, spec) in enumerate(jobs)]
        else:
            targets = [(None, None, declaration)]
        for index, folder, spec in targets:
            fd = _directory(folder)
            try:
                _mechanical(spec, fd, decisions, provenance, index)
            finally:
                os.close(fd)
            from jsonschema import Draft202012Validator

            profile = spec.get("profile", "tables")
            if (
                profile == "nested-balance"
                and isinstance(spec.get("source"), str)
                and "document_groups" in spec
            ):
                decisions.append(
                    {
                        "job": index,
                        "field": "parents",
                        "reason": "Single source. Replace document_groups with explicit parents, each with path and groups. Paths precede mapping.parent_path.",
                    }
                )
                continue
            schema = reconcile_declaration.schema(profile)
            missing = [field for field in schema["required"] if field not in spec]
            for field in missing:
                decisions.append({"job": index, "field": field, "reason": "explicit decision required"})
            errors = list(Draft202012Validator(schema).iter_errors(spec))
            for error in errors:
                if missing and (error.validator == "required" or "allOf" in error.schema_path):
                    continue
                if error.validator != "required":
                    raise _invalid()
                required = error.validator_value
                instance = error.instance
                if not isinstance(required, list) or not isinstance(instance, dict):
                    raise _invalid()
                for field in required:
                    if field not in instance:
                        path = ".".join([*(str(part) for part in error.path), field])
                        decision = {"job": index, "field": path, "reason": "explicit decision required"}
                        if not any(item["job"] == index and item["field"] == path for item in decisions):
                            decisions.append(decision)
        if len(canonical_json_bytes(declaration)) > 65536:
            raise _invalid()
        if not decisions:
            reconcile_declaration.validate(declaration)
    except BettongError:
        raise
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        zipfile.BadZipFile,
        OSError,
        UnicodeError,
        csv.Error,
        ImportError,
        OverflowError,
        RecursionError,
    ):
        raise _invalid() from None
    return {
        "schema": "bettong.intent-compilation/1",
        "state": "awaiting_decisions" if decisions else "ready",
        "declaration": declaration,
        "original_intent": copy.deepcopy(intent),
        "provenance": provenance,
        "decisions": decisions,
    }


def inspect_workspace(names: list[str], *, brief: bool = False) -> dict[str, Any]:
    """List bounded shallow directories and screened names without reading values."""
    if (
        not isinstance(names, list)
        or not 1 <= len(names) <= 8
        or len(set(n.casefold() for n in names if isinstance(n, str))) != len(names)
    ):
        raise _invalid()
    jobs: list[dict[str, Any]] = []
    for name in names:
        fd = _directory(None if name == "." else name)
        try:
            entries = sorted(os.listdir(fd))
            if len(entries) > 32 or any(not _NAME.fullmatch(entry) for entry in entries):
                raise _invalid()
            files = []
            for entry in entries:
                info = os.stat(entry, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _LIMIT:
                    raise _invalid()
                if not re.search(r"\.(?:csv|tsv|json|jsonl)(?:\.gz)?$|\.(?:xlsx|parquet|zip|txt)$", entry):
                    continue
                raw = _read(fd, entry)
                logical = entry
                if entry.endswith(".gz"):
                    from bettong.reconcile_archive import unpack

                    raw = unpack(raw, "gz", None)
                    logical = entry[:-3]
                fmt = logical.rsplit(".", 1)[-1]
                metadata: dict[str, Any] = {"name": entry, "format": fmt}
                if fmt in ("csv", "tsv"):
                    delimiter = "\t" if fmt == "tsv" else ","
                    rows = list(
                        csv.reader(
                            io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=delimiter, strict=True
                        )
                    )
                    if (
                        not rows
                        or not reconcile._names(rows[0], 256)
                        or any(len(row) != len(rows[0]) for row in rows)
                    ):
                        raise ValueError
                    metadata.update({"delimiter": delimiter, "headers": rows[0]})
                elif fmt == "zip":
                    from bettong.reconcile_archive import unpack

                    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                        members = archive.namelist()
                    if not members or len(members) > 32:
                        raise ValueError
                    unpack(raw, "zip", members[0])
                    metadata["members"] = members
                elif fmt == "parquet":
                    import pyarrow as pa
                    import pyarrow.parquet as pq

                    reader = pq.ParquetFile(
                        pa.BufferReader(raw),
                        pre_buffer=False,
                        thrift_string_size_limit=_LIMIT,
                        thrift_container_size_limit=10000,
                    )
                    if len(reader.schema_arrow) > 256 or reader.num_row_groups > 256:
                        raise ValueError
                    columns = [{"name": field.name, "type": str(field.type)} for field in reader.schema_arrow]
                    if any(not c["name"] or len(c["name"]) > 128 or len(c["type"]) > 128 for c in columns):
                        raise ValueError
                    metadata["columns"] = columns
                elif fmt == "xlsx":
                    sheet = _sheet(raw)
                    metadata["sheets"] = [sheet["name"]]
                elif fmt in ("json", "jsonl"):
                    from bettong.reconcile_declaration import _json_metadata, _metadata_tree

                    metadata["tree"] = _metadata_tree(_json_metadata(raw, fmt == "jsonl")["paths"])
                files.append(metadata)
            jobs.append({"dir": name, "files": files})
        except (
            OSError,
            ValueError,
            UnicodeError,
            csv.Error,
            KeyError,
            OverflowError,
            RecursionError,
            ImportError,
            zipfile.BadZipFile,
        ):
            raise _invalid() from None
        finally:
            os.close(fd)
    if brief:
        # Keep structural keys, headers and filenames. Repeated column types are available on demand.
        compact: dict[str, dict[str, Any]] = {}
        for job in jobs:
            fields = {}
            for item in job["files"]:
                if "tree" in item:
                    fields[item["name"]] = item["tree"]
                elif "columns" in item:
                    fields[item["name"]] = [c["name"] for c in item["columns"]]
                else:
                    fields[item["name"]] = next(
                        (item[k] for k in ("headers", "members", "sheets") if k in item), item["format"]
                    )
            compact[job["dir"]] = fields
        result: dict[str, Any] = {"schema": "bettong.workspace-brief/1", "directories": compact}
    else:
        result = {"schema": "bettong.workspace-inspection/1", "jobs": jobs}
    if len(canonical_json_bytes(result)) > 20000:
        raise _invalid()
    return result
