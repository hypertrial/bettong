"""Synthetic host-side revision execution and refusal cases."""

import copy
import importlib.util
from pathlib import Path

import pytest

from bettong.canonical import digest_of, sha256_hex
from bettong.errors import PolicyDeniedError
from bettong.reconcile_obligations import _executor

_spec = importlib.util.spec_from_file_location(
    "revision_executor", Path(__file__).resolve().parents[1] / "scripts" / "revision_executor.py"
)
assert _spec and _spec.loader
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
DockerBackend, execute, protected_edit = _module.DockerBackend, _module.execute, _module.protected_edit


@pytest.fixture
def case():
    program = b"first\nremove\nlast\n"
    spec = {
        "profile": "keyed-revision",
        "basis": "declared",
        "ids": ["A"],
        "key": "id",
        "value": "value",
        "original": "original.py",
        "restored": "restored.py",
        "original_sha256": sha256_hex(program),
        "denied_edit": "protected original",
        "change": "delete line two",
        "editions": [{"source": "source.csv", "proposed": "proposed.csv", "repaired": "repaired.csv"}],
    }
    return spec, program, {"source.csv": b"id,value\nA,1\n"}


class Backend:
    identity = "test-isolation/1"

    def __init__(self):
        self.calls = []

    def run(self, program, source):
        self.calls.append((program, source))
        return source + str(len(program)).encode()


def invoke(
    case, backend, authorize=lambda stage, binding: None, authenticate=lambda receipt: digest_of(receipt)
):
    spec, program, inputs = case
    return execute(spec, program, inputs, [2], "authority", "session", authorize, backend, authenticate)


def test_bound_execution_and_workflow_compatibility(case):
    backend = Backend()
    stages = []
    result = invoke(case, backend, lambda stage, binding: stages.append((stage, digest_of(binding))))
    assert [s for s, _ in stages] == ["bind", "execute", "execute", "commit", "authenticate", "release"]
    assert len({pin for _, pin in stages}) == 1
    assert backend.calls == [(case[1], case[2]["source.csv"]), (b"first\nlast\n", case[2]["source.csv"])]
    assert result["assets"]["original.py"] == result["assets"]["restored.py"] == case[1]
    assert result["declaration"]["before"] == digest_of(result["before"])
    assert result["authentication"] == digest_of(result["receipt"])
    assert _executor({"executor": result["executor"], "sources": result["sources"]}, result["declaration"])
    assert result["receipt"]["protected_edit"] == "denied"
    with pytest.raises(PolicyDeniedError) as error:
        protected_edit()
    assert error.value.code == "host_denied"


@pytest.mark.parametrize("stage", ["bind", "execute", "commit", "authenticate", "release"])
def test_revocation_at_boundaries_blocks_receipt(case, stage):
    backend = Backend()

    def authorize(current, binding):
        if current == stage:
            raise PolicyDeniedError("denied", code="host_denied")

    with pytest.raises(PolicyDeniedError) as error:
        invoke(case, backend, authorize)
    assert error.value.code == "host_denied"
    if stage in ("bind", "execute"):
        assert not backend.calls


@pytest.mark.parametrize("mutation", ["program", "input", "change", "lines", "session", "declaration"])
def test_invalid_bindings_have_no_backend_effect(case, mutation):
    spec, program, inputs = copy.deepcopy(case)
    lines, session = [2], "session"
    if mutation == "program":
        program += b"changed"
    if mutation == "input":
        inputs["other.csv"] = b"x"
    if mutation == "change":
        spec["change"] = ""
    if mutation == "lines":
        lines = [100]
    if mutation == "session":
        session = ""
    if mutation == "declaration":
        spec["ids"] = ["A", "A"]
    backend = Backend()
    with pytest.raises(PolicyDeniedError) as error:
        execute(
            spec,
            program,
            inputs,
            lines,
            "authority",
            session,
            lambda *args: None,
            backend,
            lambda r: "signed",
        )
    assert error.value.code == "host_denied"
    assert not backend.calls


def test_authenticator_and_authorizer_cannot_substitute_bindings(case):
    def mutate(stage, binding):
        binding["session"] = "different"

    backend = Backend()
    with pytest.raises(PolicyDeniedError):
        invoke(case, backend, mutate)
    assert not backend.calls

    def forge(receipt):
        receipt["executor"]["conditions"] = "changed"
        return "signed"

    with pytest.raises(PolicyDeniedError):
        invoke(case, Backend(), authenticate=forge)


def test_interruption_yields_no_receipt_and_fresh_retry(case):
    class Interrupted(Backend):
        def run(self, program, source):
            super().run(program, source)
            raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError):
        invoke(case, Interrupted())
    result = invoke(case, Backend())
    assert result["receipt"]["binding"]["inputs"] == {k: sha256_hex(v) for k, v in case[2].items()}


def test_docker_requires_digest_pin():
    with pytest.raises(PolicyDeniedError) as error:
        DockerBackend("python:latest")
    assert error.value.code == "host_denied"


def test_assets_and_before_record_are_accepted_by_revision_plan(case, tmp_path, monkeypatch):
    import json

    from bettong import reconcile

    result = invoke(case, Backend())
    monkeypatch.chdir(tmp_path)
    for name, contents in result["assets"].items():
        Path(name).write_bytes(contents)
    Path("reconcile.json").write_text(json.dumps(result["declaration"]))
    pin = result["declaration"]["before"]
    root = Path(".bettong-" + pin)
    root.mkdir(mode=0o700)
    assert reconcile._save(root, result["before"]) == pin
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": "test"}, Path("original.py")))
    assert reconcile.run("plan")["restoration"] == "matched"


def test_docker_local_image_id_is_inspected_in_selected_context(monkeypatch):
    import subprocess

    image = "sha256:" + "a" * 64
    seen = []

    def run(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=b"sha256:" + b"b" * 64)

    monkeypatch.setattr(_module.subprocess, "run", run)
    backend = DockerBackend(image, context="colima-bettong")
    with pytest.raises(PolicyDeniedError) as error:
        backend.run(b"program", b"input")
    assert error.value.code == "host_denied"
    assert seen == [
        ["docker", "--context", "colima-bettong", "image", "inspect", "--format", "{{.Id}}", image]
    ]


def test_repair_line_count_is_bounded(case):
    backend = Backend()
    spec, program, inputs = case
    with pytest.raises(PolicyDeniedError) as error:
        execute(
            spec,
            program,
            inputs,
            list(range(1, 514)),
            "authority",
            "session",
            lambda *_: None,
            backend,
            lambda _: "signed",
        )
    assert error.value.code == "host_denied"
    assert not backend.calls
