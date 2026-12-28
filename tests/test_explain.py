"""Static explanations must be complete, safe and available through the CLI."""

import ast
import json
from pathlib import Path

import pytest

from bettong.cli import capability_manifest, main
from bettong.errors import BettongError
from bettong.explanations import explain


@pytest.mark.parametrize(
    "code", ["budget_exceeded", "role_not_allowed", "phase_out_of_order", "missing_value", "native_mismatch"]
)
def test_known_code_has_static_description_and_action(code, capsys):
    assert main(["explain", code, "--json"]) == 0
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["status"] == "ok" and result["command"] == "explain" and result["errors"] == []
    assert result["data"] == explain(code)
    assert result["data"]["code"] == code
    assert result["data"]["description"] and result["data"]["next_action"]
    assert json.loads(captured.err)["exit_code"] == 0


@pytest.mark.parametrize(
    "private", ["secret-user-value-xy", "/private/widgets/secret-file", "token=private-123"]
)
def test_unknown_code_is_not_echoed_in_envelope_or_log(private, capsys):
    assert main(["explain", private, "--json"]) == 2
    captured = capsys.readouterr()
    assert private not in captured.out + captured.err
    response = json.loads(captured.out)
    assert response["status"] == "error" and response["data"] == {}
    assert response["errors"][0]["code"] == "explanation_unknown"
    assert json.loads(captured.err)["exit_code"] == 2


def test_manifest_describes_explain_as_read_only():
    entry = next(command for command in capability_manifest()["commands"] if command["name"] == "explain")
    assert "code" in entry["inputs"] and {"code", "description", "next_action"} <= set(entry["outputs"])
    assert 0 in entry["exit_codes"] and 2 in entry["exit_codes"]
    assert entry["side_effects"] == []


def test_help_and_missing_argument(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["explain", "--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "CODE" in help_text and "explain" in help_text
    assert main(["explain", "--json"]) == 2
    response = json.loads(capsys.readouterr().out)
    assert response["status"] == "error" and response["command"] == "usage"


def test_every_literal_error_code_has_a_static_explanation():
    package = Path(__file__).resolve().parents[1] / "src" / "bettong"
    codes = set()
    for path in package.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                codes.update(
                    keyword.value.value
                    for keyword in node.keywords
                    if keyword.arg == "code"
                    and isinstance(keyword.value, ast.Constant)
                    and isinstance(keyword.value.value, str)
                )
    missing = []
    for code in sorted(codes):
        try:
            value = explain(code)
        except BettongError as error:
            assert error.code == "explanation_unknown"
            missing.append(code)
        else:
            assert value["code"] == code and value["description"] and value["next_action"]
    assert not missing, f"literal error codes lack explanations: {missing}"


def test_dynamic_error_classes_and_rule_reasons_are_explained():
    from bettong.errors import BlockedError, PolicyDeniedError, PreconditionError, ValidationError
    from bettong.rules import _SOLVER_REASONS, _VALUE_REASONS

    codes = {
        cls.default_code for cls in (BlockedError, PolicyDeniedError, PreconditionError, ValidationError)
    }
    codes.update(_VALUE_REASONS)
    codes.update(_SOLVER_REASONS)
    for code in sorted(codes):
        value = explain(code)
        assert value["code"] == code and value["description"] and value["next_action"]
