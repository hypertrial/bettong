"""Synthetic offline workflow parity and transport accounting."""

import importlib.util
import json
from pathlib import Path

import pytest
from test_reconcile_balance import case as nested_case  # noqa: F401
from test_reconcile_census import case as census_case  # noqa: F401
from test_reconcile_revision import case as revision_case  # noqa: F401
from test_reconcile_workflow import case as table_case  # noqa: F401
from test_reconcile_workflow import suite

from bettong import reconcile_workflow as workflow
from bettong.cli import main
from bettong.reconcile_tools import ToolAdapter


def _mcp():
    path = Path(__file__).resolve().parents[1] / "scripts" / "reconcile_mcp.py"
    spec = importlib.util.spec_from_file_location("reconcile_mcp_profiles", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bytes(value):
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode())


@pytest.mark.parametrize("fixture_name", ["table_case", "suite_case", "nested_case", "census_case"])
def test_profile_cli_tool_and_mcp_workflow_parity(fixture_name, request, tmp_path_factory, capsys):
    fixture = request.getfixturevalue("table_case" if fixture_name == "suite_case" else fixture_name)
    if fixture_name == "suite_case":
        suite(2)
    if fixture_name in {"table_case", "suite_case"}:
        vault, checker_calls = fixture
    else:
        checker_calls = fixture[-1]
        vault = tmp_path_factory.mktemp("profile-vault")
        vault.chmod(0o700)
    assert main(["run", "--exploratory", "--vault", str(vault), "--ref", "cli"]) == 0
    cli_output = capsys.readouterr().out
    cli = json.loads(cli_output)["data"]
    assert cli["state"] == "handed_off" and cli["proof_execution"] == "fresh"

    def adapter(ref):
        def state():
            return workflow.status(vault, ref)["state"] if (vault / f"{ref}.json").exists() else "ready"

        return ToolAdapter(
            state,
            lambda _: None,
            {
                "status": lambda: workflow.status(vault, ref),
                "run": lambda: workflow.run(vault, ref, exploratory=True),
                "replay": lambda: workflow.run(vault, ref, exploratory=True, resume=True),
                "lookup": lambda ordinal, offset, limit: workflow.lookup(
                    vault, ref, ordinal=ordinal, offset=offset, limit=limit, all_rows=ordinal is None
                ),
            },
        )

    tool = adapter("tool")
    definitions = tool.strict_definitions()
    tool_result = tool.call("run", {})
    assert tool_result["status"] == "ok"
    rpc = _mcp()
    mcp = adapter("mcp")
    listed = rpc.dispatch(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    response = rpc.dispatch(
        mcp, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "run", "arguments": {}}}
    )
    mcp_result = json.loads(response["result"]["content"][0]["text"])
    for result in (tool_result["data"], mcp_result["data"]):
        assert result["state"] == cli["state"]
        assert result["proof_execution"] == "fresh"
        assert result["plan"] == cli["plan"]
        assert result["freeze"] == cli["freeze"]
        assert result["evidence"] == cli["evidence"]
        assert result["verdicts"] == cli["verdicts"]
    before = len(checker_calls)
    before_files = {p: p.read_bytes() for p in vault.iterdir()}
    assert tool.call("lookup", {"ordinal": True, "offset": 0, "limit": 1})["code"] == "invalid_arguments"
    bad = rpc.dispatch(
        mcp,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "lookup", "arguments": {"ordinal": None, "offset": -1, "limit": 1}},
        },
    )
    assert bad["result"]["isError"]
    assert json.loads(bad["result"]["content"][0]["text"])["code"] == "invalid_arguments"
    assert {p: p.read_bytes() for p in vault.iterdir()} == before_files
    assert len(checker_calls) == before
    lookup = tool.call("lookup", {"ordinal": 0, "offset": 0, "limit": 1})
    assert lookup["data"]["mode"] == "existing evidence"
    assert len(checker_calls) == before
    replay = tool.call("replay", {})
    assert replay["data"]["proof_execution"] == "fresh"
    assert len(checker_calls) == before + (2 if fixture_name == "suite_case" else 1)
    print(
        {
            "cli_calls": 1,
            "cli_returned_bytes": len(cli_output.encode()),
            "tool_calls": 1,
            "strict_definition_bytes": _bytes(definitions),
            "tool_returned_bytes": _bytes(tool_result),
            "mcp_calls": 2,
            "mcp_list_bytes": _bytes(listed),
            "mcp_returned_bytes": _bytes(response),
        }
    )


def test_scoped_revision_host_mcp_and_cli(tmp_path_factory, request, capsys):
    from test_reconcile_host import save_grant
    from test_reconcile_scope import policy_for

    from bettong import reconcile_handoff
    from bettong.canonical import digest_of
    from bettong.reconcile_host import HostCase
    from bettong.reconcile_tools import protected_host

    spec, calls = request.getfixturevalue("revision_case")
    Path.cwd().chmod(0o700)
    import importlib.util

    from bettong import reconcile

    executor_path = Path(__file__).resolve().parents[1] / "scripts" / "revision_executor.py"
    module_spec = importlib.util.spec_from_file_location("revision_executor_test", executor_path)
    assert module_spec and module_spec.loader
    executor = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(executor)
    spec["change"] = "Restore declared counts in a disposable copy."
    original = Path(spec["original"]).read_bytes()
    sources = {e["source"]: Path(e["source"]).read_bytes() for e in spec["editions"]}

    class Backend:
        identity = "isolated-test"

        def __init__(self):
            self.outputs = iter(Path(name).read_bytes() for name in ("p1.csv", "r1.csv", "p2.csv", "r2.csv"))

        def run(self, program, source):
            return next(self.outputs)

    executed = executor.execute(
        spec, original, sources, [1], "disposable executor", "session", lambda *_: None, Backend(), digest_of
    )
    spec = executed["declaration"]
    for name, data in executed["assets"].items():
        Path(name).write_bytes(data)
    Path("reconcile.json").write_text(json.dumps(spec))
    root = Path(".bettong-" + spec["before"])
    root.mkdir(mode=0o700)
    assert reconcile._save(root, executed["before"]) == spec["before"]
    _, document = reconcile_handoff._resolve(False)
    policy = policy_for(
        document,
        ["A", "B"],
        [f"edition/{i}/{role}" for i in range(2) for role in ("source", "proposed", "repaired")],
    )
    policy["jobs"][0]["executor"] = executed["executor"]
    vault = tmp_path_factory.mktemp("revision-vault")
    vault.chmod(0o700)
    scope = Path("scope.json")
    scope.write_text(json.dumps(policy))
    scope.chmod(0o600)
    assert main(["run", "--scope", "scope.json", "--vault", str(vault), "--ref", "cli"]) == 0
    cli = json.loads(capsys.readouterr().out)["data"]
    grant_path = vault / "grant.json"
    grant = {
        "schema": "bettong.host-grant/1",
        "operation": "reconcile",
        "session": "session",
        "plan": document["plan"],
        "freeze": digest_of(document),
        "policy": digest_of(policy),
        "members": ["A", "B"],
        "expires": "2999-01-01T00:00:00Z",
        "revoked": False,
        "revision_receipts": [digest_of(executed["receipt"])],
    }
    save_grant(grant_path, grant)

    def host(ref):
        return protected_host(
            HostCase(
                Path.cwd(),
                vault,
                grant_path,
                ref,
                document["plan"],
                digest_of(document),
                ("A", "B"),
                policy,
                lambda: "session",
                lambda: (
                    [executed["receipt"]]
                    if executed["authentication"] == digest_of(executed["receipt"])
                    else []
                ),
            )
        )

    unsigned = HostCase(
        Path.cwd(),
        vault,
        grant_path,
        "unsigned",
        document["plan"],
        digest_of(document),
        ("A", "B"),
        policy,
        lambda: "session",
    )
    assert unsigned.run() == {"status": "unavailable"}
    tool = host("tool")
    assert tool.call("run", {}) == {"status": "ok", "data": {"status": "complete"}}
    mcp = host("mcp")
    response = _mcp().dispatch(
        mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "run", "arguments": {}}}
    )
    assert json.loads(response["result"]["content"][0]["text"]) == {
        "status": "ok",
        "data": {"status": "complete"},
    }
    for ref in ("tool", "mcp"):
        result = workflow.status(vault, ref)
        assert result["state"] == "handed_off"
        assert result["evidence"] == cli["evidence"]
        assert result["freeze"] == cli["freeze"]["sha256"]
    before = len(calls)
    executed["receipt"]["binding"]["session"] = "substituted"
    assert tool.call("replay", {})["code"] == "host_denied"
    executed["receipt"]["binding"]["session"] = "session"
    grant["revision_receipts"] = ["0" * 64]
    save_grant(grant_path, grant)
    assert tool.call("replay", {})["code"] == "host_denied"
    grant["revision_receipts"] = [digest_of(executed["receipt"])]
    grant["revoked"] = True
    save_grant(grant_path, grant)
    assert tool.call("replay", {})["code"] == "host_denied"
    assert len(calls) == before
