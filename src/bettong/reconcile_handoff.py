"""Private, reproducible investigation records. Nothing here authorizes a result."""

import json
import os
import re
import stat
from collections import Counter
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path
from typing import Any

from bettong import reconcile
from bettong.canonical import canonical_json_bytes, digest_of, loads_strict
from bettong.reconcile_guide import investigation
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
            "next_action": investigation(pin, receipt["sha256"]),
        }
    receipt = _save(pin, document)
    return plan | {
        "freeze": receipt,
        "next_action": investigation(pin, receipt["sha256"], summary=False),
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
    fresh = reconcile.run("verify", plan=plan, evidence=evidence, details=True, for_handoff=True)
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


def project_nested(job: Document) -> Document:
    """Keep operand locations and verdicts while leaving full proof payloads in verified evidence."""
    parents = []
    for parent in job["parents"]:
        units = [unit | {k: _check(unit[k]) for k in ("inequality", "balance")} for unit in parent["units"]]
        parents.append(parent | {"units": units})
    return job | {"parents": parents}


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
                job = project_nested(job | {"parents": asset["parents"]})
            except (OSError, KeyError, TypeError):
                raise reconcile._mismatch() from None
        jobs.append(job)
        remaining -= len(canonical_json_bytes(job))
        if remaining < 0:
            from bettong.errors import BlockedError

            raise BlockedError("Combined output limit reached.", code="budget_exceeded")
    return fresh | {"jobs": jobs} if "jobs" in fresh else jobs[0]


def _crosscheck(document: Document, fresh: Document) -> dict[int, list[Document]]:
    """Compare fresh results with the originals before publishing any local handoff."""
    from bettong import reconcile_crossbalance, reconcile_crosscheck

    jobs = fresh.get("jobs", [fresh])
    labels: dict[int, list[Document]] = {}
    try:
        for i, (binding, job) in enumerate(zip(document["bindings"], jobs, strict=True)):
            if digest_of(binding) != job["plan"]:
                raise reconcile._mismatch()
            folder = Path.cwd()
            if "jobs" in fresh:
                folder /= document["declaration"]["jobs"][i]["dir"]
                if folder.is_symlink() or not folder.is_dir():
                    raise reconcile._mismatch()
            if "parents" in job:
                labels[i] = reconcile_crossbalance.check(folder, binding, job)
            else:
                reconcile_crosscheck.check(folder, binding, job)
        return labels
    except (OSError, ValueError, ArithmeticError, KeyError, IndexError, TypeError):
        raise reconcile._mismatch() from None


def _observations(
    document: Document, fresh: Document, labels: dict[int, list[Document]] | None = None
) -> Document:
    """Summarize checked operands without changing any proof or population verdict."""
    from bettong.reconcile_census import _decimal
    from bettong.reconcile_crosscheck import _pinned

    entries: list[Document] = []
    omitted = 0
    remaining = 12000
    for i, (binding, job) in enumerate(zip(document["bindings"], fresh.get("jobs", [fresh]), strict=True)):
        spec = binding["spec"]
        entry: Document = {"job": i}
        if "groups" in job:
            sequences: dict[str, list[list[Any]]] = {"records": [], "reports": []}
            unknown = []
            for group, result in sorted(job["groups"].items()):
                operands = result["operands"]
                for kind in sequences:
                    sequences[kind].extend([[row[0], group, *row[1:]] for row in operands[kind]])
                if group in spec["groups"] and spec["claim"] == "sum" and result["verdict"] == "UNKNOWN":
                    records, reports = operands["records"], operands["reports"]
                    valid = all(re.fullmatch(r"-?[0-9]+", row[2]) for row in records)
                    valid = valid and len(reports) == 1 and bool(re.fullmatch(r"-?[0-9]+", reports[0][1]))
                    difference = None
                    if valid and records:
                        try:
                            difference = _signed(
                                str(sum(int(row[2]) for row in records) - int(reports[0][1]))
                            )
                        except ValueError:
                            pass
                    unknown.append(
                        {
                            "group": group,
                            "record_rows": len(records),
                            "report_rows": len(reports),
                            "difference": difference,
                            "status": "observed_only" if difference is not None else "unavailable",
                        }
                    )
            # Source locators use format-specific offsets. Order by locator,
            # then compare mapped values only. Keep locators in the evidence.
            for rows in sequences.values():
                rows.sort(key=lambda row: row[0])
            entry.update(
                {
                    "mapped_sequences_sha256": {
                        kind: digest_of([row[1:] for row in rows]) for kind, rows in sequences.items()
                    },
                    "row_totals": {kind: len(rows) for kind, rows in sequences.items()},
                    "export_match": {kind: "matched" for kind in sorted(spec.get("exports", {}))},
                    "unknown_sum_groups": unknown,
                }
            )
            if spec.get("sheets"):
                entry["validated_inline_text_rectangles"] = {
                    role: {"sheet": selection["name"], "range": selection["range"]}
                    for role, selection in spec["sheets"].items()
                }
        elif "parents" in job:
            if not labels or not labels.get(i):
                continue
            entry["parent_unit_labels"] = labels[i]
        elif "buckets" in job:
            folder = Path.cwd()
            if "jobs" in fresh:
                folder /= document["declaration"]["jobs"][i]["dir"]
            control = int(_pinned(folder, spec["control"], binding["control"], 128).strip())
            valid_metrics: list[Fraction] = []
            for row in job["rows"]:
                if not row["gaps"]:
                    valid_metrics.append(_decimal(row["metric"]))
            available = bool(valid_metrics) and len(valid_metrics) == len(job["rows"])
            entry.update(
                {
                    "rows": len(job["rows"]),
                    "rows_with_gaps": job["gaps"],
                    "row_count_minus_control": _signed(str(len(job["rows"]) - control)),
                    "control_derivation": "unverified",
                    "gap_free_metric_rows": len(valid_metrics),
                    "invalid_metrics": sum("invalid_metric" in row["gaps"] for row in job["rows"]),
                    "whole_number": all(v.denominator == 1 for v in valid_metrics) if available else None,
                    "nonnegative": all(v >= 0 for v in valid_metrics) if available else None,
                    "metric_checks": "observed_only" if available else "unavailable",
                }
            )
        else:
            continue
        size = len(canonical_json_bytes(entry))
        if size > remaining:
            omitted += 1
        else:
            entries.append(entry)
            remaining -= size
    return {
        "schema": "bettong.reconciliation-observations/1",
        "jobs": entries,
        "omitted_jobs": omitted,
        "scope": "Checked local operands only; observations are not proofs or population verdicts. No cross-job identity or independence is inferred.",
    }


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
        } | {
            "population": item["population"]["verdict"],
            "rows": item["rows"][:12],
            "remaining_rows": max(0, len(item["rows"]) - 12),
        }
    return {k: v for k, v in item.items() if k not in ("job", "plan", "evidence")}


def _exception(item: Document) -> bool:
    return (
        any(
            check.get("verdict") in ("UNSAT", "UNKNOWN", "ERROR", "TIMEOUT", "UNAVAILABLE")
            for check in _checks(item)
        )
        or bool(item.get("gaps"))
        or bool(item.get("source_row", {}).get("gaps"))
        or any(
            item.get(k)
            for k in (
                "missing",
                "extra",
                "duplicates",
                "unknown",
                "mismatched",
                "changed_missing_state",
                "source_only",
                "table_only",
            )
        )
    )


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
    indexed = list(enumerate(_findings(fresh)))
    indexed.sort(key=lambda pair: not _exception(pair[1]))
    omitted_indexes = []
    report_only: list[list[int]] = []
    exception_pages = set()
    source_rows: list[Document] = []
    row_budget = 3000
    exceptions = 0
    for rank, (i, item) in enumerate(indexed):
        for check in _checks(item):
            verdict = check["verdict"]
            counts[verdict] += 1
            if verdict in ("SAT", "UNSAT"):
                if check["proof"] != "accepted":
                    raise reconcile._mismatch()
                verified += 1
        exceptions += int(_exception(item))
        excerpt = _excerpt(item)
        if not excerpt:
            # Keep original report ranges and expose bounded, numbered census rows separately.
            row = {"index": i, "job": item["job"], **item["source_row"]}
            cost = len(_display(row)) + 2
            if cost <= row_budget:
                source_rows.append(row)
                row_budget -= cost
            if report_only and i == report_only[-1][1] + 1:
                report_only[-1][1] = i
            else:
                report_only.append([i, i])
            continue
        entry = {"index": i, "job": item["job"], **excerpt}
        size = len(_display(entry)) + 2
        if size > remaining:
            omitted += 1
            omitted_indexes.append(i)
            if _exception(item):
                exception_pages.add((rank // 10) * 10)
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
        "report_only_ranges": report_only,
        **({"source_rows": source_rows} if report_only else {}),
        "exception_count": exceptions,
        "omitted_ordinals": sorted(omitted_indexes),
        "omitted_exception_pages": [{"offset": offset, "limit": 10} for offset in sorted(exception_pages)],
        "scope": "Cite report digest and [index]. Table operands begin with source ordinal. Difference is observed minus reported. Valid census rows in report. Append --finding N to replay for one indexed finding.",
        "lookup": fresh["replay"] + " --finding N" if "replay" in fresh else None,
    }


def report(
    document: Document,
    fresh: Document,
    *,
    required_freeze: str | None = None,
    scope: Document | None = None,
) -> Document:
    """Publish a bounded plaintext companion after successful replay of the entire investigation."""
    pin = fresh["plan"]
    if document["plan"] != pin or fresh["mode"] != "replayed":
        raise reconcile._mismatch()
    labels = _crosscheck(document, fresh)
    try:
        observations = _observations(document, fresh, labels)
    except (ValueError, KeyError, TypeError, IndexError, OSError, ArithmeticError):
        raise reconcile._mismatch() from None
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
    lines.append("Observations " + _display(observations))
    if scope is not None:
        lines.extend(
            [
                "Declared authorization and population scope " + _display(scope["population"]),
                "Private scope digest " + scope["policy"],
                "Assignment, membership and finding coverage " + _display(scope["links"]),
            ]
        )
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
        if scope is not None:
            request = scope["jobs"][j]
            lines.append(
                "Question and authorization "
                + _display(
                    {
                        k: request[k]
                        for k in ("id", "authority", "selection", "units", "interpretation", "edition")
                    }
                )
            )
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
        if binding["spec"].get("profile") == "threshold-census":
            lines.append(
                "The supplied count alone establishes neither independent derivation nor upstream completeness."
            )
        if binding["spec"].get("profile") == "nested-balance":
            mapping = binding["spec"]["mapping"]
            if "unit_field" in mapping:
                lines.append("Parent units are checked only when present.")
            lines.append(
                "Selected items require explicit units."
                if "item_unit_field" in mapping
                else "Item units are assumed from the declared basis. Arithmetic cannot establish them."
            )
    lines.extend(
        [
            "",
            "Findings in replay order",
            "Table differences are observed minus reported. Nested checks use end minus start and end plus terms minus start.",
        ]
    )
    total = 0
    entries = []
    counts: Counter[str] = Counter()
    accepted = 0
    for i, item in enumerate(_findings(fresh)):
        for check in _checks(item):
            counts[check["verdict"]] += 1
            if check["verdict"] in ("SAT", "UNSAT"):
                if check["proof"] != "accepted":
                    raise reconcile._mismatch()
                accepted += 1
        entries.append(
            {
                "job": item["job"],
                "plan": item["plan"],
                "evidence": item["evidence"],
                "exception": _exception(item),
            }
        )
        j = item.pop("job")
        item.pop("plan")
        item.pop("evidence")
        lines.append(f"[{i}] Job {j}  " + _label(item))
        lines.append("    " + _display(item))
        total += 1
    if not accepted:
        lines[2] = "Local source reconstruction complete. No decisive checks required proof replay."
    lines.insert(
        2,
        f"Coverage  {len(jobs)} jobs  {total} numbered findings  {accepted} formally verified decisive checks",
    )
    lines.insert(3, "Outcomes  " + _display(dict(counts)))
    if required_freeze is not None:
        check_freeze(document, required_freeze)
    payload = ("\n".join(lines) + "\n").encode()
    report_receipt = _save(pin, payload)
    offset = 0
    finding_index = 0
    for line in lines:
        raw = (line + "\n").encode()
        if line.startswith("    ") and finding_index < len(entries):
            finding_bytes = raw[4:-1]
            entries[finding_index].update(
                {
                    "offset": offset + 4,
                    "length": len(finding_bytes),
                    "sha256": reconcile.sha256_hex(finding_bytes),
                }
            )
            finding_index += 1
        offset += len(raw)
    if finding_index != total:
        raise reconcile._mismatch()
    index_receipt = _save(
        pin,
        {
            "schema": "bettong.reconciliation-index/1",
            "plan": pin,
            "evidence": fresh["evidence"],
            "report": report_receipt["sha256"],
            "entries": entries,
        },
    )
    return {
        **({"freeze_checked": "before and after calculation"} if required_freeze is not None else {}),
        "local_crosscheck": "matched",
        "observations": observations,
        "report": report_receipt,
        "index": index_receipt,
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
