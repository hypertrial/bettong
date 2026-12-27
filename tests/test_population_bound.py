"""Synthetic external evidence binding for the population lifecycle."""

import hashlib
import os
from dataclasses import asdict

import pytest

from bettong import population_bound, population_run
from bettong.canonical import digest_of
from bettong.errors import BettongError
from bettong.ledger import Actor, Ledger
from bettong.population import Projection, Search

OPERATOR = Actor("operator", "widget-operator", "operator-session")
INVESTIGATION = "widget-study"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def private_file(path, data):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
    return path


@pytest.fixture
def case(tmp_path):
    tmp_path.chmod(0o700)
    target = b"0\tt\ts\t1\t2\n"
    candidate = b"0\ta\tx\t1\t2\n"
    paths = [
        private_file(tmp_path / f"input{i}", data)
        for i, data in enumerate((target, target, candidate, candidate))
    ]
    provenance = private_file(tmp_path / "receipt", b"pinned receipt")
    evidence = {
        "manual": private_file(tmp_path / "manual", b"frozen manual"),
        "example": private_file(tmp_path / "example", b"independent example"),
    }
    spec = Search(
        sha(provenance.read_bytes()),
        Projection(sha(target), len(target), 1),
        Projection(sha(candidate), len(candidate), 1),
        2,
        (0,),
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
    return spec, tmp_path / "out", tuple(paths[:2]), tuple(paths[2:]), provenance, evidence, trusted


def run(case, *, trusted=None, evidence=None, provenance=None):
    spec, dest, targets, candidates, receipt, assets, pin = case
    return population_bound.run_bound(
        spec,
        INVESTIGATION,
        OPERATOR,
        dest,
        targets,
        candidates,
        provenance_path=provenance or receipt,
        evidence=assets if evidence is None else evidence,
        trusted=pin if trusted is None else trusted,
    )


def test_bound_lifecycle_and_projection_ledger(case):
    head = run(case)
    dest = case[1]
    outer = Ledger(dest / "lifecycle.jsonl")
    assert [event["action"] for event in outer.events()] == ["evidence_bound", "results_started", "candidate"]
    assert outer.head()["hash"] == head
    assert [event["action"] for event in Ledger(dest / "projection" / "history.jsonl").events()] == [
        "freeze",
        "agreement",
        "candidate",
    ]
    with pytest.raises((BettongError, ValueError, OSError)):
        run(case)
    assert outer.head()["hash"] == head


def test_results_started_precedes_first_output(case, monkeypatch):
    original = population_run.search
    seen = []

    def wrapped(spec, targets, candidates, agreed, sink):
        def barrier(binding):
            agreed(binding)
            lifecycle = list(case[1].parent.glob("**/lifecycle.jsonl"))
            assert len(lifecycle) == 1
            assert [event["action"] for event in Ledger(lifecycle[0]).events()] == [
                "evidence_bound",
                "results_started",
            ]
            assert sink.tell() == 0
            seen.append(True)

        return original(spec, targets, candidates, barrier, sink)

    monkeypatch.setattr(population_run, "search", wrapped)
    run(case)
    assert seen == [True]


@pytest.mark.parametrize("fault", ["pin", "missing", "contents", "name", "provenance"])
def test_missing_or_mismatched_bindings_refuse(case, fault):
    kwargs = {}
    if fault == "pin":
        kwargs["trusted"] = "0" * 64
    elif fault == "missing":
        case[5]["manual"].unlink()
    elif fault == "contents":
        case[5]["manual"].write_bytes(b"changed")
    elif fault == "name":
        kwargs["evidence"] = {"Invalid-Name": case[5]["manual"]}
    else:
        case[4].write_bytes(b"changed")
    with pytest.raises((BettongError, ValueError, OSError)):
        run(case, **kwargs)
    assert not case[1].exists()


@pytest.mark.parametrize("which", ["manual", "provenance"])
def test_change_and_restore_during_search_is_refused(case, monkeypatch, which):
    original = population_run.search
    path = case[4] if which == "provenance" else case[5][which]
    changed = []

    def wrapped(spec, targets, candidates, agreed, sink):
        def barrier(binding):
            agreed(binding)
            old = path.read_bytes()
            path.write_bytes(b"changed")
            path.write_bytes(old)
            changed.append(True)

        return original(spec, targets, candidates, barrier, sink)

    monkeypatch.setattr(population_run, "search", wrapped)
    with pytest.raises((BettongError, ValueError, OSError)):
        run(case)
    assert changed == [True]
    lifecycle = Ledger(case[1] / "lifecycle.jsonl")
    assert [event["action"] for event in lifecycle.events()] == ["evidence_bound", "results_started"]
    before = (case[1] / "lifecycle.jsonl").read_bytes()
    assert not (case[1] / "projection").exists()
    with pytest.raises((BettongError, ValueError, OSError)):
        run(case)
    assert (case[1] / "lifecycle.jsonl").read_bytes() == before


def test_altered_lifecycle_before_candidate_refuses_publication(case, monkeypatch):
    original = population_run.search
    injected = []

    def wrapped(spec, targets, candidates, agreed, sink):
        result = original(spec, targets, candidates, agreed, sink)
        path = case[1] / "lifecycle.jsonl"
        with path.open("ab") as stream:
            stream.write(b"tamper\n")
        injected.append(True)
        return result

    monkeypatch.setattr(population_run, "search", wrapped)
    with pytest.raises((BettongError, ValueError, OSError)):
        run(case)
    assert injected == [True]
    assert not (case[1] / "projection").exists()
    assert b'"action":"candidate"' not in (case[1] / "lifecycle.jsonl").read_bytes()
    with pytest.raises((BettongError, ValueError, OSError)):
        run(case)


@pytest.mark.parametrize("victim", ["results.jsonl", "history.jsonl"])
def test_damage_during_outer_commit_never_returns_a_trusted_head(case, monkeypatch, victim):
    append = Ledger.append
    changed = []

    def damaged(self, event, **options):
        result = append(self, event, **options)
        if self.path.name == "lifecycle.jsonl" and event["action"] == "candidate":
            path = case[1] / "projection" / victim
            path.unlink()
            changed.append(True)
        return result

    monkeypatch.setattr(Ledger, "append", damaged)
    with pytest.raises((BettongError, OSError)):
        run(case)
    assert changed == [True]


@pytest.mark.parametrize("which", ["target", "candidate"])
def test_projection_file_as_evidence_rejected_before_results_started(case, which):
    assets = dict(case[5])
    assets["projection"] = case[2][0] if which == "target" else case[3][0]
    contract = digest_of({"schema": "bettong.population/1", **asdict(case[0])})
    trusted = digest_of(
        {
            "schema": "bettong.population-evidence/1",
            "investigation": INVESTIGATION,
            "operator": OPERATOR.to_dict(),
            "contract": contract,
            "evidence": {name: sha(path.read_bytes()) for name, path in assets.items()},
        }
    )
    with pytest.raises((BettongError, ValueError, OSError)):
        run(case, evidence=assets, trusted=trusted)
    lifecycle = case[1] / "lifecycle.jsonl"
    if lifecycle.exists():
        assert "results_started" not in [event["action"] for event in Ledger(lifecycle).events()]
    assert not (case[1] / "projection").exists()
