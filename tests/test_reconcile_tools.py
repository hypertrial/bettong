"""Offline strict interface and host boundary checks."""

import importlib.util
import json
from pathlib import Path

import pytest
from test_reconcile_host import save_grant, setup_host

from bettong.errors import PolicyDeniedError
from bettong.reconcile_tools import ToolAdapter, approved_preparation, protected_host


def test_state_and_strict_validation_without_effects():
    calls = []
    current = ["handed_off"]
    adapter = ToolAdapter(
        lambda: current[0],
        lambda _: None,
        {
            "status": lambda: {},
            "run": lambda: calls.append("run"),
            "lookup": lambda **kw: calls.append(kw),
        },
    )
    assert {item["name"] for item in adapter.definitions()} == {"status", "lookup"}
    for args in (
        {"ordinal": True, "offset": 0, "limit": 1},
        {"ordinal": None, "offset": 0, "limit": 101},
        {"ordinal": None, "offset": 0, "limit": 1, "path": "anything"},
        {},
    ):
        assert adapter.call("lookup", args)["code"] == "invalid_arguments"
    assert adapter.call("run", {})["code"] == "action_not_permitted"
    assert not calls
    assert adapter.call("lookup", {"ordinal": 0, "offset": 0, "limit": 1})["status"] == "ok"
    assert calls == [{"ordinal": 0, "offset": 0, "limit": 1}]
    current[0] = "unknown"
    assert adapter.call("status", {})["code"] == "host_denied"


def test_host_grant_revocation_and_fixed_paths(tmp_path):
    host, grant = setup_host(tmp_path)
    adapter = protected_host(host)
    assert {x["name"] for x in adapter.definitions()} == {"status", "run"}
    assert adapter.call("run", {"path": "outside"})["code"] == "invalid_arguments"
    assert adapter.call("status", {})["data"]["state"] == "frozen"
    grant["revoked"] = True
    save_grant(host.grant, grant)
    assert adapter.call("status", {})["code"] == "host_denied"
    with pytest.raises(PolicyDeniedError):
        adapter.definitions()
    assert not list(host.vault.iterdir())


def test_approved_preparation_matches_compiler_and_refuses_invalid(tmp_path, monkeypatch):
    from bettong.reconcile_compile import compile_intent

    case = tmp_path / "case"
    case.mkdir(mode=0o700)
    job = case / "one"
    job.mkdir()
    (job / "records.tsv").write_text("group\tid\tamount\nA\tone\t1\n")
    (job / "reports.tsv").write_text("group\ttotal\nA\t1\n")
    spec = {
        "records": "records.tsv",
        "reports": "reports.tsv",
        "groups": ["A"],
        "ids": ["one"],
        "basis": "Exact values.",
    }
    intent = {"profile": "suite", "jobs": [{"dir": "one", "spec": spec}]}
    with monkeypatch.context() as patch:
        patch.chdir(case)
        expected = compile_intent(intent)["declaration"]
    checks = []
    adapter = approved_preparation(
        case, ["one"], intent, recheck=lambda: checks.append(1), screen=lambda x: x
    )
    assert adapter.call("prepare", {"intent": {}})["code"] == "invalid_arguments"
    assert not (case / "reconcile.json").exists()
    assert adapter.call("inspect", {})["status"] == "ok"
    result = adapter.call("prepare", {})
    assert result["status"] == "ok"
    assert json.loads((case / "reconcile.json").read_text()) == expected
    assert len(checks) >= 5
    assert adapter.call("prepare", {})["code"] == "action_not_permitted"


def test_mcp_dispatch_and_definition_size():
    path = Path(__file__).resolve().parents[1] / "scripts" / "reconcile_mcp.py"
    spec = importlib.util.spec_from_file_location("reconcile_mcp", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    adapter = ToolAdapter(lambda: "handed_off", lambda _: None, {"status": lambda: {}})
    response = module.dispatch(adapter, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response["result"]["tools"][0]["name"] == "status"
    assert len(json.dumps(response["result"]["tools"], separators=(",", ":")).encode()) < 512
    assert (
        module.dispatch(adapter, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {}})["error"][
            "code"
        ]
        == -32602
    )


def test_protected_lookup_uses_pins_and_fixed_selector(tmp_path, monkeypatch):
    from bettong import reconcile_workflow

    host, _ = setup_host(tmp_path)
    (host.vault / "case.json").write_text("host receipt")
    from bettong.canonical import digest_of

    saved = {
        "state": "handed_off",
        "plan": host.plan,
        "freeze": host.freeze,
        "policy": digest_of(host.policy),
        "grant_required": True,
        "exploratory": False,
    }
    seen = []
    monkeypatch.setattr(reconcile_workflow, "_read", lambda *_: saved.copy())

    def lookup(vault, ref, **kwargs):
        assert Path.cwd() == host.case
        assert (vault, ref) == (host.vault, host.ref)
        kwargs["authorize"]("handoff", host.plan, host.freeze)
        seen.append(kwargs)
        return {"mode": "existing evidence"}

    monkeypatch.setattr(reconcile_workflow, "lookup", lookup)
    adapter = protected_host(host)
    result = adapter.call("lookup", {"ordinal": None, "offset": 3, "limit": 4})
    assert result["data"] == {"mode": "existing evidence"}
    assert seen[0]["all_rows"] is True
    assert (seen[0]["offset"], seen[0]["limit"]) == (3, 4)
    saved["freeze"] = "0" * 64
    assert adapter.call("lookup", {"ordinal": 0, "offset": 0, "limit": 1})["code"] == "host_denied"
    assert len(seen) == 1


def test_strict_definitions_match_mcp_and_are_independent():
    adapter = ToolAdapter(
        lambda: "handed_off", lambda _: None, {"status": lambda: {}, "lookup": lambda **kw: kw}
    )
    definitions = adapter.definitions()
    strict = adapter.strict_definitions()
    assert [item["name"] for item in definitions] == [item["name"] for item in strict]
    assert all(item["strict"] for item in strict)
    definitions[0]["inputSchema"]["additionalProperties"] = True
    assert adapter.definitions()[0]["inputSchema"]["additionalProperties"] is False
    assert len(json.dumps(strict, separators=(",", ":")).encode()) < 1600


def test_prepare_matches_cli(tmp_path, monkeypatch, capsys):
    from bettong import cli

    intent = {
        "records": "records.tsv",
        "reports": "reports.tsv",
        "groups": ["A"],
        "ids": ["one"],
        "basis": "Exact values.",
    }
    cases = []
    for name in ("tool", "cli"):
        case = tmp_path / name
        case.mkdir(mode=0o700)
        (case / "records.tsv").write_text("group\tid\tamount\nA\tone\t1\n")
        (case / "reports.tsv").write_text("group\ttotal\nA\t1\n")
        cases.append(case)
    tool = approved_preparation(cases[0], ["."], intent, recheck=lambda: None, screen=lambda x: x)
    assert tool.call("prepare", {})["status"] == "ok"
    intent_path = cases[1] / "intent.json"
    intent_path.write_text(json.dumps(intent))
    intent_path.chmod(0o600)
    monkeypatch.chdir(cases[1])
    assert cli.main(["prepare", "--intent", "intent.json", "--write"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    assert json.loads((cases[0] / "reconcile.json").read_text()) == json.loads(
        (cases[1] / "reconcile.json").read_text()
    )


def test_mcp_invalid_envelopes_have_no_effect():
    path = Path(__file__).resolve().parents[1] / "scripts" / "reconcile_mcp.py"
    spec = importlib.util.spec_from_file_location("mcp_invalid", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []
    adapter = ToolAdapter(
        lambda: "ready", lambda _: None, {"status": lambda: {}, "run": lambda: calls.append(1)}
    )
    request = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "run", "arguments": {}}}
    for extra in ({}, {"id": None}, {"id": True}, {"id": []}, {"id": 1, "extra": 1}):
        assert module.dispatch(adapter, request | extra)["error"]["code"] == -32600
    assert calls == []


def test_protected_receipt_rejects_unprotected_or_substituted(tmp_path, monkeypatch):
    from bettong import reconcile_workflow
    from bettong.canonical import digest_of

    host, _ = setup_host(tmp_path)
    (host.vault / "case.json").write_text("host receipt")
    saved = {
        "state": "handed_off",
        "plan": host.plan,
        "freeze": host.freeze,
        "policy": digest_of(host.policy),
        "grant_required": True,
        "exploratory": False,
    }
    monkeypatch.setattr(reconcile_workflow, "_read", lambda *_: saved.copy())
    adapter = protected_host(host)
    for key, value in (
        ("grant_required", False),
        ("exploratory", True),
        ("policy", "bad"),
        ("plan", "bad"),
        ("freeze", "bad"),
    ):
        previous = saved[key]
        saved[key] = value
        for name, args in (
            ("status", {}),
            ("replay", {}),
            ("lookup", {"ordinal": 0, "offset": 0, "limit": 1}),
        ):
            assert adapter.call(name, args)["code"] == "host_denied"
        saved[key] = previous
