"""Synthetic build and installation integrity controls for joint theorems."""

import base64
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bettong import engine as installed
from bettong.errors import PreconditionError

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("joint_build_hook", ROOT / "hatch_build.py")
build = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(build)


@pytest.fixture
def declaration_check(tmp_path, monkeypatch):
    names = ["first", "second"]
    constructors = {"one": "one", "two": "two"}
    statements = {"first": "(x : Nat) : x = x", "second": ": True"}
    axioms = {"first": "[propext]", "second": "[]"}
    log = (
        "inductive BettongJoint.Claim : Type\n"
        "BettongJoint.Claim.one : BettongJoint.Claim\n"
        "BettongJoint.Claim.two : BettongJoint.Claim\n"
        + "".join(
            f"BettongJoint.{name} {statements[name]}\n"
            f"'BettongJoint.{name}' depends on axioms: {axioms[name]}\n"
            for name in names
        )
    )
    table = {
        "declarations": names,
        "constructors": constructors,
        "statements": statements,
        "axioms": axioms,
        "semantics": "joint-linear/1",
        "log": hashlib.sha256(log.encode()).hexdigest(),
    }
    module = tmp_path / "Bettong" / "Joint.lean"
    module.parent.mkdir()
    module.write_bytes(b"def enabled := true")
    table["modules"] = {"Joint": hashlib.sha256(module.read_bytes()).hexdigest()}
    path = tmp_path / "map.json"
    path.write_text(json.dumps(table))
    monkeypatch.setattr(build, "_JOINT_MAP", hashlib.sha256(path.read_bytes()).hexdigest())
    result = SimpleNamespace(stdout=log.encode(), stderr=b"")
    monkeypatch.setattr(build.subprocess, "run", lambda *args, **kwargs: result)
    return path, table, result


def test_build_binds_declaration_inventory(declaration_check, tmp_path):
    path, table, _ = declaration_check
    assert build._joint_statements(path, tmp_path, {}) == {
        "semantics": "joint-linear/1",
        "map_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "log": table["log"],
    }


@pytest.mark.parametrize("change", ["symbol", "constructor", "axiom", "statement", "log", "stderr"])
def test_build_rejects_elaborated_declaration_drift(declaration_check, tmp_path, change):
    path, _, result = declaration_check
    text = result.stdout.decode()
    if change == "symbol":
        text = text.replace("BettongJoint.first (", "BettongJoint.changed (")
    elif change == "constructor":
        text = text.replace("Claim.two :", "Claim.three :")
    elif change == "axiom":
        text = text.replace("[propext]", "[propext, sorryAx]")
    elif change == "statement":
        text = text.replace("x = x", "x = 0")
    elif change == "log":
        text += "unexpected output\n"
    else:
        result.stderr = b"warning"
    result.stdout = text.encode()
    with pytest.raises(RuntimeError):
        build._joint_statements(path, tmp_path, {})


def test_build_refuses_changed_or_symlinked_map(declaration_check, tmp_path):
    path, _, _ = declaration_check
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(RuntimeError, match="Unrecognized"):
        build._joint_statements(path, tmp_path, {})
    alias = tmp_path / "alias.json"
    alias.symlink_to(path)
    with pytest.raises(RuntimeError, match="Invalid"):
        build._joint_statements(alias, tmp_path, {})


class Entry:
    def __init__(self, root, name):
        self.root = root
        self.name = name
        self.refresh()

    def __str__(self):
        return self.name

    def locate(self):
        return self.root / self.name

    def refresh(self):
        raw = self.locate().read_bytes()
        self.size = len(raw)
        self.hash = SimpleNamespace(
            mode="sha256", value=base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
        )


@pytest.fixture
def wheel(tmp_path, monkeypatch):
    package = tmp_path / "bettong"
    folder = package / "bin"
    folder.mkdir(parents=True)
    checker = folder / "bettong-check"
    checker.write_bytes(b"synthetic checker")
    checker.chmod(0o700)
    mapping = package / "joint_theorems.json"
    mapping.write_bytes((ROOT / "src/bettong/joint_theorems.json").read_bytes())
    table = json.loads(mapping.read_bytes())
    pin = hashlib.sha256(mapping.read_bytes()).hexdigest()
    sha = "a" * 64
    lean = {f"lean/Bettong/{name}.lean": sha for name in ("Axioms", "Fast", *table["modules"])}
    lean.update({f"lean/Bettong/{name}.lean": value for name, value in table["modules"].items()})
    proof = {
        "checked": True,
        "theorem": "Bettong.Fast.normalized_range_iff_fits",
        "axioms": ["propext", "Classical.choice", "Quot.sound"],
        "lean": lean,
        "source_tree": {
            f"lean/{name}": sha for name in ("Main.lean", "Bettong.lean", "lakefile.toml", "lean-toolchain")
        },
        "checker": hashlib.sha256(checker.read_bytes()).hexdigest(),
        "engine": sha,
        "toolchain": sha,
        "log": sha,
        "joint_theorems": {"semantics": "joint-linear/1", "map_sha256": pin, "log": table["log"]},
    }
    receipt = folder / "bettong-proof.json"
    receipt.write_text(json.dumps(proof))
    entries = [
        Entry(tmp_path, name)
        for name in (
            "bettong/bin/bettong-proof.json",
            "bettong/bin/bettong-check",
            "bettong/joint_theorems.json",
        )
    ]
    distribution = SimpleNamespace(files=entries)
    engine = installed.Engine(folder / "bettong-engine", "4.1.0", sha)
    monkeypatch.setattr(installed, "__file__", str(package / "engine.py"))
    monkeypatch.setattr(installed, "installed_engine", lambda: engine)
    monkeypatch.setattr(installed.metadata, "distribution", lambda name: distribution)
    return SimpleNamespace(engine=engine, proof=proof, receipt=receipt, entries=entries, mapping=mapping)


def update_receipt(wheel):
    wheel.receipt.write_text(json.dumps(wheel.proof))
    wheel.entries[0].refresh()


def test_installed_proof_accepts_joint_and_legacy_receipts(wheel):
    assert installed.installed_proof(wheel.engine) == wheel.proof
    del wheel.proof["joint_theorems"]
    update_receipt(wheel)
    wheel.entries.pop()
    assert installed.installed_proof(wheel.engine) == wheel.proof


@pytest.mark.parametrize(
    "change",
    ["missing-record", "duplicate-record", "stale-record", "missing-hash", "changed-map", "wrong-location"],
)
def test_installed_proof_rejects_map_record_drift(wheel, tmp_path, change):
    if change == "missing-record":
        wheel.entries.pop()
    elif change == "duplicate-record":
        wheel.entries.append(wheel.entries[-1])
    elif change == "stale-record":
        wheel.entries[-1].size += 1
    elif change == "missing-hash":
        wheel.entries[-1].hash = None
    elif change == "changed-map":
        wheel.mapping.write_bytes(wheel.mapping.read_bytes() + b" ")
        wheel.entries[-1].refresh()
    else:
        wheel.entries[-1].root = tmp_path / "other"
    with pytest.raises(PreconditionError):
        installed.installed_proof(wheel.engine)


@pytest.mark.parametrize("change", ["semantics", "map_sha256", "log", "missing-module", "changed-module"])
def test_installed_proof_rejects_receipt_drift(wheel, change):
    if change == "changed-module":
        wheel.proof["lean"]["lean/Bettong/Joint.lean"] = "f" * 64
    elif change == "missing-module":
        del wheel.proof["lean"]["lean/Bettong/Joint.lean"]
    else:
        wheel.proof["joint_theorems"][change] = "incorrect"
    update_receipt(wheel)
    with pytest.raises(PreconditionError):
        installed.installed_proof(wheel.engine)


def test_build_rejects_changed_definition_with_unchanged_types(declaration_check, tmp_path):
    path, _, _ = declaration_check
    (tmp_path / "Bettong" / "Joint.lean").write_bytes(b"def enabled := false")
    with pytest.raises(RuntimeError, match="semantic module"):
        build._joint_statements(path, tmp_path, {})
