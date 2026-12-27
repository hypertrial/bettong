"""The verifier must cover both claims and authenticate its post-commit subject."""

import pytest

from bettong.canonical import digest_of
from bettong.errors import ValidationError
from bettong.stream_candidate import verification_receipt


def verification(population):
    size = min(population, 10000)
    names = ("daily-max", "daily-mean")
    body = {
        "engine": digest_of("engine"),
        "edition": digest_of("edition"),
        "audit": {
            "second_reader": {"rows": {"daily": population, "hourly": population * 24}},
            "claims": {name: {"contradictory": 0, "compatible": population} for name in names},
            "counts": {"processed": 2 * population},
        },
    }
    pins = {name: digest_of(name) for name in ("stream_agreements", "results_started", "stream_results")}
    claim = digest_of(body)
    manifest = {"claim": body, "claim_digest": claim, "bindings": pins}
    event = {
        "hash": digest_of("event"),
        "engine": body["engine"],
        "outputs": {"claim": claim, "stream_candidate": digest_of(manifest)},
    }
    sample = {
        "algorithm": "bettong.uniform-ordinal-shake256/1",
        "candidate": claim,
        "head": event["hash"],
        "population": body["edition"],
        "binding": digest_of([body["edition"], claim, event["hash"], *pins.values()]),
        "exclusions": [],
        "selected": digest_of("units"),
        "salt": digest_of("salt"),
        "reference": digest_of("reference"),
        "units": size,
        "pairs": size * 2,
        "by_claim": {name: {"attempted": size, "completed": size, "excluded": 0} for name in names},
        "lean": {
            "algorithm": "bettong.hourly-first-eligible/1",
            "checker": digest_of("checker"),
            "selected": digest_of("lean-units"),
            "questions": digest_of("questions"),
            "other_units": size,
            "checked": size * 2,
            "by_claim": {
                name: {"attempted": size, "completed": size, "excluded": 0, "contradictions": 0}
                for name in names
            },
        },
    }
    reread = {"units": population, "hourly_rows": population * 24, "parts": 1}
    return (
        manifest,
        event,
        sample,
        reread,
        "verifier",
        {"seq": 14, "hash": event["hash"]},
        digest_of("checker"),
    )


@pytest.mark.parametrize("population", [1, 100, 9999, 10000, 10001, 1000000])
def test_one_claim_cannot_cover_for_the_other(population):
    args = verification(population)
    assert verification_receipt(*args)["recomputed"] == population * 2
    lean = args[2]["lean"]
    lean["by_claim"]["daily-mean"].update(completed=0, attempted=0)
    lean["checked"] = lean["other_units"]
    with pytest.raises(ValidationError):
        verification_receipt(*args)


@pytest.mark.parametrize(
    "key", ["candidate", "head", "binding", "population", "salt", "reference", "selected"]
)
def test_wrong_or_missing_draw_bindings(key):
    args = verification(100)
    args[2][key] = ""
    with pytest.raises(ValidationError):
        verification_receipt(*args)


def test_shared_contradiction_does_not_excuse_an_omitted_ordinary_check():
    args = verification(100)
    manifest, event, sample = args[:3]
    for counts in manifest["claim"]["audit"]["claims"].values():
        counts.update(contradictory=1, compatible=99)
    claim = digest_of(manifest["claim"])
    manifest["claim_digest"] = sample["candidate"] = event["outputs"]["claim"] = claim
    event["outputs"]["stream_candidate"] = digest_of(manifest)
    sample["binding"] = digest_of(
        [sample["population"], claim, event["hash"], *manifest["bindings"].values()]
    )
    lean = sample["lean"]
    lean.update(other_units=99, checked=202)
    for entry in lean["by_claim"].values():
        entry.update(contradictions=1, attempted=101, completed=101)
    assert verification_receipt(*args)["sample"]["lean"]["checked"] == 202
    lean["by_claim"]["daily-mean"].update(attempted=100, completed=100)
    lean["checked"] -= 1
    with pytest.raises(ValidationError):
        verification_receipt(*args)


def test_other_allocation_crosses_batches_and_uses_only_first_eligible_units():
    from bettong.stream_audit import _OtherChecks

    allocation = _OtherChecks()
    allocation.consume(b"a\tdaily-max\tSAT\t")
    allocation.consume(b"a\tdaily-mean\tUNSAT\t\nb\tdaily-max\tSAT\t\nb\tdaily-mean\tUNKNOWN\t")
    pair = b"c\tdaily-max\tUNKNOWN\t\nc\tdaily-mean\tSAT\t"
    allocation.consume(b"\n".join([pair] * 10001))
    assert (allocation.units, allocation.maximum, allocation.mean) == (10000, 1, 9999)
    lean = {
        "other_units": 10000,
        "by_claim": {
            "daily-max": {"completed": 1, "contradictions": 0},
            "daily-mean": {"completed": 10001, "contradictions": 1},
        },
    }
    allocation.reconcile(lean)
    lean["by_claim"]["daily-mean"]["completed"] -= 1
    with pytest.raises(ValidationError):
        allocation.reconcile(lean)


def _attested():
    from bettong.ledger import Actor
    from bettong.stream_candidate import attest

    args = verification(100)
    manifest, event, sample = args[:3]
    manifest["claim"]["reviews"] = {"counts": {"rule-holds": 2}}
    manifest["claim"]["evidence_csv"] = {"bytes": 200, "sha256": digest_of("csv")}
    claim = digest_of(manifest["claim"])
    manifest["claim_digest"] = sample["candidate"] = event["outputs"]["claim"] = claim
    event["outputs"]["stream_candidate"] = digest_of(manifest)
    sample["binding"] = digest_of(
        [sample["population"], claim, event["hash"], *manifest["bindings"].values()]
    )
    actor = Actor("verifier", "independent", args[4])
    event["actor"] = Actor("operator", "lead", "original").to_dict()
    events = [event, {"actor": actor.to_dict(), "engine": event["engine"]}]
    rebuilt = verification_receipt(*args)
    return rebuilt, attest(rebuilt, manifest, actor), manifest, events, event


def test_attestation_includes_every_required_statement_and_the_exact_subject():
    from bettong.ledger import STATEMENTS
    from bettong.stream_candidate import check_attested

    args = _attested()
    check_attested(*args)
    rebuilt, receipt, manifest = args[:3]
    assert rebuilt == receipt
    assert receipt["attestation"]["statements"] == list(STATEMENTS)
    assert receipt["attestation"]["subject_digest"] == digest_of(manifest["claim"])


@pytest.mark.parametrize(
    "change",
    [
        "actor",
        "session",
        "prior",
        "engine",
        "counts",
        "statement",
        "candidate",
        "subject",
        "receipt",
        "absent",
        "native",
    ],
)
def test_invalid_attestation_cannot_survive_recovery_or_replay(change):
    from bettong.errors import BettongError
    from bettong.stream_candidate import check_attested

    args = _attested()
    _, receipt, _, events, _ = args
    signed = receipt["attestation"]
    if change == "actor":
        signed["actor"]["agent_id"] = "other"
    elif change == "session":
        events[0]["actor"]["session_id"] = receipt["session"]
    elif change == "prior":
        signed["ledger_ref"] = digest_of("other")
    elif change == "engine":
        events[-1]["engine"] = digest_of("other")
    elif change == "counts":
        signed["finding_counts"]["rule-holds"] -= 1
    elif change == "statement":
        signed["statements"].pop()
    elif change == "candidate":
        receipt["candidate"] = digest_of("other")
    elif change == "subject":
        signed["subject_digest"] = digest_of("other")
    elif change == "receipt":
        receipt["recomputed"] -= 1
    elif change == "absent":
        del receipt["attestation"]
    else:
        signed["native"] = {}
    with pytest.raises(BettongError):
        check_attested(*args)
