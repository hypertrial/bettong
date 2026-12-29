"""Private, reproducible investigation records. Nothing here authorizes a result."""

import json
import os
import re
import stat
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from bettong import reconcile
from bettong.canonical import canonical_json_bytes, digest_of, loads_strict
from bettong.store import guard_git_destination

type Document = dict[str, Any]


def _save(pin: str, data: Document | bytes) -> Document:
    root = Path.cwd() / (".bettong-" + pin)
    guard_git_destination(root)
    try:
        root.mkdir(mode=0o700, exist_ok=True)
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise reconcile._mismatch()
        digest = reconcile._save(root, data)
        name = f"raw/{digest}" if isinstance(data, bytes) else f"assets/{digest}.json"
        return {"sha256": digest, "path": f"{root.name}/{digest}/{name}"}
    except OSError:
        raise reconcile._mismatch() from None


def _resolve(details: bool) -> tuple[Document, Document]:
    bindings: list[Document] = []
    plan = reconcile.run("plan", details=details, bindings=bindings)
    declaration = bindings.pop(0)
    pins = [job["plan"] for job in plan.get("jobs", [plan])]
    if [digest_of(b) for b in bindings] != pins:
        raise reconcile._mismatch()
    return plan, {
        "schema": "bettong.reconciliation-freeze/1",
        "plan": plan["plan"],
        "declaration": declaration,
        "bindings": bindings,
    }


def freeze(details: bool, *, summary: bool = False) -> Document:
    """Save unchanged full bindings, optionally returning just the externally required pins."""
    if details and summary:
        raise reconcile._invalid()
    plan, document = _resolve(details)
    pin = plan["plan"]
    if summary:
        jobs = plan.get("jobs", [plan])
        receipt = _save(pin, document)
        return {
            "schema": "bettong.plan-receipt/1",
            "plan": pin,
            "freeze": receipt,
            "jobs_total": len(jobs),
            **({"jobs": [{"plan": job["plan"]} for job in jobs]} if "jobs" in plan else {}),
            "scope": "Full bindings and input hashes in freeze. Pin both digests externally before outcomes.",
            "next_action": f"bettong investigate --plan {pin} --frozen {receipt['sha256']} --verify --handoff --summary",
        }
    return plan | {
        "freeze": _save(pin, document),
        "next_action": f"bettong investigate --plan {pin} --verify --handoff",
    }


def record(plan: str) -> Document:
    """Resolve the actual bindings before execution. Never use a receipt to supply a pin."""
    resolved, document = _resolve(False)
    if resolved["plan"] != plan:
        raise reconcile._mismatch()
    return document


def check_freeze(document: Document, expected: str) -> Document:
    """Validate a previously saved, externally pinned record. Never create or repair it."""
    from bettong.errors import BettongError

    if digest_of(document) != expected:
        raise reconcile._mismatch()
    folder = Path.cwd() / (".bettong-" + document["plan"])
    path = folder / expected / "assets" / (expected + ".json")
    try:
        for directory in (folder, folder / expected, path.parent):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise reconcile._mismatch()
        info = path.lstat()
        if (
            info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
            or not stat.S_ISREG(info.st_mode)
        ):
            raise reconcile._mismatch()
        if reconcile._asset(folder / expected, expected) != document:
            raise reconcile._mismatch()
    except (OSError, BettongError):
        raise reconcile._mismatch() from None
    return {"path": str(path.relative_to(Path.cwd())), "sha256": expected}


def _check(check: Document) -> Document:
    return {k: check[k] for k in ("verdict", "proof", "difference", "reason") if k in check}


def _items(job: Document) -> Iterator[Document]:
    if "groups" in job:
        for group, result in sorted(job["groups"].items()):
            yield {"group": group, **result}
    elif "parents" in job:
        for parent in job["parents"]:
            if parent["gaps"] or not parent["units"]:
                yield {"parent": parent["locator"], "gaps": parent["gaps"]}
            for unit in parent["units"]:
                yield unit | {k: _check(unit[k]) for k in ("inequality", "balance")}
    elif "buckets" in job:
        yield {
            k: job[k]
            for k in ("population", "count", "sum", "gaps", "total_sum_proof", "partition_count_proof")
        }
        for name, bucket in sorted(job["buckets"].items()):
            yield {"bucket": name, **bucket}
        for row in job["rows"]:
            yield {"source_row": row}
    elif "editions" in job:
        for index, edition in enumerate(job["editions"]):
            for role in ("source", "proposed", "repaired"):
                table = edition["tables"][role]
                yield table | {"edition": index, "role": role, "population": _check(table["population"])}
            yield {"edition": index, "updates": edition["updates"]}
    else:
        raise reconcile._mismatch()


def _findings(fresh: Document) -> Iterator[Document]:
    for j, job in enumerate(fresh.get("jobs", [fresh])):
        if (
            job["mode"] != "replayed"
            or job["independent_review"] != "pending"
            or job["qualification"] != "pending"
        ):
            raise reconcile._mismatch()
        for item in _items(job):
            yield item | {"job": j, "plan": job["plan"], "evidence": job["evidence"]}


def finding(plan: str, evidence: str, selector: str) -> Document:
    if not re.fullmatch("0|[1-9][0-9]{0,5}", selector):
        raise reconcile._invalid()
    fresh = reconcile.run("verify", plan=plan, evidence=evidence, details=True)
    if any(job["schema"] == "bettong.nested-balance-batch/1" for job in fresh.get("jobs", [fresh])):
        fresh = with_operands(record(plan), fresh)
    for i, item in enumerate(_findings(fresh)):
        if i == int(selector):
            return {
                "schema": "bettong.reconciliation-finding/1",
                "plan": plan,
                "evidence": evidence,
                "index": i,
                "finding": item,
                "mode": "replayed",
                "independent_review": "pending",
                "qualification": "pending",
            }
    raise reconcile._invalid()


def _display(value: Any) -> str:
    # One physical line per value, even for control characters in untrusted source data.
    return json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False)


def _signed(value: str | None) -> str:
    """Format the exact difference without rounding or converting it to a float."""
    if value is None:
        return "unresolved"
    return value if value.startswith("-") or value == "0" else "+" + value


def _label(item: Document) -> str:
    """Render each result with direction, limitations and a link to its exact operands."""
    if "verdict" in item:
        label = f"Group {_display(item['group'])}  {item['verdict']}"
        if item.get("difference") is None:
            return f"{label}  {_display(item.get('reason'))}"
        return (
            f"{label}  observed {_display(item['recomputed'])} vs reported {_display(item['reported'])}"
            f"  difference {_signed(item['difference'])}"
        )
    if "inequality" in item:
        order, balance = item["inequality"], item["balance"]
        return (
            f"Group {_display(item['group'])} at {_display(item['locator'])}"
            f"  ordering {order['verdict']} ({_signed(order['difference'])})"
            f"  balance {balance['verdict']}"
            + (f" ({_signed(balance['difference'])})" if balance["difference"] is not None else "")
        )
    if "role" in item:
        return (
            f"Edition {item['edition']}  {item['role']}  population {item['population']['verdict']}"
            f"  missing {len(item['missing'])}  duplicate keys {len(item['duplicates'])}"
            f"  unknown values {len(item['unknown'])}  mismatches {len(item['mismatched'])}"
        )
    if "updates" in item:
        return f"Edition {item['edition']}  source updates {_display(item['updates'])}"
    if "source_row" in item:
        return f"Source row {item['source_row']['row']}  gaps {_display(item['source_row']['gaps'])}"
    if "bucket" in item:
        return (
            f"Category {_display(item['bucket'])}  count {_display(item['count'])} ({item['count_proof']['verdict']})"
            f"  sum {_display(item['sum'])} ({item['sum_proof']['verdict']})"
        )
    if "population" in item:
        return (
            f"Population {item['population']['verdict']}  count {_display(item['count'])}"
            f"  sum {_display(item['sum'])}  partition {item['partition_count_proof']['verdict']}"
        )
    return "Parent coverage"


def with_operands(document: Document, fresh: Document) -> Document:
    """Recover exact item locators from batch evidence already matched by fresh replay."""
    from bettong.reconcile_balance import _batch_parent

    jobs = []
    remaining = reconcile._MAX_ASSET
    for i, job in enumerate(fresh.get("jobs", [fresh])):
        if job["schema"] == "bettong.nested-balance-batch/1":
            base = Path.cwd()
            if "jobs" in fresh:
                base /= document["declaration"]["jobs"][i]["dir"]
            root = base / (".bettong-" + job["plan"])
            evidence = job["evidence"]
            try:
                if base.is_symlink() or root.is_symlink():
                    raise reconcile._mismatch()
                asset = reconcile._asset(root / evidence, evidence)
                if (
                    asset["plan"] != job["plan"]
                    or asset["binding"] != document["bindings"][i]
                    or [_batch_parent(p) for p in asset["parents"]] != job["parents"]
                ):
                    raise reconcile._mismatch()
                # Keep proof certificates in the sealed asset. The response budget
                # covers the projected operands, locators, gaps and checked outcomes.
                parents = []
                for parent in asset["parents"]:
                    units = [
                        unit | {k: _check(unit[k]) for k in ("inequality", "balance")}
                        for unit in parent["units"]
                    ]
                    parents.append(parent | {"units": units})
                job = job | {"parents": parents}
            except (OSError, KeyError, TypeError):
                raise reconcile._mismatch() from None
        jobs.append(job)
        remaining -= len(canonical_json_bytes(job))
        if remaining < 0:
            from bettong.errors import BlockedError

            raise BlockedError("Combined output limit reached.", code="budget_exceeded")
    return fresh | {"jobs": jobs} if "jobs" in fresh else jobs[0]


def _crosscheck(document: Document, fresh: Document) -> None:
    """Compare fresh results with the originals before publishing any local handoff."""
    from bettong import reconcile_crossbalance, reconcile_crosscheck

    jobs = fresh.get("jobs", [fresh])
    try:
        for i, (binding, job) in enumerate(zip(document["bindings"], jobs, strict=True)):
            if digest_of(binding) != job["plan"]:
                raise reconcile._mismatch()
            folder = Path.cwd()
            if "jobs" in fresh:
                folder /= document["declaration"]["jobs"][i]["dir"]
                if folder.is_symlink() or not folder.is_dir():
                    raise reconcile._mismatch()
            module = reconcile_crossbalance if "parents" in job else reconcile_crosscheck
            module.check(folder, binding, job)
    except (OSError, ValueError, ArithmeticError, KeyError, IndexError, TypeError):
        raise reconcile._mismatch() from None


def _checks(item: Document) -> Iterator[Document]:
    if "verdict" in item:
        yield item
    for name in (
        "population",
        "inequality",
        "balance",
        "count_proof",
        "sum_proof",
        "partition_count_proof",
        "total_sum_proof",
    ):
        if name in item:
            yield item[name]


def _excerpt(item: Document) -> Document:
    """Keep actionable discrepancies and locations. Full records stay in the report."""
    if "inequality" in item:
        return {
            "group": item["group"],
            "locator": item["locator"],
            "end-start": [item["inequality"]["verdict"], item["inequality"]["difference"]],
            "end+terms-start": [item["balance"]["verdict"], item["balance"]["difference"]],
            "gaps": sorted({gap["reason"] for gap in item["gaps"]}),
            **(
                {
                    "start": [x["value"] for x in item["start"]],
                    "end": [x["value"] for x in item["end"]],
                    "terms": [[x["id"], x["value"]] for x in item["terms"]],
                }
                if "start" in item
                else {}
            ),
        }
    if "source_row" in item:
        row = item["source_row"]
        return {"row": row["row"], "gaps": row["gaps"]} if row["gaps"] else {}
    if "verdict" in item:
        return {
            k: item[k]
            for k in (
                "group",
                "verdict",
                "difference",
                "recomputed",
                "reported",
                "reason",
                "missing",
                "extra",
                "duplicates",
            )
            if k in item and item[k] not in ([], None, "")
        } | ({"operands": item["operands"]} if "operands" in item else {})
    if "role" in item:
        return {
            k: v
            for k, v in item.items()
            if k not in ("rows", "population", "plan", "evidence", "job") and v != []
        } | {"population": item["population"]["verdict"]}
    return {k: v for k, v in item.items() if k not in ("job", "plan", "evidence")}


def summary(fresh: Document) -> Document:
    """Count every outcome even if the bounded private preview overflows."""
    counts: Counter[str] = Counter()
    verified = omitted = 0
    preview = []
    remaining = 12000
    jobs = fresh.get("jobs", [fresh])
    for i, job in enumerate(jobs):
        if "restoration" in job:
            preview.append(
                {
                    "job": i,
                    "restoration": job["restoration"],
                    "repair": job.get("repair", {}).get("bytes", "undeclared"),
                    "scope": "Proofs cover population counts only. Review authorization and execution history separately.",
                }
            )
    for i, item in enumerate(_findings(fresh)):
        for check in _checks(item):
            verdict = check["verdict"]
            counts[verdict] += 1
            if verdict in ("SAT", "UNSAT"):
                if check["proof"] != "accepted":
                    raise reconcile._mismatch()
                verified += 1
        excerpt = _excerpt(item)
        if not excerpt:
            continue
        entry = {"index": i, "job": item["job"], **excerpt}
        size = len(_display(entry)) + 2
        if size > remaining:
            omitted += 1
            continue
        remaining -= size
        preview.append(entry)
    return {
        "schema": "bettong.reconciliation-summary/1",
        "plan": fresh["plan"],
        "evidence": fresh["evidence"],
        "jobs_total": len(jobs),
        **(
            {"jobs": [{"plan": j["plan"], "evidence": j["evidence"]} for j in jobs]}
            if "jobs" in fresh
            else {}
        ),
        "verdicts": dict(counts),
        "verified": verified,
        "preview": preview,
        "omitted_entries": omitted,
        "scope": "Cite report digest and [index]. Table operands begin with source ordinal. Difference is observed minus reported. Valid census rows in report. Append --finding N to replay for one indexed finding.",
        "lookup": fresh["replay"] + " --finding N" if "replay" in fresh else None,
    }


def report(document: Document, fresh: Document, *, required_freeze: str | None = None) -> Document:
    """Publish a bounded plaintext companion after successful replay of the entire investigation."""
    pin = fresh["plan"]
    if document["plan"] != pin or fresh["mode"] != "replayed":
        raise reconcile._mismatch()
    _crosscheck(document, fresh)
    if required_freeze is None:
        frozen = _save(pin, document)
    else:
        if record(pin) != document:
            raise reconcile._mismatch()
        frozen = check_freeze(document, required_freeze)
    lines = [
        "Bettong private investigation | Fresh local replay complete",
        "Independent review pending. Qualification pending.",
        "First investigation, fresh local proof replay and source reconstruction complete.",
        "Local source cross-check complete. This cannot authenticate the declaration or replace independent reconstruction.",
        "Existing freeze matched before calculation and after replay."
        if required_freeze is not None
        else "Bindings recorded. Pre-run freeze timing was not verified.",
        "Scope is limited to the declared files and populations. No claim about omitted external data.",
        f"Plan {pin}",
        f"Evidence {fresh['evidence']}",
        f"Freeze {frozen['sha256']}",
        f"Replay from the original directory with {fresh['replay']}",
        "For one numbered finding append --finding N to the replay command. Indexes start at zero.",
        "SAT supports the declared relation. UNSAT refutes it. UNKNOWN is unresolved.",
        "Check source authenticity, intended populations, mappings and execution history independently.",
        "Preserve the originals and both pins. Challenge the assumptions and replay every eligible proof.",
    ]
    jobs = fresh.get("jobs", [fresh])
    for j, (binding, job) in enumerate(zip(document["bindings"], jobs, strict=True)):
        if digest_of(binding) != job["plan"]:
            raise reconcile._mismatch()
        summary = {
            k: v
            for k, v in job.items()
            if k
            in (
                "scope",
                "proof_scope",
                "proof",
                "proofs",
                "roles",
                "restoration",
                "denied_edit",
                "repair",
                "verdicts",
                "locators",
                "gaps",
                "tables_with_gaps",
                "units",
                "count",
                "sum",
            )
        }
        folder = document["declaration"]["jobs"][j]["dir"] if "jobs" in fresh else "."
        lines.extend(
            [
                "",
                f"Job {j} in {_display(folder)}",
                f"Plan {job['plan']}",
                f"Evidence {job['evidence']}",
                "Full evidence "
                + _display(
                    f"{folder}/.bettong-{job['plan']}/{job['evidence']}/assets/{job['evidence']}.json"
                ),
                "Declared rules and files " + _display(binding["spec"]),
                "Input digests "
                + _display(
                    {
                        k: binding[k]
                        for k in ("source", "sources", "control", "exports", "restored", "original")
                        if k in binding
                    }
                ),
                "Scope and checks " + _display(summary),
            ]
        )
    lines.extend(
        [
            "",
            "Findings in replay order",
            "Table differences are observed minus reported. Nested checks use end minus start and end plus terms minus start.",
        ]
    )
    total = 0
    counts: Counter[str] = Counter()
    accepted = 0
    for i, item in enumerate(_findings(fresh)):
        for check in _checks(item):
            counts[check["verdict"]] += 1
            if check["verdict"] in ("SAT", "UNSAT"):
                if check["proof"] != "accepted":
                    raise reconcile._mismatch()
                accepted += 1
        j = item.pop("job")
        item.pop("plan")
        item.pop("evidence")
        lines.append(f"[{i}] Job {j}  " + _label(item))
        lines.append("    " + _display(item))
        total += 1
    lines.insert(
        2,
        f"Coverage  {len(jobs)} jobs  {total} numbered findings  {accepted} formally verified decisive checks",
    )
    lines.insert(3, "Outcomes  " + _display(dict(counts)))
    if required_freeze is not None:
        check_freeze(document, required_freeze)
    return {
        **({"freeze_checked": "before and after calculation"} if required_freeze is not None else {}),
        "local_crosscheck": "matched",
        "report": _save(pin, ("\n".join(lines) + "\n").encode()),
        "findings": total,
        "freeze": frozen,
    }


def before_revision() -> Document:
    from bettong import reconcile_revision

    spec = loads_strict(reconcile._read(Path.cwd() / "reconcile.json", 65536))
    if not isinstance(spec, dict):
        raise reconcile._invalid()
    document = reconcile_revision.run(
        "before",
        plan=None,
        evidence=None,
        details=False,
        checkpoint_only=False,
        resume=None,
        retry=None,
        directory=None,
        case=(Path.cwd(), spec),
    )
    before = digest_of(document)
    return {
        "schema": "bettong.before-revision/1",
        "before": before,
        "freeze": _save(before, document),
        "next_action": "Retain this pin externally. After the authorized disposable run and restoration, add before and any repair to the declaration and run bettong plan --freeze.",
    }
