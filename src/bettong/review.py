"""Deterministic selection and evidence sheets for contradiction review."""

import hashlib
import sqlite3
import tempfile
from collections.abc import Iterable, Mapping
from contextlib import closing
from fractions import Fraction
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of, loads_strict
from bettong.contracts import reading_bases
from bettong.documents import _citations, rules_of
from bettong.example import sides
from bettong.headline import missing_inputs
from bettong.wording import in_words


def _rows(record: Mapping[str, Any]) -> dict[str, list[dict[str, str]]]:
    return {
        table: sorted((dict(row["values"]) for row in rows), key=canonical_json_bytes)
        for table, rows in sorted(record["rows"].items())
    }


def _encoded_rows(record: Mapping[str, Any], cache: dict[tuple[Any, ...], bytes]) -> bytes:
    """Encode the streaming schema once, falling back to the general review encoder.

    The caller owns the bounded cache; keys contain values, never mutable row objects.
    """
    tables = record.get("rows")
    if type(tables) is not dict or set(tables) != {"daily", "hourly"}:
        return canonical_json_bytes(_rows(record))
    encoded: dict[str, list[bytes]] = {}
    for table, fields in (("daily", ("max", "mean")), ("hourly", ("flag", "hour", "value"))):
        rows = tables[table]
        if type(rows) is not list:
            return canonical_json_bytes(_rows(record))
        items = []
        for row in rows:
            if type(row) is not dict or set(row) != {"values"}:
                return canonical_json_bytes(_rows(record))
            values = row["values"]
            if (
                type(values) is not dict
                or set(values) != set(fields)
                or any(type(values[field]) not in (str, type(None)) for field in fields)
            ):
                return canonical_json_bytes(_rows(record))
            key = tuple(values[field] for field in fields)
            if table == "hourly":
                item = cache.get(key)
                if item is None:
                    item = canonical_json_bytes(values)
                    if len(cache) < 4096:
                        cache[key] = item
            else:
                item = canonical_json_bytes(values)
            items.append(item)
        encoded[table] = sorted(items)
    return (
        b'{"daily":[' + b",".join(encoded["daily"]) + b'],"hourly":[' + b",".join(encoded["hourly"]) + b"]}"
    )


def row_hash(record: Mapping[str, Any]) -> str:
    """Hash row texts without source or row references, in canonical order."""
    return digest_of(_rows(record))


def _entry(
    reason: str,
    claim: str,
    bases: list[str],
    unit: str | None,
    rows: dict[str, Any] | None,
    group: int = 0,
    members: str | None = None,
) -> dict[str, Any]:
    return {
        "entry": digest_of([reason, bases, unit, rows]),
        "reason": reason,
        "claim": claim,
        "bases": bases,
        "unit": unit,
        "rows": None if rows is None else digest_of(rows),
        "group": group,
        "members": members,
    }


def _membership(reason: str, members: Iterable[str]) -> str:
    # This is canonical JSON for [reason, [sorted member digests]], streamed from SQLite.
    hasher = hashlib.sha256()
    hasher.update(b"[" + canonical_json_bytes(reason) + b",[")
    first = True
    for member in members:
        if not first:
            hasher.update(b",")
        first = False
        hasher.update(canonical_json_bytes(member))
    hasher.update(b"]]")
    return hasher.hexdigest()


def select_entries(contract: Mapping[str, Any], records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Select reviews from a single pass over checked records using bounded working memory."""
    rules = rules_of(contract["tables"], contract["claims"])
    bases = reading_bases(contract)
    exact = {
        claim: {r.id for r in value.readings if r.assumed_exact} for claim, value in rules.claims.items()
    }
    result: list[dict[str, Any]] = []
    exact_seen: set[tuple[str, str]] = set()
    with tempfile.TemporaryDirectory() as directory:
        with closing(sqlite3.connect(f"{directory}/selection.sqlite")) as db:
            db.execute(
                "CREATE TABLE entries (claim TEXT, reason TEXT, selection TEXT, entry TEXT, body TEXT)"
            )
            for record in records:
                if record["verdict"] != "UNSAT":
                    continue
                claim = record["subject"]["grain"]["claim_id"]
                late = set(record["late"])
                selected_bases = sorted(value for name, value in bases[claim].items() if name not in late)
                decision = (
                    loads_strict(record["derivation"]["payload"])
                    if record["derivation"]["kind"] == "declared"
                    else {}
                )
                review = decision.get("review", [])
                reasons = [reason for reason in ("fits_wider", "wider_undecided") if reason in review]
                fitting_late = {
                    item["id"]
                    for item in decision.get("readings", [])
                    if item["id"] in late and item["result"] == "fits"
                }
                if fitting_late:
                    reasons.append("late_fits")
                if missing_inputs(rules, claim, record):
                    reasons.append("with_gaps")
                if "assumed_exact" in review:
                    for name in exact[claim] - late:
                        key = (claim, bases[claim][name])
                        if key not in exact_seen:
                            result.append(_entry("assumed_exact", claim, [key[1]], None, None))
                            exact_seen.add(key)
                if not reasons and "assumed_exact" not in review:
                    reasons.append("sample")
                rows = _rows(record)
                unit = record["subject"]["ref"]
                for reason in reasons:
                    reason_bases = (
                        sorted(set(selected_bases) | {bases[claim][name] for name in fitting_late})
                        if reason == "late_fits"
                        else selected_bases
                    )
                    selection = digest_of([reason_bases, unit, rows])
                    entry = _entry(reason, claim, reason_bases, unit, rows)
                    db.execute(
                        "INSERT INTO entries VALUES (?, ?, ?, ?, ?)",
                        (
                            claim,
                            reason,
                            selection,
                            entry["entry"],
                            canonical_json_bytes(entry).decode("utf-8"),
                        ),
                    )
            db.execute("CREATE INDEX ordering ON entries (claim, reason, selection, entry)")
            categories = db.execute(
                "SELECT claim, reason, COUNT(*) FROM entries GROUP BY claim, reason"
            ).fetchall()
            for claim, reason, count in categories:
                limit = 20 if reason == "sample" or count > 100 else count
                entries = db.execute(
                    "SELECT body FROM entries WHERE claim = ? AND reason = ? ORDER BY selection, entry LIMIT ?",
                    (claim, reason, limit),
                )
                result.extend(loads_strict(row[0]) for row in entries)
                if reason != "sample" and count > 100:
                    members = db.execute(
                        "SELECT entry FROM entries WHERE claim = ? AND reason = ? ORDER BY entry",
                        (claim, reason),
                    )
                    membership = _membership(reason, (row[0] for row in members))
                    # A group binds its full membership, so a changed unsampled unit changes its identity.
                    group_bases = sorted(bases[claim].values())
                    group = _entry(reason, claim, group_bases, None, None, count, membership)
                    group["entry"] = digest_of([reason, group_bases, None, None, membership])
                    result.append(group)
    # Two claims may name the same rule over the same rows. The entry deliberately excludes claim
    # names so a rename cannot evade an adverse finding. Write just one sheet for each such identity.
    unique: dict[str, dict[str, Any]] = {}
    for item in sorted(result, key=lambda entry: (entry["claim"], entry["reason"], entry["entry"])):
        unique.setdefault(item["entry"], item)
    return list(unique.values())


def sheet(
    contract: Mapping[str, Any], entry: Mapping[str, Any], record: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Return the rule and available evidence for one selected entry."""
    rules = rules_of(contract["tables"], contract["claims"])
    claim = next(item for item in contract["claims"] if item["id"] == entry["claim"])
    result: dict[str, Any] = {
        "entry": dict(entry),
        "words": in_words(contract, rules),
        "cites": [cite for _, _, cites, _ in _citations(claim) for cite in (cites or [])],
        "limits": {reading["id"]: reading["uses"] for reading in claim.get("readings", [])},
        "rows": None,
        "sides": None,
        "discrepancies": None,
    }
    if record is not None:
        rows = _rows(record)
        computed = sides(rules, entry["claim"], rows)
        discrepancies: dict[str, Any] = {}
        for reading, equations in computed.items():
            if isinstance(equations, dict):
                discrepancies[reading] = equations
                continue
            discrepancies[reading] = [
                str(Fraction(equation["left"]["value"]) - Fraction(equation["right"]["value"]))
                for equation in equations
            ]
        result.update(rows=rows, sides=computed, discrepancies=discrepancies)
    return result
