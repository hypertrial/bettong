"""Independent verification must bind the complete committed population result."""

import hashlib
from dataclasses import asdict
from pathlib import Path

import pytest

from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import BettongError
from bettong.ledger import Actor, Ledger
from bettong.population import Projection, Search, search
from bettong.population_check import recheck

OPERATOR = Actor("operator", "widget-operator", "operator-session")
VERIFIER = Actor("verifier", "widget-verifier", "verifier-session")


def projection(data: bytes) -> Projection:
    return Projection(hashlib.sha256(data).hexdigest(), len(data), data.count(b"\n"))


@pytest.fixture
def candidate(tmp_path: Path):
    root = tmp_path / "candidate"
    root.mkdir()
    targets = b"0\tt1\ts1\t1\t2\n1\tt2\ts2\t1\t2\n"
    candidates = b"0\ta\ts1\t1\t2\n0\tb\ts3\t1\t2\n0\tc\ts3\t1\t2\n1\td\ts4\t\t2\n"
    paths = []
    for i, contents in enumerate((targets, targets, candidates, candidates)):
        path = tmp_path / f"input{i}"
        path.write_bytes(contents)
        paths.append(path)
    spec = Search("a" * 64, projection(targets), projection(candidates), 2, (-1, 0, 1), 10000)
    contract = {"schema": "bettong.population/1", **asdict(spec)}
    (root / "contract.json").write_bytes(canonical_json_bytes(contract))
    ledger = Ledger(root / "history.jsonl")
    head = {}

    def event(action, outputs):
        nonlocal head
        record = ledger.append(
            dict(
                investigation="widget-study",
                actor=OPERATOR.to_dict(),
                phase="population",
                action=action,
                status="ok",
                inputs={"contract": digest_of(contract)},
                outputs=outputs,
                error=None,
            ),
            expected_head=head,
        )
        head = {"seq": record["seq"], "hash": record["hash"]}

    event("freeze", {"provenance": spec.provenance})
    with (
        paths[0].open("rb") as a,
        paths[1].open("rb") as b,
        paths[2].open("rb") as c,
        paths[3].open("rb") as d,
        (root / "results.jsonl").open("w+b") as sink,
    ):
        result = search(
            spec, (a, b), (c, d), lambda binding: event("agreement", {"agreement": binding}), sink
        )
    (root / "result.json").write_bytes(canonical_json_bytes(result))
    event("candidate", {"candidate": digest_of(result)})
    return spec, root, tuple(paths[:2]), tuple(paths[2:]), head["hash"], tmp_path / "verification.jsonl"


def invoke(case, *, actor=VERIFIER, head=None, targets=None, candidates=None, destination=None):
    spec, root, original_t, original_c, original_head, dest = case
    return recheck(
        spec,
        root,
        targets or original_t,
        candidates or original_c,
        "widget-study",
        head if head is not None else original_head,
        actor,
        destination or dest,
    )


def test_genuine_recheck_has_fresh_verifier_ledger(candidate):
    result = invoke(candidate)
    assert isinstance(result, dict)
    events = Ledger(candidate[-1]).events()
    assert events and all(event["actor"] == VERIFIER.to_dict() for event in events)
    assert candidate[1].joinpath("history.jsonl").read_bytes() != candidate[-1].read_bytes()


@pytest.mark.parametrize("name", ["contract.json", "result.json", "results.jsonl", "history.jsonl"])
@pytest.mark.parametrize("fault", ["missing", "changed"])
def test_missing_or_changed_committed_evidence_is_refused(candidate, name, fault):
    path = candidate[1] / name
    if fault == "missing":
        path.unlink()
    else:
        path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises((BettongError, OSError)):
        invoke(candidate)
    if candidate[-1].exists():
        assert not Ledger(candidate[-1]).events()


@pytest.mark.parametrize("which", [0, 1, 2, 3])
def test_changed_input_reader_is_refused(candidate, which):
    path = (*candidate[2], *candidate[3])[which]
    path.write_bytes(path.read_bytes() + b"0\textra\ts\t1\t2\n")
    with pytest.raises((BettongError, OSError)):
        invoke(candidate)


def test_aliased_reader_paths_are_refused(candidate):
    with pytest.raises((BettongError, OSError)):
        invoke(candidate, targets=(candidate[2][0], candidate[2][0]))


@pytest.mark.parametrize(
    "actor",
    [
        OPERATOR,
        Actor("verifier", OPERATOR.agent_id, "new-session"),
        Actor("verifier", "another", OPERATOR.session_id),
    ],
)
def test_verifier_must_use_distinct_agent_and_session(candidate, actor):
    with pytest.raises((BettongError, OSError)):
        invoke(candidate, actor=actor)


def test_stale_head_and_existing_destination_are_refused(candidate):
    with pytest.raises((BettongError, OSError)):
        invoke(candidate, head="0" * 64)
    candidate[-1].write_bytes(b"existing")
    with pytest.raises((BettongError, OSError)):
        invoke(candidate)
    assert candidate[-1].read_bytes() == b"existing"


def test_replaced_history_during_recount(candidate, monkeypatch):
    import os

    import bettong.population_check as check

    real = check.recount
    history = candidate[1] / "history.jsonl"

    def substitute(*args):
        result = real(*args)
        history.unlink()
        os.mkfifo(history)
        return result

    monkeypatch.setattr(check, "recount", substitute)
    with pytest.raises(BettongError):
        invoke(candidate)
    assert not candidate[-1].exists()


@pytest.mark.parametrize("phase", ["link", "sync"])
@pytest.mark.parametrize("which", ["target", "results"])
@pytest.mark.parametrize("restore", [False, True])
def test_projection_change_during_verifier_commit_refused(candidate, monkeypatch, phase, which, restore):
    import bettong.population_check as check

    path = candidate[2][0] if which == "target" else candidate[1] / "results.jsonl"
    seen = []

    def mutate():
        if seen:
            return
        raw = path.read_bytes()
        path.write_bytes(raw + b"tampered")
        if restore:
            path.write_bytes(raw)
        seen.append(True)

    if phase == "link":
        original = check.os.link

        def link(*args, **kwargs):
            result = original(*args, **kwargs)
            mutate()
            return result

        monkeypatch.setattr(check.os, "link", link)
    else:
        original = check.sync_directory

        def sync(*args, **kwargs):
            result = original(*args, **kwargs)
            mutate()
            return result

        monkeypatch.setattr(check, "sync_directory", sync)
    with pytest.raises((BettongError, OSError)):
        invoke(candidate)
    assert seen == [True]
