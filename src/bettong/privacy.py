"""Restrictions inherited from source and document history and aggregate disclosure checks."""

import stat
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import PolicyDeniedError
from bettong.store import Store

_VERDICTS = ("SAT", "UNSAT", "UNKNOWN", "TIMEOUT", "ERROR", "UNAVAILABLE")


def _denied(code: str) -> PolicyDeniedError:
    return PolicyDeniedError(
        "the requested disclosure is not permitted",
        code=code,
        next_action="Use an approved private destination or revise the disclosure policy.",
    )


def _policy(item: Mapping[str, Any], sha: str) -> dict[str, Any]:
    licence = item.get("licence")
    disclosure = item.get("disclosure")
    if (
        not isinstance(licence, str)
        or not licence.strip()
        or (
            "disclosure" in item
            and not (
                isinstance(disclosure, Mapping)
                and disclosure.keys() == {"min_cell"}
                and type(disclosure["min_cell"]) is int
                and disclosure["min_cell"] >= 5
            )
        )
    ):
        raise _denied("restricted_source")
    result: dict[str, Any] = {"sha256": sha, "licence": licence}
    if isinstance(disclosure, Mapping):
        result["disclosure"] = dict(disclosure)
    return result


def document_restrictions(documents: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return distinct restrictions for restricted documents and their text copies."""
    found = []
    for document in documents:
        if document.get("restricted") is True:
            for key in ("sha256", "text_sha256"):
                sha = document.get(key)
                if not isinstance(sha, str):
                    raise _denied("restricted_source")
                found.append(_policy(document, sha))
    return _distinct(found)


def _distinct(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [value for _, value in sorted({canonical_json_bytes(item): item for item in items}.items())]


def restrictions(
    store: Store,
    events: Sequence[Mapping[str, Any]],
    contract: Mapping[str, Any],
    sources: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Rebuild applicable restrictions from successful ledger events and current inputs.

    Missing referenced assets propagate store errors. Source restrictions remain attached to bytes once seen.
    """
    policies: list[dict[str, Any]] = []
    acquired: dict[str, set[str]] = defaultdict(set)
    hashes = {item["sha256"] for item in sources}
    frozen: set[tuple[str, str]] = set()
    reviewer: list[dict[str, Any]] = []

    def include_documents(documents: Sequence[Mapping[str, Any]]) -> None:
        hashes.update(doc[key] for doc in documents for key in ("sha256", "text_sha256"))
        policies.extend(document_restrictions(documents))

    include_documents(contract.get("documents", []))
    for event in events:
        if event.get("status") != "ok":
            continue
        phase = event.get("phase")
        outputs = event.get("outputs", {})
        if phase == "acquire_sources":
            registry = store.get_asset(event["inputs"]["registry"])
            items = store.get_asset(outputs["sources"])
            by_id = {item["id"]: item for item in registry["sources"]}
            for item in items:
                acquired[item["id"]].add(item["sha256"])
                source = by_id[item["id"]]
                if source.get("restricted") is True:
                    policies.append(_policy(source, item["sha256"]))
        elif phase == "register_sources":
            registry = store.get_asset(outputs["registry"])
            for source in registry["sources"]:
                if source.get("restricted") is True:
                    policies.extend(_policy(source, sha) for sha in acquired[source["id"]])
            if "restricted_documents" in outputs:
                policies.extend(document_restrictions(store.get_asset(outputs["restricted_documents"])))
        elif phase == "results_started":
            started = store.get_asset(outputs["started"])
            # History may carry earlier counts or compare rows even after a source is replaced.
            include_documents(started["contract"].get("documents", []))
            hashes.update(item["sha256"] for item in store.get_asset(started["sources"]))
        elif phase == "freeze_contract":
            for name, policy in outputs.items():
                if name.startswith("restricted/"):
                    frozen.add((name.split("/")[1], policy))
        elif phase in ("review_contradictions", "record_finding"):
            findings = store.get_asset(outputs["findings"])
            for finding in findings if isinstance(findings, list) else [findings]:
                reviewer.extend(document_restrictions(finding.get("documents", [])))
    # Freeze has a ledger but no store. Until the policy itself is registered, an applicable pin
    # without a known licence must block all exports, including a retry under a different contract.
    known = {(item["sha256"], digest_of(item)) for item in policies + reviewer}
    if any(sha in hashes for sha, _ in frozen - known):
        raise _denied("restricted_source")
    return _distinct([item for item in policies if item["sha256"] in hashes] + reviewer)


def summary(audit: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Return the permitted anonymous aggregate, or raise disclosure_denied."""
    restrictions_ = audit.get("restrictions", [])
    totals = audit.get("verdict_totals")
    if (
        not restrictions_
        or len(audit.get("claims", {})) != 1
        or not isinstance(totals, Mapping)
        or set(totals) != set(_VERDICTS)
        or any(type(totals[v]) is not int or totals[v] < 0 for v in _VERDICTS)
        or any("disclosure" not in item for item in restrictions_)
    ):
        raise _denied("disclosure_denied")
    minimum = max(5, *(item["disclosure"]["min_cell"] for item in restrictions_))
    populated = [totals[v] for v in _VERDICTS if totals[v]]
    if len(populated) < 2 or any(n < minimum for n in populated):
        raise _denied("disclosure_denied")
    result = {"verdicts": {v: totals[v] for v in _VERDICTS}, "units": sum(populated)}
    contract = audit["contract_content_sha256"]
    disclosed = False
    for event in events:
        if event.get("status") != "ok":
            continue
        phase = event.get("phase")
        if phase == "results_started" and (disclosed or event.get("inputs", {}).get("contract") != contract):
            raise _denied("disclosure_denied")
        if phase == "export_summary":
            if event.get("outputs", {}).get("summary") != digest_of(result):
                raise _denied("disclosure_denied")
            disclosed = True
    return result


def private_directory(path: Path) -> None:
    """Require an existing mode-0700 directory outside all Git repositories."""
    try:
        if path.is_symlink() or not path.is_dir() or stat.S_IMODE(path.stat().st_mode) != 0o700:
            raise _denied("restricted_source")
        resolved = path.resolve(strict=True)
        if any((parent / ".git").exists() for parent in (resolved, *resolved.parents)):
            raise _denied("restricted_source")
    except OSError:
        raise _denied("restricted_source") from None
