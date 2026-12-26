"""The comparison's executable remains pinned throughout the publication pipeline."""

import sys
from dataclasses import replace
from pathlib import Path

import pytest
from lab import CASES, VERIFIER, publishable, refused, second_reader

from bettong import pipeline
from bettong.canonical import sha256_hex


@pytest.mark.parametrize(
    ("previous", "phase"),
    [
        ("check_population", "build_audit_report"),
        ("build_audit_report", "qualify_investigation"),
        ("build_publication_candidate", "attest_publication"),
        ("attest_publication", "promote_publication"),
    ],
)
def test_changed_executable_is_refused(tmp_path: Path, previous: str, phase: str) -> None:
    wrapper = tmp_path / "interpreter"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    reader = second_reader(tmp_path, units=list(CASES))
    reader["command"][0] = str(wrapper)
    lab = publishable(tmp_path, second_reader=reader)
    lab.reach(previous)
    wrapper.write_text(wrapper.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8")
    with lab.open(**(VERIFIER if phase == "attest_publication" else {})) as run:
        refused("command_changed", lab.phase, run, phase)


def test_missing_legacy_identity_is_refused(tmp_path: Path) -> None:
    lab = publishable(tmp_path)
    lab.reach("check_population")
    with lab.open() as run:
        digests = dict(run.state.digests)
        del digests["second_reader_program"]
        run.state = replace(run.state, digests=digests)
        refused("command_changed", pipeline._check_second_identity, run)


def test_comparison_event_must_itself_name_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab = publishable(tmp_path)
    lab.reach("check_population")
    with lab.open() as run:
        proof = next(pipeline._proofs(run, "compare_readers"))
        proof = {
            **proof,
            "outputs": {k: v for k, v in proof["outputs"].items() if k != "second_reader_program"},
        }
        monkeypatch.setattr(pipeline, "_proofs", lambda *_: iter([proof]))
        refused("command_changed", pipeline._check_second_identity, run)


def test_missing_listed_executable_still_reports_missing(tmp_path: Path) -> None:
    reader = second_reader(tmp_path, units=list(CASES))
    executable = tmp_path / "listed-reader"
    executable.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    executable.chmod(0o755)
    reader["command"][0] = executable.name
    reader["files"].append({"path": executable.name, "sha256": sha256_hex(executable.read_bytes())})
    lab = publishable(tmp_path, second_reader=reader)
    lab.reach("build_publication_candidate")
    executable.unlink()
    with lab.open(**VERIFIER) as run:
        refused("second_reader_missing", lab.phase, run, "attest_publication")
