"""Independent checks for example files, cases and ledger history."""

import json
from pathlib import Path
from typing import Any

import pytest
import test_before_freezing as study
from test_before_freezing import AUTHOR, Lab, refused, wrong_constant

from bettong import pipeline
from bettong.cli import main
from bettong.contracts import validate_registry
from bettong.documents import compile_contract
from bettong.errors import ValidationError
from bettong.ledger import Actor

drafted, lab, frozen, checked, candidate = (
    study.drafted,
    study.lab,
    study.frozen,
    study.checked,
    study.candidate,
)


@pytest.mark.parametrize("kind", ["outcome", "coverage", "author"])
def test_case_checks_still_protect_against_an_incorrect_rule_comparison(
    lab: Lab, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Inject a comparison that always reports equality. Each case check must still work on its own inputs.
    monkeypatch.setattr(pipeline, "compare_rules", lambda *args: [])
    if kind == "outcome":
        wrong_constant(lab)
    elif kind == "coverage":
        lab.edit(lambda contract: contract["tables"][1]["fields"][2]["missing"].append("other-code"))
    else:
        lab.rework(lambda example: example["copies_confirmed"].pop())
    lab.forge_record()
    refused("worked_example_mismatch" if kind == "outcome" else "example_incomplete", lab.freeze)


def test_absent_required_table_in_example_rows_is_not_an_empty_table(lab: Lab) -> None:
    example = lab.example()
    case = example["cases"][0]
    case["rows"] = {}
    example["cases"] = [case]
    rows = {case["files"][0]["sha256"]: []}
    assert pipeline._example_differences(compile_contract(lab.contract()), example, rows, "reader")


def test_example_sources_have_the_registry_metadata_expected_by_a_second_reader(
    frozen: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = pipeline._start_second
    observed = []

    def inspect(run: pipeline.Run, sources: list, pinned: str | None, *, verdicts: bool) -> Any:
        if sources[0]["id"].startswith("example-"):
            entries = [{k: v for k, v in source.items() if k not in ("sha256", "url")} for source in sources]
            validate_registry({"schema": "bettong.data-sources/1", "sources": entries})
            observed.extend(entries)
        assert not verdicts
        return original(run, sources, pinned, verdicts=verdicts)

    monkeypatch.setattr(pipeline, "_start_second", inspect)
    frozen.copy(tmp_path / "study").go("compare_readers")
    assert observed and all(entry["credentials"] == {"type": "none", "ref": ""} for entry in observed)


def test_example_certificates_go_to_the_configured_checker(
    checked: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = checked.copy(tmp_path / "study")
    lab.go("build_audit_report")
    monkeypatch.setattr(pipeline, "_second_checker", lambda run: (("check",), 1.0, 1.0))
    seen = []

    def reject(records: dict, under: Any) -> dict:
        seen.extend(record["subject"]["ref"] for record in records.values())
        return {0: ValidationError("refused", code="certificate_invalid")}

    monkeypatch.setattr(pipeline, "ask_second", reject)
    refused("certificate_invalid", lab.go, "qualify_investigation")
    assert seen and all(unit.startswith("ex-") for unit in seen)


def test_late_author_activity_stops_recovery_of_an_interrupted_publication(
    candidate: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = candidate.copy(tmp_path / "study")
    lab.attest()
    (lab.root / "publication").mkdir()
    original = pipeline.write_atomic

    def stop(path: Path, data: bytes) -> Any:
        if path.parent == lab.root / "publication":
            raise KeyboardInterrupt
        return original(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "write_atomic", stop)
        with lab.open() as run, pytest.raises(KeyboardInterrupt):
            lab.phase(run, "promote_publication")
    lab.event("register_sources", Actor("operator", "other", AUTHOR.session_id))
    with lab.open() as run:
        refused("same_session", lab.phase, run, "promote_publication")
        assert run.store.get_pointer("latest") is None
    assert not list((lab.root / "publication").iterdir())


def test_record_needs_a_safe_investigation_before_selecting_the_ledger(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    lab.edit(lambda contract: contract.pop("investigation"))
    code = main(
        [
            "example",
            "--contract",
            str(lab.path),
            "--example",
            str(lab.example_path),
            "--agent-id",
            AUTHOR.agent_id,
            "--session-id",
            AUTHOR.session_id,
            "--json",
        ]
    )
    assert code == 2
    assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "schema_invalid"


def test_date_missing_codes_must_agree_even_when_no_case_uses_that_date(lab: Lab) -> None:
    lab.edit(lambda contract: contract["tables"][0]["fields"][0]["missing"].append("9999-12-31"))
    lab.record()
    refused("worked_example_mismatch", lab.freeze)


@pytest.mark.parametrize("change", ["date", "documents"])
def test_a_contract_uses_text_for_dates_and_needs_documents_to_freeze(lab: Lab, change: str) -> None:
    def update(contract: dict) -> None:
        if change == "date":
            for claim in contract["claims"]:
                claim["undated_because"] = "One shipment"
            contract["tables"][0]["date_field"] = "net"
        else:
            contract["documents"] = []
            for claim in contract["claims"]:
                for reading in claim.get("readings", [claim]):
                    reading.pop("cites", None)

    lab.edit(update)
    refused("contract_invalid", lab.freeze)


def test_author_covers_missing_codes_used_only_for_dates(lab: Lab) -> None:
    lab.rework(lambda example: example["rule"]["tables"][0]["fields"][0]["missing"].append("9999-12-31"))
    refused("example_incomplete", lab.record)


def test_status_warns_the_worked_example_author(frozen: Lab) -> None:
    with frozen.open(session=AUTHOR.session_id) as run:
        assert "same_session" in run.status().missing
