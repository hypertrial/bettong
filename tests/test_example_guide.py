"""docs/EXAMPLE.md: its manual, rule and case go through the real command, and a contract that agrees freezes.

The guide gives one case in JSON and the others in words: they are built here from that one.
"""

import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from bettong.canonical import load_json, sha256_hex
from bettong.cli import main
from bettong.ledger import Actor, Ledger
from bettong.pipeline import freeze_contract
from bettong.testing import exploratory_contract

GUIDE = (Path(__file__).resolve().parents[1] / "docs" / "EXAMPLE.md").read_text(encoding="utf-8")
(MANUAL,) = re.findall(r"```text\n(.*?)```", GUIDE, re.DOTALL)
RULE, FITS = (json.loads(block) for block in re.findall(r"```json\n(.*?)```", GUIDE, re.DOTALL))
SECOND = "raise SystemExit(1)\n"  # freezing pins the second reader's file and does not run it


def _raw(case: dict[str, Any]) -> bytes:
    total = case["rows"]["sheet"][0]["total"]
    return "".join(f"{total},{','.join(row.values())}\n" for row in case["rows"]["scale"]).encode()


def _case(
    name: str, verdict: str, *, total: str = "22.4", mass: str = "10.0", status: str = "P"
) -> dict[str, Any]:
    case: dict[str, Any] = deepcopy(FITS)
    case.update(id=name, unit_ref=f"day-{name}", verdict=verdict)
    case["rows"]["sheet"][0]["total"] = total
    case["rows"]["scale"][1].update(mass=mass, status=status)
    case["readings"]["counted"] = {"outcome": "unknown", "equations": []}
    case["files"][0].update(name=f"{name}.csv", sha256=sha256_hex(_raw(case)))
    return case


def _cases() -> list[dict[str, Any]]:
    near = _case("near", "UNSAT", total="22.9")
    near["readings"] = deepcopy(FITS["readings"])
    near["readings"]["counted"]["outcome"] = "contradicts"
    near["readings"]["counted"]["equations"][0]["left"] = {"value": "22.9", "low": "22.85", "high": "22.95"}
    return [
        FITS,
        near,
        _case("no-total", "UNAVAILABLE", total=""),
        _case("no-mass", "UNKNOWN", mass=""),
        _case("no-status", "UNKNOWN", status=""),
        _case("other-status", "UNKNOWN", status="Q"),
    ]


def _contract() -> dict[str, Any]:
    """The guide's rule as a contract states it: with descriptions, meanings and quotes."""
    rule = deepcopy(RULE)
    for table in rule["tables"]:
        table["description"] = f"The {table['id']} of the crates."
        for field in table["fields"]:
            field["meaning"] = f"the {field['id']}"
    (claim,) = rule["claims"]
    claim.update(description="The total of a day.", population_id="days")
    quote = "Status P is counted. Status T is a test and is left out."
    claim["readings"][0].update(
        description="The rule as the manual states it.",
        cites=[{"document": "crate", "quote": quote, "place": "point 4"}],
    )
    sha256 = sha256_hex(MANUAL.encode())
    document = {"id": "crate", "title": "Crate sheet", "from": "2024-03-01", "to": None}
    document |= {"file": "crate.md", "sha256": sha256, "text": "crate.txt", "text_sha256": sha256}
    document["open_because"] = "The sheet names no later one."
    return exploratory_contract(
        investigation="crates",
        populations=[{"id": "days", "description": "Invented days.", "predicate": "all"}],
        claims=rule["claims"],
        tables=rule["tables"],
        documents=[document],
        example={"file": "example/example.json", "sha256": "0" * 64},
        second_reader={
            "command": ["python3", "second.py"],
            "files": [{"path": "second.py", "sha256": sha256_hex(SECOND.encode())}],
            "timeout_seconds": 30,
        },
        regression={
            "golden_ref": "golden.csv",
            "golden_sha256": "0" * 64,
            "expected": {"packed": {"day": "SAT"}},
        },
    )


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> dict[str, Any]:
    main([*argv, "--json"])
    envelope: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert envelope["errors"] == []
    data: dict[str, Any] = envelope["data"]
    return data


def test_the_guides_example_is_recorded_and_a_contract_with_its_rule_freezes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "contracts"
    (folder / "example").mkdir(parents=True)
    (tmp_path / "investigations" / "crates").mkdir(parents=True)
    for name, text in (("crate.md", MANUAL), ("crate.txt", MANUAL), ("second.py", SECOND)):
        (folder / name).write_text(text, encoding="utf-8")
    path = folder / "crates-contract-v1.json"
    contract = _contract()
    path.write_text(json.dumps(contract), encoding="utf-8")
    command = ("example", "--contract", str(path))

    assert "Equation 1 is about: sheet.total" in _run(capsys, *command, "--print")["for_author"]
    frame_file = folder / "example" / "frame.json"
    _run(capsys, *command, "--frame", str(frame_file))

    example = load_json(frame_file)
    example["author"] = {"agent_id": "author-7", "session_id": "session-7"}
    example["documents"] = {"crate": {"from": "2024-03-01", "to": None}}
    example["copies_confirmed"] = ["crate"]
    example["rule"] = RULE
    point = [{"document": "crate", "place": "point 1"}]
    example["rests_on"] = {"packed": {"counted": {"reading": point, "equations": [point], "unknowns": {}}}}
    example["objections"] = []
    example["cases"] = _cases()
    for case in example["cases"]:
        data = _raw(case)
        assert case["files"][0]["sha256"] == sha256_hex(data)  # also the one the guide prints
        (folder / "example" / case["files"][0]["name"]).write_bytes(data)
    out = folder / "example" / "example.json"
    out.write_text(json.dumps(example), encoding="utf-8")

    recorded = _run(
        capsys, *command, "--example", str(out), "--agent-id", "author-7", "--session-id", "session-7"
    )
    contract["example"]["sha256"] = recorded["example"]
    path.write_text(json.dumps(contract), encoding="utf-8")
    ledger = Ledger(tmp_path / "investigations" / "crates" / "ledger.jsonl")
    frozen = freeze_contract(path, ledger=ledger, actor=Actor("operator", "operator-1", "session-1"))
    assert frozen.data["example_event"] == 1
