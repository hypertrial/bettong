"""Validate declarations correcting a previously exposed rule."""

from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from bettong.contracts import contract_content_sha256, reading_bases
from bettong.documents import reading_quotes
from bettong.errors import BettongError, BlockedError
from bettong.store import Store


def _unsupported() -> BlockedError:
    return BlockedError(
        "the declared rule correction is not supported by the recorded history",
        code="correction_not_supported",
        next_action="Restore the original history or declare a correction supported by an independent finding.",
    )


def _quotes(contract: Mapping[str, Any], claim: str, name: str) -> set[str]:
    return reading_quotes(next(c for c in contract["claims"] if c["id"] == claim), name)


def validate_replacements(
    store: Store, events: Sequence[Mapping[str, Any]], contract: Mapping[str, Any]
) -> dict[str, dict[str, str]]:
    """Validate replacements against the ledger and return claim/readings mapped to prior bases.

    The supplied events are the complete history to recheck, or the prefix before a results marker.
    Raises BlockedError (correction_not_supported) for unsupported declarations; reads stored assets.
    """
    declarations = contract.get("replaces", [])
    if not declarations:
        return {}
    try:
        now_bases = reading_bases(contract)
        snapshots = []
        for i, event in enumerate(events):
            if event["phase"] == "results_started" and event["status"] == "ok":
                old = store.get_asset(event["outputs"]["started"])["contract"]
                if contract_content_sha256(old) != event["inputs"]["contract"]:
                    raise _unsupported()
                snapshots.append((i, old, reading_bases(old)))
        result: dict[str, dict[str, str]] = {}
        for declaration in declarations:
            claim, name, original = (declaration[k] for k in ("claim", "reading", "instead_of"))
            new_basis = now_bases[claim][name]
            reference = declaration["finding"]
            index, event = next((i, e) for i, e in enumerate(events) if e["hash"] == reference["event"])
            if event["status"] != "ok" or event["phase"] not in ("record_finding", "review_contradictions"):
                raise _unsupported()
            findings = store.get_asset(event["outputs"]["findings"])
            finding = next(f for f in findings if f["target"]["entry"] == reference["entry"])
            if finding["finding"] != "our-reading":
                raise _unsupported()
            finding_basis = finding.get("reading") or finding.get("rule")
            prior = next(
                (old, bases)
                for i, old, bases in snapshots
                if i < index
                and old["version"] < contract["version"]
                and contract_content_sha256(old) == event["inputs"]["contract"]
                and original in bases.get(claim, {}).values()
            )
            old, bases = prior
            old_name = next(n for n, base in bases[claim].items() if base == original)
            if finding_basis != original:
                # A shared-table correction must affect the finding's specific reading and
                # the corrected reading, not merely another reading under either claim.
                source_claim, source_name = next(
                    (c, n)
                    for c, readings in bases.items()
                    if finding["target"]["claim"] in (None, c)
                    for n, base in readings.items()
                    if base == finding_basis
                )
                old_tables = {t["id"]: t for t in old["tables"]}
                new_tables = {t["id"]: t for t in contract["tables"]}
                changed = {t for t in old_tables.keys() & new_tables.keys() if old_tables[t] != new_tables[t]}
                relevant = set()
                for table in changed:
                    patched = deepcopy(old)
                    patched["tables"] = [new_tables[table] if t["id"] == table else t for t in old["tables"]]
                    modified = reading_bases(patched)
                    if (
                        modified[source_claim][source_name] != finding_basis
                        and modified[claim][old_name] != original
                    ):
                        relevant.add(table)
                patched = deepcopy(old)
                patched["tables"] = [new_tables[t["id"]] if t["id"] in relevant else t for t in old["tables"]]
                if not relevant or reading_bases(patched)[claim][old_name] != new_basis:
                    raise _unsupported()
            quotes = {" ".join(c["quote"].split()) for c in finding["cites"]}
            if not (quotes & (_quotes(contract, claim, name) - _quotes(old, claim, old_name))):
                raise _unsupported()
            if any(
                new_basis in values.values()
                for i, _, all_bases in snapshots
                if i < index
                for values in all_bases.values()
            ):
                raise _unsupported()
            session = event["actor"]["session_id"]
            if event["actor"]["role"] != "falsifier" or any(
                e["actor"]["session_id"] == session
                and (e["actor"]["role"] == "operator" or e["phase"] == "freeze_contract")
                for e in events
            ):
                raise _unsupported()
            by_claim = result.setdefault(claim, {})
            if name in by_claim or original in by_claim.values():
                raise _unsupported()
            by_claim[name] = original
        return result
    except (BettongError, KeyError, TypeError, ValueError, StopIteration, IndexError):
        raise _unsupported() from None
