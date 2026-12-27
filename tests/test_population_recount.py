"""Synthetic independent verification of a bound population search."""

import hashlib
import os
from dataclasses import asdict

import pytest

from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import BettongError
from bettong.ledger import Actor, Ledger
from bettong.population import Projection, Search
from bettong.population_bound import run_bound
from bettong.population_recount import recheck_bound, replay_bound

OPERATOR = Actor("operator", "widget-operator", "operator-session")
VERIFIER = Actor("verifier", "widget-verifier", "verifier-session")
INVESTIGATION = "widget-study"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write(path, data):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
    return path


@pytest.fixture
def case(tmp_path):
    tmp_path.chmod(0o700)
    t = b"0\tt\ts\t1\t2\n"
    c = b"0\ta\tx\t1\t2\n0\tb\ty\t1\t2\n1\tc\tz\t\t2\n"
    paths = [write(tmp_path / f"input{i}", data) for i, data in enumerate((t, t, c, c))]
    provenance = write(tmp_path / "receipt", b"pinned receipt")
    evidence = {
        "manual": write(tmp_path / "manual", b"manual"),
        "example": write(tmp_path / "example", b"example"),
    }
    spec = Search(
        sha(provenance.read_bytes()),
        Projection(sha(t), len(t), 1),
        Projection(sha(c), len(c), 3),
        2,
        (0, 1),
        10000,
    )
    contract = digest_of({"schema": "bettong.population/1", **asdict(spec)})
    trusted = digest_of(
        {
            "schema": "bettong.population-evidence/1",
            "investigation": INVESTIGATION,
            "operator": OPERATOR.to_dict(),
            "contract": contract,
            "evidence": {name: sha(path.read_bytes()) for name, path in evidence.items()},
        }
    )
    root = tmp_path / "bound"
    targets, candidates = tuple(paths[:2]), tuple(paths[2:])
    lifecycle_head = run_bound(
        spec,
        INVESTIGATION,
        OPERATOR,
        root,
        targets,
        candidates,
        provenance_path=provenance,
        evidence=evidence,
        trusted=trusted,
    )
    candidate_head = Ledger(root / "projection" / "history.jsonl").head()["hash"]
    return dict(
        spec=spec,
        root=root,
        targets=targets,
        candidates=candidates,
        investigation=INVESTIGATION,
        candidate_head=candidate_head,
        verifier=VERIFIER,
        destination=tmp_path / "verification.jsonl",
        operator=OPERATOR,
        lifecycle_head=lifecycle_head,
        trusted=trusted,
        evidence=evidence,
        provenance_path=provenance,
        scratch=tmp_path,
    )


def verify(case, **overrides):
    args = {k: v for k, v in case.items() if k != "scratch"}
    args.update(overrides)
    return recheck_bound(**args)


def replay(case, head, **overrides):
    args = dict(case)
    args["verifier_head"] = head
    args.update(overrides)
    return replay_bound(**args)


def test_bound_recheck_and_fresh_replay(case):
    event = verify(case)
    assert event["actor"] == VERIFIER.to_dict()
    result = replay(case, event["hash"])
    assert result["inputs"] == event["inputs"]
    assert result["outputs"] == event["outputs"]
    assert result["actor"] == VERIFIER.to_dict()


@pytest.mark.parametrize("field", ["candidate_head", "lifecycle_head", "trusted"])
def test_wrong_external_pins_refused(case, field):
    with pytest.raises((BettongError, ValueError, OSError)):
        verify(case, **{field: "0" * 64})
    assert not case["destination"].exists()


@pytest.mark.parametrize(
    "actor",
    [
        OPERATOR,
        Actor("verifier", OPERATOR.agent_id, "other"),
        Actor("verifier", "other", OPERATOR.session_id),
    ],
)
def test_identity_separation_refused(case, actor):
    with pytest.raises((BettongError, ValueError, OSError)):
        verify(case, verifier=actor)
    assert not case["destination"].exists()


@pytest.mark.parametrize("target", ["manifest", "results", "lifecycle", "evidence", "provenance"])
def test_tampering_or_truncation_refused(case, target):
    paths = {
        "manifest": case["root"] / "manifest.json",
        "results": case["root"] / "projection/results.jsonl",
        "lifecycle": case["root"] / "lifecycle.jsonl",
        "evidence": case["evidence"]["manual"],
        "provenance": case["provenance_path"],
    }
    path = paths[target]
    if target == "lifecycle":
        path.write_bytes(path.read_bytes()[:-1])
    else:
        path.write_bytes(path.read_bytes() + b"tampered")
    with pytest.raises((BettongError, ValueError, OSError)):
        verify(case)
    assert not case["destination"].exists()


def test_projection_only_root_cannot_be_substituted(case):
    with pytest.raises((BettongError, ValueError, OSError)):
        verify(case, root=case["root"] / "projection")
    assert not case["destination"].exists()


def test_other_valid_candidate_cannot_be_swapped(case):
    second = case["root"].parent / "other"
    other_operator = Actor("operator", "another-operator", "another-session")
    contract = digest_of({"schema": "bettong.population/1", **asdict(case["spec"])})
    other_trust = digest_of(
        {
            "schema": "bettong.population-evidence/1",
            "investigation": INVESTIGATION,
            "operator": other_operator.to_dict(),
            "contract": contract,
            "evidence": {name: sha(path.read_bytes()) for name, path in case["evidence"].items()},
        }
    )
    run_bound(
        case["spec"],
        INVESTIGATION,
        other_operator,
        second,
        case["targets"],
        case["candidates"],
        provenance_path=case["provenance_path"],
        evidence=case["evidence"],
        trusted=other_trust,
    )
    assert Ledger(second / "projection" / "history.jsonl").head()["hash"] != case["candidate_head"]
    first = case["root"] / "projection"
    first.rename(case["root"] / "original-projection")
    (second / "projection").rename(first)
    with pytest.raises((BettongError, ValueError, OSError)):
        verify(case)
    assert not case["destination"].exists()


def test_existing_verification_is_never_overwritten(case):
    case["destination"].write_bytes(b"existing")
    with pytest.raises((BettongError, ValueError, OSError)):
        verify(case)
    assert case["destination"].read_bytes() == b"existing"


def test_replay_rejects_wrong_verifier_head(case):
    verify(case)
    with pytest.raises((BettongError, ValueError, OSError)):
        replay(case, "0" * 64)


@pytest.mark.parametrize("target", ["results", "target", "candidate"])
@pytest.mark.parametrize("restore", [False, True])
def test_late_input_change_during_verifier_commit_is_refused(case, monkeypatch, target, restore):
    from bettong import population_recount

    paths = {
        "results": case["root"] / "projection" / "results.jsonl",
        "target": case["targets"][0],
        "candidate": case["candidates"][0],
    }
    path = paths[target]
    original_sync = population_recount.sync_directory
    injected = []

    def mutate(parent):
        original_sync(parent)
        if parent == case["destination"].parent and not injected:
            data = path.read_bytes()
            path.write_bytes(data + b"tampered")
            if restore:
                path.write_bytes(data)
            injected.append(True)

    monkeypatch.setattr(population_recount, "sync_directory", mutate)
    with pytest.raises((BettongError, ValueError, OSError)):
        verify(case)
    assert injected == [True]


def test_successful_replay_cleans_private_workspace(case):
    event = verify(case)
    assert not list(case["scratch"].glob(".bound-replay-*"))
    fresh = replay(case, event["hash"])
    assert fresh["inputs"] == event["inputs"] and fresh["outputs"] == event["outputs"]
    assert not list(case["scratch"].glob(".bound-replay-*"))


def test_replay_does_not_issue_new_verifier_event(case, monkeypatch):
    from bettong import ledger

    event = verify(case)
    monkeypatch.setattr(ledger, "utc_now", lambda: "2050-01-02T03:04:05Z")
    assert replay(case, event["hash"]) == event


@pytest.mark.parametrize("damage", ["verifier", "results"])
def test_failed_replay_removes_private_workspace_even_with_traceback(case, damage):
    event = verify(case)
    if damage == "results":
        (case["root"] / "projection" / "results.jsonl").write_bytes(b"changed")
    with pytest.raises((BettongError, ValueError, OSError)) as caught:
        replay(case, "0" * 64 if damage == "verifier" else event["hash"])
    assert caught.traceback
    assert not list(case["scratch"].glob(".bound-replay-*"))


@pytest.fixture
def reviewed(case):
    from bettong.canonical import canonical_json_bytes

    verifier_event = verify(case)
    reviewer = Actor("falsifier", "widget-reviewer", "reviewer-session")

    def counts(n):
        return {
            "projection_rows": n,
            "raw_total": n + 1,
            "retained": n,
            "excluded": 1,
            "unexplained": 0,
            "exclusion_reasons": {"incomplete": 1},
        }

    coverage = {
        "schema": "bettong.population.coverage/2",
        "targets": counts(case["spec"].targets.rows),
        "candidates": counts(case["spec"].candidates.rows),
        "documented_gaps": ["one documented gap"],
    }
    evidence = {
        name: name.encode()
        for name in ("inventory", "coverage", "decoding", "coordinates", "findings", "controls")
    }
    evidence["coverage"] = canonical_json_bytes(coverage)
    review = {
        "schema": "bettong.population.review/1",
        "investigation": case["investigation"],
        "candidate_head": case["candidate_head"],
        "contract": digest_of({"schema": "bettong.population/1", **asdict(case["spec"])}),
        "provenance": case["spec"].provenance,
        "targets": asdict(case["spec"].targets),
        "candidates": asdict(case["spec"].candidates),
        "reviewer": reviewer.to_dict(),
        "decision": "PASS",
        "evidence": {name: sha(value) for name, value in evidence.items()},
    }
    outer = {
        "schema": "bettong.population.review/2",
        "review": review,
        "operator": OPERATOR.to_dict(),
        "verifier": VERIFIER.to_dict(),
        "lifecycle_head": case["lifecycle_head"],
        "verifier_head": verifier_event["hash"],
        "manifest": case["trusted"],
    }
    return case, verifier_event, reviewer, evidence, outer


def reviewed_replay(reviewed, *, outer=None, trusted=None, reviewer=None, evidence=None, **changes):
    from bettong.canonical import canonical_json_bytes
    from bettong.population_recount import replay_review_bound

    case, event, default_reviewer, original_evidence, original_outer = reviewed
    raw = canonical_json_bytes(original_outer if outer is None else outer)
    args = dict(case)
    args.update(
        verifier_head=event["hash"],
        reviewer=reviewer or default_reviewer,
        review=raw,
        review_digest=sha(raw) if trusted is None else trusted,
        review_evidence=original_evidence if evidence is None else evidence,
    )
    args.update(changes)
    return replay_review_bound(**args)


def test_reviewed_bound_replay_returns_independently_bound_summary(reviewed):
    case, event, _, _, outer = reviewed
    result = reviewed_replay(reviewed)
    assert result == {
        "schema": "bettong.population.reviewed-bound-replay/1",
        "investigation": case["investigation"],
        "contract": outer["review"]["contract"],
        "candidate_head": case["candidate_head"],
        "lifecycle_head": case["lifecycle_head"],
        "manifest": case["trusted"],
        "verifier_head": event["hash"],
        "review": sha(canonical_json_bytes(outer)),
        "results": event["outputs"]["results"],
        "raw_recomputed": False,
    }


@pytest.mark.parametrize(
    "field", ["operator", "verifier", "lifecycle_head", "verifier_head", "manifest", "schema"]
)
def test_resigned_review_metadata_drift_is_refused(reviewed, field):
    import copy

    outer = copy.deepcopy(reviewed[4])
    outer[field] = (
        {"role": "operator", "agent_id": "other", "session_id": "other"}
        if field in ("operator", "verifier")
        else "0" * 64
    )
    with pytest.raises((BettongError, ValueError, OSError)):
        reviewed_replay(reviewed, outer=outer)


def test_wrong_review_digest_and_damaged_results_refused(reviewed):
    with pytest.raises((BettongError, ValueError, OSError)):
        reviewed_replay(reviewed, trusted="0" * 64)
    path = reviewed[0]["root"] / "projection/results.jsonl"
    path.write_bytes(b"damaged")
    with pytest.raises((BettongError, ValueError, OSError)):
        reviewed_replay(reviewed)


@pytest.mark.parametrize(
    "reviewer",
    [
        OPERATOR,
        VERIFIER,
        Actor("falsifier", OPERATOR.agent_id, "third"),
        Actor("falsifier", "third", VERIFIER.session_id),
    ],
)
def test_review_role_and_identity_collisions_refused(reviewed, reviewer):
    with pytest.raises((BettongError, ValueError, OSError)):
        reviewed_replay(reviewed, reviewer=reviewer)


def test_same_candidate_swapped_verifier_and_head_refused(reviewed):
    case, event, _, _, _ = reviewed
    other = Actor("verifier", "another-verifier", "another-session")
    swapped = case["destination"].with_name("other-verification.jsonl")
    replacement = verify(case, verifier=other, destination=swapped)
    assert replacement["hash"] != event["hash"]
    with pytest.raises((BettongError, ValueError, OSError)):
        reviewed_replay(reviewed, verifier=other, destination=swapped, verifier_head=replacement["hash"])


def test_review_evidence_substitution_and_missing_refused(reviewed):
    evidence = dict(reviewed[3])
    evidence["inventory"] += b"changed"
    with pytest.raises((BettongError, ValueError, OSError)):
        reviewed_replay(reviewed, evidence=evidence)
    del evidence["inventory"]
    with pytest.raises((BettongError, ValueError, OSError)):
        reviewed_replay(reviewed, evidence=evidence)


@pytest.mark.parametrize("fault", ["extra", "missing"])
def test_outer_review_exact_keys_required(reviewed, fault):
    import copy

    outer = copy.deepcopy(reviewed[4])
    if fault == "extra":
        outer["extra"] = "unexpected"
    else:
        del outer["manifest"]
    with pytest.raises((BettongError, ValueError, OSError)):
        reviewed_replay(reviewed, outer=outer)
