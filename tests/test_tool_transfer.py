"""Transfer of a pinned case between separately authorized operator sessions."""

from dataclasses import replace
from pathlib import Path

import pytest
from test_reconcile_host import save_grant
from test_reconcile_scope import table_scope
from test_reconcile_workflow import case as case  # noqa: F401

from bettong import reconcile_handoff, reconcile_workflow
from bettong.canonical import digest_of
from bettong.reconcile_host import HostCase
from bettong.reconcile_tools import protected_host


def _case(case):
    vault, calls = case
    root = Path.cwd()
    root.chmod(0o700)
    document, policy = table_scope()
    reconcile_handoff.freeze(False)
    grant = {
        "schema": "bettong.host-grant/1",
        "operation": "reconcile",
        "session": "operator-one",
        "plan": document["plan"],
        "freeze": digest_of(document),
        "policy": digest_of(policy),
        "members": ["01", "02"],
        "expires": "2999-01-01T00:00:00Z",
        "revoked": False,
    }
    grant_path = vault / "grant.json"
    save_grant(grant_path, grant)

    def host(session):
        return HostCase(
            root,
            vault,
            grant_path,
            "transfer",
            document["plan"],
            digest_of(document),
            ("01", "02"),
            policy,
            lambda: session,
        )

    return host, grant, grant_path, calls


def test_transfer_restart_and_grant_reversal(case):
    host, grant, grant_path, calls = _case(case)
    first = protected_host(host("operator-one"))
    assert first.call("run", {}) == {"status": "ok", "data": {"status": "complete"}}
    expected = first.call("lookup", {"ordinal": 1, "offset": 0, "limit": 1})
    assert expected["status"] == "ok" and expected["data"]["mode"] == "existing evidence"
    assert expected["data"]["findings"][0]["finding"]["verdict"] == "UNSAT"
    count = len(calls)

    # A new process/session has no authority until the trusted grant is rotated.
    second = protected_host(host("operator-two"))
    assert second.call("lookup", {"ordinal": 1, "offset": 0, "limit": 1})["code"] == "host_denied"
    grant["session"] = "operator-two"
    save_grant(grant_path, grant)
    assert first.call("lookup", {"ordinal": 1, "offset": 0, "limit": 1})["code"] == "host_denied"
    assert second.call("lookup", {"ordinal": 1, "offset": 0, "limit": 1}) == expected
    assert len(calls) == count  # Existing evidence is not a replay.
    assert second.call("replay", {}) == {"status": "ok", "data": {"status": "complete"}}
    assert len(calls) == count + 1
    grant["session"] = "operator-one"
    save_grant(grant_path, grant)
    assert second.call("replay", {})["code"] == "host_denied"
    restarted = protected_host(replace(host("operator-one")))
    assert restarted.call("lookup", {"ordinal": 1, "offset": 0, "limit": 1}) == expected
    assert len(calls) == count + 1
    assert restarted.call("lookup", {"ordinal": 1, "offset": 0, "limit": 1, "path": "anything"}) == {
        "status": "error",
        "code": "invalid_arguments",
    }


@pytest.mark.parametrize("tamper", ["declaration", "evidence"])
def test_transfer_refuses_tampering_and_recovers_with_new_grant(case, tamper):
    host, grant, grant_path, calls = _case(case)
    first_host = host("operator-one")
    first = protected_host(first_host)
    assert first.call("run", {})["status"] == "ok"
    state = reconcile_workflow.status(first_host.vault, first_host.ref)
    if tamper == "declaration":
        target = first_host.case / "reconcile.json"
    else:
        evidence = state["evidence"]
        target = first_host.case / (".bettong-" + state["plan"]) / evidence / "assets" / (evidence + ".json")
    original = target.read_bytes()
    target.write_bytes(b"{}")
    grant["session"] = "operator-two"
    save_grant(grant_path, grant)
    second = protected_host(host("operator-two"))
    count = len(calls)
    assert first.call("replay", {})["code"] == "host_denied"
    result = second.call("replay", {})
    assert result == {"status": "error", "code": "host_denied"}
    assert len(calls) == count
    target.write_bytes(original)
    # The supervisor rotates authority again before recovery in a fresh adapter.
    grant["session"] = "operator-three"
    save_grant(grant_path, grant)
    assert second.call("replay", {})["code"] == "host_denied"
    third = protected_host(host("operator-three"))
    assert third.call("replay", {}) == {"status": "ok", "data": {"status": "complete"}}
    assert (
        third.call("lookup", {"ordinal": 1, "offset": 0, "limit": 1})["data"]["mode"] == "existing evidence"
    )
