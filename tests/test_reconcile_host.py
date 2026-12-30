import json
import sys
import types
from dataclasses import replace
from pathlib import Path

import pytest

from bettong.canonical import digest_of
from bettong.errors import PolicyDeniedError
from bettong.reconcile_host import HostCase, pending


def setup_host(tmp_path: Path) -> tuple[HostCase, dict[str, object]]:
    case = tmp_path / "case"
    vault = tmp_path / "vault"
    case.mkdir(mode=0o700)
    vault.mkdir(mode=0o700)
    grant_path = tmp_path / "grant.json"
    freeze = digest_of({"binding": "synthetic"})
    policy = {
        "jobs": [
            {
                "id": "test",
                "authority": "register",
                "selection": "all",
                "units": "widgets",
                "interpretation": "exact",
                "members": [
                    {"id": "one", "decision": "included", "authority": "register", "basis": "declared"}
                ],
            }
        ]
    }
    grant: dict[str, object] = {
        "policy": digest_of(policy),
        "schema": "bettong.host-grant/1",
        "operation": "reconcile",
        "session": "synthetic-session",
        "members": ["one"],
        "plan": "a" * 64,
        "freeze": freeze,
        "expires": "2999-01-01T00:00:00Z",
        "revoked": False,
    }
    save_grant(grant_path, grant)
    return HostCase(
        case, vault, grant_path, "case", "a" * 64, freeze, ("one",), policy, lambda: "synthetic-session"
    ), grant


def save_grant(path: Path, grant: dict[str, object]) -> None:
    path.write_text(json.dumps(grant), encoding="utf-8")
    path.chmod(0o600)


def test_opaque_before_freeze() -> None:
    assert pending() == {"status": "pending"}


def test_stages_reread_grant_and_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host, grant = setup_host(tmp_path)
    calls: list[str] = []

    def run(vault: Path, ref: str, *, resume: bool, authorize: object, policy: object) -> None:
        assert vault == host.vault and ref == host.ref and Path.cwd() == host.case
        assert callable(authorize)
        authorize("investigate", host.plan, host.freeze)
        calls.append("investigate")
        grant["revoked"] = True
        save_grant(host.grant, grant)
        authorize("verify", host.plan, host.freeze)
        calls.append("verify")

    from bettong import reconcile_workflow

    monkeypatch.setattr(reconcile_workflow, "run", run)
    assert host.run() == {"status": "unavailable"}
    assert calls == ["investigate"]
    assert replace(host).run(resume=True) == {"status": "unavailable"}
    assert calls == ["investigate"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("expires", "2000-01-01T00:00:00Z"),
        ("revoked", True),
        ("plan", "c" * 64),
        ("freeze", "c" * 64),
        ("members", ["other"]),
        ("operation", "other"),
    ],
)
def test_invalid_grants_are_denied(tmp_path: Path, field: str, value: object) -> None:
    host, grant = setup_host(tmp_path)
    grant[field] = value
    save_grant(host.grant, grant)
    with pytest.raises(PolicyDeniedError, match="Host authorization denied") as exc:
        host.authorize("investigate", host.plan, host.freeze)
    assert exc.value.code == "host_denied"
    assert host.run() == {"status": "unavailable"}


def test_substituted_pins_and_unsafe_grant_rejected(tmp_path: Path) -> None:
    host, _ = setup_host(tmp_path)
    for stage, plan, freeze in [("other", host.plan, host.freeze), ("verify", "c" * 64, host.freeze)]:
        with pytest.raises(PolicyDeniedError) as exc:
            host.authorize(stage, plan, freeze)
        assert exc.value.code == "host_denied"
    host.grant.chmod(0o644)
    with pytest.raises(PolicyDeniedError) as exc:
        host.authorize("handoff", host.plan, host.freeze)
    assert exc.value.code == "host_denied"


def test_changed_binding_blocks_before_workflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bettong import reconcile_handoff

    host, _ = setup_host(tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(
        reconcile_handoff, "_resolve", lambda _: ({"plan": host.plan}, {"binding": "changed"})
    )
    monkeypatch.setitem(
        sys.modules,
        "bettong.reconcile_workflow",
        types.SimpleNamespace(run=lambda *args, **kwargs: calls.append("run")),
    )
    assert host.run() == {"status": "unavailable"}
    assert calls == []


def test_absent_or_wrong_isolation_session_is_denied(tmp_path):
    host, _ = setup_host(tmp_path)
    for check in (None, lambda: None, lambda: "other"):
        with pytest.raises(PolicyDeniedError):
            replace(host, isolated_session=check).authorize("investigate", host.plan, host.freeze)


@pytest.mark.parametrize("key", ["basis", "authority"])
def test_grant_cannot_override_missing_eligibility(tmp_path, monkeypatch, key):
    from bettong import reconcile_handoff

    host, grant = setup_host(tmp_path)
    del host.policy["jobs"][0]["members"][0][key]
    grant["policy"] = digest_of(host.policy)
    save_grant(host.grant, grant)
    monkeypatch.setattr(reconcile_handoff, "_resolve", lambda *_: pytest.fail("read protected sources"))
    with pytest.raises(PolicyDeniedError) as denied:
        host.authorize("investigate", host.plan, host.freeze)
    assert denied.value.code == "host_denied"
    assert host.run() == host.run(resume=True) == {"status": "unavailable"}
