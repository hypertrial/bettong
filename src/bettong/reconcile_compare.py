"""Compare verified reconciliation summaries without inferring causes."""

from collections import Counter
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of


def _rows(group: dict[str, Any] | None, kind: str) -> Counter[tuple[Any, ...]]:
    if group is None:
        return Counter()
    return Counter(tuple(row) for row in group["operands"][kind])


def _expanded(rows: Counter[tuple[Any, ...]]) -> list[list[Any]]:
    return [list(row) for row in sorted(rows.elements(), key=canonical_json_bytes)]


def compare(before: dict[str, Any], after: dict[str, Any], details: bool) -> dict[str, Any]:
    """Compare two trusted, freshly verified detailed summaries.

    Return digests, counts, and optionally group-level differences and operands. Rows are
    multisets, so repetitions, identifiers and locators are all significant. Changes
    are observations, not proof of their cause or of independent verification.
    """
    fields = ("sources", "rule", "plan", "evidence", "environment", "claim", "population", "mapping")

    def pin(value: Any) -> str:
        if isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value):
            return value
        return digest_of(value)

    bindings = {
        field: {
            "before": pin(before[field]),
            "after": pin(after[field]),
            "changed": before[field] != after[field],
        }
        for field in fields
    }
    counts = {
        "groups_added": 0,
        "groups_removed": 0,
        "groups_changed": 0,
        "outcomes_changed": 0,
        "records_added": 0,
        "records_removed": 0,
        "reports_added": 0,
        "reports_removed": 0,
    }
    changes: dict[str, Any] = {}
    old_groups, new_groups = before["groups"], after["groups"]
    for name in sorted(old_groups.keys() | new_groups.keys()):
        old, new = old_groups.get(name), new_groups.get(name)
        counts["groups_added"] += int(old is None)
        counts["groups_removed"] += int(new is None)
        delta: dict[str, Any] = {}
        for kind in ("records", "reports"):
            old_rows, new_rows = _rows(old, kind), _rows(new, kind)
            removed, added = old_rows - new_rows, new_rows - old_rows
            counts[f"{kind}_removed"] += sum(removed.values())
            counts[f"{kind}_added"] += sum(added.values())
            if removed or added:
                delta[kind] = {"removed": _expanded(removed), "added": _expanded(added)}
        old_outcome = None if old is None else {key: old[key] for key in ("verdict", "difference", "reason")}
        new_outcome = None if new is None else {key: new[key] for key in ("verdict", "difference", "reason")}
        if old_outcome != new_outcome:
            counts["outcomes_changed"] += 1
            delta["outcome"] = {"before": old_outcome, "after": new_outcome}
        if delta:
            counts["groups_changed"] += 1
            if details:
                changes[name] = delta
    result: dict[str, Any] = {
        "schema": "bettong.reconciliation-comparison/1",
        "bindings": bindings,
        "counts": counts,
    }
    factors = [
        f
        for f in ("sources", "rule", "environment", "claim", "population", "mapping")
        if bindings[f]["changed"]
    ]
    result["changed_factors"] = factors
    if len(factors) > 1:
        interpretation = "multiple factors changed, effects cannot be separated"
    elif factors == ["sources"]:
        interpretation = "first observed difference at the input, upstream cause unverified"
    elif factors:
        interpretation = f"{factors[0]} changed with identical source bytes"
    else:
        interpretation = "no change in source bytes or declared method"
    result["interpretation"] = interpretation
    if details:
        result["groups"] = changes
    return result
