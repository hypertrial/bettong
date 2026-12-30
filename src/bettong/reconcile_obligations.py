"""Bind pre-outcome scope to every job and account for each finding after replay."""

import copy
from datetime import datetime
from pathlib import Path
from typing import Any

from bettong import reconcile, reconcile_handoff
from bettong.canonical import digest_of, sha256_hex
from bettong.errors import BlockedError

type Document = dict[str, Any]


def _require(ok: bool) -> None:
    if not ok:
        raise BlockedError(
            "Unresolved population, authority, units or edition.",
            code="scope_required",
            next_action="Supply the independent scope record before calculation.",
        )


def _text(x: Any) -> bool:
    return type(x) is str and x.isprintable() and bool(x.strip()) and len(x) <= 1024


def _population(binding: Document, base: Path) -> list[str]:
    spec = binding["spec"]

    def bound(name: str, pin: str) -> bytes:
        raw = reconcile._read(base / name, reconcile._MAX_FILE)
        _require(sha256_hex(raw) == pin)
        return raw

    if "ids" in spec:
        # The host must refuse a mixed file before any child can calculate or expose operands.
        allowed = set(spec["ids"])
        if spec.get("profile") == "keyed-revision":
            for name, pin in binding["sources"].items():
                rows = reconcile._table(bound(name, pin), ",")
                _require(bool(rows) and rows[0].count(spec["key"]) == 1)
                column = rows[0].index(spec["key"])
                _require(all(row[column] in allowed for row in rows[1:]))
        else:
            inputs = {
                k: reconcile._content(spec, k, bound(spec[k], pin)) for k, pin in binding["sources"].items()
            }
            exports = {k: bound(spec["exports"][k]["file"], pin) for k, pin in binding["exports"].items()}
            groups = reconcile._project(spec, inputs, exports)
            _require(set(groups) == set(spec["groups"]))
            _require(all(row[1] in allowed for group in groups.values() for row in group["records"]))
        return list(spec["ids"])
    if "parents" in spec:
        from bettong import reconcile_balance as balance

        try:
            if isinstance(binding["source"], list):
                root = [balance._decode(bound(x["name"], x["sha256"])) for x in binding["source"]]
            else:
                root = balance._decode(bound(spec["source"], binding["source"]))
            mapping = spec["mapping"]
            for parent in spec["parents"]:
                allowed = set(parent["groups"])
                scope = balance._get(root, parent["path"] + mapping.get("parent_path", []))
                _require(isinstance(scope, dict))

                def sequence(obj: Document, key: str) -> list[Document]:
                    entries = obj.get(mapping[key], [])
                    _require(isinstance(entries, list) and all(isinstance(item, dict) for item in entries))
                    return list(entries)

                def check_id(item: Document, key: str, allowed: set[str] = allowed) -> None:
                    value = item.get(mapping[key])
                    _require(type(value) is str and value in allowed)

                for group in sequence(scope, "groups"):
                    check_id(group, "group_id")
                for period in sequence(scope, "periods"):
                    for category, items in (("milestones", "milestone_items"), ("terms", "term_items")):
                        for line in sequence(period, category):
                            for item in sequence(line, items):
                                check_id(item, "item_group")
        except (ValueError, TypeError, RecursionError):
            raise reconcile._invalid() from None
        return sorted({g for p in spec["parents"] for g in p["groups"]})
    _require(spec.get("profile") == "threshold-census")
    raw = reconcile._read(base / spec["source"], reconcile._MAX_FILE)
    _require(sha256_hex(raw) == binding["source"])
    rows = reconcile._table(raw, ",")
    _require(bool(rows) and rows[0].count(spec["id"]) == 1)
    column = rows[0].index(spec["id"])
    identities = [row[column] for row in rows[1:]]
    _require(reconcile._names(identities, 256))
    return identities


def decisions(policy: Document, declaration: Document) -> Document:
    """Check the supplied decision record only. Do not inspect source files or authorize work."""
    from bettong import reconcile_balance, reconcile_declaration, reconcile_suite

    reconcile_declaration.validate(declaration)
    specs = (
        [child for _, child in reconcile_suite._jobs(declaration)]
        if declaration.get("profile") == "suite"
        else [declaration]
    )
    jobs = policy.get("jobs", [])
    _require(
        set(policy) == {"schema", "declaration", "jobs"}
        and policy["schema"] == "bettong.scope/1"
        and policy["declaration"] == digest_of(declaration)
        and isinstance(jobs, list)
        and 0 < len(jobs) == len(specs) <= 8
    )
    job_ids = [j.get("id") for j in jobs if isinstance(j, dict)]
    summaries = []
    waiting = False
    for index, job in enumerate(jobs):
        _require(isinstance(job, dict))
        spec = specs[index]
        if spec.get("profile") == "nested-balance":
            spec = reconcile_balance._config(copy.deepcopy(spec), reconcile._invalid, structure=False)
        missing = [
            k
            for k in (
                "id",
                "authority",
                "selection",
                "units",
                "interpretation",
                "edition",
                "required_edition",
            )
            if not _text(job.get(k))
        ]
        if "id" not in missing and job_ids.count(job["id"]) != 1:
            missing.append("id")
        members = job.get("members", [])
        _require(isinstance(members, list) and len(members) <= 1024)
        counts = {"included": 0, "excluded": 0, "unresolved": 0}
        seen = set()
        for member in members:
            _require(isinstance(member, dict) and _text(member.get("id")) and member["id"] not in seen)
            seen.add(member["id"])
            decision = member.get("decision", "unresolved")
            _require(isinstance(decision, str) and decision in counts)
            if not all(_text(member.get(k)) for k in ("authority", "basis")):
                decision = "unresolved"
            counts[decision] += 1
        included = {m["id"] for m in members if m.get("decision") == "included"}
        declared = set(spec.get("ids", included))
        if "parents" in spec:
            declared = {g for parent in spec["parents"] for g in parent["groups"]}
        if not counts["included"] or included != declared:
            missing.append("members")
        if not counts["unresolved"] and "inventory" in job and not _inventory(job, seen):
            missing.append("inventory")
        if "edition" not in missing and job.get("edition") != job.get("required_edition"):
            missing.append("edition")
        if not _extracted(job.get("extracted")):
            missing.append("extracted")
        if not _checks(job, spec):
            missing.append("checks")
        if not reconcile_declaration.valid_source_pins(spec, job.get("sources")):
            missing.append("sources")
        if not _executor(job, spec):
            missing.append("executor")
        waiting |= bool(missing or counts["unresolved"])
        summaries.append({"job": index, "missing": missing, **counts})
    return {
        "schema": "bettong.decision-review/1",
        "scope": digest_of(policy),
        "jobs": summaries,
        "state": "awaiting_decisions" if waiting else "decisions_supplied",
        "authorized": False,
        "next_action": "Resolve missing decisions before outcomes."
        if waiting
        else "Check source bindings, edition and authority on the trusted host.",
    }


def _extracted(value: Any) -> bool:
    try:
        return _text(value) and datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _inventory(record: Document, seen: set[str]) -> bool:
    inventory = record["inventory"]
    return (
        isinstance(inventory, dict)
        and set(inventory) == {"origin", "edition", "ids"}
        and _text(inventory["origin"])
        and inventory["origin"] != record.get("authority")
        and inventory["edition"] == record.get("edition")
        and reconcile._names(inventory["ids"], 1024)
        and set(inventory["ids"]) == seen
    )


def _executor(record: Document, spec: Document) -> bool:
    if spec.get("profile") != "keyed-revision":
        return "executor" not in record
    executor = record.get("executor")
    sources = record.get("sources")
    return (
        isinstance(executor, dict)
        and isinstance(sources, dict)
        and set(executor) == {"authority", "before", "conditions", "outputs", "restored"}
        and _text(executor["authority"])
        and "before" in spec
        and executor["before"] == spec["before"]
        and executor["conditions"] == "matched"
        and executor["outputs"] == sources.get("sources")
        and executor["restored"]
        == sources.get("original")
        == sources.get("restored")
        == spec["original_sha256"]
    )


def _checks(record: Document, spec: Document) -> bool:
    names = record.get("checks")
    return isinstance(names, list) and all(_text(k) for k in names) and sorted(names) == sorted(checks(spec))


def _validate(binding: Document, record: Document, base: Path) -> None:
    spec = binding["spec"]
    required = {
        "id",
        "authority",
        "units",
        "interpretation",
        "members",
        "edition",
        "required_edition",
        "extracted",
        "selection",
        "checks",
        "sources",
    }
    _require(isinstance(record, dict) and set(record) - {"inventory", "executor"} == required)
    _require(all(_text(record[k]) for k in required - {"members", "sources", "checks"}))
    _require(record["edition"] == record["required_edition"])
    _require(_extracted(record["extracted"]))
    expected = {
        k: v
        for k, v in binding.items()
        if k in {"sources", "source", "control", "exports", "original", "restored"}
    }
    _require(digest_of(record["sources"]) == digest_of(expected))
    members = record["members"]
    _require(isinstance(members, list) and 0 < len(members) <= 1024)
    seen = set()
    included = set()
    for member in members:
        _require(
            isinstance(member, dict)
            and member.keys() == {"id", "decision", "authority", "basis"}
            and all(_text(v) for v in member.values())
        )
        _require(member["id"] not in seen and member["decision"] in ("included", "excluded"))
        seen.add(member["id"])
        if member["decision"] == "included":
            included.add(member["id"])
    _require(included == set(_population(binding, base)))
    _require("inventory" not in record or _inventory(record, seen))
    _require(_executor(record, spec))
    _require(_checks(record, spec))


def checks(spec: Document) -> list[str]:
    """Stable relation identifiers independent of measured values."""
    match spec.get("profile", "tables"):
        case "tables":
            return ["group/" + name for name in spec["groups"]]
        case "keyed-revision":
            return [
                f"edition/{i}/{role}"
                for i in range(len(spec["editions"]))
                for role in ("source", "proposed", "repaired")
            ]
        case "threshold-census":
            return ["population", "total_sum_proof", "partition_count_proof"] + [
                f"{bucket}/{k}_proof"
                for bucket in ("below", "at_or_above", "empty")
                for k in ("count", "sum")
            ]
        case "nested-balance":
            return [
                f"parent/{i}/{kind}/" + name
                for i, parent in enumerate(spec["parents"])
                for name in parent["groups"]
                for kind in ("inequality", "balance")
            ]
        case _:
            raise reconcile._invalid()


def _links(job: Document, names: list[str], start: int) -> dict[str, Document]:
    # One requested nested relation can cover multiple periods. Preserve every ordinal.
    links: dict[str, Document] = {name: {"findings": []} for name in names}

    def add(name: str, i: int) -> None:
        if name not in links:
            raise reconcile._mismatch()
        links[name]["findings"].append(i)

    if "parents" in job:
        ordinal = start
        p = -1
        for parent in job["parents"]:
            # Undeclared siblings have their own gap ordinal but no declared parent index.
            if any(gap["reason"] == "extra_parent" for gap in parent["gaps"]):
                ordinal += 1
                continue
            p += 1
            if parent["gaps"] or not parent["units"]:
                for name in names:
                    if name.startswith(f"parent/{p}/"):
                        links[name]["gap"] = ordinal
                ordinal += 1
            for unit in parent["units"]:
                for kind in ("inequality", "balance"):
                    add(f"parent/{p}/{kind}/" + unit["group"], ordinal)
                ordinal += 1
    else:
        for i, item in enumerate(reconcile_handoff._items(job), start):
            if "groups" in job:
                if item.get("reason") != "unexpected_group":
                    add("group/" + item["group"], i)
            elif "role" in item:
                add("edition/" + str(item["edition"]) + "/" + item["role"], i)
            elif "bucket" in item:
                for kind in ("count_proof", "sum_proof"):
                    add(item["bucket"] + "/" + kind, i)
            elif "total_sum_proof" in item:
                for kind in ("population", "total_sum_proof", "partition_count_proof"):
                    add(kind, i)
    for link in links.values():
        if not link["findings"]:
            if "gap" not in link:
                raise reconcile._mismatch()
            link["disposition"] = "unresolved"
    return links


def prepare(document: Document, policy: Document | None) -> list[Document]:
    """The host supplies authority. Local calls are restricted to the supplied snapshot."""
    bindings = document["bindings"]
    if policy is not None:
        _require(
            isinstance(policy, dict)
            and set(policy) == {"schema", "declaration", "jobs"}
            and policy["schema"] == "bettong.scope/1"
            and policy["declaration"] == digest_of(document["declaration"])
            and isinstance(policy["jobs"], list)
            and len(policy["jobs"]) == len(bindings)
        )
    result = []
    for j, binding in enumerate(bindings):
        spec = binding["spec"]
        if policy is None:
            _require(spec.get("profile") != "keyed-revision")
            record = {
                "id": f"job-{j}",
                "scope": "supplied snapshot only",
                "basis": spec["basis"],
                "pending": ["authority", "units", "interpretation", "source completeness"],
            }
        else:
            record = policy["jobs"][j]
            declaration = document["declaration"]
            base = Path.cwd()
            if declaration.get("profile") == "suite":
                base = base / declaration["jobs"][j]["dir"]
                _require(base.is_dir() and not base.is_symlink())
            _validate(binding, record, base)
        required_checks = checks(spec)
        result.append(
            {
                "checks": required_checks,
                "job": j,
                "request": record,
                "plan": digest_of(binding),
                "proof_policy": binding["proof_policy"],
            }
        )
    _require(len({r["request"]["id"] for r in result}) == len(result))
    return result


def reconcile_findings(
    obligations: list[Document], fresh: Document, *, policy: Document | None = None
) -> list[Document]:
    jobs = fresh.get("jobs", [fresh])
    if len(jobs) != len(obligations) or (policy is not None and len(policy["jobs"]) != len(jobs)):
        raise reconcile._mismatch()
    coverage = []
    ordinal = 0
    for j, (request, job) in enumerate(zip(obligations, jobs, strict=True)):
        if request["plan"] != job["plan"] or request["job"] != j:
            raise reconcile._mismatch()
        if policy is not None:
            original = policy["jobs"][j]
            if digest_of(request["request"]) != digest_of(original) or sorted(request["checks"]) != sorted(
                original["checks"]
            ):
                raise reconcile._mismatch()
        start = ordinal
        proofs = unknown = 0
        for item in reconcile_handoff._items(job):
            ordinal += 1
            for check in reconcile_handoff._checks(item):
                if check["verdict"] in ("SAT", "UNSAT"):
                    if check["proof"] != "accepted":
                        raise reconcile._mismatch()
                    proofs += 1
                else:
                    unknown += 1
        if (
            start == ordinal
            or ("proof" in job and proofs != job["proof"]["verified"])
            or ("proofs" in job and proofs != job["proofs"])
            or ("parents" in job and (proofs + unknown) != 2 * job["units"])
            or ("buckets" in job and (proofs + unknown) != 9)
        ):
            raise reconcile._mismatch()
        relations = _links(job, request["checks"], start)
        # Reverse reconciliation: every ordinal is either a requested check or
        # supporting evidence (e.g. original census rows and revision updates).
        linked = {i for link in relations.values() for i in link["findings"]}
        linked.update(link["gap"] for link in relations.values() if "gap" in link)
        supporting = []
        for i, item in enumerate(reconcile_handoff._items(job), start):
            if i in linked:
                continue
            if "source_row" in item:
                reason = "census_source_row"
            elif "updates" in item:
                reason = "revision_updates"
            elif item.get("reason") == "unexpected_group" or "gaps" in item:
                reason = "unresolved_population"
            else:
                raise reconcile._mismatch()
            supporting.append({"ordinal": i, "reason": reason})
        coverage.append(
            request
            | {
                "evidence": job["evidence"],
                "relations": relations,
                "supporting": supporting,
                "first": start,
                "last": ordinal - 1,
                "verified": proofs,
                "unresolved_checks": unknown,
                "independent_review": "pending",
            }
        )
    return coverage
