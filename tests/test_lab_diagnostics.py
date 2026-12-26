"""Safe adapter diagnostics and independent-method outcomes through the real pipeline."""

import dataclasses
import inspect
import json
from pathlib import Path
from typing import Any

import pytest
from lab import Checker, Reader, answer, claiming, evidence, source_bytes
from test_lab_cli import (
    FREEZE,
    OPERATOR,
    WINDOW,
    codes,
    lab_events,
    lean_make_lab,
    make_lab,
    verb,
)
from test_pipeline_population import LeanAdapter, lean_lab

from bettong.canonical import sha256_hex
from bettong.evidence import check_evidence
from bettong.leanbridge import LeanBridge

MARKER = "invented-private-cell"


class BrokenReader(Reader):
    def decode(self, path: Path, contract: dict[str, Any]) -> Any:
        if "widget-3" in path.read_text(encoding="utf-8"):
            raise ValueError(f"{MARKER} {path}")
        yield from super().decode(path, contract)


class BrokenChecker(Checker):
    def check(self, claim_id: str, unit_ref: str, rows: Any, contract: Any) -> Any:
        raise ValueError(f"{MARKER} /invented/private/path")


def raise_line(method: Any) -> int:
    lines, first = inspect.getsourcelines(method)
    return first + next(i for i, text in enumerate(lines) if "raise ValueError" in text)


@pytest.mark.parametrize("kind", ["reader", "checker"])
@pytest.mark.parametrize("restricted", [False, True])
def test_cli_adapter_failure_has_only_safe_console_location(
    tmp_path: Path, kind: str, restricted: bool
) -> None:
    lab = make_lab(tmp_path)
    contract_path = lab.repo / "contracts/widgets-contract-v1.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["claims"][0]["checker_files"].append(
        {"path": Path(__file__).name, "sha256": sha256_hex(Path(__file__).read_bytes())}
    )
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    if restricted:
        path = lab.repo / "contracts/data-sources.json"
        registry = json.loads(path.read_text(encoding="utf-8"))
        registry["sources"][0].update(restricted=True, licence="invented licence")
        path.write_text(json.dumps(registry), encoding="utf-8")
    assert verb(lab, "freeze", *FREEZE).code == 0
    assert verb(lab, "fetch", *OPERATOR).code == 0
    if kind == "reader":

        class ReaderWithFrame(BrokenReader):
            def expected_units(self, contract: dict[str, Any]) -> list[tuple[str, str]]:
                return lab.adapters.reader.expected_units(contract)

        adapters = dataclasses.replace(lab.adapters, reader=ReaderWithFrame())
        line, digest, position = raise_line(BrokenReader.decode), sha256_hex(source_bytes("archive")), 2
    else:
        adapters = dataclasses.replace(lab.adapters, checker=BrokenChecker())
        line, digest, position = raise_line(BrokenChecker.check), sha256_hex(source_bytes("feed")), 1
    result = verb(lab, "audit", *OPERATOR, "--window", WINDOW, adapters=adapters)
    assert codes(result) == ["adapter_failed"]
    console = result.stdout + result.stderr
    assert MARKER not in console and str(tmp_path) not in console and "/invented/private/path" not in console
    error = result.envelope["errors"][0]
    if restricted:
        assert error["message"] == "The command failed."
        assert digest not in console and f"lab line {line}" not in console
    else:
        assert "ValueError" in error["message"]
        assert f"lab line {line}" in error["message"]
        assert f"registry entry {position} SHA-256 {digest}" in error["message"]
    ledger = json.dumps(lab_events(lab))
    assert MARKER not in ledger and str(tmp_path) not in ledger
    assert f"lab line {line}" not in ledger and "registry entry" not in ledger
    assert lab_events(lab)[-1]["error"]["code"] == "adapter_failed"


@pytest.mark.parametrize(
    ("word", "counts"),
    [("ERROR", {"ERROR": 2, "opposite_verdict": 0}), ("UNSAT", {"ERROR": 0, "opposite_verdict": 1})],
)
def test_check_population_distinguishes_lean_error_from_opposite(
    tmp_path: Path, word: str, counts: dict
) -> None:
    command = ["/bin/echo", word]
    lab = lean_lab(tmp_path, command)
    with lab.open(lean=LeanBridge(command, 10, LeanAdapter())) as run:
        result = lab.advance(run, "check_population")
        assert result.data["lean"] == counts
        records = evidence(run)
        assert records["widget-1"]["verdict"] == "ERROR"
        assert (
            next(s["verdict"] for s in records["widget-1"]["subclaims"] if s["id"] == "method:lean") == word
        )


def test_replay_distinguishes_lean_error_and_opposite_verdict(tmp_path: Path) -> None:
    lab, adapters = lean_make_lab(tmp_path)
    assert verb(lab, "freeze", *FREEZE).code == 0
    assert verb(lab, "fetch", *OPERATOR).code == 0
    assert verb(lab, "audit", *OPERATOR, "--window", WINDOW, adapters=adapters).code == 0
    answer(tmp_path, {"widget-1": "ERROR", "widget-2": "UNSAT"})
    failed = verb(lab, "replay", *OPERATOR, adapters=adapters)
    assert codes(failed) == ["replay_inconclusive"]
    report = failed.envelope["data"]["phases"][0]["data"]
    assert any(
        item["status"] == "inconclusive" and "ERROR" in item["detail"] for item in report["unverified"]
    )
    answer(tmp_path, {"widget-1": "UNSAT", "widget-2": "UNSAT"})
    opposite = verb(lab, "replay", *OPERATOR, adapters=adapters)
    assert codes(opposite) == ["verdict_mismatch"]


def test_unavailable_record_with_unequal_counts_can_be_checked(tmp_path: Path) -> None:
    from lab import Lab

    lab = Lab(tmp_path)
    checker = claiming(
        lambda result: (
            {"population": {"expected": 3, "observed": 1}} if result["unit_ref"] == "widget-3" else {}
        )
    )
    with lab.open(checker=checker) as run:
        lab.advance(run, "check_population")
        record = evidence(run)["widget-3"]
        assert record["verdict"] == "UNAVAILABLE"
        population = next(item for item in record["subclaims"] if item["id"] == "population")
        assert population == {"id": "population", "verdict": "UNKNOWN", "detail": "expected 3, observed 1"}
        check_evidence(record)
