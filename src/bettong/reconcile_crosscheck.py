"""Local diagnostic reconstruction; not a substitute for proof or independent review."""

from collections import Counter, defaultdict
from fractions import Fraction
from pathlib import Path
from typing import Any

from bettong.canonical import digest_of, sha256_hex
from bettong.reconcile import _MAX_FILE, _content, _read, _read_rows, _table
from bettong.reconcile_census import _date, _decimal


def _pinned(folder: Path, name: str, digest: str, limit: int) -> bytes:
    # Names are part of the validated plan; reject traversal even for an invalid caller.
    if not isinstance(name, str) or Path(name).name != name or name in ("", ".", ".."):
        raise ValueError
    raw = _read(folder / name, limit)
    if sha256_hex(raw) != digest:
        raise ValueError
    return raw


def _tables(folder: Path, binding: dict[str, Any], result: dict[str, Any]) -> None:
    spec = binding["spec"]
    groups: dict[str, dict[str, list[list[Any]]]] = {
        g: {"records": [], "reports": []} for g in spec["groups"]
    }
    for kind, fields in (("records", ("group", "id", "amount")), ("reports", ("group", "total"))):
        original = _pinned(folder, spec[kind], binding["sources"][kind], _MAX_FILE)
        content = _content(spec, kind, original)
        if sha256_hex(content) != binding["content"][kind]:
            raise ValueError
        exports = {
            k: _pinned(folder, ex["file"], binding["exports"][k], _MAX_FILE)
            for k, ex in spec["exports"].items()
        }
        rows = _read_rows(spec, kind, content, exports)
        positions = [rows[0].index(spec["columns"][key]) for key in fields]
        from bettong.reconcile import _format

        start = {"json": 0, "jsonl": 1, "parquet": 0}.get(_format(spec, kind), 2)
        for ordinal, row in enumerate(rows[1:], start):
            group, *fields_values = (row[i] for i in positions)
            groups.setdefault(group, {"records": [], "reports": []})[kind].append([ordinal, *fields_values])
    if set(groups) != set(result["groups"]):
        raise ValueError
    for name, operands in groups.items():
        output = result["groups"][name]
        if output["operands"] != operands:
            raise ValueError
        if name not in spec["groups"]:
            if output["verdict"] != "UNKNOWN" or output["difference"] is not None:
                raise ValueError
            continue
        records, reports = operands["records"], operands["reports"]
        counts = Counter(row[1] for row in records)
        expected = set(spec["ids"])
        if (
            output["duplicates"] != sorted(k for k, v in counts.items() if v > 1)
            or output["missing"] != sorted(expected - counts.keys())
            or output["extra"] != sorted(counts.keys() - expected)
        ):
            raise ValueError
        if output["verdict"] in ("SAT", "UNSAT"):
            if (
                set(counts) != expected
                or any(n != 1 for n in counts.values())
                or len(reports) != 1
                or not records
            ):
                raise ValueError
            method = spec["claim"]
            values = [int(row[2]) for row in records] if method != "count" else []
            if method == "count":
                actual = Fraction(len(records))
            elif method == "sum":
                actual = Fraction(sum(values))
            elif method == "mean":
                actual = Fraction(sum(values), len(values))
            elif method == "min":
                actual = Fraction(min(values))
            elif method == "max":
                actual = Fraction(max(values))
            else:
                raise ValueError
            difference = actual - Fraction(reports[0][1])
            if (
                output["recomputed"] != str(actual)
                or output["difference"] != str(difference)
                or (output["verdict"] == "SAT") != (difference == 0)
            ):
                raise ValueError
        elif output["verdict"] != "UNKNOWN" or output["difference"] is not None:
            raise ValueError


def _revision(folder: Path, binding: dict[str, Any], result: dict[str, Any]) -> None:
    spec = binding["spec"]
    original = _pinned(folder, spec["original"], binding["original"], 2 << 20)
    _pinned(folder, spec["restored"], binding["restored"], 2 << 20)
    if binding["original"] != binding["restored"] or len(result["editions"]) != len(spec["editions"]):
        raise ValueError
    if "repair" in spec:
        repair = spec["repair"]
        patched = _pinned(folder, repair["file"], repair["sha256"], 2 << 20)
        deleted = set(repair["delete_lines"])
        lines = original.splitlines(keepends=True)
        if (
            not deleted
            or max(deleted) > len(lines)
            or patched != b"".join(line for index, line in enumerate(lines, 1) if index not in deleted)
        ):
            raise ValueError
    parsed: dict[str, list[tuple[int, str, str]]] = {}
    for name, digest in binding["sources"].items():
        raw_rows = _table(_pinned(folder, name, digest, 2 << 20), ",")
        ki, vi = raw_rows[0].index(spec["key"]), raw_rows[0].index(spec["value"])
        parsed[name] = [(i, row[ki], row[vi]) for i, row in enumerate(raw_rows[1:], 2)]

    def grouped(rows: list[tuple[int, str, str]]) -> dict[str, list[str]]:
        groups: dict[str, list[str]] = defaultdict(list)
        for _, key, value in rows:
            groups[key].append(value)
        return groups

    previous = None
    for edition, output in zip(spec["editions"], result["editions"], strict=True):
        source = grouped(parsed[edition["source"]])
        updates: list[str] = (
            []
            if previous is None
            else sorted(
                k
                for k in previous.keys() | source.keys()
                if Counter(previous.get(k, [])) != Counter(source.get(k, []))
            )
        )
        if output["updates"] != updates:
            raise ValueError
        for kind in ("source", "proposed", "repaired"):
            rows = parsed[edition[kind]]
            current = grouped(rows)
            table = output["tables"][kind]
            shared = source.keys() & current.keys()
            checks = {
                "rows": [{"row": i, "key": k, "value": v} for i, k, v in rows],
                "missing": sorted(set(spec["ids"]) - current.keys()),
                "extra": sorted(current.keys() - set(spec["ids"])),
                "duplicates": sorted(k for k, v in current.items() if len(v) > 1),
                "unknown": sorted(
                    k
                    for k, v in current.items()
                    if not k
                    or any(not x for x in v)
                    or (kind != "source" and k in source and any(not x for x in source[k]))
                ),
                "mismatched": []
                if kind == "source"
                else sorted(
                    k
                    for k in shared
                    if k and all(source[k]) and all(current[k]) and Counter(source[k]) != Counter(current[k])
                ),
                "changed_missing_state": sorted(
                    k
                    for k in shared
                    if len(source[k]) == len(current[k])
                    and Counter(map(bool, source[k])) != Counter(map(bool, current[k]))
                ),
                "source_only": [] if kind == "source" else sorted(source.keys() - current.keys()),
                "table_only": [] if kind == "source" else sorted(current.keys() - source.keys()),
            }
            if any(table[k] != v for k, v in checks.items()):
                raise ValueError
            population = table["population"]
            if any(population[k] != checks[k] for k in ("missing", "extra", "duplicates")):
                raise ValueError
            if population["verdict"] in ("SAT", "UNSAT"):
                if checks["missing"] or checks["extra"] or checks["duplicates"]:
                    raise ValueError
                difference = len(rows) - len(spec["ids"])
                if (
                    population["recomputed"] != str(len(rows))
                    or population["difference"] != str(difference)
                    or (population["verdict"] == "SAT") != (difference == 0)
                ):
                    raise ValueError
            elif population["verdict"] != "UNKNOWN" or population["difference"] is not None:
                raise ValueError
        previous = source


def _census(folder: Path, binding: dict[str, Any], result: dict[str, Any]) -> None:
    spec = binding["spec"]
    data = _table(_pinned(folder, spec["source"], binding["source"], 2 << 20), ",")
    control = int(_pinned(folder, spec["control"], binding["control"], 128).strip())
    if not data or not 1 <= len(data) - 1 <= 256:
        raise ValueError
    positions = [data[0].index(spec[k]) for k in ("id", "category", "metric", "timestamp", "label")]
    items = [[row[i] for i in positions] for row in data[1:]]
    counts = Counter(row[0] for row in items)
    start, end = _date(spec["from"]), _date(spec["through"])
    cutoff, minimum = _decimal(spec["threshold"]), _decimal(spec["minimum"])
    rows = []
    buckets: dict[str, list[Fraction]] = {k: [] for k in ("below", "at_or_above", "empty")}
    for ordinal, (identity, category, metric, timestamp, label) in enumerate(items, 2):
        gaps = []
        if not identity.strip():
            gaps.append("missing_id")
        if counts[identity] != 1:
            gaps.append("duplicate_id")
        try:
            amount = _decimal(metric)
        except ValueError:
            amount = None
            gaps.append("invalid_metric")
        try:
            when = _date(timestamp)
        except ValueError:
            when = None
            gaps.append("invalid_timestamp")
        try:
            cat = _decimal(category) if category else None
        except ValueError:
            cat = None
            gaps.append("invalid_category")
        if label != spec["required"]:
            gaps.append("label_mismatch")
        if when is not None and not start <= when <= end:
            gaps.append("timestamp_outside_window")
        if amount is not None and amount < minimum:
            gaps.append("metric_below_minimum")
        bucket = None if gaps else "empty" if cat is None else "below" if cat < cutoff else "at_or_above"
        if bucket is not None:
            if amount is None:
                raise ValueError
            buckets[bucket].append(amount)
        rows.append(
            {
                "row": ordinal,
                "id": identity,
                "category": category,
                "metric": metric,
                "timestamp": timestamp,
                "label": label,
                "gaps": gaps,
                "selected": None if gaps else True,
                "bucket": bucket,
            }
        )
    gap_count = sum(bool(row["gaps"]) for row in rows)
    if result["rows"] != rows or result["gaps"] != gap_count:
        raise ValueError
    if set(result["buckets"]) != set(buckets):
        raise ValueError

    def decisive(proof: dict[str, Any], actual: int, reported: int) -> None:
        difference = actual - reported
        if (
            proof["proof"] != "accepted"
            or proof["recomputed"] != str(actual)
            or proof["difference"] != str(difference)
            or proof["verdict"] != ("SAT" if difference == 0 else "UNSAT")
        ):
            raise ValueError

    def unknown(proof: dict[str, Any], reason: str) -> None:
        if proof["verdict"] != "UNKNOWN" or proof["proof"] != "inapplicable" or proof["reason"] != reason:
            raise ValueError

    if gap_count:
        proofs = [result["population"], result["total_sum_proof"], result["partition_count_proof"]]
        proofs += [result["buckets"][k][p] for k in buckets for p in ("count_proof", "sum_proof")]
        for proof in proofs:
            unknown(proof, "invalid_rows")
        if result["count"] is not None or result["sum"] is not None:
            raise ValueError
    else:
        decisive(result["population"], len(items), control)
        total = sum((v for b in buckets.values() for v in b), Fraction())
        scaled = total * 1_000_000
        if scaled.denominator != 1:
            raise ValueError
        decisive(result["total_sum_proof"], int(scaled), int(scaled))
        decisive(result["partition_count_proof"], len(items), len(items))
        if result["count"] != len(items) or result["sum"] != str(
            sum((v for b in buckets.values() for v in b), Fraction())
        ):
            raise ValueError
    for name, values in buckets.items():
        entry = result["buckets"][name]
        if not gap_count:
            if values:
                scaled = sum(values, Fraction()) * 1_000_000
                if scaled.denominator != 1:
                    raise ValueError
                decisive(entry["count_proof"], len(values), len(values))
                decisive(entry["sum_proof"], int(scaled), int(scaled))
            else:
                unknown(entry["count_proof"], "empty_population")
                unknown(entry["sum_proof"], "empty_population")
        if entry["count"] != (None if gap_count else len(values)) or entry["sum"] != (
            None if gap_count else str(sum(values, Fraction()))
        ):
            raise ValueError


def check(folder: Path, binding: dict[str, Any], result: dict[str, Any]) -> None:
    """Reconstruct pinned inputs and detailed replay output; raise on any disagreement."""
    try:
        if result["mode"] != "replayed" or result["plan"] != digest_of(binding):
            raise ValueError
        schema = binding["schema"]
        function = {
            "bettong.reconciliation-plan/1": _tables,
            "bettong.keyed-revision-plan/1": _revision,
            "bettong.threshold-census-plan/1": _census,
        }[schema]
        function(folder, binding, result)
    except Exception:
        raise ValueError("Local reconstruction did not agree.") from None
