"""Account for independently enumerated reconciliation candidates and their work."""

from collections import Counter, defaultdict, deque
from copy import deepcopy
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import ValidationError

type Document = dict[str, Any]
_KEY = ("clause", "rule", "parent", "entity", "period", "population", "roles", "occurrence")


def _invalid() -> ValidationError:
    return ValidationError("Invalid inventory record.", code="record_invalid")


def candidate(
    *,
    clause: str,
    rule: str,
    parent: str,
    entity: str,
    period: str,
    population: str,
    roles: list[str],
    occurrence: int,
) -> Document:
    """Create a logical candidate without inspecting data or evaluating a guard."""
    values = (clause, rule, parent, entity, period, population)
    if (
        not all(type(v) is str and v.strip() for v in values)
        or not isinstance(roles, list)
        or not roles
        or any(type(v) is not str or not v.strip() for v in roles)
        or len(set(roles)) != len(roles)
        or type(occurrence) is not int
        or occurrence < 0
    ):
        raise _invalid()
    key = dict(zip(_KEY, (*values, sorted(roles, key=canonical_json_bytes), occurrence), strict=True))
    return {"id": digest_of(key), **key}


def inventory(candidates: list[Document], requirements: list[Document]) -> Document:
    """Seal the independently derived candidate roster; do not infer it from a map."""
    if not isinstance(candidates, list) or not candidates:
        raise _invalid()
    checked = []
    for item in candidates:
        if not isinstance(item, dict) or set(item) != {"id", *_KEY}:
            raise _invalid()
        made = candidate(**{key: item[key] for key in _KEY})
        if item != made:
            raise _invalid()
        checked.append(made)
    if len({item["id"] for item in checked}) != len(checked):
        raise _invalid()
    ids = {item["id"] for item in checked}
    if not isinstance(requirements, list) or len(requirements) != len(ids):
        raise _invalid()
    by_id: dict[str, Document] = {}
    required_fields = {
        "candidate",
        "guard",
        "queries",
        "dependencies",
        "expected_type",
        "consequence",
        "guard_rule",
        "authority",
    }
    for item in requirements:
        if not isinstance(item, dict) or set(item) != required_fields:
            raise _invalid()
        key = item["candidate"]
        if not isinstance(key, str) or key not in ids or key in by_id:
            raise _invalid()
        if not all(
            isinstance(item[k], str) and item[k].strip()
            for k in ("expected_type", "consequence", "guard_rule", "authority")
        ):
            raise _invalid()
        guard, queries, deps = item["guard"], item["queries"], item["dependencies"]
        if (
            not isinstance(guard, dict)
            or set(guard) != {"decision", "inputs", "reason"}
            or guard["decision"] not in ("applicable", "excluded", "unknown")
            or not isinstance(guard["inputs"], dict)
            or (guard["reason"] is not None and not isinstance(guard["reason"], str))
            or (
                guard["decision"] != "applicable"
                and not (isinstance(guard["reason"], str) and guard["reason"].strip())
            )
            or not isinstance(queries, list)
            or not isinstance(deps, list)
            or any(not isinstance(d, str) or d not in ids for d in deps)
            or len(set(deps)) != len(deps)
        ):
            raise _invalid()
        seen_queries: set[str] = set()
        for query in queries:
            if (
                not isinstance(query, dict)
                or set(query) != {"id", "reading", "groups", "purpose"}
                or not all(isinstance(query[x], str) and query[x] for x in ("id", "reading", "purpose"))
                or not isinstance(query["groups"], list)
                or not query["groups"]
                or any(not isinstance(g, str) or not g for g in query["groups"])
                or len(set(query["groups"])) != len(query["groups"])
                or query["id"] != digest_of({"reading": query["reading"], "groups": sorted(query["groups"])})
                or query["id"] in seen_queries
            ):
                raise _invalid()
            seen_queries.add(query["id"])
        if guard["decision"] == "applicable" and not queries:
            raise _invalid()
        canonical_json_bytes(item)
        by_id[key] = deepcopy(item)
    indegree = {key: len(item["dependencies"]) for key, item in by_id.items()}
    dependents: dict[str, list[str]] = defaultdict(list)
    for key, item in by_id.items():
        for dep in item["dependencies"]:
            dependents[dep].append(key)
    ready = deque(key for key, degree in indegree.items() if not degree)
    visited = 0
    while ready:
        key = ready.popleft()
        visited += 1
        for dependent in dependents[key]:
            indegree[dependent] -= 1
            if not indegree[dependent]:
                ready.append(dependent)
    if visited != len(ids):
        raise _invalid()
    for item in by_id.values():
        item["dependencies"] = sorted(item["dependencies"])
        item["queries"] = sorted(item["queries"], key=canonical_json_bytes)
    body = {
        "schema": "bettong.obligation-inventory/1",
        "candidates": sorted(checked, key=lambda x: x["id"]),
        "requirements": sorted(by_id.values(), key=lambda x: x["candidate"]),
    }
    return {**body, "digest": digest_of(body)}


def compare(
    expected: Document,
    operator: list[Document],
    verifier: list[Document],
    execution: list[Document],
    attempts: list[Document],
    evidence: list[Document],
    findings: list[Document],
    *,
    expected_digest: str,
) -> Document:
    """Compare both maps and frozen work to an externally pinned candidate inventory.

    This is accounting, not authentication or independent verification. The caller must
    authenticate the inventory pin, role commitments, evidence checks and review records.
    """
    if not isinstance(expected, dict) or set(expected) != {"schema", "candidates", "requirements", "digest"}:
        raise _invalid()
    if canonical_json_bytes(
        inventory(expected["candidates"], expected["requirements"])
    ) != canonical_json_bytes(expected):
        raise _invalid()
    if expected_digest != expected["digest"]:
        raise ValidationError("Inventory pin mismatch.", code="binding_mismatch")
    if not all(isinstance(x, list) for x in (operator, verifier, execution, attempts, evidence, findings)):
        raise _invalid()
    differences: list[Document] = []

    def diff(code: str, boundary: str, key: Any, old: Any, new: Any) -> None:
        differences.append(
            {"code": code, "boundary": boundary, "candidate": key, "expected": old, "actual": new}
        )

    candidates_by_id = {x["id"]: x for x in expected["candidates"]}
    ids = set(candidates_by_id)
    requirements_by_id = {x["candidate"]: x for x in expected["requirements"]}
    maps: list[dict[str, Document]] = []
    for label, rows in (("operator", operator), ("verifier", verifier), ("execution", execution)):
        indexed: dict[str, Document] = {}
        multiplicities: Counter[str] = Counter()
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"candidate", "bindings", "guard", "queries"}:
                raise _invalid()
            key, guard, queries = row["candidate"], row["guard"], row["queries"]
            if (
                not isinstance(key, str)
                or not isinstance(row["bindings"], dict)
                or not isinstance(guard, dict)
                or set(guard) != {"decision", "inputs", "reason"}
                or guard["decision"] not in ("applicable", "excluded", "unknown")
                or not isinstance(guard["inputs"], dict)
                or (
                    guard["decision"] != "applicable"
                    and not (isinstance(guard["reason"], str) and guard["reason"].strip())
                )
                or (guard["reason"] is not None and not isinstance(guard["reason"], str))
                or not isinstance(queries, list)
            ):
                raise _invalid()
            canonical_json_bytes(row)
            if key in candidates_by_id:
                required = requirements_by_id[key]
                if canonical_json_bytes(guard) != canonical_json_bytes(required["guard"]):
                    diff("guard_changed", f"{label}:assignment_guard", key, required["guard"], guard)
                actual_queries = sorted(queries, key=canonical_json_bytes)
                if canonical_json_bytes(actual_queries) != canonical_json_bytes(required["queries"]):
                    diff(
                        "coverage_mismatch",
                        f"{label}:assignment_queries",
                        key,
                        required["queries"],
                        actual_queries,
                    )
                expected_roles = set(candidates_by_id[key]["roles"])
                actual_roles = set(row["bindings"])
                if actual_roles != expected_roles:
                    diff(
                        "binding_mismatch",
                        f"{label}:roles",
                        key,
                        candidates_by_id[key]["roles"],
                        sorted(actual_roles),
                    )
            if guard["decision"] == "unknown":
                diff("coverage_mismatch", f"{label}:unknown_guard", key, "known eligibility", guard)
            multiplicities[key] += 1
            indexed.setdefault(key, row)
        for key in sorted(ids | multiplicities.keys()):
            if multiplicities[key] != (1 if key in ids else 0):
                diff("coverage_mismatch", label, key, int(key in ids), multiplicities[key])
        maps.append(indexed)
    op, ver, exe = maps
    for left_name, left, right_name, right in (
        ("operator", op, "verifier", ver),
        ("operator", op, "execution", exe),
        ("verifier", ver, "execution", exe),
    ):
        for key in sorted(ids & left.keys() & right.keys()):
            for field in ("bindings", "guard", "queries"):
                # Query order is not meaningful, but multiplicity is.
                a, b = left[key][field], right[key][field]
                if field == "queries":
                    a, b = sorted(a, key=canonical_json_bytes), sorted(b, key=canonical_json_bytes)
                if canonical_json_bytes(a) != canonical_json_bytes(b):
                    diff(
                        "guard_changed" if field == "guard" else "binding_mismatch",
                        f"{left_name}:{right_name}:{field}",
                        key,
                        a,
                        b,
                    )

    queries_by_id: dict[str, Document] = {}
    consumers: dict[str, set[str]] = defaultdict(set)
    for key, row in exe.items():
        seen: set[str] = set()
        for query in row["queries"]:
            if (
                not isinstance(query, dict)
                or set(query) != {"id", "reading", "groups", "purpose"}
                or not all(isinstance(query[x], str) and query[x] for x in ("id", "reading", "purpose"))
                or not isinstance(query["groups"], list)
                or not query["groups"]
                or any(not isinstance(g, str) or not g for g in query["groups"])
                or len(set(query["groups"])) != len(query["groups"])
            ):
                raise _invalid()
            q = query["id"]
            if q in seen:
                diff("coverage_mismatch", "execution:queries", key, 1, 2)
            seen.add(q)
            identity = {"reading": query["reading"], "groups": sorted(query["groups"])}
            if q != digest_of(identity):
                diff("binding_mismatch", "execution:query_key", key, digest_of(identity), q)
            if q in queries_by_id and queries_by_id[q] != identity:
                diff("binding_mismatch", "execution:query", key, queries_by_id[q], identity)
            queries_by_id.setdefault(q, identity)
            consumers[q].add(key)
        if row["guard"]["decision"] == "applicable" and not seen:
            diff("coverage_mismatch", "execution:queries", key, "required query", None)

    def index(rows: list[Document], fields: set[str], label: str) -> dict[str, Document]:
        result: dict[str, Document] = {}
        for row in rows:
            if (
                not isinstance(row, dict)
                or not fields <= row.keys()
                or not isinstance(row["id"], str)
                or not row["id"]
            ):
                raise _invalid()
            canonical_json_bytes(row)
            if row["id"] in result:
                diff("coverage_mismatch", label, None, "unique id", row["id"])
            else:
                result[row["id"]] = row
        return result

    aa = index(attempts, {"id", "query", "verdict"}, "attempts")
    ee = index(evidence, {"id", "attempt", "checked"}, "evidence")
    ff = index(findings, {"id", "candidate", "query", "evidence", "ordinal"}, "findings")
    attempts_by_query: dict[str, list[Document]] = defaultdict(list)
    checked_by_query: dict[str, list[Document]] = defaultdict(list)
    findings_by_candidate_query: dict[tuple[str, str], list[Document]] = defaultdict(list)
    linked_evidence: set[str] = set()
    verdicts: dict[str, set[str]] = defaultdict(set)
    for a in aa.values():
        if not isinstance(a["query"], str) or a["verdict"] not in (
            "SAT",
            "UNSAT",
            "UNKNOWN",
            "TIMEOUT",
            "ERROR",
            "UNAVAILABLE",
        ):
            raise _invalid()
        attempts_by_query[a["query"]].append(a)
        if a["query"] not in queries_by_id:
            diff("coverage_mismatch", "extra_attempt", None, None, a)
    for e in ee.values():
        if type(e["checked"]) is not bool or not isinstance(e["attempt"], str):
            raise _invalid()
        attempt = aa.get(e["attempt"])
        if attempt is None or attempt["query"] not in queries_by_id:
            diff("coverage_mismatch", "extra_evidence", None, None, e)
        elif e["checked"]:
            checked_by_query[attempt["query"]].append(e)
            if attempt["verdict"] in ("SAT", "UNSAT"):
                verdicts[attempt["query"]].add(attempt["verdict"])
    for query, values in verdicts.items():
        if len(values) > 1:
            diff("binding_mismatch", "conflicting_verdicts", None, query, sorted(values))
    seen_findings: set[tuple[str, str, str]] = set()
    for f in ff.values():
        if (
            not all(isinstance(f[k], str) and f[k] for k in ("candidate", "query", "evidence"))
            or type(f["ordinal"]) is not int
            or f["ordinal"] < 0
            or ("independently_checked" in f and type(f["independently_checked"]) is not bool)
        ):
            raise _invalid()
        finding_identity = (f["candidate"], f["query"], f["evidence"])
        if finding_identity in seen_findings:
            diff("coverage_mismatch", "duplicate_finding", f["candidate"], None, f)
        seen_findings.add(finding_identity)
        linked_record = ee.get(f["evidence"])
        a = aa.get(linked_record["attempt"]) if linked_record else None
        if f["candidate"] not in consumers.get(f["query"], set()) or a is None or a["query"] != f["query"]:
            diff("coverage_mismatch", "extra_finding", f["candidate"], None, f)
        else:
            linked_evidence.add(f["evidence"])
            if linked_record is not None and linked_record["checked"]:
                findings_by_candidate_query[(f["candidate"], f["query"])].append(f)
    for e in ee.values():
        if e["id"] not in linked_evidence:
            diff("coverage_mismatch", "unlinked_evidence", None, None, e)
    accounted_attempts = {ee[eid]["attempt"] for eid in linked_evidence if ee[eid]["checked"]}
    for attempt in aa.values():
        if attempt["verdict"] in ("SAT", "UNSAT") and attempt["id"] not in accounted_attempts:
            diff("coverage_mismatch", "unaccounted_decisive_attempt", None, None, attempt)
    ordinals = Counter(f["ordinal"] for f in ff.values())
    if sorted(ordinals.elements()) != list(range(len(ff))):
        diff("coverage_mismatch", "finding_ordinals", None, list(range(len(ff))), sorted(ordinals.elements()))

    coverage = []
    counts: dict[str, Document] = {}
    for item in expected["candidates"]:
        key = item["id"]
        entry = exe.get(key)
        decision = entry["guard"]["decision"] if entry else "unknown"
        qs = {q["id"] for q in entry["queries"]} if entry else set()
        att = [a for q in qs for a in attempts_by_query[q]]
        checked = [e for q in qs for e in checked_by_query[q]]
        linked = [f for q in qs for f in findings_by_candidate_query[(key, q)]]
        decisive_qs = {
            f["query"]
            for f in linked
            if aa[ee[f["evidence"]]["attempt"]]["verdict"] in ("SAT", "UNSAT")
            and len(verdicts[f["query"]]) == 1
        }
        decisive = decision == "applicable" and bool(qs) and qs <= decisive_qs
        independent_qs = {
            f["query"]
            for f in linked
            if f.get("independently_checked") is True
            and aa[ee[f["evidence"]]["attempt"]]["verdict"] in ("SAT", "UNSAT")
            and len(verdicts[f["query"]]) == 1
        }
        independent = decisive and qs <= independent_qs
        unresolved = decision == "unknown" or (decision == "applicable" and not decisive)
        if decision == "applicable" and not decisive:
            diff("coverage_mismatch", "unresolved_result", key, "decisive linked evidence", None)
        coverage.append(
            {
                "candidate": key,
                "requirement": requirements_by_id[key],
                "guard": entry["guard"] if entry else None,
                "queries": sorted(qs),
                "attempts": sorted(a["id"] for a in att),
                "evidence": sorted(e["id"] for e in checked),
                "findings": sorted(f["id"] for f in linked),
                "decisive": decisive,
                "independently_checked": independent,
                "unresolved": unresolved,
            }
        )
        group = digest_of([item["rule"], item["population"]])
        count = counts.setdefault(
            group,
            {
                "rule": item["rule"],
                "population": item["population"],
                "expected": 0,
                "applicable": 0,
                "excluded": 0,
                "attempted": 0,
                "decisive": 0,
                "independently_checked": 0,
                "unresolved": 0,
            },
        )
        count["expected"] += 1
        count["applicable"] += int(decision == "applicable")
        count["excluded"] += int(decision == "excluded")
        count["attempted"] += int(bool(att))
        count["decisive"] += int(decisive)
        count["independently_checked"] += int(independent)
        count["unresolved"] += int(unresolved)
    for q in sorted(queries_by_id):
        if not attempts_by_query[q]:
            diff("coverage_mismatch", "missing_attempt", None, q, None)
        elif not checked_by_query[q]:
            diff("coverage_mismatch", "missing_checked_evidence", None, q, None)
        for key in sorted(consumers[q]):
            if not findings_by_candidate_query[(key, q)]:
                diff("coverage_mismatch", "missing_finding", key, q, None)
    return {
        "schema": "bettong.obligation-comparison/1",
        "inventory": expected["digest"],
        "differences": differences,
        "coverage": coverage,
        "counts": list(counts.values()),
        "consumers": {q: sorted(v) for q, v in sorted(consumers.items())},
        "complete": not differences,
        "code": next(
            (
                code
                for code in ("coverage_mismatch", "guard_changed", "binding_mismatch")
                if any(item["code"] == code for item in differences)
            ),
            None,
        ),
    }
