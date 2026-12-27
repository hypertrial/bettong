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
    assert stream_readers.validate(contract, root) == frozen[2]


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


@pytest.fixture
def reader_job(tmp_path):
    from bettong.stream import Part

    job = tmp_path / "job"
    job.mkdir(mode=0o700)
    source = job / "input"
    output = job / "output"
    source.mkdir(mode=0o700)
    output.mkdir(mode=0o700)
    (source / "daily.parquet").write_bytes(b"daily")
    (source / "hourly.parquet").write_bytes(b"hourly")
    part = Part(
        "a" * 64, "p1", "hourly", 1, 24, "S/2023-01-01", "S/2023-01-01", sha(b"daily"), sha(b"hourly")
    )
    return source, output, part


@pytest.mark.parametrize("role", ["", "PRIMARY", "third", None])
def test_execute_rejects_invalid_roles(frozen, reader_job, role, monkeypatch):
    import time

    monkeypatch.setattr(stream_readers.sys, "platform", "darwin")
    root, contract, _, _ = frozen
    source, output, part = reader_job
    with pytest.raises(ValidationError):
        stream_readers.execute(
            contract, root, source, output, role=role, part=part, deadline=time.monotonic() + 30
        )
    assert list(output.iterdir()) == []


@pytest.mark.parametrize(
    "damage", ["changed_daily", "changed_hourly", "missing", "extra", "nonempty_output", "pin"]
)
def test_execute_refuses_untrusted_inputs_before_handoff(frozen, reader_job, damage, monkeypatch):
    import time

    monkeypatch.setattr(stream_readers.sys, "platform", "darwin")
    root, contract, _, _ = frozen
    source, output, part = reader_job
    if damage == "changed_daily":
        (source / "daily.parquet").write_bytes(b"different")
    elif damage == "changed_hourly":
        (source / "hourly.parquet").write_bytes(b"different")
    elif damage == "missing":
        (source / "daily.parquet").unlink()
    elif damage == "extra":
        (source / "extra").write_bytes(b"x")
    elif damage == "nonempty_output":
        (output / "extra").write_bytes(b"x")
    else:
        (root / "primary.py").write_bytes(b"substitution")
    with pytest.raises(ValidationError):
        stream_readers.execute(
            contract, root, source, output, role="primary", part=part, deadline=time.monotonic() + 30
        )


@pytest.mark.parametrize("role", ["primary", "second"])
@pytest.mark.parametrize(
    "fault", ["none", "missing_receipt", "wrong_receipt", "extra", "changed_primary", "failure", "timeout"]
)
def test_execute_sandbox_handoff_and_failures(frozen, reader_job, monkeypatch, role, fault):
    import subprocess
    import time

    from bettong.canonical import loads_strict

    monkeypatch.setattr(stream_readers.sys, "platform", "darwin")
    root, contract, spec, _ = frozen
    source, output, part = reader_job
    observed = []
    killed = []

    class Process:
        pid = 12345

        def wait(self, timeout=None):
            if fault == "timeout" and timeout is not None:
                raise subprocess.TimeoutExpired("reader", timeout)
            return 1 if fault == "failure" else 0

    def launch(command, **kwargs):
        observed.append(command)
        assert command[:2] == ["/usr/bin/sandbox-exec", "-f"]
        assert command[3:6] == [spec[role]["command"][0], "-I", "-B"]
        assert kwargs["cwd"] == source.parent
        assert kwargs["start_new_session"] is True
        assert command[6:10] == ["-S", "-c", stream_readers._BOOTSTRAP, str(8 << 20)]
        policy = __import__("pathlib").Path(command[2]).read_text()
        assert "file-write-unlink" not in policy and "(deny file-read-data)" in policy
        script, job_path = map(__import__("pathlib").Path, command[10:])
        assert script.is_absolute() and script.read_bytes() == (root / spec[role]["command"][1]).read_bytes()
        job_data = job_path.read_bytes()
        job = loads_strict(job_data)
        assert job_data == canonical_json_bytes(job)
        assert job == {
            "schema": "bettong.hourly-job/1",
            "role": role,
            "part": part.fields(),
            "input": "input",
            "output": "output",
        }
        for name in ("daily", "hourly"):
            data = (source / f"{name}.parquet").read_bytes()
            if fault == "changed_primary" and role == "primary" and name == "daily":
                data = b"different"
            (output / f"{name}.parquet").write_bytes(data)
        (output / "frame.parquet").write_bytes(b"frame")
        receipt = {
            "schema": "bettong.hourly-output/1",
            "job": digest_of(job),
            "sources": part.fields()["sources"],
        }
        if fault == "wrong_receipt":
            receipt["job"] = "0" * 64
        if fault != "missing_receipt":
            (output / "receipt.json").write_bytes(canonical_json_bytes(receipt))
        if fault == "extra":
            (output / "extra").write_bytes(b"x")
        return Process()

    monkeypatch.setattr(stream_readers.subprocess, "Popen", launch)
    monkeypatch.setattr(stream_readers.os, "killpg", lambda pid, sig: killed.append(pid))
    deadline = time.monotonic() + 30
    should_pass = fault == "none" or (fault == "changed_primary" and role == "second")
    if should_pass:
        result = stream_readers.execute(
            contract, root, source, output, role=role, part=part, deadline=deadline
        )
        assert result.directory == output and result.sources == part.fields()["sources"]
    else:
        with pytest.raises(ValidationError):
            stream_readers.execute(contract, root, source, output, role=role, part=part, deadline=deadline)
    assert len(observed) == 1
    assert killed == ([12345] if fault == "timeout" else [])


@pytest.mark.parametrize(
    "damage", ["expired", "too_far", "nan", "unsupported_platform", "wrong_parent", "public_input"]
)
def test_execute_scheduling_and_directory_refusals(frozen, reader_job, monkeypatch, tmp_path, damage):
    import time

    root, contract, _, _ = frozen
    source, output, part = reader_job
    monkeypatch.setattr(
        stream_readers.sys, "platform", "linux" if damage == "unsupported_platform" else "darwin"
    )
    monkeypatch.setattr(
        stream_readers.subprocess, "Popen", lambda *a, **k: pytest.fail("invalid job launched")
    )
    deadline = time.monotonic() + 30
    if damage == "expired":
        deadline = time.monotonic() - 1
    elif damage == "too_far":
        deadline = time.monotonic() + 3601
    elif damage == "nan":
        deadline = float("nan")
    elif damage == "wrong_parent":
        output = tmp_path / "output"
        output.mkdir(mode=0o700)
    elif damage == "public_input":
        source.chmod(0o755)
    with pytest.raises(ValidationError):
        stream_readers.execute(contract, root, source, output, role="primary", part=part, deadline=deadline)
