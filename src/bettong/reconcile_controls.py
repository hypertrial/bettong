"""Private, isolated synthetic controls for proposed reconciliation declarations."""

import copy
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from bettong.canonical import canonical_json_bytes
from bettong.errors import BettongError, BlockedError, ValidationError
from bettong.reconcile_declaration import validate

_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.(?:csv|tsv|json|jsonl|txt|py)")
_LIMIT = 2 << 20


def _invalid() -> ValidationError:
    return ValidationError("Invalid synthetic control packet.", code="reconciliation_invalid")


def _projection(result: dict[str, Any], profile: str) -> dict[str, Any]:
    if profile == "tables":
        fields = (
            "verdict",
            "reason",
            "difference",
            "recomputed",
            "duplicates",
            "missing",
            "extra",
            "operands",
        )
        return {
            "groups": {
                name: {k: group[k] for k in fields if k in group} for name, group in result["groups"].items()
            }
        }
    if profile == "suite":
        from bettong import reconcile_suite

        return {
            "jobs": [
                _projection(row, child.get("profile", "tables"))
                for row, (_, child) in zip(
                    result["jobs"], reconcile_suite._jobs(result["_declaration"]), strict=True
                )
            ]
        }
    if profile == "threshold-census":

        def proof(value: dict[str, Any]) -> dict[str, Any]:
            return {k: value[k] for k in ("verdict", "reason", "difference") if k in value}

        return {
            "rows": result["rows"],
            "gaps": result["gaps"],
            "count": result["count"],
            "sum": result["sum"],
            "population": proof(result["population"]),
            "total_sum_proof": proof(result["total_sum_proof"]),
            "partition_count_proof": proof(result["partition_count_proof"]),
            "buckets": {
                name: {
                    "count": entry["count"],
                    "sum": entry["sum"],
                    "count_proof": proof(entry["count_proof"]),
                    "sum_proof": proof(entry["sum_proof"]),
                }
                for name, entry in result["buckets"].items()
            },
        }
    if profile == "keyed-revision":
        revision_fields = (
            "missing",
            "extra",
            "duplicates",
            "unknown",
            "mismatched",
            "changed_missing_state",
            "source_only",
            "table_only",
            "rows",
        )
        return {
            "restoration": result["restoration"],
            "editions": [
                {
                    "updates": edition["updates"],
                    "tables": {
                        name: {
                            **{k: table[k] for k in revision_fields},
                            "population": {
                                k: table["population"][k]
                                for k in ("verdict", "reason", "difference")
                                if k in table["population"]
                            },
                        }
                        for name, table in edition["tables"].items()
                    },
                }
                for edition in result["editions"]
            ],
        }
    parents = []
    for parent in result["parents"]:
        units = []
        for unit in parent["units"]:
            units.append(
                {
                    "locator": unit["locator"],
                    "group": unit["group"],
                    "gaps": unit["gaps"],
                    "start": unit["start"],
                    "end": unit["end"],
                    "terms": unit["terms"],
                    "terms_supplied": unit["terms_supplied"],
                    **{
                        key: {k: unit[key][k] for k in ("verdict", "reason", "difference")}
                        for key in ("inequality", "balance")
                    },
                }
            )
        parents.append({"locator": parent["locator"], "gaps": parent["gaps"], "units": units})
    return {"parents": parents}


def _execute(declaration: dict[str, Any]) -> dict[str, Any]:
    from bettong import reconcile, reconcile_suite
    from bettong.canonical import digest_of, sha256_hex
    from bettong.reconcile_revision import _before

    declaration = copy.deepcopy(declaration)
    jobs = (
        reconcile_suite._jobs(declaration) if declaration.get("profile") == "suite" else [("", declaration)]
    )
    expanded = []
    for folder, spec in jobs:
        base = Path(folder) if folder else Path.cwd()
        # Only the disposable control copy may bind the synthetic fixture.
        if spec.get("profile") == "nested-balance" and "source_sha256" in spec:
            spec["source_sha256"] = sha256_hex(reconcile._read(base / spec["source"], 2 << 20))
        if spec.get("profile") == "keyed-revision":
            original = (base / spec["original"]).read_bytes()
            if sha256_hex(original) != spec["original_sha256"]:
                raise _invalid()
            (base / spec["restored"]).write_bytes(original)
            before = _before(spec, {e["source"]: (base / e["source"]).read_bytes() for e in spec["editions"]})
            pin = digest_of(before)
            directory = base / (".bettong-" + pin)
            directory.mkdir(mode=0o700)
            reconcile._save(directory, before)
            spec["before"] = pin
        expanded.append({"dir": folder, "spec": spec})
    if declaration.get("profile") == "suite":
        declaration = {"profile": "suite", "jobs": expanded}
    else:
        declaration = jobs[0][1]
    Path("reconcile.json").write_bytes(canonical_json_bytes(declaration))
    plan = reconcile.run("plan")["plan"]
    result = reconcile.run("investigate", plan=plan, details=True)
    if declaration.get("profile") == "suite":
        result["_declaration"] = declaration
    return _projection(result, declaration.get("profile", "tables"))


def _child() -> None:
    """Run only in the temporary working directory of a fresh interpreter."""
    from bettong.errors import BettongError

    try:
        declaration = json.loads(Path("reconcile.json").read_bytes())
        result: dict[str, Any] = {"actual": _execute(declaration)}
    except BettongError as exc:
        result = {"error": exc.code}
    except Exception:
        result = {"error": "reconciliation_unverified"}
    Path("control-result.json").write_bytes(canonical_json_bytes(result))


def check(packet: dict[str, Any]) -> dict[str, Any]:
    """Compare a declaration on inline synthetic inputs with independent expected results.

    The packet has exactly ``declaration``, ``sources`` (basename to UTF-8 text), and
    ``expected`` (the complete profile-specific projection). Supported jobs use inline text sources. Suite source names are prefixed with the job directory.
    Revision controls require a pre-revision declaration; restoration and its before pin are synthetic. A private temporary child process runs the normal
    proof-bearing investigation. Returns a match flag and the synthetic actual projection;
    raises a BettongError on invalid input, an unavailable engine, or a failed run. No live
    workspace or process working directory is modified.
    """
    if not isinstance(packet, dict) or set(packet) != {"declaration", "sources", "expected"}:
        raise _invalid()
    declaration, sources, expected = packet["declaration"], packet["sources"], packet["expected"]
    if not isinstance(declaration, dict) or not isinstance(sources, dict) or not isinstance(expected, dict):
        raise _invalid()
    profile = declaration.get("profile", "tables")
    try:
        validate(declaration)
    except BettongError:
        raise _invalid() from None
    from bettong import reconcile_suite

    jobs = reconcile_suite._jobs(copy.deepcopy(declaration)) if profile == "suite" else [("", declaration)]
    names: list[str] = []
    folders: set[str] = set()
    for folder, spec in jobs:
        if folder:
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}", folder) or folder.casefold() in folders:
                raise _invalid()
            folders.add(folder.casefold())
        kind = spec.get("profile", "tables")
        if kind == "tables":
            if set(spec) & {"exports", "members", "sheets"}:
                raise _invalid()
            inputs = [spec["records"], spec["reports"]]
        elif kind == "nested-balance":
            if not isinstance(spec["source"], str) or "document_groups" in spec:
                raise _invalid()
            inputs = [spec["source"]]
        elif kind == "threshold-census":
            inputs = [spec["source"], spec["control"]]
        elif kind == "keyed-revision":
            if "change" not in spec or "before" in spec or "repair" in spec:
                raise _invalid()
            inputs = [
                spec["original"],
                *(e[k] for e in spec["editions"] for k in ("source", "proposed", "repaired")),
            ]
            all_names = inputs + [spec["restored"]]
            if (
                any(type(n) is not str or not _NAME.fullmatch(n) for n in all_names)
                or any(n.casefold() in {"reconcile.json", "control-result.json"} for n in all_names)
                or len({n.casefold() for n in all_names}) != len(all_names)
            ):
                raise _invalid()
        else:
            raise _invalid()
        if any(type(n) is not str or not _NAME.fullmatch(n) for n in inputs):
            raise _invalid()
        names.extend(f"{folder}/{name}" if folder else name for name in inputs)
    if (
        not 1 <= len(sources) <= 32
        or len({name.casefold() for name in names}) != len(names)
        or any(type(name) is not str for name in sources)
        or any(type(value) is not str for value in sources.values())
        or set(names) != set(sources)
        or any(
            name.rsplit("/", 1)[-1].casefold() in {"reconcile.json", "control-result.json"} for name in names
        )
    ):
        raise _invalid()
    try:
        encoded = {name: value.encode("utf-8") for name, value in sources.items()}
        spec_bytes = canonical_json_bytes(declaration)
        expected_bytes = canonical_json_bytes(expected)
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise _invalid() from None
    if sum(map(len, encoded.values())) > _LIMIT or len(spec_bytes) > 65536 or len(expected_bytes) > _LIMIT:
        raise _invalid()
    with tempfile.TemporaryDirectory(prefix="bettong-control-") as folder:
        root = Path(folder)
        (root / "reconcile.json").write_bytes(spec_bytes)
        for name, value in encoded.items():
            path = root / name
            path.parent.mkdir(mode=0o700, exist_ok=True)
            path.write_bytes(value)
        try:
            completed = subprocess.run(
                [sys.executable, "-I", "-B", "-c", "from bettong.reconcile_controls import _child; _child()"],
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=150,
                check=False,
            )
            result_file = root / "control-result.json"
            if completed.returncode != 0 or result_file.stat().st_size > _LIMIT:
                raise ValueError
            result = json.loads(result_file.read_bytes())
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise BlockedError(
                "Synthetic control could not complete.", code="reconciliation_unverified"
            ) from None
    if "error" in result:
        raise BlockedError("Synthetic control could not complete.", code=result["error"])
    actual = result["actual"]
    return {
        "schema": "bettong.synthetic-control/1",
        "passed": canonical_json_bytes(actual) == expected_bytes,
        "actual": actual,
    }
