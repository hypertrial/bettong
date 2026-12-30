"""Private scope must be decided, complete and pinned before protected work."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from test_reconcile_census import case as census  # noqa: F401
from test_reconcile_revision import case as revision  # noqa: F401
from test_reconcile_workflow import case as case

from bettong import reconcile, reconcile_handoff, reconcile_host, reconcile_obligations, reconcile_workflow
from bettong.canonical import digest_of
from bettong.errors import BettongError


def policy_for(document, ids, checks):
    binding = document["bindings"][0]
    return {
        "schema": "bettong.scope/1",
        "declaration": digest_of(document["declaration"]),
        "jobs": [
            {
                "id": "question-one",
                "authority": "register",
                "units": "widgets",
                "interpretation": "exact counts",
                "members": [
                    {"id": i, "authority": "register", "decision": "included", "basis": "declared"}
                    for i in ids
                ],
                "selection": "all registered",
                "checks": checks,
                "edition": "one",
                "required_edition": "one",
                "extracted": "2025-01-01T00:00:00Z",
                "sources": {
                    k: binding[k]
                    for k in ("source", "control", "sources", "exports", "original", "restored")
                    if k in binding
                },
                "inventory": {"origin": "independent roster", "ids": ids, "edition": "one"},
            }
        ],
    }


def table_scope():
    _, document = reconcile_handoff._resolve(False)
    return document, policy_for(document, ["01", "02"], ["group/A", "group/B", "group/C"])


@pytest.mark.parametrize(
    "change", ["unresolved", "units", "edition", "truncated", "removed", "added", "source", "authority"]
)
def test_science_preflight(case, change):
    vault, calls = case
    _, policy = table_scope()
    job = policy["jobs"][0]
    if change == "unresolved":
        job["members"].append(dict(job["members"][0], id="03", decision="unresolved"))
        job["inventory"]["ids"].append("03")
    elif change == "truncated":
        # A self-derived matching count cannot excuse a missing independent member.
        job["inventory"]["ids"].append("03")
    elif change == "removed":
        job["checks"].pop()
    elif change == "added":
        job["checks"].append("group/D")
    elif change == "source":
        job["sources"] = {}
    elif change == "edition":
        job["edition"] = "old"
    else:
        job[change] = ""
    with pytest.raises(BettongError, match="Unresolved"):
        reconcile_workflow.run(vault, "audit", policy=policy)
    assert not calls and not list(vault.iterdir())


def test_coverage_and_missing_proof(case):
    vault, _ = case
    document, policy = table_scope()
    job = policy["jobs"][0]
    job.pop("inventory")
    job["members"].append(dict(job["members"][0], id="03", decision="excluded", basis="outside scope"))
    result = reconcile_workflow.run(vault, "audit", policy=policy)
    assert result["population_scope"] == "supplied snapshot"
    text = Path(result["report"]["path"]).read_text()
    assert digest_of(policy) in text and result["coverage"]["sha256"] in text
    assert "question-one" in text and "register" in text and "exact counts" in text
    links = json.loads(Path(result["coverage"]["path"]).read_bytes())["obligations"][0]
    assert links["relations"]["group/B"]["findings"] == [1]
    assert links["request"]["members"][-1]["decision"] == "excluded"
    obligations = reconcile_obligations.prepare(document, policy)
    fresh = reconcile.run("verify", plan=result["plan"], evidence=result["evidence"], details=True)
    del fresh["groups"]["C"]
    with pytest.raises(BettongError):
        reconcile_obligations.reconcile_findings(obligations, fresh)
    fresh = reconcile.run("verify", plan=result["plan"], evidence=result["evidence"], details=True)
    fresh["groups"]["B"]["proof"] = "missing"
    with pytest.raises(BettongError):
        reconcile_obligations.reconcile_findings(obligations, fresh)


def test_protected_revision_requires_executor(revision, tmp_path_factory):  # noqa: F811
    spec, calls = revision
    vault = tmp_path_factory.mktemp("revhost")
    vault.chmod(0o700)
    spec["change"] = "Restore exact counts in disposable copy."
    Path("reconcile.json").write_text(json.dumps(spec))
    spec["before"] = reconcile_handoff.before_revision()["before"]
    Path("reconcile.json").write_text(json.dumps(spec))
    _, document = reconcile_handoff._resolve(False)
    binding = document["bindings"][0]
    policy = policy_for(
        document,
        ["A", "B"],
        [f"edition/{i}/{role}" for i in range(2) for role in ("source", "proposed", "repaired")],
    )
    for incomplete in (None, policy):
        with pytest.raises(BettongError):
            reconcile_workflow.run(vault, "revision", policy=incomplete)
    assert not calls
    policy["jobs"][0]["executor"] = {
        "authority": "disposable executor",
        "before": spec["before"],
        "conditions": "matched",
        "outputs": binding["sources"],
        "restored": binding["original"],
    }
    result = reconcile_workflow.run(vault, "revision", policy=policy)
    exceptions = reconcile_workflow.lookup(vault, "revision")["findings"]
    assert any(e["finding"].get("changed_missing_state") == ["A"] for e in exceptions)
    assert result["verified"] == 5 and result["state"] == "handed_off"
    from bettong.reconcile_suite import investigate_verified

    manual = investigate_verified(
        result["plan"], False, handoff=True, summary=True, frozen=result["freeze"]["sha256"]
    )
    assert all(result[k] == manual[k] for k in ("evidence", "verdicts", "verified", "findings"))
    # The scoped report also commits to the private authorization and assignment.
    assert result["report"] != manual["report"]

    def findings(receipt):
        return Path(receipt["report"]["path"]).read_text().split("Findings in replay order", 1)[1]

    assert findings(result) == findings(manual)


def test_host_mismatch_and_mid_stage_revocation(case, monkeypatch):
    Path.cwd().chmod(0o700)
    vault, calls = case
    document, policy = table_scope()
    path = vault / "grant.json"
    grant = {
        "schema": "bettong.host-grant/1",
        "operation": "reconcile",
        "session": "synthetic-session",
        "plan": document["plan"],
        "freeze": digest_of(document),
        "policy": digest_of(policy),
        "members": ["01"],
        "expires": "2999-01-01T00:00:00Z",
        "revoked": False,
    }
    path.write_text(json.dumps(grant))
    path.chmod(0o600)
    host = reconcile_host.HostCase(
        Path.cwd(),
        vault,
        path,
        "one",
        document["plan"],
        digest_of(document),
        ("01",),
        policy,
        lambda: "synthetic-session",
    )
    assert host.run() == {"status": "unavailable"} and not calls
    host = replace(host, members=("01", "02"))
    grant["members"].append("02")
    path.write_text(json.dumps(grant))
    assert host.run() == {"status": "unavailable"} and not calls
    assert not (vault / "one.json").exists()
    assert not (Path.cwd() / (".bettong-" + document["plan"]) / digest_of(document)).exists()
    reconcile_handoff.freeze(False)
    assert host.run() == {"status": "complete"}
    assert reconcile_workflow.lookup(vault, "one", ordinal=1, authorize=host.authorize)["findings"]
    narrowed = replace(host, members=("01",))
    path.write_text(json.dumps(dict(grant, members=["01"])))
    with pytest.raises(BettongError, match="authorization denied"):
        reconcile_workflow.lookup(vault, "one", ordinal=1, authorize=narrowed.authorize)
    other_policy = dict(policy, jobs=[dict(policy["jobs"][0], authority="different register")])
    other_host = replace(host, policy=other_policy)
    path.write_text(json.dumps(dict(grant, policy=digest_of(other_policy))))
    with pytest.raises(BettongError, match="authorization mismatch"):
        reconcile_workflow.lookup(vault, "one", ordinal=1, authorize=other_host.authorize)
    path.write_text(json.dumps(grant))
    calls.clear()
    original = reconcile_handoff._save

    def revoke(pin, data):
        if isinstance(data, bytes):
            grant["revoked"] = True
            path.write_text(json.dumps(grant))
        return original(pin, data)

    monkeypatch.setattr(reconcile_handoff, "_save", revoke)
    other = replace(host, ref="two")
    assert other.run() == {"status": "unavailable"} and calls
    assert reconcile_workflow.status(vault, "two")["state"] == "replayed"
    assert replace(other).run(resume=True) == {"status": "unavailable"}
    assert reconcile._ACCESS.get() is None
    calls.clear()
    with pytest.raises(BettongError, match="authorization"):
        reconcile_workflow.run(vault, "two", resume=True, policy=policy)
    with pytest.raises(BettongError, match="authorization"):
        reconcile_workflow.lookup(vault, "one", ordinal=1)
    with pytest.raises(BettongError, match="authorization"):
        reconcile_workflow.lookup(vault, "one", ordinal=1, authorize=host.authorize)
    assert not calls


def test_census_checks_original_ids_before_computing(census):  # noqa: F811
    spec, calls = census
    Path("reconcile.json").write_text(json.dumps(spec))
    _, document = reconcile_handoff._resolve(False)
    names = ["population", "total_sum_proof", "partition_count_proof"] + [
        f"{bucket}/{k}_proof" for bucket in ("below", "at_or_above", "empty") for k in ("count", "sum")
    ]
    for invalid in (["census"], ["A", "B", "C"]):
        with pytest.raises(BettongError):
            reconcile_obligations.prepare(document, policy_for(document, invalid, names))
    assert reconcile_obligations.prepare(document, policy_for(document, ["A", "B", "C", "D"], names))
    assert not calls


def test_excluded_physical_row_cannot_reach_checker(case):
    vault, calls = case
    with Path("widgets.csv").open("a") as source:
        source.write("A,03,123\n")
    _, policy = table_scope()
    job = policy["jobs"][0]
    job["inventory"]["ids"].append("03")
    job["members"].append(dict(job["members"][0], id="03", decision="excluded"))
    with pytest.raises(BettongError, match="Unresolved"):
        reconcile_workflow.run(vault, "protected", policy=policy)
    assert not calls and not list(vault.iterdir())


def test_unrequested_sibling_does_not_shift_declared_parent_links():
    from bettong.reconcile_obligations import _links

    job = {
        "parents": [
            {"gaps": [{"reason": "extra_parent"}], "units": []},
            {"gaps": [], "units": [{"group": "A"}]},
        ]
    }
    names = ["parent/0/inequality/A", "parent/0/balance/A"]
    assert _links(job, names, 4) == {name: {"findings": [5]} for name in names}
