"""Private declaration tooling; no operation here calculates outcomes."""

import copy
import csv
import io
import re
import zipfile
from pathlib import Path
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import BettongError, ValidationError
from bettong.reconcile_sheet import _NAMESPACE_BASE

_STRING = {"type": "string", "minLength": 1, "maxLength": 1024}
_NAMES = {
    "type": "array",
    "minItems": 1,
    "maxItems": 256,
    "uniqueItems": True,
    "items": {"type": "string", "minLength": 1, "maxLength": 128},
}
_PROFILE_FIELDS = {
    "tables": ("records reports groups ids basis", "claim columns delimiter paths members sheets exports"),
    "nested-balance": ("profile source basis mapping", "parents document_groups source_sha256"),
    "threshold-census": (
        "profile basis source control id category threshold metric minimum timestamp from through label required",
        "",
    ),
    "keyed-revision": (
        "profile basis ids key value editions original restored original_sha256 denied_edit",
        "change before repair",
    ),
    "suite": ("profile jobs", "shared"),
}


class DeclarationError(ValidationError):
    """A screened diagnostic containing only known declaration fields and job indexes."""

    def __init__(self, code: str, *, field: str | None = None, job_index: int | None = None) -> None:
        messages = {
            "reference_invalid": (
                "Invalid --ref.",
                "Use --ref audit or a name matching [a-z][a-z0-9_-]{0,47}.",
            ),
            "declaration_missing": (
                "Missing reconcile.json.",
                "Create reconcile.json here from bettong capabilities --task tables|balance|revision|census|suite.",
            ),
            "reconciliation_invalid": (
                "Invalid declaration or source.",
                "Consult the profile schema and correct the input.",
            ),
            "declaration_unknown_field": (
                "Declaration has an unknown field.",
                "Remove unknown fields; consult the profile schema.",
            ),
            "declaration_invalid_claim": ("Invalid claim.", "Choose a claim from the profile schema."),
            "declaration_invalid_ids": ("Invalid population identifiers.", "Supply unique text identifiers."),
            "declaration_invalid_path": (
                "Invalid inspection source.",
                "Check the file exists and use its authorized basename.",
            ),
            "reconciliation_mismatch": (
                "Binding or pin mismatch.",
                "Check the retained digest and the complete original record.",
            ),
            "budget_exceeded": ("Inspection limit reached.", "Use a smaller source."),
        }
        if code not in messages:
            code = "reconciliation_invalid"
        message, action = messages[code]
        if code == "reconciliation_invalid" and field == "sheets":
            action = "Omit sheet settings for a supported single-sheet workbook or match its exact metadata."
        if code == "reconciliation_invalid" and field == "parents":
            action = "For an authorized array supply parents as one object with each_authorized and groups. Use a list only for explicit path and groups entries."
        if code == "reconciliation_invalid" and field == "namespace":
            action = "Use the schema base ending in /, before spreadsheetml/2006/main."
        super().__init__(message, code=code, next_action=action, retryable=True)
        allowed = set().union(
            *(set((required + " " + optional).split()) for required, optional in _PROFILE_FIELDS.values())
        )
        allowed.update(
            {
                "spec",
                "dir",
                "use",
                "path",
                "groups",
                "file",
                "group_size",
                "name",
                "range",
                "header",
                "namespace",
                "authorization",
                "delete_lines",
                "sha256",
            }
        )
        self.field = field if field in allowed else None
        self.job_index = job_index if type(job_index) is int and 0 <= job_index < 8 else None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = super().to_dict()
        if self.field is not None:
            result["field"] = self.field
        if self.job_index is not None:
            result["job_index"] = self.job_index
        return result


def _error(code: str, message: str, action: str) -> DeclarationError:
    del message, action
    return DeclarationError(code)


def schema(profile: str) -> dict[str, Any]:
    """Return the structural schema for a supported declaration profile."""
    if not isinstance(profile, str) or profile not in _PROFILE_FIELDS:
        raise _error("reconciliation_invalid", "Unknown declaration profile.", "Choose a supported profile.")
    required, optional = _PROFILE_FIELDS[profile]
    fields = (required + " " + optional).split()
    props: dict[str, Any] = {field: copy.deepcopy(_STRING) for field in fields}
    for key in ("ids", "groups", "document_groups"):
        if key in props:
            props[key] = copy.deepcopy(_NAMES)
    for key in ("columns", "paths", "members", "sheets", "exports", "mapping", "shared", "repair"):
        if key in props:
            props[key] = {"type": "object"}
    for key in ("parents", "editions", "jobs"):
        if key in props:
            props[key] = {"type": "array", "minItems": 1, "maxItems": 32, "items": {"type": "object"}}
    short = {"type": "string", "minLength": 1, "maxLength": 128}
    filename = {"type": "string", "pattern": r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}$"}
    digest = {"type": "string", "pattern": "^[0-9a-f]{64}$"}

    def obj(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": properties,
            "required": required or [],
            "additionalProperties": False,
        }

    def role_map(value: dict[str, Any]) -> dict[str, Any]:
        return obj({"records": value, "reports": value})

    constraints: list[dict[str, Any]] = []
    if profile == "tables":
        props["groups"]["maxItems"] = 32
        source_pattern = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.((csv|tsv|json|jsonl)(\.gz)?|zip|xlsx|parquet)$"
        props["records"] = props["reports"] = {"type": "string", "pattern": source_pattern}
        columns = {key: short for key in ("group", "id", "amount", "total")}
        props["columns"] = obj(columns, list(columns))
        props["paths"] = role_map({"type": "array", "maxItems": 8, "items": short})
        props["members"] = role_map(short)
        sheet_text = {**short, "maxLength": 64}
        props["sheets"] = role_map(
            obj(
                {
                    "name": sheet_text,
                    "range": sheet_text,
                    "header": {"const": 1},
                    "namespace": {**sheet_text, "pattern": rf"^{_NAMESPACE_BASE}(?![\s\S])"},
                },
                ["name", "range", "header", "namespace"],
            )
        )
        props["exports"] = role_map(
            obj(
                {
                    "file": {"type": "string", "pattern": r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.csv$"},
                    "group_size": {"type": "integer", "minimum": 1, "maximum": 10000},
                },
                ["file", "group_size"],
            )
        )
        for role in ("records", "reports"):
            constraints.append(
                {
                    "if": {"required": ["paths"], "properties": {"paths": {"required": [role]}}},
                    "then": {
                        "anyOf": [
                            {"properties": {role: {"pattern": r"\.json(\.gz)?$"}}},
                            {
                                "required": ["members"],
                                "properties": {
                                    role: {"pattern": r"\.zip$"},
                                    "members": {
                                        "required": [role],
                                        "properties": {role: {"pattern": r"\.json$"}},
                                    },
                                },
                            },
                        ]
                    },
                }
            )
            for extension, config in (("zip", "members"), ("xlsx", "sheets"), ("parquet", "exports")):
                selected = {"required": [config], "properties": {config: {"required": [role]}}}
                constraints.append(
                    {
                        "if": {"properties": {role: {"pattern": rf"\.{extension}$"}}},
                        "then": selected,
                        "else": {"not": selected},
                    }
                )
    elif profile == "nested-balance":
        mapping_keys = (
            "groups group_id periods milestones milestone_kind start end milestone_items terms term_id term_items item_group value"
        ).split()
        mapping = {
            key: short
            for key in mapping_keys + ["unit_field", "unit_value", "item_unit_field", "item_unit_value"]
        }
        mapping["parent_path"] = {"type": "array", "maxItems": 8, "items": short}
        props["mapping"] = obj(mapping, mapping_keys)
        props["mapping"]["dependentRequired"] = {
            "unit_field": ["unit_value"],
            "unit_value": ["unit_field"],
            "item_unit_field": ["item_unit_value"],
            "item_unit_value": ["item_unit_field"],
        }
        path = {
            "type": "array",
            "maxItems": 8,
            "items": {"oneOf": [short, {"type": "integer", "minimum": 0, "maximum": 9999}]},
        }
        props["parents"] = {
            "type": "array",
            "minItems": 1,
            "maxItems": 32,
            "items": obj({"path": path, "groups": {**_NAMES, "maxItems": 32}}, ["path", "groups"]),
        }
        json_source = {"type": "string", "pattern": r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.json$"}
        sources = {"type": "array", "minItems": 1, "maxItems": 32, "uniqueItems": True, "items": json_source}
        props["source"] = {"oneOf": [json_source, sources]}
        props["source_sha256"] = digest
        constraints.append(
            {"if": {"required": ["source_sha256"]}, "then": {"properties": {"source": json_source}}}
        )
        props["document_groups"]["maxItems"] = 32
        constraints.append(
            {
                "oneOf": [
                    {"required": ["parents"], "not": {"required": ["document_groups"]}},
                    {
                        "required": ["document_groups"],
                        "not": {"required": ["parents"]},
                        "properties": {"source": sources},
                    },
                ]
            }
        )
    elif profile == "threshold-census":
        for field, suffix in (("source", "csv"), ("control", "txt")):
            props[field] = {"type": "string", "pattern": rf"^[a-zA-Z0-9][a-zA-Z0-9_.-]{{0,119}}\.{suffix}$"}
        for field in ("id", "category", "metric", "timestamp", "label", "required"):
            props[field] = short
    elif profile == "keyed-revision":
        props["original"] = props["restored"] = filename
        constraints.append({"if": {"required": ["before"]}, "then": {"required": ["change"]}})
        constraints.append(
            {
                "if": {"required": ["change"], "not": {"required": ["before"]}},
                "then": {"not": {"required": ["repair"]}},
            }
        )
        props["original_sha256"] = digest
        props["before"] = digest
        edition = obj(
            {key: filename for key in ("source", "proposed", "repaired")}, ["source", "proposed", "repaired"]
        )
        props["editions"] = {"type": "array", "minItems": 1, "maxItems": 8, "items": edition}
        props["repair"] = obj(
            {
                "file": filename,
                "sha256": digest,
                "delete_lines": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 512,
                    "uniqueItems": True,
                    "items": {"type": "integer", "minimum": 1},
                },
                "authorization": _STRING,
            },
            ["file", "sha256", "delete_lines", "authorization"],
        )
    elif profile == "suite":
        # Shared entries and specs are partial until expanded, then validated as a complete profile.
        child_schemas = [
            schema(name) for name in ("tables", "nested-balance", "threshold-census", "keyed-revision")
        ]
        partials = [
            {k: v for k, v in child.items() if k not in {"required", "allOf", "$id"}}
            for child in child_schemas
        ]
        partial = {"anyOf": partials}
        job = obj({"dir": filename, "use": short, "spec": partial}, ["dir", "spec"])
        job["allOf"] = [
            {"if": {"not": {"required": ["use"]}}, "then": {"properties": {"spec": {"anyOf": child_schemas}}}}
        ]
        props["jobs"] = {"type": "array", "minItems": 1, "maxItems": 8, "items": job}
        props["shared"] = {"type": "object", "additionalProperties": partial}
    if "profile" in props:
        props["profile"] = {"const": profile}
    if profile == "tables":
        props["claim"] = {"enum": ["sum", "count", "min", "max", "mean"]}
        props["delimiter"] = {"enum": [",", "\t"]}
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"urn:bettong:declaration:{profile}:1",
        "title": profile,
        "type": "object",
        "properties": props,
        "required": required.split(),
        "additionalProperties": False,
        **({"allOf": constraints} if constraints else {}),
    }


def validate(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate a declaration without reading source files; return its profile."""
    if not isinstance(spec, dict):
        raise _error(
            "reconciliation_invalid", "Declaration must be an object.", "Supply a declaration object."
        )
    profile = spec.get("profile", "tables")
    if not isinstance(profile, str) or profile not in _PROFILE_FIELDS:
        raise _error("reconciliation_invalid", "Unknown declaration profile.", "Choose a supported profile.")
    from jsonschema import Draft202012Validator

    errors = list(Draft202012Validator(schema(profile)).iter_errors(spec))
    if errors:
        if profile == "suite":
            from bettong import reconcile_suite

            try:
                children = reconcile_suite._jobs(copy.deepcopy(spec))
            except BettongError:
                children = []
            for index, (_, child) in enumerate(children):
                try:
                    validate(child)
                except DeclarationError as exc:
                    raise DeclarationError(exc.code, field=exc.field, job_index=index) from None
        job_index = next(
            (e.path[1] for e in errors if len(e.path) > 1 and e.path[0] == "jobs" and type(e.path[1]) is int),
            None,
        )
        if any(e.validator == "additionalProperties" for e in errors):
            raise DeclarationError("declaration_unknown_field", job_index=job_index)
        if profile == "tables" and any(list(e.path) == ["claim"] for e in errors):
            raise DeclarationError("declaration_invalid_claim", field="claim")
        if any(list(e.path) and list(e.path)[0] in ("ids", "groups", "document_groups") for e in errors):
            raise DeclarationError(
                "declaration_invalid_ids",
                field=str(
                    next(
                        e.path[0]
                        for e in errors
                        if e.path and e.path[0] in ("ids", "groups", "document_groups")
                    )
                ),
            )
        first_path = list(errors[0].path)
        field = next((part for part in reversed(first_path) if isinstance(part, str)), None)
        raise DeclarationError("reconciliation_invalid", field=field, job_index=job_index)
    # Existing validators cover detailed format, mapping, and population rules.
    try:
        if profile == "tables":
            from bettong import reconcile

            reconcile._specification(copy.deepcopy(spec), structure=False)
        elif profile == "nested-balance":
            from bettong import reconcile, reconcile_balance

            reconcile_balance._config(copy.deepcopy(spec), reconcile._invalid, structure=False)
        elif profile == "suite":
            from bettong import reconcile_suite

            for index, (_, child) in enumerate(reconcile_suite._jobs(copy.deepcopy(spec))):
                try:
                    validate(child)
                except DeclarationError as exc:
                    raise DeclarationError(exc.code, field=exc.field, job_index=index) from None
        elif profile == "threshold-census":
            from bettong.reconcile_census import _date, _decimal

            for field in ("threshold", "minimum"):
                _decimal(spec[field])
            if not spec["basis"].strip() or len(spec["required"]) > 128:
                raise ValueError
            if _date(spec["from"]) > _date(spec["through"]):
                raise ValueError
            columns = [spec[k] for k in ("id", "category", "metric", "timestamp", "label")]
            if len(set(columns)) != len(columns) or any(len(c) > 128 for c in columns):
                raise ValueError
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.csv", spec["source"]) or not re.fullmatch(
                r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.txt", spec["control"]
            ):
                raise ValueError
        elif profile == "keyed-revision":
            if any(not spec[k].strip() for k in ("basis", "key", "value", "denied_edit")):
                raise ValueError
            if "before" in spec and ("change" not in spec or not spec["change"].strip()):
                raise ValueError
            if "change" in spec and "before" not in spec:
                # This is the supported pre-revision declaration.
                if "repair" in spec or not spec["change"].strip():
                    raise ValueError
            repair = spec.get("repair")
            if repair is not None and (
                not repair["authorization"].strip()
                or sorted(repair["delete_lines"]) != repair["delete_lines"]
            ):
                raise ValueError
            editions = spec["editions"]
            if len(editions) > 8 or any(set(e) != {"source", "proposed", "repaired"} for e in editions):
                raise ValueError
            if spec["key"] == spec["value"] or not re.fullmatch(r"[0-9a-f]{64}", spec["original_sha256"]):
                raise ValueError
            names = [
                spec["original"],
                spec["restored"],
                *(e[k] for e in editions for k in ("source", "proposed", "repaired")),
            ]
            if repair is not None:
                names.append(repair["file"])
            if any(
                type(n) is not str or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}", n) for n in names
            ) or len({n.casefold() for n in names}) != len(names):
                raise ValueError
    except DeclarationError:
        raise
    except (BettongError, ValueError, TypeError, KeyError):
        raise _error(
            "reconciliation_invalid",
            "Invalid declaration structure.",
            "Consult the profile schema and correct the declaration.",
        ) from None
    return {"schema": "bettong.declaration-validation/1", "profile": profile, "valid": True}


def _header_selection(value: dict[str, Any], delimiter: str) -> dict[str, str]:
    """Resolve explicit zero-based roles from two screened metadata replies only."""
    from bettong import reconcile

    if set(value) != {"schema", "records", "reports"}:
        raise reconcile._invalid()
    columns: dict[str, str] = {}
    for kind, roles in (("records", {"group", "id", "amount"}), ("reports", {"group", "total"})):
        packet = value[kind]
        if not isinstance(packet, dict) or set(packet) != {"metadata", "positions"}:
            raise reconcile._invalid()
        metadata, positions = packet["metadata"], packet["positions"]
        if (
            not isinstance(metadata, dict)
            or set(metadata) != {"schema", "format", "delimiter", "headers"}
            or metadata["schema"] != "bettong.metadata/1"
            or metadata["format"] != ("tsv" if delimiter == "\t" else "csv")
            or metadata["delimiter"] != delimiter
            or not reconcile._names(metadata["headers"], 256)
            or not isinstance(positions, dict)
            or set(positions) != roles
        ):
            raise reconcile._invalid()
        headers = metadata["headers"]
        for role, index in positions.items():
            if type(index) is not int or not 0 <= index < len(headers):
                raise reconcile._invalid()
            if role in columns and columns[role] != headers[index]:
                raise reconcile._invalid()
            columns[role] = headers[index]
    return columns


def expand(template: dict[str, Any], pin: str, overrides: dict[str, Any]) -> dict[str, Any]:
    """Expand a digest-pinned template with explicitly permitted top-level overrides."""
    if (
        not isinstance(template, dict)
        or set(template) != {"schema", "declaration", "overrides"}
        or template.get("schema") != "bettong.declaration-template/1"
        or not isinstance(template.get("declaration"), dict)
        or not isinstance(template.get("overrides"), list)
        or not isinstance(overrides, dict)
    ):
        raise _error(
            "reconciliation_invalid",
            "Invalid declaration template.",
            "Supply a versioned template and overrides.",
        )
    allowed = template["overrides"]
    if (
        any(type(k) is not str or k not in template["declaration"] for k in allowed)
        or len(set(k for k in allowed if type(k) is str)) != len(allowed)
        or set(overrides) - set(allowed)
    ):
        raise _error(
            "reconciliation_invalid", "Invalid template overrides.", "Use only declared override fields."
        )
    try:
        actual = digest_of(template)
    except (TypeError, ValueError):
        raise _error(
            "reconciliation_invalid", "Invalid declaration template.", "Supply a JSON template."
        ) from None
    if pin != actual:
        raise _error(
            "reconciliation_mismatch",
            "Binding or pin mismatch.",
            "Check the retained digest and the complete original record.",
        )
    declaration = copy.deepcopy(template["declaration"])
    declaration.update(copy.deepcopy(overrides))
    selection = overrides.get("columns")
    if isinstance(selection, dict) and selection.get("schema") == "bettong.header-selection/1":
        declaration["columns"] = _header_selection(selection, declaration.get("delimiter", ","))
    validate(declaration)
    return {
        "schema": "bettong.declaration-expansion/1",
        "template": actual,
        "overrides": copy.deepcopy(overrides),
        "declaration": declaration,
    }


def materialize(expansion: dict[str, Any]) -> dict[str, Any]:
    """Publish a validated expansion without replacing an existing declaration."""
    import os
    import tempfile

    from bettong import reconcile, reconcile_handoff
    from bettong.store import guard_git_destination

    target = Path.cwd() / "reconcile.json"
    guard_git_destination(target)
    raw = canonical_json_bytes(expansion["declaration"])
    if len(raw) > 65536 or target.exists() or target.is_symlink():
        raise reconcile._invalid()
    receipt = reconcile_handoff._save(digest_of(expansion), expansion)
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent) as temp:
            temp.write(raw)
            temp.flush()
            os.fsync(temp.fileno())
            os.link(temp.name, target)
    except OSError:
        raise reconcile._invalid() from None
    return {
        "schema": "bettong.declaration-written/1",
        "expansion": receipt,
        "declaration": digest_of(expansion["declaration"]),
    }


def _json_metadata(raw: bytes, lines: bool) -> dict[str, Any]:
    from bettong.reconcile_balance import _decode
    from bettong.reconcile_json import _Number

    if lines:
        parts = raw.splitlines()
        if not parts or len(parts) > 10000 or any(not part.strip() for part in parts):
            raise ValueError
        root = [_decode(part) for part in parts]
    else:
        root = _decode(raw)
    shapes: dict[tuple[Any, ...], set[str]] = {}
    keys: dict[tuple[Any, ...], tuple[set[str], set[str]]] = {}
    stack: list[tuple[tuple[Any, ...], Any]] = [((), root)]
    nodes = 0
    while stack:
        path, value = stack.pop()
        nodes += 1
        if nodes > 100000 or len(path) > 16 or len(shapes) > 2048:
            raise ValueError
        if isinstance(value, dict):
            kind = "object" if value else "empty_object"
            current = set(value)
            if any(len(k) > 128 for k in current):
                raise ValueError
            if path in keys:
                keys[path][0].update(current)
                keys[path][1].intersection_update(current)
            else:
                keys[path] = (current.copy(), current.copy())
            stack.extend((path + (key,), child) for key, child in value.items())
        elif isinstance(value, list):
            kind = "array" if value else "empty_array"
            stack.extend((path + (None,), child) for child in value)
        elif value is None:
            kind = "null"
        elif type(value) is bool:
            kind = "boolean"
        elif isinstance(value, _Number):
            kind = "number"
        else:
            kind = "string"
        shapes.setdefault(path, set()).add(kind)
    missing = {path + (key,) for path, (union, intersection) in keys.items() for key in union - intersection}
    result = []
    for path in sorted(shapes, key=lambda p: str(p)):
        item: dict[str, Any] = {"path": list(path), "types": sorted(shapes[path])}
        if any(path[:i] in missing for i in range(1, len(path) + 1)):
            item["missing"] = True
        result.append(item)
    return {"paths": result}


def _metadata_tree(paths: list[dict[str, Any]]) -> dict[str, Any]:
    """Share path prefixes. Object keys occupy their own namespace, distinct from type tags."""
    root: dict[str, Any] = {}
    for entry in paths:
        node = root
        for key in entry["path"]:
            if key is None:
                node = node.setdefault("array", {})
            else:
                node = node.setdefault("object", {}).setdefault(key, {})
        for kind in entry["types"]:
            node.setdefault(kind, {} if kind in {"array", "object"} else True)
        if entry.get("missing"):
            node["missing"] = True
    return root


def inspect_metadata(name: str, *, brief: bool = False) -> dict[str, Any]:
    """Inspect a bounded local basename. Brief JSON shares path prefixes without returning values."""
    from bettong import reconcile

    if type(name) is not str or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.((csv|tsv|json|jsonl)(\.gz)?|xlsx|parquet|zip|txt)", name
    ):
        raise _error(
            "declaration_invalid_path",
            "Invalid inspection source.",
            "Check the file exists and use its authorized basename.",
        )
    try:
        raw = reconcile._read(Path(name), 2 << 20)
    except BettongError as exc:
        if exc.code == "reconciliation_invalid":
            raise DeclarationError("declaration_invalid_path") from None
        raise
    logical_name = name
    result: dict[str, Any]
    try:
        if logical_name.endswith(".gz"):
            from bettong.reconcile_archive import unpack

            raw = unpack(raw, "gz", None)
            logical_name = logical_name[:-3]
        if logical_name.endswith(".txt"):
            # A count control has no header. Do not expose its value, size or validity.
            result = {"schema": "bettong.metadata/1", "format": "txt"}
        elif logical_name.endswith(".zip"):
            from bettong.reconcile_archive import unpack

            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                members = archive.namelist()
            if not members or len(members) > 32:
                raise ValueError
            # The reconciliation archive reader validates every entry and the complete container.
            unpack(raw, "zip", members[0])
            result = {"schema": "bettong.metadata/1", "format": "zip", "members": members}
        elif logical_name.endswith((".json", ".jsonl")):
            fmt = "jsonl" if logical_name.endswith(".jsonl") else "json"
            result = {
                "schema": "bettong.metadata/1",
                "format": fmt,
                "structure": _json_metadata(raw, fmt == "jsonl"),
            }
        elif logical_name.endswith(".xlsx"):
            from bettong.reconcile_archive import sheet_parts
            from bettong.reconcile_sheet import _parse

            parts = sheet_parts(raw)
            book = _parse(parts["xl/workbook.xml"])
            sheets = [node.get("name") for node in book.iter() if node.tag.endswith("}sheet")]
            if (
                not sheets
                or len(sheets) > 32
                or any(not isinstance(n, str) or not n or len(n) > 128 for n in sheets)
            ):
                raise ValueError
            result = {"schema": "bettong.metadata/1", "format": "xlsx", "sheets": sheets}
        elif logical_name.endswith(".parquet"):
            import pyarrow as pa
            import pyarrow.parquet as pq

            reader = pq.ParquetFile(
                pa.BufferReader(raw),
                pre_buffer=False,
                thrift_string_size_limit=2 << 20,
                thrift_container_size_limit=10000,
            )
            arrow = reader.schema_arrow
            if len(arrow) > 256 or reader.num_row_groups > 256:
                raise ValueError
            columns = [{"name": field.name, "type": str(field.type)} for field in arrow]
            if any(not c["name"] or len(c["name"]) > 128 or len(c["type"]) > 128 for c in columns):
                raise ValueError
            result = {"schema": "bettong.metadata/1", "format": "parquet", "columns": columns}
        else:
            delimiter = "\t" if logical_name.endswith(".tsv") else ","
            rows = csv.reader(
                io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=delimiter, strict=True
            )
            header = next(rows)
            if not header or len(header) > 256 or any(len(h) > 128 for h in header):
                raise ValueError
            for row in rows:
                if len(row) != len(header):
                    raise ValueError
            result = {
                "schema": "bettong.metadata/1",
                "format": "tsv" if delimiter == "\t" else "csv",
                "delimiter": delimiter,
                "headers": header,
            }
        if len(canonical_json_bytes(result)) > 20_000:
            raise ValueError
        if brief and "structure" in result:
            result = {
                "schema": "bettong.metadata-tree/1",
                "format": result["format"],
                "tree": _metadata_tree(result["structure"]["paths"]),
            }
            if len(canonical_json_bytes(result)) > 20_000:
                raise ValueError
        return result
    except (
        UnicodeError,
        zipfile.BadZipFile,
        csv.Error,
        StopIteration,
        ValueError,
        KeyError,
        OverflowError,
        ImportError,
        RecursionError,
        OSError,
    ):
        raise _error(
            "reconciliation_invalid", "Invalid inspection source.", "Supply a valid bounded source."
        ) from None


def diff(
    left: dict[str, Any], right: dict[str, Any], *, left_pin: str | None = None, right_pin: str | None = None
) -> dict[str, Any]:
    """Classify declaration or externally pinned freeze changes without disclosing values."""
    if any(
        isinstance(item, dict) and item.get("schema") == "bettong.reconciliation-freeze/1"
        for item in (left, right)
    ):
        return _freeze_diff(left, right, left_pin, right_pin)
    if left_pin is not None or right_pin is not None:
        raise DeclarationError("reconciliation_invalid")
    validate(left)
    validate(right)
    categories = {
        "source": {
            "source",
            "records",
            "reports",
            "control",
            "original",
            "original_sha256",
            "source_sha256",
            "restored",
            "editions",
            "members",
            "exports",
            "sheets",
            "paths",
        },
        "membership": {"ids", "groups", "parents", "document_groups", "jobs", "shared"},
        "mapping": {"columns", "mapping", "key", "value", "id", "category", "metric", "timestamp", "label"},
        "rules": {
            "claim",
            "basis",
            "threshold",
            "minimum",
            "from",
            "through",
            "required",
            "change",
            "denied_edit",
            "repair",
            "before",
        },
        "environment": {"delimiter"},
    }

    def normalized(spec: dict[str, Any]) -> dict[str, Any]:
        value = copy.deepcopy(spec)
        if "profile" not in value:
            defaults = {
                "claim": "sum",
                "delimiter": ",",
                "columns": {key: key for key in ("group", "id", "amount", "total")},
                "paths": {},
                "members": {},
                "sheets": {},
                "exports": {},
            }
            for key, default in defaults.items():
                if value.get(key) == default:
                    value.pop(key)
        return value

    left, right = normalized(left), normalized(right)
    changed = {
        k for k in left.keys() | right.keys() if left.get(k) != right.get(k) or (k in left) != (k in right)
    }
    kinds = {category for category, keys in categories.items() if changed & keys} | (
        {"other"} if changed - set().union(*categories.values()) else set()
    )
    unit_fields = {"unit_field", "unit_value", "item_unit_field", "item_unit_value"}
    if (
        "mapping" in changed
        and isinstance(left.get("mapping"), dict)
        and isinstance(right.get("mapping"), dict)
    ):
        lm, rm = left["mapping"], right["mapping"]
        if any(lm.get(k) != rm.get(k) or (k in lm) != (k in rm) for k in unit_fields):
            kinds.add("units")
        if {k: v for k, v in lm.items() if k not in unit_fields} == {
            k: v for k, v in rm.items() if k not in unit_fields
        }:
            kinds.discard("mapping")
    if left.get("profile") == right.get("profile") == "suite" and changed & {"jobs", "shared"}:
        from bettong import reconcile_suite

        before, after = (
            reconcile_suite._jobs(copy.deepcopy(left)),
            reconcile_suite._jobs(copy.deepcopy(right)),
        )
        if [folder for folder, _ in before] == [folder for folder, _ in after]:
            kinds.discard("membership")
            for (_, old), (_, new) in zip(before, after, strict=True):
                kinds.update(diff(old, new)["categories"])
            if not kinds:
                changed.difference_update({"jobs", "shared"})

    return {
        "schema": "bettong.declaration-diff/1",
        "changed": bool(changed),
        "categories": sorted(kinds),
        "affected_obligations": "all" if changed else "none",
        "required_revalidation": "new version and freeze; revalidate affected obligations"
        if changed
        else "none",
    }


SOURCE_KEYS = ("sources", "source", "control", "exports", "original", "restored")


def _valid_digest(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _pin_map(value: Any, keys: set[str]) -> bool:
    return isinstance(value, dict) and set(value) == keys and all(_valid_digest(v) for v in value.values())


def valid_source_pins(spec: dict[str, Any], pins: Any) -> bool:
    """Check declared roles and digest shapes without opening the named sources."""
    if not isinstance(pins, dict):
        return False
    match spec.get("profile", "tables"):
        case "tables":
            return (
                set(pins) == {"sources", "exports"}
                and _pin_map(pins["sources"], {"records", "reports"})
                and _pin_map(pins["exports"], set(spec.get("exports", {})))
            )
        case "threshold-census":
            return _pin_map(pins, {"source", "control"})
        case "keyed-revision":
            names = {edition[k] for edition in spec["editions"] for k in ("source", "proposed", "repaired")}
            return (
                set(pins) == {"sources", "original", "restored"}
                and _pin_map(pins["sources"], names)
                and pins["original"] == pins["restored"] == spec["original_sha256"]
            )
        case "nested-balance":
            if set(pins) != {"source"}:
                return False
            source = pins["source"]
            if not isinstance(spec["source"], list):
                return _valid_digest(source) and spec.get("source_sha256", source) == source
            return (
                isinstance(source, list)
                and len(source) == len(spec["source"])
                and all(
                    isinstance(item, dict)
                    and set(item) == {"ordinal", "name", "sha256"}
                    and type(item["ordinal"]) is int
                    and item["ordinal"] == i
                    and item["name"] == spec["source"][i]
                    and _valid_digest(item["sha256"])
                    for i, item in enumerate(source)
                )
            )
        case _:
            return False


def _freeze_jobs(
    document: dict[str, Any], pin: str | None
) -> list[tuple[str | None, dict[str, Any], dict[str, Any]]]:
    """Check the external freeze pin, plan pin, and resolved declaration bindings."""
    from bettong import reconcile, reconcile_balance, reconcile_suite

    if (
        not isinstance(document, dict)
        or set(document) != {"schema", "plan", "declaration", "bindings"}
        or document["schema"] != "bettong.reconciliation-freeze/1"
        or not isinstance(pin, str)
        or not re.fullmatch(r"[0-9a-f]{64}", pin)
    ):
        raise DeclarationError("reconciliation_invalid")
    try:
        if digest_of(document) != pin:
            raise DeclarationError("reconciliation_mismatch")
        declaration = document["declaration"]
        validate(declaration)
        suite = declaration.get("profile") == "suite"
        jobs = reconcile_suite._jobs(copy.deepcopy(declaration)) if suite else [(None, declaration)]
        bindings = document["bindings"]
        if not isinstance(bindings, list) or len(bindings) != len(jobs):
            raise DeclarationError("reconciliation_mismatch")
        hashes = []
        for (_, spec), binding in zip(jobs, bindings, strict=True):
            if not isinstance(binding, dict):
                raise DeclarationError("reconciliation_mismatch")
            profile = spec.get("profile", "tables")
            expected_schema = {
                "tables": "bettong.reconciliation-plan/1",
                "threshold-census": "bettong.threshold-census-plan/1",
                "keyed-revision": "bettong.keyed-revision-plan/1",
                "nested-balance": "bettong.nested-balance-batch-plan/1"
                if isinstance(spec.get("source"), list)
                else "bettong.nested-balance-plan/1",
            }[profile]
            expected = copy.deepcopy(spec)
            if profile == "tables":
                expected = reconcile._specification(expected, structure=False)
            elif profile == "nested-balance":
                expected = reconcile_balance._config(expected, reconcile._invalid, structure=False)
            fields = {
                "tables": {
                    "schema",
                    "spec",
                    "rules",
                    "sampling",
                    "claim",
                    "proof_policy",
                    "sources",
                    "content",
                    "exports",
                    "environment",
                },
                "threshold-census": {
                    "schema",
                    "spec",
                    "proof_policy",
                    "source",
                    "control",
                    "environment",
                    "rules",
                },
                "keyed-revision": {
                    "schema",
                    "spec",
                    "proof_policy",
                    "sources",
                    "original",
                    "restored",
                    "environment",
                    "rule",
                },
                "nested-balance": {
                    "schema",
                    "spec",
                    "source",
                    "environment",
                    "rules",
                    "proof_policy",
                    "sampling",
                },
            }[profile]
            if (
                set(binding) != fields
                or binding.get("schema") != expected_schema
                or binding.get("spec") != expected
                or not isinstance(binding.get("environment"), dict)
                or not binding["environment"]
            ):
                raise DeclarationError("reconciliation_mismatch")

            if not _valid_digest(binding["environment"].get("checker")):
                raise DeclarationError("reconciliation_mismatch")
            if not valid_source_pins(expected, {k: binding[k] for k in SOURCE_KEYS if k in binding}):
                raise DeclarationError("reconciliation_mismatch")
            if profile == "tables" and (
                not _pin_map(binding["content"], {"records", "reports"})
                or any(
                    not expected[k].endswith((".gz", ".zip"))
                    and binding["sources"][k] != binding["content"][k]
                    for k in ("records", "reports")
                )
            ):
                raise DeclarationError("reconciliation_mismatch")
            hashes.append(digest_of(binding))
        plan = (
            digest_of({"schema": "bettong.suite-plan/1", "manifest": declaration, "plans": hashes})
            if suite
            else hashes[0]
        )
        if document["plan"] != plan:
            raise DeclarationError("reconciliation_mismatch")
        return [(folder, spec, binding) for (folder, spec), binding in zip(jobs, bindings, strict=True)]
    except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
        raise DeclarationError("reconciliation_invalid") from None


def _freeze_diff(
    left: dict[str, Any], right: dict[str, Any], left_pin: str | None, right_pin: str | None
) -> dict[str, Any]:
    before, after = _freeze_jobs(left, left_pin), _freeze_jobs(right, right_pin)
    changes: list[dict[str, Any]] = []
    for index in range(max(len(before), len(after))):
        if index >= len(before) or index >= len(after):
            kinds = {"membership"}
        else:
            old_folder, old_spec, old_binding = before[index]
            new_folder, new_spec, new_binding = after[index]
            kinds = set(diff(old_spec, new_spec)["categories"])
            if old_folder != new_folder:
                kinds.add("membership")
            if old_binding["environment"] != new_binding["environment"]:
                kinds.add("environment")
            for field in ("sources", "source", "control", "original", "restored", "content", "exports"):
                if old_binding.get(field) != new_binding.get(field):
                    kinds.add("source")
            for field in ("rules", "rule", "claim", "proof_policy", "sampling", "schema"):
                if old_binding.get(field) != new_binding.get(field):
                    kinds.add("rules")
        if kinds:
            changes.append({"job": index, "categories": sorted(kinds), "affected_obligations": "all"})
    categories = sorted({kind for change in changes for kind in change["categories"]})
    return {
        "schema": "bettong.freeze-diff/1",
        "changed": bool(changes),
        "categories": categories,
        "affected_jobs": changes,
        "affected_obligations": "all affected jobs" if changes else "none",
        "required_revalidation": "new version and freeze; revalidate affected obligations"
        if changes
        else "none",
    }
