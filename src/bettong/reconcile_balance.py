"""Bounded, configured nested JSON balance diagnostics."""

import json
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any

from bettong.canonical import digest_of, sha256_hex
from bettong.errors import BlockedError
from bettong.leanbridge import check_lines
from bettong.reconcile_json import _Scanner
from bettong.reconcile_rules import ProofBatch, declaration
from bettong.rules import check_decision, checker_questions, compile_rules, decide
from bettong.store import guard_git_destination

_KEYS = {
    "groups",
    "group_id",
    "periods",
    "milestones",
    "milestone_kind",
    "start",
    "end",
    "milestone_items",
    "terms",
    "term_id",
    "term_items",
    "item_group",
    "value",
}
_MISSING = object()


def _state(value: Any) -> str:
    if value is _MISSING:
        return "missing"
    if value is None:
        return "null"
    if value == [] or value == "":
        return "empty"
    return "invalid"


def _get(root: Any, path: list[Any]) -> Any:
    for key in path:
        if isinstance(root, dict) and type(key) is str:
            root = root.get(key, _MISSING)
        elif isinstance(root, list) and type(key) is int and 0 <= key < len(root):
            root = root[key]
        else:
            return _MISSING
    return root


def _config(spec: dict[str, Any], invalid: Any, *, structure: bool) -> dict[str, Any]:
    if "document_groups" in spec:
        documents = spec.get("source")
        if "parents" in spec or not isinstance(documents, list) or not 1 <= len(documents) <= 32:
            raise invalid()
        groups = spec.pop("document_groups")
        spec["parents"] = [{"path": [i], "groups": groups} for i in range(len(documents))]
    if not isinstance(spec, dict) or set(spec) - {
        "profile",
        "source",
        "basis",
        "parents",
        "mapping",
        "source_sha256",
    }:
        raise invalid()
    source = spec.get("source")
    if "source_sha256" in spec and (
        not isinstance(source, str)
        or not isinstance(spec["source_sha256"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", spec["source_sha256"])
    ):
        raise invalid()
    names: list[Any] = source if isinstance(source, list) else [source]
    if (
        spec.get("profile") != "nested-balance"
        or not 1 <= len(names) <= 32
        or any(
            not isinstance(name, str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.json", name)
            or (isinstance(source, list) and name.casefold() == "reconcile.json")
            for name in names
        )
        or len({name.casefold() for name in names}) != len(names)
    ):
        raise invalid()
    mapping = spec.get("mapping")
    if (
        not isinstance(mapping, dict)
        or not _KEYS <= mapping.keys()
        or mapping.keys()
        - (_KEYS | {"parent_path", "unit_field", "unit_value", "item_unit_field", "item_unit_value"})
    ):
        raise invalid()
    if ("item_unit_field" in mapping) != ("item_unit_value" in mapping):
        raise invalid()
    if ("unit_field" in mapping) != ("unit_value" in mapping):
        raise invalid()
    if any(
        not isinstance(mapping[k], str) or not mapping[k] or len(mapping[k]) > 128
        for k in mapping
        if k != "parent_path"
    ):
        raise invalid()
    # Sibling fields have distinct roles. Names in unrelated objects may coincide.
    siblings = [
        ("start", "end"),
        ("groups", "periods", "unit_field"),
        ("terms", "milestones"),
        ("milestone_kind", "milestone_items"),
        ("term_id", "term_items"),
        ("item_group", "value", "item_unit_field"),
    ]
    if any(
        len({mapping[k] for k in keys if k in mapping}) != sum(k in mapping for k in keys)
        for keys in siblings
    ):
        raise invalid()
    path = mapping.get("parent_path", [])
    if (
        not isinstance(path, list)
        or len(path) > 8
        or any(type(x) is not str or not x or len(x) > 128 for x in path)
    ):
        raise invalid()
    parents = spec.get("parents")
    if not isinstance(parents, list) or not parents or len(parents) > 32:
        if structure and parents is None:
            return spec
        raise BlockedError("Declared parent and group population required.", code="population_required")
    paths = []
    for parent in parents:
        if not isinstance(parent, dict) or set(parent) != {"path", "groups"}:
            raise invalid()
        p, groups = parent["path"], parent["groups"]
        if (
            not isinstance(p, list)
            or len(p) > 8
            or any(
                not ((type(x) is str and 0 < len(x) <= 128) or (type(x) is int and 0 <= x < 10000)) for x in p
            )
            or not isinstance(groups, list)
            or not 1 <= len(groups) <= 32
            or any(type(g) is not str or not g or len(g) > 128 for g in groups)
            or len(set(groups)) != len(groups)
        ):
            raise invalid()
        paths.append(tuple(p))
    if len(set(paths)) != len(paths):
        raise invalid()
    if isinstance(source, list) and set(paths) != {(i,) for i in range(len(source))}:
        raise BlockedError("Declare one parent per document.", code="population_required")
    if not isinstance(spec.get("basis"), str) or not spec["basis"].strip() or len(spec["basis"]) > 1024:
        raise BlockedError("A population and exactness basis is required.", code="population_required")
    return spec


def _decode(raw: bytes) -> Any:
    # Compare independently implemented parsers, preserving JSON numeric lexemes.
    text = raw.decode("utf-8")
    if "\x00" in text or "\ufeff" in text:
        raise ValueError("invalid text")
    first = _Scanner(text).parse()

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for k, v in items:
            if k in result or len(result) >= 64:
                raise ValueError("duplicate key")
            result[k] = v
        return result

    from bettong.reconcile_json import _Number

    second = json.loads(
        text,
        parse_int=_Number,
        parse_float=_Number,
        object_pairs_hook=pairs,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError("constant")),
    )
    if first != second:
        raise ValueError("reader disagreement")
    return first


class _Gaps(list[dict[str, Any]]):
    def __init__(self, budget: list[int]) -> None:
        super().__init__()
        self.budget = budget

    def append(self, item: dict[str, Any]) -> None:
        if self.budget[0] >= 4096:
            raise ValueError("too many expanded gaps")
        self.budget[0] += 1
        super().append(item)


def _extract(root: Any, spec: dict[str, Any]) -> list[dict[str, Any]]:
    m = spec["mapping"]
    budget = [0]
    parents = []
    count = 0
    deadline = time.monotonic() + 120
    declared_paths = [parent["path"] for parent in spec["parents"]]
    scanned: set[tuple[Any, ...]] = set()
    for path in declared_paths:
        for offset, component in enumerate(path):
            if type(component) is not int:
                continue
            prefix = tuple(path[:offset])
            if prefix in scanned:
                continue
            scanned.add(prefix)
            siblings = _get(root, list(prefix))
            if isinstance(siblings, list):
                if len(siblings) > 256:
                    raise ValueError("too many parent occurrences")
                selected = {
                    p[offset]
                    for p in declared_paths
                    if len(p) > offset and tuple(p[:offset]) == prefix and type(p[offset]) is int
                }
                for index in range(len(siblings)):
                    if index not in selected:
                        locator = [*prefix, index]
                        gaps = _Gaps(budget)
                        gaps.append({"reason": "extra_parent", "locator": locator})
                        parents.append({"locator": locator, "gaps": gaps, "units": []})
    for declaration_ in spec["parents"]:
        if time.monotonic() >= deadline:
            raise BlockedError("Time limit reached.", code="budget_exceeded")
        pp = declaration_["path"] + m.get("parent_path", [])
        module = _get(root, pp)
        parent: dict[str, Any] = {"locator": pp, "gaps": _Gaps(budget), "units": []}
        parents.append(parent)
        if not isinstance(module, dict):
            parent["gaps"].append({"reason": "missing_parent", "locator": pp, "state": _state(module)})
            continue
        unit = module.get(m.get("unit_field", ""), _MISSING)
        unit_ok = "unit_field" not in m or unit is _MISSING or (type(unit) is str and unit == m["unit_value"])
        if not unit_ok:
            parent["gaps"].append({"reason": "unit_mismatch", "locator": pp + [m["unit_field"]]})
        declared_groups = module.get(m["groups"], _MISSING)
        seen: list[str] = []
        if not isinstance(declared_groups, list):
            parent["gaps"].append(
                {"reason": "missing_groups", "locator": pp + [m["groups"]], "state": _state(declared_groups)}
            )
        else:
            if len(declared_groups) > 256:
                raise ValueError("too many groups")
            for i, group in enumerate(declared_groups):
                identity = group.get(m["group_id"]) if isinstance(group, dict) else None
                if type(identity) is not str or not identity or len(identity) > 128:
                    parent["gaps"].append({"reason": "invalid_group", "locator": pp + [m["groups"], i]})
                else:
                    seen.append(identity)
            for g in declaration_["groups"]:
                if seen.count(g) != 1:
                    locators = [
                        pp + [m["groups"], i]
                        for i, row in enumerate(declared_groups)
                        if isinstance(row, dict)
                        and type(row.get(m["group_id"])) is str
                        and row[m["group_id"]] == g
                    ]
                    parent["gaps"].append(
                        {
                            "reason": "missing_group" if not locators else "duplicate_group",
                            "group": g,
                            "locator": pp + [m["groups"]],
                            "occurrences": locators,
                        }
                    )
            for i, row in enumerate(declared_groups):
                g = row.get(m["group_id"]) if isinstance(row, dict) else None
                if type(g) is str and g and len(g) <= 128 and g not in declaration_["groups"]:
                    parent["gaps"].append(
                        {"reason": "extra_group", "group": g, "locator": pp + [m["groups"], i]}
                    )
        population_gap = bool(parent["gaps"])
        periods = module.get(m["periods"], _MISSING)
        if not isinstance(periods, list) or not periods:
            parent["gaps"].append(
                {
                    "reason": "missing_or_empty_periods",
                    "locator": pp + [m["periods"]],
                    "state": _state(periods),
                }
            )
            continue
        if len(periods) > 256:
            raise ValueError("too many periods")
        for pi, period in enumerate(periods):
            if time.monotonic() >= deadline:
                raise BlockedError("Time limit reached.", code="budget_exceeded")
            loc = pp + [m["periods"], pi]
            if not isinstance(period, dict):
                parent["gaps"].append({"reason": "invalid_period", "locator": loc, "state": _state(period)})
                for group in declaration_["groups"]:
                    count += 1
                    if count > 256:
                        raise ValueError("too many units")
                    gaps = _Gaps(budget)
                    gaps.append({"reason": "invalid_period", "locator": loc, "state": _state(period)})
                    parent["units"].append(
                        {
                            "locator": loc,
                            "group": group,
                            "gaps": gaps,
                            "start": [],
                            "end": [],
                            "terms": [],
                            "terms_supplied": True,
                        }
                    )
                continue
            milestones = period.get(m["milestones"], _MISSING)
            terms = period.get(m["terms"], [])
            if (isinstance(milestones, list) and len(milestones) > 256) or (
                isinstance(terms, list) and len(terms) > 256
            ):
                raise ValueError("too many entries")
            for group in declaration_["groups"]:
                count += 1
                if count > 256:
                    raise ValueError("too many units")
                entry: dict[str, Any] = {
                    "locator": loc,
                    "group": group,
                    "gaps": _Gaps(budget),
                    "terms_state": "present"
                    if isinstance(terms, list) and terms
                    else _state(period.get(m["terms"], _MISSING)),
                    "milestones_state": "present"
                    if isinstance(milestones, list) and milestones
                    else _state(milestones),
                    "start": [],
                    "end": [],
                    "terms": [],
                }
                parent["units"].append(entry)
                if population_gap:
                    entry["gaps"].append({"reason": "parent_population_or_unit_gap", "locator": pp})
                for name in ("start", "end"):
                    choices = (
                        []
                        if not isinstance(milestones, list)
                        else [
                            (i, v)
                            for i, v in enumerate(milestones)
                            if isinstance(v, dict)
                            and type(v.get(m["milestone_kind"])) is str
                            and v[m["milestone_kind"]] == m[name]
                        ]
                    )
                    if len(choices) != 1:
                        entry["gaps"].append(
                            {
                                "reason": "milestone_cardinality",
                                "locator": loc + [m["milestones"]],
                                "kind": name,
                                "occurrences": [loc + [m["milestones"], i] for i, _ in choices],
                            }
                        )
                        continue
                    i, choice = choices[0]
                    _items(
                        entry,
                        name,
                        choice.get(m["milestone_items"], _MISSING),
                        group,
                        m,
                        loc + [m["milestones"], i, m["milestone_items"]],
                        expected=declaration_["groups"],
                    )
                if not isinstance(terms, list):
                    entry["gaps"].append(
                        {"reason": "invalid_terms", "locator": loc + [m["terms"]], "state": _state(terms)}
                    )
                else:
                    ids = [t.get(m["term_id"]) if isinstance(t, dict) else None for t in terms]
                    ids = [x if type(x) is str and 0 < len(x) <= 128 else None for x in ids]
                    if any(type(x) is not str or not x.strip() for x in ids) or len(
                        set(x for x in ids if type(x) is str)
                    ) != len(ids):
                        entry["gaps"].append({"reason": "term_identity", "locator": loc + [m["terms"]]})
                    for ti, term in enumerate(terms):
                        tl = loc + [m["terms"], ti]
                        if not isinstance(term, dict):
                            entry["gaps"].append({"reason": "invalid_term", "locator": tl})
                            continue
                        _items(
                            entry,
                            "terms",
                            term.get(m["term_items"], _MISSING),
                            group,
                            m,
                            tl + [m["term_items"]],
                            expected=declaration_["groups"],
                            term_id=ids[ti],
                        )
                entry["terms_supplied"] = bool(terms) if isinstance(terms, list) else True
    return parents


def _items(
    entry: dict[str, Any],
    name: str,
    items: Any,
    group: str,
    m: dict[str, Any],
    loc: list[Any],
    *,
    expected: list[str],
    term_id: Any = None,
) -> None:
    if not isinstance(items, list):
        entry["gaps"].append(
            {"reason": "missing_items", "locator": loc, "part": name, "state": _state(items)}
        )
        return
    if len(items) > 256:
        raise ValueError("too many items")
    matches = []
    for i, item in enumerate(items):
        iloc = loc + [i]
        if (
            not isinstance(item, dict)
            or type(item.get(m["item_group"])) is not str
            or not item[m["item_group"]]
            or len(item[m["item_group"]]) > 128
        ):
            entry["gaps"].append({"reason": "invalid_item_key", "locator": iloc, "part": name})
        elif item[m["item_group"]] not in expected:
            entry["gaps"].append(
                {"reason": "extra_item_key", "locator": iloc, "part": name, "group": item[m["item_group"]]}
            )
        elif item[m["item_group"]] == group:
            matches.append((item, iloc))
    if len(matches) != 1:
        entry["gaps"].append({"reason": "item_cardinality", "locator": loc, "part": name})
    for item, iloc in matches:
        if "item_unit_field" in m:
            unit = item.get(m["item_unit_field"], _MISSING)
            if type(unit) is not str or unit != m["item_unit_value"]:
                entry["gaps"].append(
                    {
                        "reason": "item_unit_mismatch",
                        "locator": iloc + [m["item_unit_field"]],
                        "part": name,
                        "state": _state(unit),
                    }
                )
                continue
        value = item.get(m["value"], _MISSING)
        if type(value) is not str or not re.fullmatch(r"[0-9]+", value) or len(value) > 128:
            entry["gaps"].append(
                {
                    "reason": "invalid_value",
                    "locator": iloc + [m["value"]],
                    "part": name,
                    "state": _state(value),
                }
            )
        else:
            record = {"value": value, "locator": iloc + [m["value"]]}
            if name == "terms":
                record["id"] = term_id
            entry[name].append(record)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BlockedError("Time limit reached.", code="budget_exceeded")
    return remaining


def _proof(
    start: str,
    values: list[str],
    basis: str,
    batch: ProofBatch,
    *,
    inequality: bool,
    deadline: float,
) -> dict[str, Any]:
    _remaining(deadline)
    ids = [str(i) for i in range(len(values))]
    rule = declaration(ids, basis)
    if inequality:
        equation = rule["claims"][0]["readings"][0]["equations"][0]
        equation["left"], equation["right"], equation["is"] = equation["right"], equation["left"], "<="
    compiled = compile_rules(**rule)
    operands = {
        "reported": [{"total": start}],
        "records": [{"id": k, "amount": v} for k, v in zip(ids, values, strict=True)],
    }
    decision = decide(compiled, "sum", operands, timeout_seconds=min(30, _remaining(deadline)))
    if not check_decision(compiled, "sum", operands, decision):
        raise ValueError("decision rejected")
    lines = list(checker_questions(compiled, "sum", operands, decision, folded=True))
    expected = sum(
        part["certificate"] is not None
        for entry in decision["readings"]
        for part in (entry, entry["wider"])
        if part is not None
    )
    if len(lines) != expected or (decision["verdict"] in ("SAT", "UNSAT") and not lines):
        raise ValueError("proof questions missing")
    _remaining(deadline)
    difference = sum(map(int, values)) - int(start)
    if decision["verdict"] in ("SAT", "UNSAT"):
        holds = difference <= 0 if inequality else difference == 0
        if holds != (decision["verdict"] == "SAT"):
            raise ValueError("independent arithmetic disagrees")
    return batch.add(
        {
            "verdict": decision["verdict"],
            "reason": decision["reason"],
            "proof": "accepted" if lines else "inapplicable",
            "difference": str(difference),
            "rule": rule,
            "decision": decision,
            "questions": [line.decode("utf-8") for line in lines],
        }
    )


def _calculate(
    parents: list[dict[str, Any]], basis: str, checker: Path, checker_hash: str
) -> list[dict[str, Any]]:
    deadline = time.monotonic() + 120
    batch = ProofBatch(checker, checker_hash, deadline)
    for parent in parents:
        for entry in parent["units"]:
            if time.monotonic() >= deadline:
                raise BlockedError("Time limit reached.", code="budget_exceeded")
            base_gap = any(
                g.get("part") != "terms"
                and g["reason"] not in ("invalid_terms", "term_identity", "invalid_term")
                for g in entry["gaps"]
            )
            term_gap = any(
                g.get("part") == "terms" or g["reason"] in ("invalid_terms", "term_identity", "invalid_term")
                for g in entry["gaps"]
            )
            unknown = {
                "verdict": "UNKNOWN",
                "reason": "incomplete_operands",
                "proof": "inapplicable",
                "difference": None,
            }
            if base_gap or len(entry["start"]) != 1 or len(entry["end"]) != 1:
                entry["inequality"] = dict(unknown)
                entry["balance"] = (
                    {
                        "verdict": "INAPPLICABLE",
                        "reason": "no_terms",
                        "proof": "inapplicable",
                        "difference": None,
                    }
                    if not entry["terms_supplied"]
                    else dict(unknown)
                )
                continue
            start, end = entry["start"][0]["value"], entry["end"][0]["value"]
            entry["inequality"] = _proof(start, [end], basis, batch, inequality=True, deadline=deadline)
            if not entry["terms_supplied"]:
                entry["balance"] = {
                    "verdict": "INAPPLICABLE",
                    "reason": "no_terms",
                    "proof": "inapplicable",
                    "difference": None,
                }
            elif term_gap:
                entry["balance"] = dict(unknown)
            else:
                entry["balance"] = _proof(
                    start,
                    [end, *[x["value"] for x in entry["terms"]]],
                    basis,
                    batch,
                    inequality=False,
                    deadline=deadline,
                )
    batch.finish(check_lines)
    _remaining(deadline)
    return parents


def _batch_parent(parent: dict[str, Any]) -> dict[str, Any]:
    """Keep locators and both outcomes visible. Full operands and certificates stay sealed."""
    units = []
    for unit in parent["units"]:
        item = {key: unit[key] for key in ("locator", "group", "gaps")}
        for relation in ("inequality", "balance"):
            item[relation] = {
                key: unit[relation][key] for key in ("verdict", "proof", "difference", "reason")
            }
        units.append(item)
    return {"locator": parent["locator"], "gaps": parent["gaps"], "units": units}


def _summary(result: dict[str, Any], digest: str, mode: str, details: bool) -> dict[str, Any]:
    units = [u for p in result["parents"] for u in p["units"]]
    checks = [u[k] for u in units for k in ("inequality", "balance")]
    output: dict[str, Any] = {
        "schema": "bettong.nested-balance/1",
        "mode": mode,
        "plan": result["plan"],
        "evidence": digest,
        "qualification": "pending",
        "independent_review": "pending",
        "proof_execution": "fresh" if any(c["proof"] == "accepted" for c in checks) else "no_decisive_checks",
        "scope": "Exact relations on configured operands; extraction and population require independent review.",
        "parents": len(result["parents"]),
        "units": len(units),
        "verdicts": dict(Counter(c["verdict"] for c in checks)),
        "proof": {
            "verified": sum(c["proof"] == "accepted" for c in checks),
            "certificates": sum(len(c.get("questions", [])) for c in checks),
        },
        "gaps": sum(len(p["gaps"]) + sum(len(u["gaps"]) for u in p["units"]) for p in result["parents"]),
        "replay": f"bettong verify --plan {result['plan']} --evidence {digest}",
        "next_action": "Have an independent verifier reconstruct all source mappings and replay proofs.",
    }
    batch = isinstance(result["source"], list)
    if batch:
        output["schema"] = "bettong.nested-balance-batch/1"
        output["documents"] = len(result["source"])
    if details:
        output["parents"] = [_batch_parent(p) for p in result["parents"]] if batch else result["parents"]
        output["source"] = result["source"]
    return output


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
    from bettong.reconcile import (
        _asset,
        _invalid,
        _job_environment,
        _mismatch,
        _read,
        _save,
        solver_available,
    )

    if directory is not None or checkpoint_only or resume is not None or retry is not None:
        raise _invalid()
    if case is None:
        raise _invalid()
    base, spec = case
    spec = _config(spec, _invalid, structure=command == "inspect")
    batch = isinstance(spec["source"], list)
    names = spec["source"] if batch else [spec["source"]]
    documents = []
    sources = []
    size = 0
    try:
        for i, name in enumerate(names):
            raw = _read(base / name, 2 << 20)
            size += len(raw)
            if size > 2 << 20:
                raise BlockedError("Combined source limit reached.", code="budget_exceeded")
            sources.append({"ordinal": i, "name": name, "sha256": sha256_hex(raw)})
            if "source_sha256" in spec and spec["source_sha256"] != sources[-1]["sha256"]:
                raise _mismatch()
            documents.append(_decode(raw))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise _invalid() from None
    if command == "inspect":
        return {
            "schema": "bettong.structure/1",
            "source_bytes": size,
            "next_action": "Declare the parent paths, groups and exactness basis before planning.",
        }
    environment, checker = _job_environment()
    binding = {
        "schema": "bettong.nested-balance-batch-plan/1" if batch else "bettong.nested-balance-plan/1",
        "spec": spec,
        "source": sources if batch else sources[0]["sha256"],
        "environment": environment,
        "rules": ["end <= start", "end + sum(terms) = start when terms are present"],
        "proof_policy": "every eligible relation",
        "sampling": "all",
    }
    pin = digest_of(binding)
    if command == "plan":
        if bindings is not None:
            bindings.append(binding)
        return {
            "schema": binding["schema"],
            "plan": pin,
            "source": [s["sha256"] for s in sources] if batch else binding["source"],
            "checker": environment["checker"],
            "sampling": "all",
            "selection": binding["proof_policy"],
            "z3_available": solver_available(),
            "proof_scope": "Exact relations on configured operands; extraction and population need independent review.",
            "solver_required": False,
            "limits": {"source_bytes": 2 << 20, "units": 256, "calculation_seconds": 120},
            "next_action": f"bettong investigate --plan {pin}",
        }
    if plan != pin:
        raise _mismatch()
    folder = base / (".bettong-" + pin)
    try:
        if command == "investigate":
            guard_git_destination(folder)
            folder.mkdir(mode=0o700, exist_ok=True)
        import os
        import stat

        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise _mismatch()
        parents = _extract(documents if batch else documents[0], spec)
        result = {
            "schema": "bettong.nested-balance-batch-evidence/1"
            if batch
            else "bettong.nested-balance-evidence/1",
            "plan": pin,
            "source": binding["source"],
            "binding": binding,
            "parents": _calculate(parents, spec["basis"], checker, environment["checker"]),
        }
        if command == "verify":
            if (
                evidence is None
                or _asset(folder / evidence, evidence) != result
                or digest_of(result) != evidence
            ):
                raise _mismatch()
            return _summary(result, evidence, "replayed", details)
        return _summary(result, _save(folder, result), "computed", details)
    except ValueError:
        raise BlockedError(
            "The nested reconciliation or proof was not accepted.", code="reconciliation_unverified"
        ) from None
    except OSError:
        raise _mismatch() from None
