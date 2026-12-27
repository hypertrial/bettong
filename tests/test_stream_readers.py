"""Adversarial tests for frozen reader and streaming inventory bindings."""

import copy
import hashlib

import pytest

from bettong import stream_plan, stream_readers
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import ValidationError


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def frozen(tmp_path):
    root = tmp_path.resolve()
    for name, data in (
        ("interpreter", b"interpreter"),
        ("dependency", b"dependency"),
        ("primary.py", b"primary"),
        ("second.py", b"second"),
    ):
        (root / name).write_bytes(data)
    (root / "interpreter").chmod(0o700)

    def reader(name):
        return {
            "command": [str(root / "interpreter"), name],
            "executable": sha(b"interpreter"),
            "files": [{"path": name, "sha256": sha((root / name).read_bytes())}],
            "dependencies": [{"path": str(root / "dependency"), "sha256": sha(b"dependency")}],
        }

    spec = {
        "schema": "bettong.hourly-readers/1",
        "primary": reader("primary.py"),
        "second": reader("second.py"),
    }
    proof = {"checker": "c" * 64, "checked": True}
    contract = {
        "extensions": {"x_native": {"proof": digest_of(proof), "checker": proof["checker"]}},
        "second_reader": {k: copy.deepcopy(spec["second"][k]) for k in ("command", "files")},
    }

    def save():
        data = canonical_json_bytes(spec)
        (root / "native.json").write_bytes(data)
        contract["extensions"]["x_native"]["configuration"] = sha(data)

    (root / "proof.json").write_bytes(canonical_json_bytes(proof))
    save()
    return root, contract, spec, save


def rejected(contract, root):
    with pytest.raises(ValidationError) as error:
        stream_readers.validate(contract, root)
    assert error.value.code == "native_binding_invalid"
    assert str(root) not in str(error.value)
    assert "sensitive-diagnostic" not in str(error.value)


def test_valid_distinct_readers(frozen):
    root, contract, _, _ = frozen
    assert stream_readers.validate(contract, root) is None


@pytest.mark.parametrize(
    "damage",
    [
        "primary_changed",
        "second_changed",
        "interpreter_changed",
        "dependency_changed",
        "script_symlink",
        "interpreter_symlink",
        "dependency_symlink",
        "missing_script",
        "missing_proof",
        "corrupt_proof",
        "noncanonical_proof",
        "missing_config",
        "corrupt_config",
    ],
)
def test_changed_missing_and_linked_files_rejected(frozen, damage):
    root, contract, _, _ = frozen
    targets = {
        "primary_changed": "primary.py",
        "second_changed": "second.py",
        "interpreter_changed": "interpreter",
        "dependency_changed": "dependency",
        "script_symlink": "primary.py",
        "interpreter_symlink": "interpreter",
        "dependency_symlink": "dependency",
    }
    if damage.endswith("_changed"):
        (root / targets[damage]).write_bytes(b"substituted")
    elif damage.endswith("_symlink"):
        path = root / targets[damage]
        backup = root / (path.name + ".real")
        path.rename(backup)
        path.symlink_to(backup)
    elif damage == "missing_script":
        (root / "second.py").unlink()
    elif damage == "missing_proof":
        (root / "proof.json").unlink()
    elif damage == "corrupt_proof":
        (root / "proof.json").write_bytes(b"{}")
    elif damage == "noncanonical_proof":
        data = b'{ "checked": true, "checker": "' + b"c" * 64 + b'" }'
        (root / "proof.json").write_bytes(data)
        contract["extensions"]["x_native"]["proof"] = sha(data)
    elif damage == "missing_config":
        (root / "native.json").unlink()
    else:
        (root / "native.json").write_bytes(b"{}")
    rejected(contract, root)


@pytest.mark.parametrize(
    "damage",
    [
        "extra_spec",
        "extra_reader",
        "extra_file",
        "extra_dependency",
        "extra_argument",
        "option_script",
        "relative_interpreter",
        "traversal",
        "duplicate_file",
        "duplicate_dependency",
        "empty_dependencies",
        "bad_hash",
        "identical_scripts",
        "second_command",
        "second_files",
        "unknown_script",
        "wrong_schema",
    ],
)
def test_invalid_or_unfrozen_declarations(frozen, damage):
    root, contract, spec, save = frozen
    first, second = spec["primary"], spec["second"]
    if damage == "extra_spec":
        spec["extra"] = True
    elif damage == "extra_reader":
        first["extra"] = True
    elif damage == "extra_file":
        first["files"][0]["extra"] = True
    elif damage == "extra_dependency":
        first["dependencies"][0]["extra"] = True
    elif damage == "extra_argument":
        first["command"].append("--option")
    elif damage == "option_script":
        first["command"][1] = "-option"
    elif damage == "relative_interpreter":
        first["command"][0] = "interpreter"
    elif damage == "traversal":
        first["files"][0]["path"] = "../primary.py"
    elif damage == "duplicate_file":
        first["files"].append(copy.deepcopy(first["files"][0]))
    elif damage == "duplicate_dependency":
        first["dependencies"].append(copy.deepcopy(first["dependencies"][0]))
    elif damage == "empty_dependencies":
        first["dependencies"] = []
    elif damage == "bad_hash":
        first["executable"] = "A" * 64
    elif damage == "identical_scripts":
        (root / "second.py").write_bytes((root / "primary.py").read_bytes())
        second["files"][0]["sha256"] = first["files"][0]["sha256"]
        contract["second_reader"]["files"] = copy.deepcopy(second["files"])
    elif damage == "second_command":
        contract["second_reader"]["command"][1] = "primary.py"
    elif damage == "second_files":
        contract["second_reader"]["files"] = []
    elif damage == "unknown_script":
        first["command"][1] = "other.py"
    else:
        spec["schema"] = "wrong"
    save()
    rejected(contract, root)


def test_unexpected_exception_is_redacted(frozen, monkeypatch):
    root, contract, _, _ = frozen

    def fail(*args, **kwargs):
        raise RuntimeError(f"sensitive-diagnostic {root}")

    monkeypatch.setattr(stream_readers, "program_sha256", fail)
    rejected(contract, root)


def test_configuration_checks_readers_before_declaring_inventory(frozen, monkeypatch):
    root, contract, _, _ = frozen
    inventory = {"schema": "test inventory"}
    data = canonical_json_bytes(inventory)
    (root / "stream.json").write_bytes(data)
    contract["extensions"]["x_stream_inventory"] = sha(data)
    seen = []
    monkeypatch.setattr(stream_plan, "_declared", lambda c, i, pin: seen.append((i, pin)))
    assert stream_plan.configuration(contract, root) == inventory
    assert seen == [(inventory, sha(data))]
    (root / "primary.py").write_bytes(b"changed")
    with pytest.raises(ValidationError):
        stream_plan.configuration(contract, root)
    assert len(seen) == 1


@pytest.mark.parametrize("damage", ["unbound", "missing", "noncanonical"])
def test_configuration_rejects_unpinned_inventory(frozen, monkeypatch, damage):
    root, contract, _, _ = frozen
    data = canonical_json_bytes({"inventory": 1})
    (root / "stream.json").write_bytes(data)
    contract["extensions"]["x_stream_inventory"] = sha(data)
    if damage == "unbound":
        contract["extensions"]["x_stream_inventory"] = "0" * 64
    elif damage == "missing":
        (root / "stream.json").unlink()
    else:
        data = b'{ "inventory": 1 }'
        (root / "stream.json").write_bytes(data)
        contract["extensions"]["x_stream_inventory"] = sha(data)
    monkeypatch.setattr(
        stream_plan, "_declared", lambda *args: pytest.fail("untrusted inventory reached declaration")
    )
    with pytest.raises(ValidationError):
        stream_plan.configuration(contract, root)


def test_checker_and_proof_bind_installed_receipt(frozen, monkeypatch):
    _, contract, _, _ = frozen
    proof = {"checker": "c" * 64, "checked": True}

    class Engine:
        sha256 = "e" * 64

    monkeypatch.setattr(stream_plan.native, "binding", lambda _: Engine())
    monkeypatch.setattr(stream_plan, "installed_proof", lambda _: proof)
    assert stream_plan._engine_digest(contract) == "e" * 64
    contract["extensions"]["x_native"]["checker"] = "d" * 64
    with pytest.raises(ValidationError):
        stream_plan._engine_digest(contract)
    contract["extensions"]["x_native"]["checker"] = proof["checker"]
    contract["extensions"]["x_native"]["proof"] = "0" * 64
    with pytest.raises(ValidationError):
        stream_plan._engine_digest(contract)
