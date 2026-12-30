"""Bounded local reconciliation. A verified diagnostic never authorizes promotion."""

import csv
import importlib
import io
import json
import os
import platform
import re
import stat
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from bettong import reconcile_reference, reconcile_rules
from bettong.canonical import canonical_json_bytes, digest_of, file_sha256, loads_strict, sha256_hex
from bettong.engine import installed_engine, installed_proof
from bettong.errors import BlockedError, ValidationError
from bettong.plan import classify
from bettong.reconcile_sheet import _NAMESPACE_BASE
from bettong.rules import compile_rules
from bettong.store import Store, guard_git_destination

type Document = dict[str, Any]
_FIELDS = {"records": ("group", "id", "amount"), "reports": ("group", "total")}
_DEFAULT_COLUMNS = {key: key for names in _FIELDS.values() for key in names}
_MAX_FILE = 2 << 20
_MAX_ASSET = 8 << 20
_MAX_GROUPS = 32
_MAX_IDS = 256


def _invalid() -> ValidationError:
    return ValidationError(
        "Invalid reconciliation input.",
        code="reconciliation_invalid",
        next_action="Check the installed reconciliation guide and source mappings.",
    )


def _mismatch() -> ValidationError:
    return ValidationError(
        "The pinned inputs or evidence differ.",
        code="reconciliation_mismatch",
        next_action="Restore the pinned inputs and evidence or plan a separate investigation.",
    )


_ACCESS: ContextVar[Callable[[], None] | None] = ContextVar("reconciliation_access", default=None)


def _authorize_access() -> None:
    check = _ACCESS.get()
    if check is not None:
        check()


def _read(path: Path, limit: int) -> bytes:
    _authorize_access()
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit or info.st_nlink != 1:
                raise _invalid()
            raw = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            if (
                len(raw) != info.st_size
                or after.st_ctime_ns != info.st_ctime_ns
                or not os.path.samestat(after, path.lstat())
            ):
                raise _mismatch()
            _authorize_access()
            return raw
    except OSError:
        raise _invalid() from None


def _names(value: Any, maximum: int) -> bool:
    return (
        isinstance(value, list)
        and 0 < len(value) <= maximum
        and all(isinstance(s, str) and s.isprintable() and s.strip() and len(s) <= 128 for s in value)
        and len(set(value)) == len(value)
    )


def _specification(spec: Document, *, structure: bool) -> Document:
    if not isinstance(spec, dict) or spec.keys() - {
        "records",
        "reports",
        "groups",
        "ids",
        "basis",
        "claim",
        "columns",
        "delimiter",
        "paths",
        "members",
        "sheets",
        "exports",
    }:
        raise _invalid()
    if structure:
        return _sources(spec)
    if spec.setdefault("claim", "sum") not in reconcile_rules.METHODS:
        raise _invalid()
    if not spec.get("groups") or not spec.get("ids") or not spec.get("basis"):
        raise BlockedError(
            "Expected population and exactness basis required.",
            code="population_required",
            next_action="Supply the authorized groups, IDs and basis before computing outcomes.",
        )
    if not _names(spec["groups"], _MAX_GROUPS) or not _names(spec["ids"], _MAX_IDS):
        raise _invalid()
    if not isinstance(spec["basis"], str) or not spec["basis"].strip() or len(spec["basis"]) > 1024:
        raise _invalid()
    return _sources(spec)


def _sources(spec: Document) -> Document:
    columns = spec.setdefault("columns", _DEFAULT_COLUMNS.copy())
    if (
        not isinstance(columns, dict)
        or columns.keys() != _DEFAULT_COLUMNS.keys()
        or any(not _names([columns[key] for key in names], len(names)) for names in _FIELDS.values())
    ):
        raise _invalid()
    if spec.setdefault("delimiter", ",") not in (",", "\t"):
        raise _invalid()
    for option in ("paths", "members", "sheets", "exports"):
        values = spec.setdefault(option, {})
        if not isinstance(values, dict) or values.keys() - {"records", "reports"}:
            raise _invalid()
    for name in ("records", "reports"):
        if not isinstance(spec.get(name), str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.((csv|tsv|json|jsonl)(\.gz)?|zip|xlsx|parquet)", spec[name]
        ):
            raise _invalid()
        if spec[name].endswith(".zip"):
            if not isinstance(spec["members"].get(name), str):
                raise _invalid()
        elif name in spec["members"]:
            raise _invalid()
        if spec[name].endswith(".xlsx"):
            sheet = spec["sheets"].get(name)
            if (
                not isinstance(sheet, dict)
                or set(sheet) != {"name", "range", "header", "namespace"}
                or type(sheet["header"]) is not int
                or sheet["header"] != 1
                or not all(
                    isinstance(sheet[k], str) and 0 < len(sheet[k]) <= 64
                    for k in ("name", "range", "namespace")
                )
                or not re.fullmatch(_NAMESPACE_BASE, sheet["namespace"])
            ):
                raise _invalid()
        elif name in spec["sheets"]:
            raise _invalid()
        if spec[name].endswith(".parquet"):
            export = spec["exports"].get(name)
            if (
                not isinstance(export, dict)
                or set(export) != {"file", "group_size"}
                or type(export["group_size"]) is not int
                or not 1 <= export["group_size"] <= 10000
                or type(export["file"]) is not str
                or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.csv", export["file"])
            ):
                raise _invalid()
        elif name in spec["exports"]:
            raise _invalid()
        if name in spec["paths"]:
            path = spec["paths"][name]
            if (
                _format(spec, name) != "json"
                or not isinstance(path, list)
                or len(path) > 8
                or not all(type(key) is str and 0 < len(key) <= 128 for key in path)
            ):
                raise _invalid()
    files = [spec["records"], spec["reports"], *(v["file"] for v in spec["exports"].values())]
    if len(set(f.casefold() for f in files)) != len(files):
        raise _invalid()
    return spec


def _format(spec: Document, kind: str) -> str:
    name = spec["members"].get(kind, spec[kind].removesuffix(".gz"))
    return str(name.rsplit(".", 1)[-1])


def _content(spec: Document, kind: str, raw: bytes) -> bytes:
    if spec[kind].endswith((".gz", ".zip")):
        from bettong.reconcile_archive import unpack

        try:
            return unpack(raw, spec[kind].rsplit(".", 1)[1], spec["members"].get(kind))
        except ValueError:
            raise _invalid() from None
    return raw


def solver_available() -> bool:
    """Probe the optional solver without making it a dependency of exact checks."""
    try:
        return bool(importlib.import_module("z3").get_version())
    except Exception:
        return False


# Only suite siblings in this synchronous stage share the installation measurement.
# Sources, checker execution and replay are never cached.
_STAGE: ContextVar[list[tuple[Document, Path]] | None] = ContextVar("reconciliation_stage", default=None)


def _job_environment() -> tuple[Document, Path]:
    stage = _STAGE.get()
    if stage is None:
        return _environment()
    if not stage:
        stage.append(_environment())
    env, checker = stage[0]
    return env.copy(), checker


def _environment() -> tuple[Document, Path]:
    engine = installed_engine()
    receipt = installed_proof(engine)
    package = Path(__file__).parent
    return {
        "version": engine.version,
        "python": platform.python_version(),
        "machine": platform.machine(),
        "engine": engine.sha256,
        "checker": receipt["checker"],
        "proof_receipt": digest_of(receipt),
        "code": digest_of({p.name: file_sha256(p) for p in package.glob("*.py")}),
    }, engine.path.with_name("bettong-check")


def _table(raw: bytes, delimiter: str) -> list[list[str]]:
    try:
        reference = reconcile_reference.read_table(raw, delimiter)
        reader = csv.reader(io.StringIO(raw.decode("utf-8"), newline=""), delimiter=delimiter, strict=True)
        for expected in reference:
            if next(reader, None) != expected:
                raise _mismatch()
        if next(reader, None) is not None:
            raise _mismatch()
        return reference
    except (ValueError, csv.Error):
        raise _invalid() from None


class _Number(str):
    """Retain the original numeric lexeme while distinguishing it from a text ID."""


def _json_rows(raw: bytes, lines: bool, path: list[str], columns: list[str]) -> list[list[str]]:
    from bettong.reconcile_json import read_rows

    def unique(pairs: list[tuple[str, Any]]) -> Document:
        if len(dict(pairs)) != len(pairs) or len(pairs) > 64:
            raise _invalid()
        return dict(pairs)

    def decode(text: str) -> Any:
        return json.loads(text, parse_int=_Number, parse_float=_Number, object_pairs_hook=unique)

    try:
        # Apply the bounded reference scanner before the general-purpose decoder.
        reference = read_rows(raw, lines, path, columns)
        text = raw.decode("utf-8")
        if lines:
            objects = [decode(line) for line in text.removesuffix("\n").split("\n")]
        else:
            objects = decode(text)
            for key in path:
                objects = objects[key]
        if not isinstance(objects, list) or len(objects) != len(reference):
            raise _invalid()
        for row, expected in zip(objects, reference, strict=True):
            fields = [row[name] for name in columns]
            if any(type(x) is not str for x in fields[:-1]) or not isinstance(fields[-1], str):
                raise _invalid()
            if fields != expected:
                raise _mismatch()
        return [columns, *reference]
    except (ValueError, KeyError, TypeError, RecursionError):
        raise _invalid() from None


def _check_sheet(raw: bytes, rows: list[list[str]]) -> None:
    """Compare every cell and its address using a second, event-driven projection."""
    from xml.parsers import expat

    expected = iter(
        (f"{chr(65 + c)}{r}", value) for r, row in enumerate(rows, 1) for c, value in enumerate(row)
    )
    parser = expat.ParserCreate(namespace_separator="|")
    address = ""
    collecting = False
    text: list[str] = []

    def start(tag: str, attributes: dict[str, str]) -> None:
        nonlocal address, collecting
        local = tag.rsplit("|", 1)[-1]
        if local == "c":
            address = attributes.get("r", "")
            text.clear()
        if local == "t":
            collecting = True

    def end(tag: str) -> None:
        nonlocal collecting
        local = tag.rsplit("|", 1)[-1]
        if local == "t":
            collecting = False
        if local == "c" and next(expected, None) != (address, "".join(text)):
            raise _mismatch()

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = lambda data: text.append(data) if collecting else None
    try:
        parser.Parse(raw, True)
    except expat.ExpatError:
        raise _invalid() from None
    if next(expected, None) is not None:
        raise _mismatch()


def _read_rows(spec: Document, kind: str, raw: bytes, exports: dict[str, bytes]) -> list[list[str]]:
    fmt = _format(spec, kind)
    if fmt in ("csv", "tsv"):
        return _table(raw, spec["delimiter"])
    columns = [spec["columns"][name] for name in _FIELDS[kind]]
    if fmt == "xlsx":
        from bettong.reconcile_archive import sheet_parts
        from bettong.reconcile_sheet import read_sheet

        selection = spec["sheets"][kind]
        try:
            parts = sheet_parts(raw)
            rows = read_sheet(parts, selection["name"], selection["range"], selection["namespace"])
            if not rows or not _names(rows[0], 64) or any(row == rows[0] for row in rows[1:]):
                raise _invalid()
            _check_sheet(parts["xl/worksheets/sheet1.xml"], rows)
            return rows
        except ValueError:
            raise _invalid() from None
    if fmt == "parquet":
        from bettong.reconcile_parquet import read_rows

        try:
            agreed = _table(exports[kind], ",")
            if agreed[0] != columns:
                raise _invalid()
            return [columns, *read_rows(raw, columns, agreed[1:], spec["exports"][kind]["group_size"])]
        except ValueError:
            raise _invalid() from None
    if fmt not in ("json", "jsonl"):
        raise _invalid()
    return _json_rows(raw, fmt == "jsonl", spec["paths"].get(kind, []), columns)


def _project(spec: Document, inputs: dict[str, bytes], exports: dict[str, bytes]) -> Document:
    groups: Document = {group: {"records": [], "reports": []} for group in spec["groups"]}
    for kind, names in _FIELDS.items():
        rows = _read_rows(spec, kind, inputs[kind], exports)
        try:
            positions = [rows[0].index(spec["columns"][name]) for name in names]
        except ValueError:
            raise _invalid() from None
        start = {"json": 0, "jsonl": 1, "parquet": 0}.get(_format(spec, kind), 2)
        for ordinal, row in enumerate(rows[1:], start=start):
            group, *fields = [row[i] for i in positions]
            if not group or len(group) > 128 or any(len(field) > 128 for field in fields):
                raise _invalid()
            bucket = groups.setdefault(group, {"records": [], "reports": []})[kind]
            if len(groups) > _MAX_GROUPS or len(bucket) >= _MAX_IDS:
                raise _invalid()
            bucket.append([ordinal, *fields])
    return groups


def _calculate(
    binding: Document, groups: Document, checker: Path, cached: Document | None = None
) -> Document:
    results: Document = {}
    deadline = time.monotonic() + 120
    batch = reconcile_rules.ProofBatch(checker, binding["environment"]["checker"], deadline)
    for group, source in groups.items():
        if time.monotonic() >= deadline:
            raise BlockedError("Time limit reached.", code="budget_exceeded")
        if group not in binding["spec"]["groups"]:
            results[group] = {
                "verdict": "UNKNOWN",
                "reason": "unexpected_group",
                "proof": "inapplicable",
                "difference": None,
            }
            continue
        try:
            result = reconcile_rules.evaluate(
                binding["rules"],
                [(k, v) for _, k, v in source["records"]],
                [v for _, v in source["reports"]],
                checker,
                binding["environment"]["checker"],
                cached=None if cached is None else cached[group],
                batch=batch,
            )
        except ValueError:
            raise BlockedError(
                "The proof was not accepted.",
                code="reconciliation_unverified",
                next_action="Check the pinned installation and the certificate.",
            ) from None
        results[group] = result
    try:
        batch.finish()
    except ValueError:
        raise BlockedError("The proof was not accepted.", code="reconciliation_unverified") from None
    if time.monotonic() >= deadline:
        raise BlockedError("Time limit reached.", code="budget_exceeded")
    return results


def _asset(root: Path, digest: str) -> Document:
    _authorize_access()
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise _mismatch()
    with Store(root, readonly=True) as store:
        assets = root / "assets"
        if assets.is_symlink() or (assets / (digest + ".json")).lstat().st_size > _MAX_ASSET:
            raise _mismatch()
        data = store.get_asset(digest)
        if not isinstance(data, dict) or digest_of(data) != digest:
            raise _mismatch()
        return data


def _save(root: Path, document: Document | bytes) -> str:
    _authorize_access()
    payload = document if isinstance(document, bytes) else canonical_json_bytes(document)
    if len(payload) > _MAX_ASSET:
        raise BlockedError("Evidence limit reached.", code="budget_exceeded")
    # Only open a writer on a new store. Never sweep an existing investigation's scratch.
    digest = sha256_hex(payload)
    folder = root / digest

    def validate() -> None:
        if isinstance(document, bytes):
            with Store(folder, readonly=True) as store:
                raw = folder / "raw"
                if raw.is_symlink() or _read(raw / digest, _MAX_ASSET) != payload:
                    raise _mismatch()
                if store.raw_path(digest) != raw / digest:
                    raise _mismatch()
        else:
            _asset(folder, digest)

    if folder.exists():
        validate()
        return digest
    # Only the invocation's own temporary directory is disposable. A competing
    # publisher may already have installed the same immutable object.
    with tempfile.TemporaryDirectory(prefix=".attempt-", dir=root) as temporary:
        staging = Path(temporary) / "store"
        staging.mkdir(mode=0o700)
        with Store(staging, max_total_bytes=_MAX_ASSET) as store:
            stored = (
                store.ingest_stream([document])[0]
                if isinstance(document, bytes)
                else store.put_asset(document)
            )
            if stored != digest:
                raise _mismatch()
            path = staging / ("raw" if isinstance(document, bytes) else "assets")
            (path / (digest if isinstance(document, bytes) else digest + ".json")).chmod(0o600)
        try:
            _authorize_access()
            staging.rename(folder)
        except OSError:
            if not folder.exists():
                raise
            validate()
    return digest


def _source_digests(binding: Document) -> dict[str, str]:
    """Include the independent CSV inputs used to validate Parquet projections."""
    return {**binding["sources"], **{f"{k}_export": v for k, v in binding["exports"].items()}}


def _summary(result: Document, digest: str, mode: str, details: bool, agreement: Document) -> Document:
    outcomes = result["results"]
    plan = result["plan"]
    eligible = sum(o["verdict"] in ("SAT", "UNSAT") for o in outcomes.values())
    proved = sum(o["proof"] == "accepted" for o in outcomes.values())
    data: Document = {
        "schema": "bettong.reconciliation/1",
        "mode": mode,
        "plan": plan,
        "evidence": digest,
        "checkpoint": result["checkpoint"],
        "qualification": "pending",
        "independent_review": "pending",
        "selection": "every decisive group",
        "proof_execution": "previously checked"
        if mode == "retry"
        else ("fresh" if proved else "no_decisive_checks"),
        "handoff": {
            "role": "independent verifier",
            "inputs": [
                "trusted wheel and digest",
                "declaration",
                "originals",
                "plan",
                "checkpoint",
                "evidence",
            ],
            "task": "Reconstruct every population and operand independently before comparing and replaying.",
        },
        "scope": f"exact {agreement['binding']['claim']} on declared operands",
        "verdicts": dict(Counter(o["verdict"] for o in outcomes.values())),
        "proof": {
            "verified": proved,
            "eligible": eligible,
            "selected": eligible,
            "attempted": eligible,
            "inapplicable": len(outcomes) - eligible,
            "groups": len(outcomes),
            "gaps": dict(Counter(o["reason"] for o in outcomes.values() if o["proof"] != "accepted")),
            "certificates": sum(len(o.get("questions", [])) for o in outcomes.values()),
        },
        "replay": f"bettong verify --plan {plan} --evidence {digest}",
        "next_action": "Have an independent verifier reconstruct the population and operands and replay the proof.",
    }
    if details:
        binding = agreement["binding"]
        data["sources"] = _source_digests(binding)
        spec = binding["spec"]
        data["population"] = digest_of({k: spec[k] for k in ("groups", "ids", "basis")})
        data["mapping"] = digest_of(
            {k: spec[k] for k in ("columns", "paths", "members", "delimiter", "sheets", "exports")}
            | {"formats": [_format(spec, kind) for kind in ("records", "reports")]}
        )
        data["rule"] = digest_of(binding["rules"])
        data["locators"] = {
            k: {
                "format": _format(spec, k),
                "path": spec["paths"].get(k),
                "member": spec["members"].get(k),
                "sheet": spec["sheets"].get(k),
            }
            for k in ("records", "reports")
        }
        data["environment"] = binding["environment"]
        data["claim"] = binding["claim"]
        data["groups"] = {
            g: {k: v for k, v in out.items() if k not in ("decision", "questions")}
            for g, out in outcomes.items()
        }
        for name, group in data["groups"].items():
            source = agreement["groups"][name]
            group["operands"] = source
            if group["verdict"] in ("SAT", "UNSAT"):
                group["reported"] = source["reports"][0][1]
            group["proof_reference"] = {"asset": digest, "group": name}
    return data


def run(
    command: str,
    *,
    plan: str | None = None,
    evidence: str | None = None,
    details: bool = False,
    checkpoint_only: bool = False,
    resume: str | None = None,
    retry: str | None = None,
    directory: str | None = None,
    bindings: list[dict[str, Any]] | None = None,
    job: tuple[str, Document] | None = None,
    for_handoff: bool = False,
) -> Document:
    """Inspect, pin, investigate or replay a private case in the current directory."""
    if (
        command not in ("inspect", "plan", "investigate", "verify")
        or sum((checkpoint_only, resume is not None, retry is not None)) > 1
    ):
        raise _invalid()
    if (command == "verify") != (evidence is not None) or (
        command != "investigate" and (checkpoint_only or resume is not None or retry is not None)
    ):
        raise _invalid()
    base = Path.cwd()
    if directory is not None:
        if command != "verify" or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}", directory):
            raise _invalid()
        base = base / directory
        if base.is_symlink() or not base.is_dir():
            raise _invalid()
    if job is None:
        candidate = loads_strict(_read(base / "reconcile.json", 65536))
        if bindings is not None and isinstance(candidate, dict):
            bindings.append(candidate.copy())
    else:
        folder, candidate = job
        if directory is not None or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}", folder):
            raise _invalid()
        base = base / folder
        if base.is_symlink() or not base.is_dir():
            raise _invalid()
        candidate = candidate.copy()
    if not isinstance(candidate, dict):
        raise _invalid()
    profile = candidate.get("profile")
    if profile == "suite":
        from bettong.reconcile_suite import suite

        if (
            job is not None
            or directory is not None
            or checkpoint_only
            or resume is not None
            or retry is not None
        ):
            raise _invalid()
        stage: list[tuple[Document, Path]] = []
        token = _STAGE.set(stage)
        try:
            result = suite(candidate, command, plan, evidence, details, bindings, for_handoff=for_handoff)
            if stage and len(candidate["jobs"]) > 1 and stage[0] != _environment():
                raise _mismatch()
            return result
        finally:
            _STAGE.reset(token)
    if profile in ("threshold-census", "keyed-revision", "nested-balance"):
        from bettong import reconcile_balance, reconcile_census, reconcile_revision

        handler = {
            "threshold-census": reconcile_census.run,
            "keyed-revision": reconcile_revision.run,
            "nested-balance": reconcile_balance.run,
        }[profile]
        result = handler(
            command,
            plan=plan,
            evidence=evidence,
            details=details,
            checkpoint_only=checkpoint_only,
            resume=resume,
            retry=retry,
            directory=directory,
            case=(base, candidate),
            bindings=bindings,
        )
        if for_handoff and details and command == "verify" and result["schema"] == "bettong.nested-balance/1":
            from bettong.reconcile_handoff import project_nested

            return project_nested(result)
        return result
    spec = _specification(candidate, structure=command == "inspect")
    originals = {k: _read(base / spec[k], _MAX_FILE) for k in ("records", "reports")}
    inputs = {k: _content(spec, k, v) for k, v in originals.items()}
    exports = {k: _read(base / ex["file"], _MAX_FILE) for k, ex in spec["exports"].items()}
    if command == "inspect":
        tables = {k: _read_rows(spec, k, v, exports) for k, v in inputs.items()}
        data: Document = {
            "schema": "bettong.structure/1",
            "columns": {k: len(rows[0]) for k, rows in tables.items()},
            "next_action": "Establish the expected keys and exactness rule before planning.",
        }
        if details:
            data["exploratory"] = {
                k: {"rows": len(rows) - 1, "empty_cells": sum(row.count("") for row in rows[1:])}
                for k, rows in tables.items()
            }
        return data
    environment, checker = _job_environment()
    if any(_format(spec, k) == "parquet" for k in inputs):
        from importlib.metadata import version

        environment["pyarrow"] = version("pyarrow")
    method = spec["claim"]
    declared = reconcile_rules.declaration(spec["ids"], spec["basis"], method)
    compiled = compile_rules(**declared)
    if any(classify(compiled, r) for r in compiled.claims[method].readings):
        raise _invalid()
    binding = {
        "schema": "bettong.reconciliation-plan/1",
        "spec": spec,
        "rules": declared,
        "sampling": "all",
        "claim": method,
        "proof_policy": "check every decisive result",
        "sources": {k: sha256_hex(v) for k, v in originals.items()},
        "content": {k: sha256_hex(v) for k, v in inputs.items()},
        "exports": {k: sha256_hex(v) for k, v in exports.items()},
        "environment": environment,
    }
    pin = digest_of(binding)
    if command == "plan":
        if bindings is not None:
            bindings.append(binding)
        return {
            "schema": binding["schema"],
            "plan": pin,
            "expected_groups": len(spec["groups"]),
            "ids_per_group": len(spec["ids"]),
            "method": f"exact {method} of integer records",
            "sampling": binding["sampling"],
            "rule": digest_of(declared),
            "sources": _source_digests(binding),
            "checker": environment["checker"],
            "unsupported": ["inferred populations", "fractional record amounts", "tolerance"],
            "selection": binding["proof_policy"],
            "proof": "Lean witness or refutation",
            "solver_required": False,
            "z3_available": solver_available(),
            "proof_scope": "Exact arithmetic on declared operands. Extraction and population need independent review.",
            "limits": {
                "source_bytes": _MAX_FILE,
                "asset_bytes": _MAX_ASSET,
                "calculation_seconds": 120,
                "groups": _MAX_GROUPS,
                "rows_per_group": _MAX_IDS,
                "checker_seconds_per_call": 60,
            },
            "input_bytes": sum(map(len, originals.values())) + sum(map(len, exports.values())),
            "estimated_max_evidence_bytes": 2 * _MAX_ASSET,
            "next_action": f"bettong investigate --plan {pin}",
        }
    if plan != pin:
        raise _mismatch()
    root = base / (".bettong-" + pin)
    try:
        if command == "investigate" and retry is None and resume is None:
            guard_git_destination(root)
            root.mkdir(mode=0o700, exist_ok=True)
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise _mismatch()
        groups = _project(spec, inputs, exports)
        agreement = {
            "schema": "bettong.reader-agreement/1",
            "plan": pin,
            "binding": binding,
            "groups": groups,
        }
        checkpoint = digest_of(agreement)
        if resume is not None and resume != checkpoint:
            raise _mismatch()
        previous = evidence if evidence is not None else retry
        if resume is not None or previous is not None:
            _asset(root / checkpoint, checkpoint)
        else:
            _save(root, agreement)
        if checkpoint_only:
            return {
                "plan": pin,
                "checkpoint": checkpoint,
                "next_action": f"bettong investigate --plan {pin} --resume {checkpoint}",
            }
        if previous is not None:
            if not re.fullmatch("[0-9a-f]{64}", previous):
                raise _mismatch()
            old = _asset(root / previous, previous)
            if (
                old.get("schema") != "bettong.reconciliation-evidence/1"
                or old.get("plan") != pin
                or old.get("checkpoint") != checkpoint
            ):
                raise _mismatch()
            if retry is not None:
                # The caller retains the original trusted digest. Revalidate each stored
                # decision against fresh operands without issuing another solver/checker call.
                cached = old.get("results")
                if (
                    not isinstance(cached, dict)
                    or cached.keys() != groups.keys()
                    or not all(isinstance(outcome, dict) for outcome in cached.values())
                ):
                    raise _mismatch()
                try:
                    validated = _calculate(binding, groups, checker, cached)
                    if digest_of(validated) != digest_of(old["results"]):
                        raise _mismatch()
                except (KeyError, TypeError, IndexError, AttributeError):
                    raise _mismatch() from None
                return _summary(old, previous, "retry", details, agreement)
        result = {
            "schema": "bettong.reconciliation-evidence/1",
            "plan": pin,
            "checkpoint": checkpoint,
            "results": _calculate(binding, groups, checker),
        }
        if evidence is not None:
            if digest_of(result) != evidence:
                raise _mismatch()
            return _summary(result, evidence, "replayed", details, agreement)
        return _summary(result, _save(root, result), "resumed" if resume else "computed", details, agreement)
    except OSError:
        raise _mismatch() from None
