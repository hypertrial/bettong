"""The independent reader must not decide before the population check."""

from pathlib import Path

import pytest
import test_second_reader as reader
from lab import VERIFIER, asset, refused, remembered_events


@pytest.fixture(autouse=True)
def ledger():
    with remembered_events():
        yield


@pytest.fixture
def make_reader(monkeypatch):
    # The program obeys the job's flag; an adversarial plan can ignore it.
    old = '    for line in plan["lines"]:\n'
    new = (
        old
        + '        if "verdicts" in line and not job.get("verdicts", True) and not plan.get("premature"):\n            continue\n'
    )
    monkeypatch.setattr(reader, "PUPPET", reader.PUPPET.replace(old, new))
    return reader.make


def test_precheck_requests_no_verdicts(make_reader, tmp_path: Path):
    lab = make_reader(tmp_path / "lab")
    lab.reach(reader.COMPARE)
    (first,) = reader.ran(lab)
    assert first["job"]["verdicts"] is False
    with lab.open() as run:
        assert not asset(run, "second").get("verdict_packs")


def test_precheck_refuses_even_one_premature_verdict(make_reader, tmp_path: Path):
    lab = make_reader(tmp_path / "lab")
    reader.tell(lab.root, premature=True)
    with lab.open() as run:
        lab.advance(run, "validate_population")
        refused("second_reader_invalid", lab.phase, run, reader.COMPARE)
        assert "second" not in run.state.digests


def test_lab_audit_collects_verdicts_and_attestation_repeats_once(make_reader, tmp_path: Path):
    lab = make_reader(tmp_path / "lab")
    lab.reach(reader.CANDIDATE)
    assert [r["job"]["verdicts"] for r in reader.ran(lab)] == [False, True]
    with lab.open() as run:
        second = asset(run, "second")
        verdicts = asset(run, "second_verdicts")
        assert verdicts["rows_sha256"] == second["rows_sha256"]
        assert asset(run, "audit")["inputs"]["second_verdicts"] == run.state.digests["second_verdicts"]
    with lab.open(**VERIFIER) as run:
        lab.phase(run, reader.ATTEST)
    assert [r["job"]["verdicts"] for r in reader.ran(lab)] == [False, True, True]


@pytest.mark.parametrize("change", ["row", "pair"])
def test_audit_checks_rows_and_pairs_again_before_using_verdicts(make_reader, tmp_path: Path, change: str):
    lab = make_reader(tmp_path / "lab")
    later = reader.honest()
    if change == "row":
        later["rows"]["widget-1"]["readings"][0]["reading"] = "9"
    else:
        later["pairs"].append("widget-4")
        later["verdicts"]["widget-4"] = "SAT"
    reader.tell(lab.root, later={"lines": reader.lines(later)})
    with lab.open() as run:
        lab.advance(run, reader.CHECK)
        refused("readers_disagree", lab.phase, run, reader.AUDIT)
        assert "audit" not in run.state.digests
    assert len(reader.ran(lab)) == 2


def test_linear_only_audit_does_not_run_reader_again(make_reader, tmp_path: Path):
    import test_declared as declared

    root = tmp_path / "linear"
    root.mkdir()
    program = reader.program(root)
    lab = declared.make(root, second_reader=program)
    output = []
    for unit, (total, rates) in declared.UNITS.items():
        tables = {}
        for table, _, values in declared._rows(total, rates, False):
            tables.setdefault(table, []).append(values)
        output.extend({"rows": [unit, table, "archive", values]} for table, values in tables.items())
    output.append({"pairs": ["total", list(declared.UNITS)]})
    reader.tell(root, lines=output)
    lab.reach(reader.AUDIT)
    assert [r["job"]["verdicts"] for r in reader.ran(lab)] == [False]
