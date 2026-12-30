"""Private decision review, screened header mapping and binding comparisons."""

import copy
import json
from pathlib import Path

import pytest
from test_reconcile_scope import table_scope
from test_reconcile_workflow import SPEC
from test_reconcile_workflow import case as case

from bettong import reconcile, reconcile_declaration, reconcile_obligations, reconcile_workflow
from bettong.canonical import digest_of
from bettong.cli import main
from bettong.errors import BettongError


def test_preparation_reviews_unresolved_members_without_touching_inputs(case, monkeypatch, capsys):
    vault, calls = case
    _, policy = table_scope()
    job = policy["jobs"][0]
    job["members"].extend(
        [
            dict(job["members"][0], id="withheld", decision="excluded"),
            dict(job["members"][0], id="secret", decision="unresolved"),
        ]
    )
    del job["units"]
    Path("scope.json").write_text(json.dumps(policy))
    original_read = reconcile._read

    def screened(path, limit):
        assert path.name in ("reconcile.json", "scope.json")
        return original_read(path, limit)

    monkeypatch.setattr(reconcile, "_read", screened)
    assert main(["prepare", "--scope", "scope.json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["state"] == "awaiting_decisions" and not data["authorized"]
    assert data["jobs"] == [{"job": 0, "missing": ["units"], "included": 2, "excluded": 1, "unresolved": 1}]
    assert "secret" not in json.dumps(data) and "withheld" not in json.dumps(data)
    with pytest.raises(BettongError) as error:
        reconcile_workflow.run(vault, "pending", policy=policy)
    assert error.value.code == "scope_required" and not calls
    assert not list(vault.iterdir())


def test_independent_question_removal_or_relabel_blocks_coverage(case):
    document, policy = table_scope()
    obligations = reconcile_obligations.prepare(document, policy)
    first = reconcile.run("investigate", plan=document["plan"])
    fresh = reconcile.run("verify", plan=document["plan"], evidence=first["evidence"], details=True)
    links = reconcile_obligations.reconcile_findings(obligations, fresh, policy=policy)
    assert set(links[0]["relations"]) == set(policy["jobs"][0]["checks"])
    for change in ("id", "member", "order"):
        altered = copy.deepcopy(obligations)
        if change == "id":
            altered[0]["request"]["id"] = "other question"
        elif change == "member":
            altered[0]["request"]["members"].pop()
        else:
            altered[0]["checks"].pop()
        with pytest.raises(BettongError):
            reconcile_obligations.reconcile_findings(altered, fresh, policy=policy)


def test_select_headers_by_declared_positions_only(case, monkeypatch):
    metadata = reconcile_declaration.inspect_metadata
    columns = {
        "schema": "bettong.header-selection/1",
        "records": {"metadata": metadata("widgets.csv"), "positions": {"group": 0, "id": 1, "amount": 2}},
        "reports": {"metadata": metadata("reports.csv"), "positions": {"group": 0, "total": 1}},
    }
    template = {
        "schema": "bettong.declaration-template/1",
        "declaration": dict(SPEC, columns={}),
        "overrides": ["columns"],
    }
    monkeypatch.setattr(reconcile, "_read", lambda *_: pytest.fail("live bytes read during expansion"))

    def expand(c):
        return reconcile_declaration.expand(template, digest_of(template), {"columns": c})

    result = expand(columns)
    assert result["declaration"]["columns"] == {k: k for k in ("group", "id", "amount", "total")}
    assert result["overrides"]["columns"] == columns
    for pos in (-1, True, 0, 9, "2"):
        wrong = copy.deepcopy(columns)
        wrong["records"]["positions"]["id"] = pos
        with pytest.raises(BettongError):
            expand(wrong)
    wrong = copy.deepcopy(columns)
    wrong["reports"]["metadata"]["headers"][0] = "other"
    with pytest.raises(BettongError):
        expand(wrong)


def test_external_freeze_diff_cli(case, capsys):
    record, _ = table_scope()
    pin = digest_of(record)
    Path("old.json").write_text(json.dumps(record))
    Path("new.json").write_text(json.dumps(record, indent=2))
    args = ["prepare", "--diff", "old.json", "new.json", "--pins", pin]
    assert main([*args, pin]) == 0
    assert not json.loads(capsys.readouterr().out)["data"]["changed"]
    assert main([*args, "0" * 64]) == 2


@pytest.mark.parametrize("field", ["edition", "extracted", "members", "checks", "sources", "inventory"])
def test_incomplete_decision_never_reads_sources(case, monkeypatch, field):
    vault, calls = case
    document, policy = table_scope()
    job = policy["jobs"][0]
    if field == "checks":
        job["checks"][0] = "unrelated"
    elif field == "members":
        job["members"][0]["id"] = "unrelated"
    elif field == "inventory":
        job[field]["origin"] = job["authority"]
    elif field == "sources":
        job[field]["sources"]["reports"] = "missing"
    else:
        job.pop(field)
    review = reconcile_obligations.decisions(policy, document["declaration"])
    assert review["state"] == "awaiting_decisions" and field in review["jobs"][0]["missing"]
    read = reconcile._read

    def guard(path, limit):
        assert path.name == "reconcile.json"
        return read(path, limit)

    monkeypatch.setattr(reconcile, "_read", guard)
    with pytest.raises(BettongError) as error:
        reconcile_workflow.run(vault, "blocked", policy=policy)
    assert error.value.code == "scope_required"
    assert not calls and not list(vault.iterdir())


def test_metadata_batch_order_and_failure(case, capsys):
    args = ["inspect", "--metadata", "reports.csv", "widgets.csv"]
    assert main(args) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert [item["headers"] for item in data["items"]] == [["group", "total"], ["group", "id", "amount"]]
    for extra, code in [
        (["absent.csv"], "declaration_invalid_path"),
        (["reports.csv"] * 7, "reconciliation_invalid"),
    ]:
        assert main(args + extra) == 2
        response = json.loads(capsys.readouterr().out)
        assert response["errors"][0]["code"] == code and response["data"] == {}


def test_host_does_not_read_inputs_until_decisions_complete(case, monkeypatch):
    from dataclasses import replace

    from test_reconcile_host import save_grant, setup_host

    from bettong import reconcile_handoff

    vault, calls = case
    document, policy = table_scope()
    del policy["jobs"][0]["edition"]
    host, grant = setup_host(vault)
    Path.cwd().chmod(0o700)
    host = replace(
        host,
        case=Path.cwd(),
        plan=document["plan"],
        freeze=digest_of(document),
        policy=policy,
        members=("01", "02"),
    )
    grant.update(policy=digest_of(policy), plan=host.plan, freeze=host.freeze, members=list(host.members))
    save_grant(host.grant, grant)
    monkeypatch.setattr(reconcile_handoff, "_resolve", lambda *_: pytest.fail("read protected sources"))
    assert host.run() == host.run(resume=True) == {"status": "unavailable"}
    assert not calls


def test_duplicate_question_ids_flag_every_job_without_sources(case):
    from test_reconcile_scope import policy_for
    from test_reconcile_workflow import suite

    from bettong import reconcile_handoff

    suite(2)
    _, document = reconcile_handoff._resolve(False)
    policy = policy_for(document, ["01", "02"], ["group/A", "group/B", "group/C"])
    policy["jobs"] *= 2
    review = reconcile_obligations.decisions(policy, document["declaration"])
    assert review["state"] == "awaiting_decisions"
    assert [job["missing"] for job in review["jobs"]] == [["id"], ["id"]]


def test_grant_cannot_adopt_unprotected_receipt(case):
    vault, _ = case
    _, policy = table_scope()
    reconcile_workflow.run(vault, "local", policy=policy)
    with pytest.raises(BettongError) as error:
        reconcile_workflow.run(
            vault, "local", policy=policy, resume=True, authorize=lambda *_: digest_of(policy)
        )
    assert error.value.code == "host_denied"


def test_invalid_receipt_name_points_to_the_flag(case, capsys):
    vault, calls = case
    for cmd in (["run", "--exploratory"], ["run", "--status"], ["lookup"]):
        assert main([*cmd, "--vault", str(vault), "--ref", "private.json"]) == 2
        text = capsys.readouterr().out
        error = json.loads(text)["errors"][0]
        assert error["code"] == "reference_invalid" and "--ref" in error["next_action"]
        assert error["retryable"] and "private.json" not in text
    assert not calls and not list(vault.iterdir())


def test_complete_batched_discovery_budget(case, capsys):
    vault, _ = case
    reconcile_workflow.run(vault, "audit", exploratory=True)
    total = 0
    for args in (
        ["--help"],
        ["capabilities", "--task", "tables"],
        ["inspect", "--metadata", "absent.csv"],
        ["inspect", "--metadata", "widgets.csv", "reports.csv"],
        ["run", "--help"],
        ["lookup", "--help"],
        ["run", "--vault", str(vault), "--ref", "audit", "--status"],
    ):
        try:
            status = main(args)
        except SystemExit as error:
            status = error.code
        assert status == (2 if "absent.csv" in args else 0)
        out, err = capsys.readouterr()
        total += len((out + err + f"exit={status}\n").encode())
    assert total <= 3000
