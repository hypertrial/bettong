"""Ordered investigations under a single externally retained plan and evidence pin."""

import os
import re
import stat
from pathlib import Path
from typing import Any

from bettong import reconcile
from bettong.canonical import canonical_json_bytes, digest_of, loads_strict
from bettong.errors import BlockedError
from bettong.store import guard_git_destination

type Document = dict[str, Any]


def _jobs(manifest: Document) -> list[tuple[str, Document]]:
    jobs = manifest.get("jobs")
    shared = manifest.get("shared", {})
    if (
        manifest.keys() - {"profile", "jobs", "shared"}
        or not isinstance(jobs, list)
        or not 1 <= len(jobs) <= 8
        or not isinstance(shared, dict)
    ):
        raise reconcile._invalid()
    expanded = []
    directories: set[str] = set()
    used: set[str] = set()
    for entry in jobs:
        if not isinstance(entry, dict) or entry.keys() - {"dir", "use", "spec"}:
            raise reconcile._invalid()
        folder, spec = entry.get("dir"), entry.get("spec")
        if not isinstance(folder, str) or folder.casefold() in directories or not isinstance(spec, dict):
            raise reconcile._invalid()
        directories.add(folder.casefold())
        if "use" in entry:
            key = entry["use"]
            if (
                not isinstance(key, str)
                or not isinstance(shared.get(key), dict)
                or shared[key].keys() & spec.keys()
            ):
                raise reconcile._invalid()
            used.add(key)
            spec = shared[key] | spec
        if len(canonical_json_bytes(spec)) > 65536:
            raise reconcile._invalid()
        expanded.append((folder, spec))
    if used != shared.keys():
        raise reconcile._invalid()
    return expanded


def suite(
    manifest: Document,
    command: str,
    plan: str | None,
    evidence: str | None,
    details: bool,
    bindings: list[Document] | None = None,
    *,
    for_handoff: bool = False,
) -> Document:
    """Preflight every job before outcomes. Publish a receipt only for a complete ordered set."""
    if command not in ("plan", "investigate", "verify"):
        raise reconcile._invalid()
    jobs = _jobs(manifest)
    plans = [reconcile.run("plan", job=job, bindings=bindings) for job in jobs]
    for item in plans:
        item.pop("next_action", None)
    pins = [item["plan"] for item in plans]
    pin = digest_of({"schema": "bettong.suite-plan/1", "manifest": manifest, "plans": pins})
    if command == "plan":
        return {
            "schema": "bettong.suite-plan/1",
            "plan": pin,
            "jobs": plans
            if details
            else [{"plan": p["plan"], "profile": p["schema"], "scope": p["proof_scope"]} for p in plans],
            "selection": "every eligible claim",
            "sampling": "all",
            "solver_required": False,
            "limits": {"jobs": 8, "asset_bytes": reconcile._MAX_ASSET, "calculation_seconds_per_job": 120},
            "next_action": f"bettong investigate --plan {pin} --verify",
        }
    if plan != pin:
        raise reconcile._mismatch()
    root = Path.cwd() / (".bettong-" + pin)
    try:
        if command == "investigate":
            guard_git_destination(root)
            root.mkdir(mode=0o700, exist_ok=True)
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise reconcile._mismatch()
        previous: list[Any] = [None] * len(jobs)
        if evidence is not None:
            if not re.fullmatch("[0-9a-f]{64}", evidence) or not (root / evidence).is_dir():
                raise reconcile._mismatch()
            old = reconcile._asset(root / evidence, evidence)
            previous = old.get("evidence", [])
            if (
                old.get("plan") != pin
                or old.get("plans") != pins
                or not isinstance(previous, list)
                or len(previous) != len(jobs)
                or not all(isinstance(item, str) for item in previous)
            ):
                raise reconcile._mismatch()
        results = []
        size = 0
        for job, child, prior in zip(jobs, pins, previous, strict=True):
            result = reconcile.run(
                command, job=job, plan=child, evidence=prior, details=details, for_handoff=for_handoff
            )
            result.pop("replay", None)
            result.pop("next_action", None)
            size += len(canonical_json_bytes(result))
            if size > reconcile._MAX_ASSET:
                raise BlockedError("Combined output limit reached.", code="budget_exceeded")
            results.append(result)
        if digest_of(loads_strict(reconcile._read(Path.cwd() / "reconcile.json", 65536))) != digest_of(
            manifest
        ):
            raise reconcile._mismatch()
        receipt = {
            "schema": "bettong.suite-evidence/1",
            "plan": pin,
            "plans": pins,
            "evidence": [r["evidence"] for r in results],
        }
        if evidence is None:
            evidence = reconcile._save(root, receipt)
        elif digest_of(receipt) != evidence:
            raise reconcile._mismatch()
        return {
            "schema": "bettong.suite/1",
            "plan": pin,
            "evidence": evidence,
            "jobs": results,
            **(
                {
                    "proof_execution": "fresh"
                    if any(job.get("proof_execution") == "fresh" for job in results)
                    else "no_decisive_checks"
                }
                if command == "verify"
                else {}
            ),
            "mode": "replayed" if command == "verify" else "computed",
            "qualification": "pending",
            "independent_review": "pending",
            "replay": f"bettong verify --plan {pin} --evidence {evidence}",
        }
    except OSError:
        raise reconcile._mismatch() from None


def _brief(result: Document) -> Document:
    """Select findings from a fresh replay. Keep the full proof payload in the private store."""
    out = {
        k: v
        for k, v in result.items()
        if k
        in (
            "schema",
            "plan",
            "evidence",
            "verdicts",
            "gaps",
            "proof",
            "proofs",
            "roles",
            "units",
            "count",
            "sum",
            "scope",
            "proof_scope",
            "repair",
            "restoration",
            "tables_with_gaps",
            "denied_edit",
            "checkpoint",
        )
    }
    out["profile"] = result["schema"]
    out["schema"] = "bettong.reconciliation-handoff/1"
    if "jobs" in result:
        out["jobs"] = [_brief(job) for job in result["jobs"]]
    if "groups" in result:
        out["groups"] = {
            group: {
                k: v
                for k, v in row.items()
                if k
                in (
                    "verdict",
                    "difference",
                    "recomputed",
                    "reported",
                    "reason",
                    "missing",
                    "extra",
                    "duplicates",
                )
            }
            for group, row in result["groups"].items()
        }
    if isinstance(result.get("parents"), list):
        out["parents"] = [
            {
                "locator": p["locator"],
                "gaps": p["gaps"],
                "units": [
                    {
                        "locator": u["locator"],
                        "group": u["group"],
                        "gaps": u["gaps"],
                        **{k: [u[k]["verdict"], u[k]["difference"]] for k in ("inequality", "balance")},
                    }
                    for u in p["units"]
                ],
            }
            for p in result["parents"]
        ]
    if isinstance(result.get("editions"), int):
        out["editions"] = result["editions"]
    if isinstance(result.get("editions"), list):
        out["editions"] = [
            {
                "updates": e["updates"],
                "tables": {
                    name: {k: v for k, v in table.items() if k not in ("population", "rows") and v}
                    | {
                        "population": {
                            key: table["population"][key] for key in ("verdict", "reason", "proof")
                        }
                    }
                    for name, table in e["tables"].items()
                },
            }
            for e in result["editions"]
        ]
    if "buckets" in result:
        out["population"] = result["population"]
        out["buckets"] = {
            name: {k: entry[k] for k in ("count", "sum")} for name, entry in result["buckets"].items()
        }
        proofs = [result[k] for k in ("population", "total_sum_proof", "partition_count_proof")]
        proofs.extend(entry[k] for entry in result["buckets"].values() for k in ("count_proof", "sum_proof"))
        out["checks"] = [[p["verdict"], p["proof"], p["reason"]] for p in proofs]
        if "rows" in result:
            out["invalid_rows"] = [r for r in result["rows"] if r["gaps"]]
    return out


def investigate_verified(
    plan: str, details: bool, *, handoff: bool = False, summary: bool = False, frozen: str | None = None
) -> Document:
    """Replay from original inputs, pinned installation and stored evidence. No retries or qualification."""
    from bettong import reconcile_handoff

    if (summary and (not handoff or details)) or (frozen is not None and not handoff):
        raise reconcile._invalid()
    record = reconcile_handoff.record(plan) if handoff else None
    if frozen is not None and record is not None:
        reconcile_handoff.check_freeze(record, frozen)
    first = reconcile.run("investigate", plan=plan)
    fresh = reconcile.run(
        "verify", plan=plan, evidence=first["evidence"], details=details or handoff, for_handoff=True
    )
    if fresh["mode"] != "replayed" or fresh["plan"] != plan or fresh["evidence"] != first["evidence"]:
        raise reconcile._mismatch()
    result = _brief(fresh if details or not handoff else first)
    if record is not None:
        fresh = reconcile_handoff.with_operands(record, fresh)
        if summary:
            result = reconcile_handoff.summary(fresh)
        report = (
            reconcile_handoff.report(record, fresh)
            if frozen is None
            else reconcile_handoff.report(record, fresh, required_freeze=frozen)
        )
        # The manual handoff returns private artifact references. Only the
        # authorized workflow exposes the descriptive observations inline.
        result.update({k: v for k, v in report.items() if k != "observations"})
    return result | {
        "mode": "replayed",
        "proof_execution": fresh.get("proof_execution", "no_decisive_checks"),
        "replay": fresh["replay"],
        "qualification": "pending",
        "independent_review": "pending",
        "handoff": "First run and fresh replay complete. Retain pins and inputs. Independent reviewer must reconstruct population, operands and mappings, challenge assumptions and replay all proofs.",
    }
