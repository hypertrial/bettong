"""Bounded, local keyed revision diagnostics with independently checked population counts."""

import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from bettong.canonical import digest_of, sha256_hex
from bettong.errors import BlockedError
from bettong.reconcile_rules import ProofBatch, declaration, evaluate
from bettong.store import guard_git_destination


def run(
    command: str,
    *,
    plan: str | None,
    evidence: str | None,
    details: bool,
    checkpoint_only: bool,
    resume: str | None,
    retry: str | None,
    directory: str | None,
    bindings: list[dict[str, Any]] | None = None,
    case: tuple[Path, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    import os
    import stat

    from bettong.reconcile import (
        _MAX_ASSET,
        _asset,
        _invalid,
        _job_environment,
        _mismatch,
        _read,
        _save,
        _table,
        solver_available,
    )

    if directory is not None or checkpoint_only or resume is not None or retry is not None:
        raise _invalid()
    if case is None:
        raise _invalid()
    base, spec = case
    fields = {
        "profile",
        "basis",
        "ids",
        "key",
        "value",
        "editions",
        "original",
        "restored",
        "original_sha256",
        "denied_edit",
    }
    if not isinstance(spec, dict) or spec.get("profile") != "keyed-revision":
        raise _invalid()
    if (
        not spec.get("ids")
        or not spec.get("basis")
        or (type(spec.get("basis")) is str and not spec["basis"].strip())
    ):
        raise BlockedError("Population and basis required.", code="population_required")
    if command == "before" or "before" in spec:
        if (
            not isinstance(spec.get("change"), str)
            or not spec["change"].strip()
            or len(spec["change"]) > 1024
        ):
            raise _invalid()
        fields.add("change")
        if command == "before":
            if "repair" in spec:
                raise _invalid()
        else:
            fields.add("before")
    repair = spec.get("repair")
    if "repair" in spec:
        if (
            not isinstance(repair, dict)
            or set(repair) != {"file", "sha256", "delete_lines", "authorization"}
            or type(repair["authorization"]) is not str
            or not repair["authorization"].strip()
            or len(repair["authorization"]) > 1024
            or not isinstance(repair["delete_lines"], list)
            or not 1 <= len(repair["delete_lines"]) <= 512
            or any(type(n) is not int or n < 1 for n in repair["delete_lines"])
            or sorted(set(repair["delete_lines"])) != repair["delete_lines"]
        ):
            raise _invalid()
        fields.add("repair")
    if set(spec) != fields:
        raise _invalid()
    ids = spec["ids"]
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 256
        or any(type(i) is not str or not i or len(i) > 128 for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise _invalid()
    for key in ("basis", "key", "value", "denied_edit"):
        if type(spec[key]) is not str or not spec[key].strip() or len(spec[key]) > 1024:
            raise _invalid()
    if (
        spec["key"] == spec["value"]
        or type(spec["original_sha256"]) is not str
        or not re.fullmatch(r"[0-9a-f]{64}", spec["original_sha256"])
    ):
        raise _invalid()
    editions = spec["editions"]
    if not isinstance(editions, list) or not 1 <= len(editions) <= 8:
        raise _invalid()
    for edition in editions:
        if not isinstance(edition, dict) or set(edition) != {"source", "proposed", "repaired"}:
            raise _invalid()
    names = [
        spec["original"],
        spec["restored"],
        *[e[k] for e in editions for k in ("source", "proposed", "repaired")],
    ]
    if repair is not None:
        names.append(repair["file"])
    if any(type(n) is not str or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}", n) for n in names):
        raise _invalid()
    if len({n.casefold() for n in names}) != len(names):
        raise _invalid()
    original = _read(base / spec["original"], 2 << 20)
    if sha256_hex(original) != spec["original_sha256"]:
        raise _mismatch()
    if command == "before":
        sources = {e["source"]: _read(base / e["source"], 2 << 20) for e in editions}
        if sum(map(len, sources.values())) + len(original) > 16 << 20:
            raise BlockedError("Input limit reached.", code="budget_exceeded")
        return _before(spec, sources)
    restored = _read(base / spec["restored"], 2 << 20)
    if (
        os.path.samestat((base / spec["original"]).stat(), (base / spec["restored"]).stat())
        or sha256_hex(restored) != spec["original_sha256"]
    ):
        raise _mismatch()
    raw = {name: _read(base / name, 2 << 20) for name in names[2:]}
    if sum(map(len, raw.values())) + len(original) + len(restored) > 16 << 20:
        raise BlockedError("Input limit reached.", code="budget_exceeded")
    if "before" in spec:
        expected = _before(spec, raw)
        before = digest_of(expected)
        folder = base / (".bettong-" + before)
        if spec["before"] != before or folder.is_symlink() or not folder.is_dir():
            raise _mismatch()
        try:
            if _asset(folder / before, before) != expected:
                raise _mismatch()
        except OSError:
            raise _mismatch() from None
    if repair is not None:
        patched = raw.pop(repair["file"])
        lines = original.splitlines(keepends=True)
        deleted = set(repair["delete_lines"])
        if (
            max(deleted) > len(lines)
            or sha256_hex(patched) != repair["sha256"]
            or patched != b"".join(line for i, line in enumerate(lines, 1) if i not in deleted)
        ):
            raise _mismatch()
    if command == "inspect":
        return {
            "schema": "bettong.revision-structure/1",
            "editions": len(editions),
            "restoration": "matched",
            "next_action": "Plan the declared population and exact comparisons.",
        }
    environment, checker = _job_environment()
    rule = declaration(ids, spec["basis"], "count")
    binding = {
        "schema": "bettong.keyed-revision-plan/1",
        "spec": spec,
        "proof_policy": "check every decisive result",
        "sources": {n: sha256_hex(v) for n, v in raw.items()},
        "original": sha256_hex(original),
        "restored": sha256_hex(restored),
        "environment": environment,
        "rule": rule,
    }
    pin = digest_of(binding)
    if command == "plan":
        if bindings is not None:
            bindings.append(binding)
        return {
            "schema": binding["schema"],
            "plan": pin,
            "checker": environment["checker"],
            "selection": binding["proof_policy"],
            "proof": "Lean witness or refutation",
            "solver_required": False,
            "z3_available": solver_available(),
            "estimated_max_evidence_bytes": _MAX_ASSET,
            "limits": {
                "rows_per_file": 512,
                "ids": 256,
                "editions": 8,
                "source_bytes": 2 << 20,
                "combined_bytes": 16 << 20,
                "calculation_seconds": 120,
                "asset_bytes": _MAX_ASSET,
            },
            "editions": len(editions),
            "proof_scope": "Declared population count only; key and value comparisons are not formally proved.",
            "restoration": "matched",
            "next_action": f"bettong investigate --plan {pin}",
        }
    if plan != pin:
        raise _mismatch()
    folder = base / (".bettong-" + pin)
    try:
        if command == "investigate":
            guard_git_destination(folder)
            folder.mkdir(mode=0o700, exist_ok=True)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise _mismatch()
        parsed: dict[str, list[tuple[int, str, str]]] = {}
        for name, content in raw.items():
            csv_rows = _table(content, ",")
            if (
                not csv_rows
                or csv_rows[0].count(spec["key"]) != 1
                or csv_rows[0].count(spec["value"]) != 1
                or len(csv_rows) > 513
            ):
                raise _invalid()
            ki, vi = csv_rows[0].index(spec["key"]), csv_rows[0].index(spec["value"])
            parsed[name] = [(i, row[ki], row[vi]) for i, row in enumerate(csv_rows[1:], 2)]
            if any(len(k) > 128 or len(v) > 128 for _, k, v in parsed[name]):
                raise _invalid()

        def groups(rows: list[tuple[int, str, str]]) -> dict[str, list[tuple[int, str]]]:
            out: dict[str, list[tuple[int, str]]] = defaultdict(list)
            for i, k, v in rows:
                out[k].append((i, v))
            return dict(out)

        deadline = time.monotonic() + 120
        batch = ProofBatch(checker, environment["checker"], deadline)
        previous: dict[str, list[tuple[int, str]]] | None = None
        results: list[dict[str, Any]] = []
        for edition in editions:
            source = groups(parsed[edition["source"]])
            tables: dict[str, Any] = {}
            for kind in ("source", "proposed", "repaired"):
                rows = parsed[edition[kind]]
                current = groups(rows)
                missing = sorted(set(ids) - current.keys())
                extra = sorted(current.keys() - set(ids))
                duplicates = sorted(k for k, v in current.items() if len(v) > 1)
                unknown = sorted(
                    k
                    for k in current
                    if not k
                    or any(not v for _, v in current[k])
                    or (kind != "source" and k in source and any(not v for _, v in source[k]))
                )
                mismatch = (
                    sorted(
                        k
                        for k in set(source) & set(current)
                        if k
                        and all(v for _, v in source[k])
                        and all(v for _, v in current[k])
                        and Counter(v for _, v in source.get(k, []))
                        != Counter(v for _, v in current.get(k, []))
                    )
                    if kind != "source"
                    else []
                )
                if time.monotonic() >= deadline:
                    raise BlockedError("Time limit reached.", code="budget_exceeded")
                population = evaluate(
                    rule,
                    [(k, "1") for _, k, _ in rows],
                    [str(len(ids))],
                    checker,
                    environment["checker"],
                    batch=batch,
                )
                if time.monotonic() >= deadline:
                    raise BlockedError("Time limit reached.", code="budget_exceeded")
                tables[kind] = {
                    "missing": missing,
                    "extra": extra,
                    "duplicates": duplicates,
                    "unknown": unknown,
                    "mismatched": mismatch,
                    "changed_missing_state": sorted(
                        k
                        for k in set(source) & set(current)
                        if sum(not v for _, v in source[k]) != sum(not v for _, v in current[k])
                    ),
                    "source_only": sorted(set(source) - set(current)) if kind != "source" else [],
                    "table_only": sorted(set(current) - set(source)) if kind != "source" else [],
                    "rows": [{"row": i, "key": k, "value": v} for i, k, v in rows],
                    "population": population,
                }
            updates = (
                []
                if previous is None
                else sorted(
                    k
                    for k in set(previous) | set(source)
                    if Counter(v for _, v in previous.get(k, [])) != Counter(v for _, v in source.get(k, []))
                )
            )
            results.append({"tables": tables, "updates": updates})
            previous = source
        batch.finish()
        result = {
            "schema": "bettong.keyed-revision-evidence/1",
            "plan": pin,
            "binding": binding,
            "editions": results,
        }
        if command == "verify":
            if (
                evidence is None
                or _asset(folder / evidence, evidence) != result
                or digest_of(result) != evidence
            ):
                raise _mismatch()
            digest, mode = evidence, "replayed"
        else:
            digest, mode = _save(folder, result), "computed"
        outcomes = [table for edition in results for table in edition["tables"].values()]
        out: dict[str, Any] = {
            "schema": "bettong.keyed-revision/1",
            "plan": pin,
            "evidence": digest,
            "mode": mode,
            "restoration": "matched",
            "denied_edit": "operator statement only",
            "qualification": "pending",
            "independent_review": "pending",
            "proof_scope": "Declared population count only; key and value comparisons are not formally proved.",
            "editions": len(results),
            "tables_with_gaps": sum(
                bool(
                    t["missing"]
                    or t["extra"]
                    or t["duplicates"]
                    or t["unknown"]
                    or t["mismatched"]
                    or t["source_only"]
                    or t["table_only"]
                )
                for t in outcomes
            ),
            "proofs": sum(t["population"]["proof"] == "accepted" for t in outcomes),
            "replay": f"bettong verify --plan {pin} --evidence {digest}",
        }
        if command == "verify" and batch.claims:
            out["proof_execution"] = "fresh"
        out["roles"] = {
            kind: {
                "population_verdicts": dict(
                    Counter(e["tables"][kind]["population"]["verdict"] for e in results)
                ),
                "population_gaps": sum(
                    bool(t["missing"] or t["extra"] or t["duplicates"])
                    for t in (e["tables"][kind] for e in results)
                ),
                "value_mismatches": sum(len(e["tables"][kind]["mismatched"]) for e in results),
                "missing_state_changes": sum(
                    len(e["tables"][kind]["changed_missing_state"]) for e in results
                ),
                "unknown_values": sum(len(e["tables"][kind]["unknown"]) for e in results),
                "eligible": sum(
                    e["tables"][kind]["population"]["verdict"] in ("SAT", "UNSAT") for e in results
                ),
                "verified": sum(e["tables"][kind]["population"]["proof"] == "accepted" for e in results),
                "certificates": sum(len(e["tables"][kind]["population"]["questions"]) for e in results),
            }
            for kind in ("source", "proposed", "repaired")
        }
        if repair is not None:
            out["repair"] = {
                "bytes": "matched",
                "sha256": repair["sha256"],
                "scope": "Declared deletions and restored bytes only. Authorization and execution history require independent review.",
            }
            if details:
                out["repair"]["delete_lines"] = repair["delete_lines"]
        if details:
            out["editions"] = results
            out["denied_edit"] = spec["denied_edit"]
        return out
    except (ValueError, IndexError):
        raise BlockedError(
            "The revision or population proof was not accepted.", code="reconciliation_unverified"
        ) from None
    except OSError:
        raise _mismatch() from None


def _before(spec: dict[str, Any], inputs: dict[str, bytes]) -> dict[str, Any]:
    """Bind the intended change, protected input bytes and planned output names before execution."""
    return {
        "schema": "bettong.before-revision/1",
        "declaration": {k: v for k, v in spec.items() if k not in ("before", "repair")},
        "sources": {e["source"]: sha256_hex(inputs[e["source"]]) for e in spec["editions"]},
    }
