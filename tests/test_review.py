"""Independent synthetic tests of contradiction review and its publication gates."""

import json
from pathlib import Path
from typing import Any

import pytest
from lab import MANUAL, Lab, asset, publishable, refused

from bettong import pipeline
from bettong.canonical import digest_of
from bettong.errors import PreconditionError

QUALIFY = "qualify_investigation"
CANDIDATE = "build_publication_candidate"
ATTEST = "attest_publication"
PROMOTE = "promote_publication"
CITE = {"document": "manual", "place": "1", "quote": " ".join(MANUAL.split()[:8])}
BECAUSE = "The synthetic manual states this rule clearly."


def put(root: Path, name: str, value: Any) -> Path:
    path = root / name
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def entries(lab: Lab) -> list[dict[str, Any]]:
    with lab.open() as run:
        return asset(run, "review")


def finding(entry: dict[str, Any], kind: str = "rule-holds", **fields: Any) -> dict[str, Any]:
    item = {"entry": entry["entry"], "finding": kind, "because": BECAUSE}
    if kind in ("rule-holds", "our-reading"):
        item["cites"] = [CITE]
    if kind == "our-reading":
        item["reading"] = entry["bases"][0]
    return {**item, **fields}


def submit(lab: Lab, items: list[dict[str, Any]], session: str = "reviewer-1") -> dict[str, Any]:
    path = put(lab.root, f"{session}-findings.json", items)
    with lab.open(session, role="falsifier") as run:
        pipeline.review_contradictions(run, path)
    return lab.ledger.events()[-1]


def rule(lab: Lab, item: dict[str, Any], session: str = "reviewer-1") -> dict[str, Any]:
    path = put(lab.root, f"{session}-rule.json", item)
    with lab.open(session, role="falsifier") as run:
        pipeline.record_finding(run, path)
    return lab.ledger.events()[-1]


def review_all(lab: Lab, session: str = "reviewer-1") -> dict[str, Any]:
    found = entries(lab)
    assert found, "the synthetic UNSAT unit must produce a review entry"
    return submit(lab, [finding(entry) for entry in found], session)


def candidate(lab: Lab) -> None:
    with lab.open() as run:
        lab.phase(run, CANDIDATE)


def attest(lab: Lab, session: str = "session-verifier") -> None:
    with lab.open(session, role="verifier") as run:
        lab.phase(run, ATTEST)


def promote(lab: Lab) -> None:
    with lab.open() as run:
        lab.phase(run, PROMOTE)


@pytest.fixture
def qualified(tmp_path: Path) -> Lab:
    lab = publishable(tmp_path)
    lab.reach(QUALIFY)
    assert entries(lab)
    return lab


def test_complete_independent_review_can_promote(qualified: Lab) -> None:
    review_all(qualified)
    candidate(qualified)
    attest(qualified)
    promote(qualified)
    assert any(qualified.publication_dir.iterdir())


def test_candidate_cannot_bypass_review_and_partial_retry_does_not_cover_missing(qualified: Lab) -> None:
    refused("contradictions_unreviewed", candidate, qualified)
    # An empty, valid partial submission cannot make any entry reviewed.
    submit(qualified, [])
    refused("contradictions_unreviewed", candidate, qualified)
    review_all(qualified)
    candidate(qualified)
    attest(qualified)
    promote(qualified)


@pytest.mark.parametrize(
    "bad", ["unknown-entry", "bad-citation", "short-reason", "punctuation", "extra-field", "missing-entry"]
)
def test_invalid_batch_is_atomic_and_retry_is_allowed(qualified: Lab, bad: str) -> None:
    found = entries(qualified)
    good = finding(found[0])
    invalid = dict(good)
    if bad == "unknown-entry":
        invalid["entry"] = "f" * 64
    elif bad == "bad-citation":
        invalid["cites"] = [{**CITE, "quote": "Eight invented words do not occur in this document."}]
    elif bad == "short-reason":
        invalid["because"] = "Too short"
    elif bad == "punctuation":
        invalid["because"] = ". . . . ."
    elif bad == "extra-field":
        invalid["unexpected"] = True
    else:
        del invalid["entry"]
    code = "citation_not_found" if bad == "bad-citation" else "finding_invalid"
    before = len(
        [
            e
            for e in qualified.ledger.events()
            if e["phase"] == "review_contradictions" and e["status"] == "ok"
        ]
    )
    # Check the item on its own first. In the batch, duplicate entry IDs could mask a missing validation.
    refused(code, submit, qualified, [invalid])
    refused(code, submit, qualified, [good, invalid])
    after = len(
        [
            e
            for e in qualified.ledger.events()
            if e["phase"] == "review_contradictions" and e["status"] == "ok"
        ]
    )
    assert before == after
    refused("contradictions_unreviewed", candidate, qualified)
    review_all(qualified)
    candidate(qualified)


def test_findings_file_requires_strict_json(qualified: Lab) -> None:
    path = qualified.root / "invalid.json"
    path.write_text('[{"entry": NaN}]', encoding="utf-8")
    with qualified.open("reviewer-1", role="falsifier") as run:
        refused("finding_invalid", pipeline.review_contradictions, run, path)
    refused("contradictions_unreviewed", candidate, qualified)


@pytest.mark.parametrize("session", ["session-1", "session-freeze"])
def test_operator_or_scaffolder_cannot_review_under_another_role(qualified: Lab, session: str) -> None:
    refused("same_session", submit, qualified, [finding(entries(qualified)[0])], session)
    refused("contradictions_unreviewed", candidate, qualified)


def test_reviewer_cannot_attest_their_own_review(qualified: Lab) -> None:
    review_all(qualified)
    candidate(qualified)
    refused("same_session", attest, qualified, "reviewer-1")
    attest(qualified)
    promote(qualified)


def test_reviewer_who_later_operates_is_rejected_at_gate(qualified: Lab) -> None:
    review_all(qualified)
    with qualified.open("reviewer-1", role="operator") as run:
        refused("same_session", qualified.phase, run, CANDIDATE)


@pytest.mark.parametrize("kind", ["our-reading", "source-changed", "undecided"])
def test_blocking_findings_need_two_independent_answers(qualified: Lab, kind: str) -> None:
    found = entries(qualified)
    review_all(qualified)
    blocked = submit(qualified, [finding(found[0], kind)], "reviewer-2")
    refused("contradiction_in_doubt", candidate, qualified)
    with qualified.open() as run:
        stored = run.store.get_asset(blocked["outputs"]["findings"])
    assert len(stored) == 1
    answer = finding(found[0], answers=digest_of([blocked["hash"], stored[0]]))
    refused("same_session", submit, qualified, [answer], "reviewer-2")
    submit(qualified, [answer], "reviewer-3")
    refused("contradiction_in_doubt", candidate, qualified)
    # Repeating one session does not constitute the second independent vote.
    submit(qualified, [answer], "reviewer-3")
    refused("contradiction_in_doubt", candidate, qualified)
    submit(qualified, [answer], "reviewer-4")
    candidate(qualified)
    attest(qualified)
    promote(qualified)


def test_identical_blocking_findings_require_separate_overturns(qualified: Lab) -> None:
    found = entries(qualified)
    review_all(qualified)
    first = submit(qualified, [finding(found[0], "undecided")], "reviewer-2")
    second = submit(qualified, [finding(found[0], "undecided")], "reviewer-3")
    refused("contradiction_in_doubt", candidate, qualified)
    with qualified.open() as run:
        first_item = run.store.get_asset(first["outputs"]["findings"])[0]
        second_item = run.store.get_asset(second["outputs"]["findings"])[0]
    for session in ("reviewer-4", "reviewer-5"):
        submit(qualified, [finding(found[0], answers=digest_of([first["hash"], first_item]))], session)
    refused("contradiction_in_doubt", candidate, qualified)
    for session in ("reviewer-4", "reviewer-5"):
        submit(qualified, [finding(found[0], answers=digest_of([second["hash"], second_item]))], session)
    candidate(qualified)
    attest(qualified)


def test_new_blocking_rule_finding_invalidates_prior_attestation(qualified: Lab) -> None:
    found = entries(qualified)
    review_all(qualified)
    candidate(qualified)
    attest(qualified)
    rule(
        qualified,
        {"rule": found[0]["bases"][0], "finding": "our-reading", "because": BECAUSE, "cites": [CITE]},
        "reviewer-2",
    )
    refused("contradiction_in_doubt", promote, qualified)
    assert not list(qualified.publication_dir.iterdir())


def test_missing_findings_asset_fails_closed(qualified: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    review = review_all(qualified)
    candidate(qualified)
    from bettong.store import Store

    original = Store.get_asset
    missing = review["outputs"]["findings"]

    def absent(self: Any, digest: str) -> Any:
        if digest == missing:
            raise PreconditionError("synthetic missing asset", code="object_missing")
        return original(self, digest)

    monkeypatch.setattr(Store, "get_asset", absent)
    refused("findings_missing", attest, qualified)


def test_punctuation_is_not_a_word_in_review_citations(qualified: Lab) -> None:
    from bettong.canonical import sha256_hex

    quote = "Five words about these widgets . . ."
    for name in ("extra.txt", "extra.pdf"):
        (qualified.root / name).write_text(quote)
    digest = sha256_hex(quote.encode())
    with qualified.open() as run:
        extra = dict(
            run.contract["documents"][0],
            id="extra",
            file="extra.pdf",
            text="extra.txt",
            sha256=digest,
            text_sha256=digest,
        )
    item = finding(
        entries(qualified)[0], documents=[extra], cites=[{**CITE, "document": "extra", "quote": quote}]
    )
    refused("citation_not_found", submit, qualified, [item])
