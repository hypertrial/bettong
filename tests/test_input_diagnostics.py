"""Incomplete public drafts remain actionable; private failures stay redacted."""

import json
import tracemalloc
from pathlib import Path

import pytest
from test_lab_cli import FREEZE, SLUG, codes, make_lab, run

from bettong.schemas import _float_paths


def test_float_paths_use_depth_bounded_workspace_and_keep_paths() -> None:
    leaf = [None] * 15_000
    leaf[0], leaf[-1] = 1.5, 2.5
    node = leaf
    for _ in range(400):
        node = [None] * 14_999 + [node]
    tracemalloc.start()
    try:
        paths = list(_float_paths(node))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert paths == [(14_999,) * 400 + (0,), (14_999,) * 400 + (14_999,)]
    assert peak < 8_000_000


@pytest.mark.parametrize("restricted", [False, True])
def test_missing_question_reports_schema_error_with_restricted_redaction(
    tmp_path: Path, restricted: bool
) -> None:
    lab = make_lab(tmp_path)
    contract_path = lab.repo / "contracts" / f"{SLUG}-contract-v1.json"
    contract = json.loads(contract_path.read_text())
    del contract["question"]
    contract_path.write_text(json.dumps(contract))
    if restricted:
        registry_path = lab.repo / "contracts" / "data-sources.json"
        registry = json.loads(registry_path.read_text())
        registry["sources"][0].update(restricted=True, licence="invented licence")
        registry_path.write_text(json.dumps(registry))
    result = run(lab, ["freeze", *FREEZE])
    assert codes(result) == ["schema_invalid"]
    message = result.envelope["errors"][0]["message"]
    if restricted:
        assert message == "The command failed."
    else:
        assert "question" in message


def test_malformed_contract_fails_closed_without_leaking_input(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    path = lab.repo / "contracts" / f"{SLUG}-contract-v1.json"
    path.write_text('{"private-marker":')
    result = run(lab, ["freeze", *FREEZE, "--debug"])
    assert codes(result) == ["invalid_json"]
    assert "private-marker" not in result.stdout + result.stderr
    assert result.envelope["errors"][0]["message"] == "The command failed."


def test_incomplete_contract_with_relevant_history_is_redacted(tmp_path: Path) -> None:
    from test_ledger import event

    from bettong.ledger import Ledger

    lab = make_lab(tmp_path)
    ledger = Ledger(lab.repo / "investigations" / SLUG / "ledger.jsonl")
    ledger.append(event(investigation=SLUG, phase="register_sources"))
    path = lab.repo / "contracts" / f"{SLUG}-contract-v1.json"
    contract = json.loads(path.read_text())
    del contract["question"]
    path.write_text(json.dumps(contract))
    result = run(lab, ["freeze", *FREEZE])
    assert codes(result) == ["schema_invalid"]
    assert result.envelope["errors"][0]["message"] == "The command failed."
