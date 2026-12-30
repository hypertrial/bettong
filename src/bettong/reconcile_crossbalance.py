"""Independent local reconstruction for fresh nested-balance replay.

This diagnostic does not establish population validity or independent review.
"""

import re
from pathlib import Path
from typing import Any

from bettong.canonical import digest_of, sha256_hex
from bettong.reconcile import _read
from bettong.reconcile_balance import _decode


def _at(value: Any, path: list[Any]) -> Any:
    for key in path:
        if isinstance(value, dict) and type(key) is str and key in value:
            value = value[key]
        elif isinstance(value, list) and type(key) is int and 0 <= key < len(value):
            value = value[key]
        else:
            return None
    return value


def _item(
    items: Any, group: str, groups: list[str], m: dict[str, Any], loc: list[Any], term: str | None = None
) -> dict[str, Any] | None:
    if not isinstance(items, list) or len(items) > 256:
        return None
    matches = []
    for i, item in enumerate(items):
        if (
            not isinstance(item, dict)
            or type(item.get(m["item_group"])) is not str
            or item[m["item_group"]] not in groups
        ):
            return None
        if item[m["item_group"]] == group:
            unit_key = m.get("item_unit_field")
            if unit_key is not None and (
                type(item.get(unit_key)) is not str or item[unit_key] != m["item_unit_value"]
            ):
                return None
            value = item.get(m["value"])
            if type(value) is not str or not re.fullmatch(r"[0-9]{1,128}", value):
                return None
            record = {"value": value, "locator": loc + [i, m["value"]]}
            if term is not None:
                record["id"] = term
            matches.append(record)
    return matches[0] if len(matches) == 1 else None


def _operands(
    period: Any, group: str, groups: list[str], m: dict[str, Any], loc: list[Any], parent_ok: bool
) -> tuple[Any, Any, Any, bool]:
    if not isinstance(period, dict):
        return None, None, None, True
    milestones = period.get(m["milestones"])
    base: list[dict[str, Any] | None] = []
    for name in ("start", "end"):
        choices = (
            [
                (i, row)
                for i, row in enumerate(milestones)
                if isinstance(row, dict)
                and type(row.get(m["milestone_kind"])) is str
                and row[m["milestone_kind"]] == m[name]
            ]
            if isinstance(milestones, list) and len(milestones) <= 256
            else []
        )
        if len(choices) != 1 or not parent_ok:
            base.append(None)
            continue
        i, row = choices[0]
        base.append(
            _item(
                row.get(m["milestone_items"]),
                group,
                groups,
                m,
                loc + [m["milestones"], i, m["milestone_items"]],
            )
        )
    terms = period.get(m["terms"], [])
    supplied = bool(terms) if isinstance(terms, list) else True
    if not isinstance(terms, list) or len(terms) > 256:
        return base[0], base[1], None, supplied
    ids = [t.get(m["term_id"]) if isinstance(t, dict) else None for t in terms]
    if any(type(x) is not str or not x or x.isspace() or len(x) > 128 for x in ids) or len(set(ids)) != len(
        ids
    ):
        return base[0], base[1], None, supplied
    records = [
        _item(t.get(m["term_items"]), group, groups, m, loc + [m["terms"], i, m["term_items"]], ids[i])
        for i, t in enumerate(terms)
    ]
    return base[0], base[1], None if any(x is None for x in records) else records, supplied


def _outcome(outcome: Any, difference: int | None, inequality: bool, inapplicable: bool = False) -> None:
    if not isinstance(outcome, dict):
        raise ValueError
    verdict = outcome.get("verdict")
    if verdict == "UNKNOWN":
        if (
            difference is not None
            or inapplicable
            or outcome.get("proof") != "inapplicable"
            or outcome.get("difference") is not None
        ):
            raise ValueError
    elif verdict == "INAPPLICABLE":
        if (
            not inapplicable
            or outcome.get("proof") != "inapplicable"
            or outcome.get("difference") is not None
        ):
            raise ValueError
    elif verdict in ("SAT", "UNSAT"):
        if (
            difference is None
            or inapplicable
            or outcome.get("proof") != "accepted"
            or outcome.get("difference") != str(difference)
        ):
            raise ValueError
        if (difference <= 0 if inequality else difference == 0) != (verdict == "SAT"):
            raise ValueError
    else:
        raise ValueError


def check(folder: Path, binding: dict[str, Any], result: dict[str, Any]) -> list[dict[str, Any]]:
    """Fail closed if replay coverage or decisive arithmetic disagrees with originals."""
    try:
        return _check(folder, binding, result)
    except Exception:
        raise ValueError("Nested balance reconstruction failed.") from None


def _check(folder: Path, binding: dict[str, Any], result: dict[str, Any]) -> list[dict[str, Any]]:
    spec = binding["spec"]
    m = spec["mapping"]
    batch = isinstance(spec["source"], list)
    names = spec["source"] if batch else [spec["source"]]
    documents = []
    total = 0
    for i, name in enumerate(names):
        raw = _read(folder / name, 2 << 20)
        total += len(raw)
        if total > 2 << 20:
            raise ValueError
        pin = binding["source"][i] if batch else binding["source"]
        if (
            pin != {"ordinal": i, "name": name, "sha256": sha256_hex(raw)}
            if batch
            else pin != sha256_hex(raw)
        ):
            raise ValueError
        documents.append(_decode(raw))
    if (
        result["mode"] != "replayed"
        or result["plan"] != digest_of(binding)
        or result["independent_review"] != "pending"
        or result["qualification"] != "pending"
    ):
        raise ValueError
    root = documents if batch else documents[0]
    parents = result["parents"]
    expected: dict[tuple[Any, ...], Any] = {}
    extra_parents: set[tuple[Any, ...]] = set()
    paths = [p["path"] for p in spec["parents"]]
    scanned = set()
    for path in paths:
        for offset, component in enumerate(path):
            prefix = tuple(path[:offset])
            if type(component) is not int or prefix in scanned:
                continue
            scanned.add(prefix)
            siblings = _at(root, list(prefix))
            if isinstance(siblings, list):
                if len(siblings) > 256:
                    raise ValueError
                selected = {
                    p[offset]
                    for p in paths
                    if len(p) > offset and tuple(p[:offset]) == prefix and type(p[offset]) is int
                }
                extra_parents.update(prefix + (i,) for i in range(len(siblings)) if i not in selected)
    unit_labels: list[dict[str, Any]] = []
    declared_parents = {}
    for declaration in spec["parents"]:
        path = declaration["path"] + m.get("parent_path", [])
        groups = declaration["groups"]
        if tuple(path) in declared_parents:
            raise ValueError
        declared_parents[tuple(path)] = False
        module = _at(root, path)
        periods = module.get(m["periods"]) if isinstance(module, dict) else None
        rows = module.get(m["groups"]) if isinstance(module, dict) else None
        identities = (
            [
                x[m["group_id"]] if isinstance(x, dict) and type(x.get(m["group_id"])) is str else None
                for x in rows
            ]
            if isinstance(rows, list)
            else []
        )
        unit_ok = "unit_field" not in m or (
            isinstance(module, dict)
            and (
                m["unit_field"] not in module
                or type(module[m["unit_field"]]) is str
                and module[m["unit_field"]] == m["unit_value"]
            )
        )
        if "unit_field" in m:
            field = m["unit_field"]
            if not isinstance(module, dict):
                status = "parent_unavailable"
            elif field not in module:
                status = "absent"
            else:
                status = "matched" if unit_ok else "mismatch"
            unit_labels.append({"locator": [*path, field], "expected": m["unit_value"], "status": status})
        parent_ok = (
            isinstance(rows, list)
            and len(rows) <= 256
            and len(identities) == len(groups)
            and all(identities.count(g) == 1 for g in groups)
            and unit_ok
        )
        parent_gap = not parent_ok or not isinstance(periods, list) or not periods
        declared_parents[tuple(path)] = parent_gap
        if not isinstance(periods, list):
            periods = []
        if len(periods) > 256:
            raise ValueError
        for i, period in enumerate(periods):
            loc = path + [m["periods"], i]
            for group in groups:
                key = (tuple(loc), group)
                if key in expected or len(expected) >= 256:
                    raise ValueError
                expected[key] = (tuple(path), _operands(period, group, groups, m, loc, parent_ok))
    actual = {}
    found_parents = set()
    for parent in parents:
        parent_key = tuple(parent["locator"])
        if parent_key in found_parents:
            raise ValueError
        found_parents.add(parent_key)
        if parent_key not in declared_parents and (
            parent_key not in extra_parents
            or parent["units"]
            or not any(
                g.get("reason") == "extra_parent" and tuple(g.get("locator", [])) == parent_key
                for g in parent["gaps"]
            )
        ):
            raise ValueError
        if parent_key in declared_parents and declared_parents[parent_key] and not parent["gaps"]:
            raise ValueError
        for entry in parent["units"]:
            key = (tuple(entry["locator"]), entry["group"])
            if key in actual or key not in expected or expected[key][0] != parent_key:
                raise ValueError
            actual[key] = entry
    if set(declared_parents) | extra_parents != found_parents or actual.keys() != expected.keys():
        raise ValueError
    for key, (_, (start, end, terms, supplied)) in expected.items():
        entry = actual[key]
        if (start is None or end is None or terms is None) and not entry["gaps"]:
            raise ValueError
        if "start" in entry:
            for name, value in (("start", start), ("end", end), ("terms", terms)):
                if value is not None and entry[name] != (value if name == "terms" else [value]):
                    raise ValueError
        base = start is not None and end is not None
        ordering = int(end["value"]) - int(start["value"]) if base else None
        balance = (
            ordering + sum(int(t["value"]) for t in terms)
            if ordering is not None and terms is not None and supplied
            else None
        )
        _outcome(entry["inequality"], ordering, True)
        _outcome(entry["balance"], balance, False, not supplied)
    return unit_labels
