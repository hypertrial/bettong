"""Cross-build replay binds both explicitly trusted proof receipts."""

import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bettong import reports
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import BettongError
from bettong.ledger import Actor, Ledger
from bettong.store import Store

OPERATOR = Actor("operator", "widget-operator", "operator-session")
VERIFIER = Actor("verifier", "widget-verifier", "verifier-session")
READERS = (
    b"import json; print(open('0.raw').read())\n# first\n",
    b"import json; print(open('0.raw').read())\n# second\n",
)
ORIGINAL = {
    "checked": True,
    "checker": "a" * 64,
    "engine": "b" * 64,
    "theorem": "example.theorem",
    "reports": {"protocol": "bettong.report-check/1", "theorem": "example.report", "log": "c" * 64},
    "axioms": ["propext"],
    "lean": {"example": "d" * 64},
    "source_tree": {"example": "e" * 64},
    "toolchain": "f" * 64,
    "log": "1" * 64,
}
LOCAL = {**ORIGINAL, "checker": "2" * 64, "engine": "3" * 64}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request):
    current = [ORIGINAL]
    monkeypatch.setattr(reports, "installed_engine", lambda: SimpleNamespace(path=tmp_path / "engine"))
    monkeypatch.setattr(reports, "installed_proof", lambda engine: current[0])
    monkeypatch.setattr(reports, "check_program", lambda *args: None)
    monkeypatch.setattr(
        reports,
        "check_lines",
        lambda command, timeout, lines: [True, False, False] + [True] * (len(lines) - 3),
    )
    rows = [
        ["target", "subject", "loc1", ["1", "2"], [1, 2]],
        ["equal", "other", "loc2", ["1", "2"], [1, 2]],
        ["different", "other", "loc3", ["3", "2"], [3, 2]],
    ]
    source = json.dumps(rows).encode()
    contract = {
        "schema": getattr(request, "param", "bettong.reports.lean/1"),
        "investigation": "widget-reports",
        "edition": "one",
        "sources": [["input", sha(source), len(source)]],
        "readers": [sha(r) for r in READERS],
        "frame": [[r[0], r[1], r[2], [[1, 0, 1], [1, 0, 1]]] for r in rows],
        "names": ["a", "b"],
        "units": ["count", "count"],
        "fields": 2,
    }
    encoded = canonical_json_bytes(contract)
    with Store(tmp_path / "store") as store:
        ledger = Ledger(tmp_path / "ledger.jsonl")
        head = reports.freeze(store, ledger, OPERATOR, encoded, sha(encoded), (source,))
        head = reports.commit(store, ledger, OPERATOR, head, READERS)
        head = reports.recheck(store, ledger, VERIFIER, head, READERS)
        data = reports.export(store, ledger, head, READERS)
    current[0] = LOCAL
    return data, head, current


def replay(bundle, original=ORIGINAL, local=LOCAL, head=None):
    data, actual_head, _ = bundle
    return reports.replay_bundle(
        data, sha(data), head or actual_head, READERS, trusted_proofs=(original, local)
    )


def test_compatible_replay_binds_both_proofs(bundle):
    result = replay(bundle)
    assert result["matches"] == ["equal"]
    assert result["differences"] == [[0, 0], [-2, 0]]
    assert result["offline_replay"]["head"] == bundle[1]
    assert result["offline_replay"]["original_proof"] == digest_of(ORIGINAL)
    assert result["offline_replay"]["local_proof"] == digest_of(LOCAL)


def test_default_replay_remains_strict(bundle):
    data, head, _ = bundle
    with pytest.raises(BettongError):
        reports.replay_bundle(data, sha(data), head, READERS)


@pytest.mark.parametrize("mutation", ["original_pin", "local_pin", "same_checker", "semantic", "stale_head"])
def test_reject_incompatible_proofs_and_stale_head(bundle, mutation):
    original, local = copy.deepcopy(ORIGINAL), copy.deepcopy(LOCAL)
    head = None
    if mutation == "original_pin":
        original["checker"] = "4" * 64
    elif mutation == "local_pin":
        local["checker"] = "4" * 64
    elif mutation == "same_checker":
        local["checker"] = original["checker"]
    elif mutation == "semantic":
        local["reports"]["theorem"] = "different"
    else:
        head = "0" * 64
    with pytest.raises(BettongError):
        replay(bundle, original, local, head)


def test_reject_checker_failure_instead_of_fallback(bundle, monkeypatch):
    monkeypatch.setattr(reports, "check_lines", lambda *args: [True, False, False, False, True])
    with pytest.raises(BettongError):
        replay(bundle)


@pytest.mark.parametrize("bundle", ["bettong.reports/1"], indirect=True)
def test_non_lean_contract_cannot_use_compatible_replay(bundle):
    with pytest.raises(BettongError):
        replay(bundle)


def test_changed_question_receipt_is_rejected(bundle, monkeypatch):
    original_lean = reports._lean

    def altered(*args, **kwargs):
        result = original_lean(*args, **kwargs)
        result["questions"] = "0" * 64
        return result

    monkeypatch.setattr(reports, "_lean", altered)
    with pytest.raises(BettongError):
        replay(bundle)


def test_cross_build_binds_optional_joint_inventory(monkeypatch):
    joint = {"semantics": "joint-linear/1", "map_sha256": "4" * 64, "log": "5" * 64}
    original = dict(ORIGINAL, joint_theorems=joint)
    local = dict(LOCAL, joint_theorems=joint)
    monkeypatch.setattr(reports, "installed_engine", lambda: object())
    monkeypatch.setattr(reports, "installed_proof", lambda _: local)
    reports._check_builds((original, local))
    for changed in (ORIGINAL, dict(original, joint_theorems=dict(joint, log="6" * 64))):
        with pytest.raises(BettongError):
            reports._check_builds((changed, local))
    monkeypatch.setattr(reports, "installed_proof", lambda _: LOCAL)
    reports._check_builds((ORIGINAL, LOCAL))
    with pytest.raises(BettongError):
        reports._check_builds((original, LOCAL))
