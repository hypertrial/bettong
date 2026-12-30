"""Bounded exact threshold census over a declared local snapshot."""

import re
import time
from collections import Counter
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from bettong.canonical import digest_of, sha256_hex
from bettong.errors import BlockedError
from bettong.reconcile_rules import ProofBatch, declaration, evaluate
from bettong.store import guard_git_destination

_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,6})?\Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z\Z")
_SCALE = 1_000_000


def _decimal(value: Any) -> Fraction:
    if type(value) is not str or not _DECIMAL.fullmatch(value):
        raise ValueError("invalid fixed decimal")
    return Fraction(value)


def _date(value: Any) -> datetime:
    if type(value) is not str or not _DATE.fullmatch(value):
        raise ValueError("invalid UTC timestamp")
    return datetime.fromisoformat(value[:-1] + "+00:00")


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
        "source",
        "control",
        "id",
        "category",
        "threshold",
        "metric",
        "minimum",
        "timestamp",
        "from",
        "through",
        "label",
        "required",
    }
    if not isinstance(spec, dict) or set(spec) != fields or spec.get("profile") != "threshold-census":
        raise _invalid()
    if type(spec["basis"]) is not str or not spec["basis"].strip():
        raise BlockedError("Population and exactness basis required.", code="population_required")
    if (
        len(spec["basis"]) > 1024
        or type(spec["source"]) is not str
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.csv", spec["source"])
    ):
        raise _invalid()
    columns = [spec[k] for k in ("id", "category", "metric", "timestamp", "label")]
    if any(type(x) is not str or not x or len(x) > 128 for x in columns) or len(set(columns)) != len(columns):
        raise _invalid()
    if type(spec["required"]) is not str or not spec["required"] or len(spec["required"]) > 128:
        raise _invalid()
    if (
        type(spec["control"]) is not str
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.txt", spec["control"])
        or spec["control"].casefold() == spec["source"].casefold()
    ):
        raise _invalid()
    try:
        cutoff, minimum = _decimal(spec["threshold"]), _decimal(spec["minimum"])
        start, end = _date(spec["from"]), _date(spec["through"])
        if start > end:
            raise ValueError("reversed range")
    except ValueError:
        raise _invalid() from None
    raw = _read(base / spec["source"], 2 << 20)
    control_raw = _read(base / spec["control"], 128)
    try:
        if os.path.samestat((base / spec["source"]).stat(), (base / spec["control"]).stat()):
            raise _invalid()
    except OSError:
        raise _mismatch() from None
    if command == "inspect":
        return {
            "schema": "bettong.census-structure/1",
            "source_bytes": len(raw),
            "next_action": "Plan the declared census.",
        }
    environment, checker = _job_environment()
    binding = {
        "schema": "bettong.threshold-census-plan/1",
        "spec": spec,
        "proof_policy": "check every decisive result",
        "source": sha256_hex(raw),
        "control": sha256_hex(control_raw),
        "environment": environment,
        "rules": "closed UTC interval; exact label; metric at least minimum; partition by category threshold; integer scale 1000000",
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
            "source": binding["source"],
            "control": binding["control"],
            "proof_scope": "Exact count and scaled sums on extracted operands; selection and completeness require independent review.",
            "limits": {
                "rows": 256,
                "source_bytes": 2 << 20,
                "control_bytes": 128,
                "calculation_seconds": 120,
                "asset_bytes": _MAX_ASSET,
            },
            "next_action": f"bettong investigate --plan {pin}",
        }
    if pin != plan:
        raise _mismatch()
    if not re.fullmatch(rb"[0-9]{1,9}(?:\r?\n)?", control_raw):
        raise _invalid()
    control = int(control_raw.rstrip(b"\r\n"))
    folder = base / (".bettong-" + pin)
    try:
        if command == "investigate":
            guard_git_destination(folder)
            folder.mkdir(mode=0o700, exist_ok=True)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise _mismatch()
        data = _table(raw, ",")
        if not data or not 1 <= len(data) - 1 <= 256 or any(data[0].count(c) != 1 for c in columns):
            raise _invalid()
        positions = [data[0].index(c) for c in columns]
        items = [[row[i] for i in positions] for row in data[1:]]
        if any(len(x) > 128 for row in items for x in row):
            raise _invalid()
        counts = Counter(row[0] for row in items)
        rows = []
        buckets: dict[str, list[tuple[str, int]]] = {"below": [], "at_or_above": [], "empty": []}
        all_values: list[tuple[str, int]] = []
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
            if amount is not None:
                all_values.append((identity, int(amount * _SCALE)))
            selected = not gaps
            bucket = (
                ("empty" if cat is None else "below" if cat < cutoff else "at_or_above") if selected else None
            )
            if bucket is not None and amount is not None:
                buckets[bucket].append((identity, int(amount * _SCALE)))
            rows.append(
                {
                    "row": ordinal,
                    "id": identity,
                    "category": category,
                    "metric": metric,
                    "timestamp": timestamp,
                    "label": label,
                    "gaps": gaps,
                    "selected": None if gaps else selected,
                    "bucket": bucket,
                }
            )
        gap_count = sum(bool(row["gaps"]) for row in rows)
        if not gap_count and (
            sum(len(entries) for entries in buckets.values()) != len(items)
            or sum(value for entries in buckets.values() for _, value in entries)
            != sum(value for _, value in all_values)
        ):
            raise ValueError("partition disagrees with source")
        deadline = time.monotonic() + 120
        batch = ProofBatch(checker, environment["checker"], deadline)

        def proof(values: list[tuple[str, int]], method: str, report: int) -> dict[str, Any]:
            if gap_count or not values:
                return {
                    "verdict": "UNKNOWN",
                    "proof": "inapplicable",
                    "reason": "invalid_rows" if gap_count else "empty_population",
                    "questions": [],
                }
            if time.monotonic() >= deadline:
                raise BlockedError("Time limit reached.", code="budget_exceeded")
            result = evaluate(
                declaration([k for k, _ in values], spec["basis"], method),
                [(k, str(v)) for k, v in values],
                [str(report)],
                checker,
                environment["checker"],
                batch=batch,
            )
            if time.monotonic() >= deadline:
                raise BlockedError("Time limit reached.", code="budget_exceeded")
            return result

        population = proof(all_values, "count", control)
        result_buckets: dict[str, Any] = {}
        for name, entries in buckets.items():
            scaled = sum(v for _, v in entries)
            result_buckets[name] = {
                "count": None if gap_count else len(entries),
                "sum": None if gap_count else str(Fraction(scaled, _SCALE)),
                "count_proof": proof(entries, "count", len(entries)),
                "sum_proof": proof(entries, "sum", scaled),
            }
        total_sum_proof = proof(all_values, "sum", sum(v for _, v in all_values))
        partition_proof = proof(
            [(name, len(entries)) for name, entries in buckets.items()], "sum", len(items)
        )
        batch.finish()
        result = {
            "schema": "bettong.threshold-census-evidence/1",
            "plan": pin,
            "binding": binding,
            "rows": rows,
            "gaps": gap_count,
            "population": population,
            "total_sum_proof": total_sum_proof,
            "partition_count_proof": partition_proof,
            "count": None if gap_count else len(items),
            "sum": None if gap_count else str(Fraction(sum(v for _, v in all_values), _SCALE)),
            "buckets": result_buckets,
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

        def public_proof(value: dict[str, Any]) -> dict[str, Any]:
            return {k: v for k, v in value.items() if k not in ("decision", "questions")}

        public_buckets = {
            name: {
                "count": entry["count"],
                "sum": entry["sum"],
                "count_proof": public_proof(entry["count_proof"]),
                "sum_proof": public_proof(entry["sum_proof"]),
            }
            for name, entry in result_buckets.items()
        }
        out: dict[str, Any] = {
            "schema": "bettong.threshold-census/1",
            "plan": pin,
            "evidence": digest,
            "mode": mode,
            "qualification": "pending",
            "independent_review": "pending",
            "proof_scope": "Exact count and scaled sums on extracted operands; selection and completeness require independent review.",
            "gaps": gap_count,
            "population": public_proof(population),
            "total_sum_proof": public_proof(total_sum_proof),
            "partition_count_proof": public_proof(partition_proof),
            "count": result["count"],
            "sum": result["sum"],
            "buckets": public_buckets,
            "replay": f"bettong verify --plan {pin} --evidence {digest}",
        }
        if command == "verify" and batch.claims:
            out["proof_execution"] = "fresh"
        if details:
            out["rows"] = rows
            out["evidence_reference"] = {"asset": digest, "proofs": "sealed evidence"}
        return out
    except (ValueError, IndexError):
        raise BlockedError(
            "The census or proof was not accepted.", code="reconciliation_unverified"
        ) from None
    except OSError:
        raise _mismatch() from None
