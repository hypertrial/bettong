"""Validate independent contradiction findings and rederive their effect from the ledger."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bettong.canonical import digest_of, load_json
from bettong.contracts import contract_content_sha256, reading_bases
from bettong.documents import check_citation, check_documents, word_count
from bettong.errors import BettongError, BlockedError, PolicyDeniedError, ValidationError
from bettong.review import row_hash, select_entries
from bettong.second import read_listed
from bettong.store import Store


@dataclass(frozen=True)
class Ruling:
    item: dict[str, Any]
    session: str


def _error(code: str) -> ValidationError:
    return ValidationError(
        "finding could not be validated", code=code, next_action="Correct the finding and retry."
    )


def independent(events: Iterable[Mapping[str, Any]], session: str) -> None:
    """Require a reviewer session to remain separate from operators, scaffolders and attesters."""
    for event in events:
        if event["actor"]["session_id"] != session:
            continue
        if event["status"] == "failed" and event.get("error", {}).get("code") in {
            "same_session",
            "role_not_allowed",
        }:
            continue
        if (
            event["actor"]["role"] in {"operator", "scaffolder", "verifier"}
            or event["phase"] == "attest_publication"
        ):
            raise PolicyDeniedError("reviewer session is not independent", code="same_session")


def rulings(store: Store, events: Sequence[Mapping[str, Any]]) -> dict[str, Ruling]:
    """Load every successful finding, including its original review selection."""
    found: dict[str, Ruling] = {}
    for event in events:
        if event["status"] != "ok" or event["phase"] not in {"review_contradictions", "record_finding"}:
            continue
        session = event["actor"]["session_id"]
        independent(events, session)
        if event["actor"]["role"] != "falsifier":
            raise _error("findings_missing")
        try:
            items = store.get_asset(event["outputs"]["findings"])
            selection = (
                store.get_asset(event["inputs"]["review"])
                if event["phase"] == "review_contradictions"
                else None
            )
            if not isinstance(items, list) or (selection is not None and not isinstance(selection, list)):
                raise ValueError
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("target"), dict):
                    raise ValueError
                target = item["target"]
                if selection is not None and target not in selection:
                    raise ValueError
                if selection is not None and item.get("entry") != target.get("entry"):
                    raise ValueError
                if selection is None and (
                    item.get("rule") not in target.get("bases", []) or target.get("reason") != "rule"
                ):
                    raise ValueError
                for document in item.get("documents", []):
                    store.get_asset_bytes(document["sha256"])
                    store.get_asset_bytes(document["text_sha256"])
                found[digest_of([event["hash"], item])] = Ruling(item, session)
        except (BettongError, KeyError, TypeError, ValueError):
            raise _error("findings_missing") from None
    return found


def submitted(
    store: Store,
    events: Sequence[Mapping[str, Any]],
    contract: Mapping[str, Any],
    folder: Path,
    path: Path,
    session: str,
    entries: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Validate a complete submission and preserve its cited document bytes."""
    independent(events, session)
    past = rulings(store, events)
    try:
        value = load_json(path)
    except BettongError:
        raise _error("finding_invalid") from None
    if entries is None:
        if not isinstance(value, dict) or not any(
            e["phase"] == "results_started"
            and e["status"] == "ok"
            and e["inputs"].get("contract") == contract_content_sha256(contract)
            for e in events
        ):
            raise _error("finding_invalid")
        values = [value]
    elif isinstance(value, list):
        values = value
    else:
        raise _error("finding_invalid")
    bases = {basis for claims in reading_bases(contract).values() for basis in claims.values()}
    targets = {entry["entry"]: entry for entry in entries or []}
    result: list[dict[str, Any]] = []
    assets: list[tuple[Path, Mapping[str, Any]]] = []
    for item in values:
        if not isinstance(item, dict):
            raise _error("finding_invalid")
        kind = item.get("finding")
        required = {"finding", "because", "rule" if entries is None else "entry"}
        if not isinstance(kind, str) or kind not in {
            "rule-holds",
            "our-reading",
            "source-changed",
            "undecided",
        }:
            raise _error("finding_invalid")
        if entries is None and kind not in {"our-reading", "rule-holds"}:
            raise _error("finding_invalid")
        if entries is None and kind == "rule-holds" and "answers" not in item:
            raise _error("finding_invalid")
        if kind in {"rule-holds", "our-reading"}:
            required.add("cites")
        if kind == "our-reading" and entries is not None:
            required.add("reading")
        if not required <= item.keys() or item.keys() - required - {"documents", "answers"}:
            raise _error("finding_invalid")
        if not isinstance(item["because"], str) or word_count(item["because"]) < 5:
            raise _error("finding_invalid")
        if entries is None:
            rule = item["rule"]
            if not isinstance(rule, str) or rule not in bases:
                raise _error("finding_invalid")
            target: dict[str, Any] = {
                "entry": digest_of(["rule", [rule], None, None]),
                "reason": "rule",
                "claim": None,
                "bases": [rule],
                "unit": None,
                "rows": None,
                "group": 0,
                "members": None,
            }
        else:
            key = item["entry"]
            if not isinstance(key, str) or key not in targets:
                raise _error("finding_invalid")
            target = targets[key]
            if kind == "our-reading" and item["reading"] not in target["bases"]:
                raise _error("finding_invalid")
        if "answers" in item:
            answer = item["answers"]
            if not isinstance(answer, str) or answer not in past or kind != "rule-holds":
                raise _error("finding_invalid")
            original = past[answer]
            if original.session == session:
                raise PolicyDeniedError("a reviewer cannot answer their own finding", code="same_session")
            if (
                original.item["finding"] == "rule-holds"
                or original.item["target"]["entry"] != target["entry"]
            ):
                raise _error("finding_invalid")
        docs = item.get("documents", [])
        if not isinstance(docs, list):
            raise _error("finding_invalid")
        try:
            texts = check_documents(folder, contract.get("documents", []))
            extra = check_documents(path.parent, docs)
            if texts.keys() & extra.keys():
                raise _error("finding_invalid")
            texts.update(extra)
        except BettongError:
            raise _error("finding_invalid") from None
        if "cites" in item:
            cites = item["cites"]
            if not isinstance(cites, list) or not cites:
                raise _error("citation_not_found")
            for cite in cites:
                check_citation(cite, texts, minimum_words=8)
        assets.extend((path.parent, doc) for doc in docs)
        result.append({**item, "target": dict(target)})
    if len({(x["target"]["entry"], x.get("answers")) for x in result}) != len(result):
        raise _error("finding_invalid")
    for base, doc in assets:
        for name, sha in (("file", "sha256"), ("text", "text_sha256")):
            data = read_listed(base, doc[name], doc[sha], keep=True)
            if data is None:
                raise _error("finding_invalid")
            store.put_asset_bytes(data)
    return result


def judge(
    store: Store,
    events: Sequence[Mapping[str, Any]],
    contract: Mapping[str, Any],
    records: Iterable[Mapping[str, Any]],
    entries: list[dict[str, Any]] | None,
    *,
    restricted: bool,
    actor: str | None = None,
) -> dict[str, Any]:
    """Recompute review coverage and unresolved findings from the complete history."""
    found = rulings(store, events)
    if actor is not None and any(ruling.session == actor for ruling in found.values()):
        raise PolicyDeniedError("reviewer cannot attest their own work", code="same_session")
    bases = {basis for claims in reading_bases(contract).values() for basis in claims.values()}
    unit_rows: set[tuple[str, str]] = set()
    needed = {r.item["target"]["unit"] for r in found.values() if r.item["target"].get("unit") is not None}

    def capture() -> Iterable[Mapping[str, Any]]:
        for record in records:
            unit = record["subject"]["ref"]
            if unit in needed:
                unit_rows.add((unit, row_hash(record)))
            yield record

    if entries is not None:
        selected = select_entries(contract, capture())
        if selected != entries:
            raise _error("findings_missing")
    else:
        for _ in capture():
            pass
    return _adjudicate(found, bases, unit_rows, entries, restricted=restricted)


def judge_first_hourly(
    store: Store,
    events: Sequence[Mapping[str, Any]],
    contract: Mapping[str, Any],
    records: Iterable[Mapping[str, Any]],
    entries: list[dict[str, Any]],
    *,
    actor: str,
) -> dict[str, Any]:
    """Judge a freshly rebuilt hourly selection before any correction or publication.

    The caller must rebuild the complete selection, including group membership, and
    obtain the bounded records through Selection.selected_records on that same pass.
    This path cannot establish relevance for findings from another selection or edition.
    """
    if contract.get("replaces"):
        raise _error("findings_missing")
    selection_digest = digest_of(entries)
    for event in events:
        if event["status"] != "ok":
            continue
        if event["phase"] in {
            "record_finding",
            "open_correction",
            "promote_publication",
        }:
            raise _error("findings_missing")
        if event["phase"] == "review_contradictions" and (
            event.get("inputs", {}).get("review") != selection_digest
        ):
            raise _error("findings_missing")
    found = rulings(store, events)
    if any(ruling.session == actor for ruling in found.values()):
        raise PolicyDeniedError("reviewer cannot attest their own work", code="same_session")
    try:
        by_id = {entry["entry"]: entry for entry in entries}
        if len(by_id) != len(entries):
            raise ValueError
        if any(by_id.get(r.item["target"]["entry"]) != r.item["target"] for r in found.values()):
            raise ValueError
        expected = {
            (entry["claim"], entry["unit"], entry["rows"]) for entry in entries if entry["unit"] is not None
        }
        actual: set[tuple[str, str, str]] = set()
        for record in records:
            key = (record["subject"]["grain"]["claim_id"], record["subject"]["ref"], row_hash(record))
            if key not in expected or key in actual:
                raise ValueError
            actual.add(key)
        if actual != expected:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise _error("findings_missing") from None
    bases = {basis for claims in reading_bases(contract).values() for basis in claims.values()}
    unit_rows = {(unit, rows) for _, unit, rows in actual}
    return _adjudicate(found, bases, unit_rows, entries, restricted=False)


def check_selection(
    store: Store,
    events: Sequence[Mapping[str, Any]],
    contract: Mapping[str, Any],
    entries: list[dict[str, Any]],
) -> None:
    """Check recorded selection coverage for guidance. Full judgment also re-derives historical rows."""
    found = rulings(store, events)
    bases = {basis for claims in reading_bases(contract).values() for basis in claims.values()}
    rows = {(entry["unit"], entry["rows"]) for entry in entries}
    _adjudicate(found, bases, rows, entries, restricted=True)


def _adjudicate(
    found: Mapping[str, Ruling],
    bases: set[str],
    unit_rows: set[tuple[str, str]],
    entries: list[dict[str, Any]] | None,
    *,
    restricted: bool,
) -> dict[str, Any]:
    """Apply the same relevance, voting, coverage and history rules to both paths."""
    votes: dict[str, set[str]] = {}
    for ruling in found.values():
        answer = ruling.item.get("answers")
        if (
            isinstance(answer, str)
            and answer in found
            and ruling.item["finding"] == "rule-holds"
            and ruling.session != found[answer].session
            and ruling.item["target"]["entry"] == found[answer].item["target"]["entry"]
        ):
            votes.setdefault(answer, set()).add(ruling.session)
    history = []
    unresolved = False
    for key, ruling in found.items():
        item, target = ruling.item, ruling.item["target"]
        kind = item["finding"]
        relevant = (
            bool(set(target["bases"]) & bases)
            if target["unit"] is None
            else (target["unit"], target["rows"]) in unit_rows
        )
        if kind == "our-reading":
            relevant = item.get("reading", item.get("rule")) in bases and (
                target["unit"] is None or any(unit == target["unit"] for unit, _ in unit_rows)
            )
        cleared = kind != "rule-holds" and (not relevant or len(votes.get(key, set())) >= 2)
        if kind != "rule-holds" and not cleared:
            unresolved = True
        history.append({"entry": target["entry"], "finding": kind, "cleared": cleared})
    history.sort(key=lambda item: (item["entry"], item["finding"], item["cleared"]))
    counts = {
        word: sum(item["finding"] == word for item in history)
        for word in ("rule-holds", "our-reading", "source-changed", "undecided")
    }
    result = {"counts": counts, "history": [] if restricted else history, "digest": digest_of(history)}
    if entries is not None:
        if unresolved:
            raise BlockedError("a contradiction remains in doubt", code="contradiction_in_doubt")
        covered = {r.item["target"]["entry"] for r in found.values() if r.item["finding"] == "rule-holds"}
        if any(entry["entry"] not in covered for entry in entries):
            raise BlockedError("contradictions need review", code="contradictions_unreviewed")
    return result


def judge_corrected_hourly(
    store: Store,
    events: Sequence[Mapping[str, Any]],
    contract: Mapping[str, Any],
    records: Sequence[Mapping[str, Any]],
    entries: list[dict[str, Any]],
    *,
    actor: str,
    terminal: Mapping[str, Any],
    historical_rows: Mapping[str, str],
) -> dict[str, Any]:
    """Reconcile fresh findings and prior rulings after both exposures were authenticated.

    The caller must validate the predecessor, transition, complete suffix and selection.
    Historical rows are current row hashes for all previously reviewed units, including
    those that no longer contradict. Historical votes cannot provide current coverage.
    """
    seq = terminal.get("seq")
    if type(seq) is not int or not 1 <= seq <= len(events):
        raise _error("findings_missing")
    end = events[seq - 1]
    if (
        end["hash"] != terminal["hash"]
        or end["phase"] != "check_population"
        or end["status"] != "ok"
        or end["inputs"]["contract"] != contract_content_sha256(contract)
        or "stream_transition" not in end["outputs"]
    ):
        raise _error("findings_missing")
    prior = rulings(store, events[:seq])
    wanted = {r.item["target"]["unit"] for r in prior.values() if r.item["target"]["unit"] is not None}
    if wanted != historical_rows.keys():
        raise _error("findings_missing")
    current = judge_first_hourly(store, events[seq:], contract, records, entries, actor=actor)
    found = rulings(store, events)
    if any(r.session == actor for r in found.values()):
        raise PolicyDeniedError("reviewer cannot attest their own work", code="same_session")
    bases = {basis for claims in reading_bases(contract).values() for basis in claims.values()}
    rows = dict(historical_rows)
    for record in records:
        unit = record["subject"]["ref"]
        digest = row_hash(record)
        if rows.setdefault(unit, digest) != digest:
            raise _error("findings_missing")
    combined = _adjudicate(found, bases, set(rows.items()), entries, restricted=False)
    return {**combined, "current": current}
