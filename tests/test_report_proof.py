"""Report proof requests remain ordered, bound and fail closed."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from bettong import reports
from bettong.canonical import digest_of, sha256_hex
from bettong.errors import BettongError

PROGRAM = Path(__file__).resolve().parents[1] / "lean" / ".lake" / "build" / "bin" / "bettong-check"
ROWS = [("target", ("1", "2"), (1, 2)), ("same", ("1", "2"), (1, 2)), ("other", ("-3", "4"), (-3, 4))]
CONTROLS = [b"1 1 1 0 0 0", b"1 1 0 0 0 0", b"1 1 1 0 0 1"]
QUESTIONS = [b"2 2 1 1 2 1 2 0 0", b"2 2 0 1 2 -3 4 4 -2"]


@pytest.fixture
def pinned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
    proof = {"checker": "a" * 64, "reports": {"protocol": "reports-v1"}}
    monkeypatch.setattr(reports, "installed_engine", lambda: SimpleNamespace(path=tmp_path / "engine"))
    monkeypatch.setattr(reports, "installed_proof", lambda engine: proof)
    monkeypatch.setattr(reports, "check_program", lambda command, pin: None)
    return proof


def test_ordered_questions_controls_and_receipt(pinned: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(
        reports,
        "check_lines",
        lambda cmd, timeout, lines: seen.extend(lines) or [True, False, False, True, True],
    )
    receipt = reports._lean(ROWS, 2, ("same",), ((0, 0), (4, -2)))
    assert seen == CONTROLS + QUESTIONS
    assert receipt["questions"] == sha256_hex(b"".join(line + b"\n" for line in QUESTIONS))
    assert receipt["answers"] == digest_of([True, True])
    assert receipt["checked"] == 2 and receipt["controls"] == 3


@pytest.mark.parametrize(
    "answers",
    [
        [True, True, False, True, True],
        [True, False, False, True],
        [True, False, False, False, True],
        [True, False, False, True, False],
    ],
)
def test_wrong_controls_missing_or_rejected_proofs_fail(
    pinned: dict, monkeypatch: pytest.MonkeyPatch, answers: list
) -> None:
    monkeypatch.setattr(reports, "check_lines", lambda *args: answers)
    with pytest.raises(BettongError) as error:
        reports._lean(ROWS, 2, ("same",), ((0, 0), (4, -2)))
    assert error.value.code == "reports_invalid"


def test_missing_report_proof_and_changed_proof_fail(pinned: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reports, "installed_proof", lambda engine: {"checker": pinned["checker"]})
    with pytest.raises(BettongError) as error:
        reports._lean(ROWS, 2, ("same",), ((0, 0), (4, -2)))
    assert error.value.code == "reports_invalid"
    proofs = iter([pinned, {**pinned, "checker": "b" * 64}])
    monkeypatch.setattr(reports, "installed_proof", lambda engine: next(proofs))
    monkeypatch.setattr(reports, "check_lines", lambda *args: [True, False, False, True, True])
    with pytest.raises(BettongError) as error:
        reports._lean(ROWS, 2, ("same",), ((0, 0), (4, -2)))
    assert error.value.code == "reports_invalid"


def test_actual_lean_checker_rejects_swapped_and_substituted_answers(
    pinned: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not PROGRAM.is_file():
        if os.environ.get("BETTONG_LEAN_REQUIRED") == "1":
            pytest.fail("build Lean checker with make lean")
        pytest.skip("the Lean checker is not built; run make lean")

    def check(cmd: list, timeout: int, lines: list[bytes]) -> list[bool]:
        result = subprocess.run(
            [PROGRAM, "--reports-v1"],
            input=b"\n".join(lines) + b"\n",
            capture_output=True,
            check=True,
            timeout=timeout,
        )
        return [{b"true": True, b"false": False}[v] for v in result.stdout.split()]

    monkeypatch.setattr(reports, "check_lines", check)
    assert reports._lean(ROWS, 2, ("same",), ((0, 0), (4, -2)))["checked"] == 2
    for matches, differences in [
        ((), ((0, 0), (4, -2))),
        (("same",), ((4, -2), (0, 0))),
        (("same", "other"), ((0, 0), (4, -2))),
    ]:
        with pytest.raises(BettongError) as error:
            reports._lean(ROWS, 2, matches, differences)
        assert error.value.code == "reports_invalid"
