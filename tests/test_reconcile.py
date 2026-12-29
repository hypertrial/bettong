"""Exercise declaration, independent reading, evidence and recovery together."""

import json
from pathlib import Path

import pytest

from bettong import reconcile, reconcile_rules
from bettong.canonical import file_sha256
from bettong.errors import BettongError

SPEC = {
    "records": "widgets.csv",
    "reports": "reports.csv",
    "groups": ["A", "B", "C"],
    "ids": ["01", "02"],
    "basis": "The widget register requires both IDs and exact counts.",
}


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("widgets.csv").write_text("group,id,amount\nA,01,4\nA,02,6\nB,01,4\nB,02,5\nC,01,5\nC,01,5\n")
    Path("reports.csv").write_text("group,total\nA,10\nB,10\nC,10\n")
    Path("reconcile.json").write_text(json.dumps(SPEC))
    checker = Path(__file__)
    env = {"checker": file_sha256(checker)}
    monkeypatch.setattr(reconcile, "_environment", lambda: (env, checker))
    calls = []

    def accept(command, seconds, questions):
        calls.append(questions)
        return [True] * len(questions)

    monkeypatch.setattr(reconcile_rules, "check_lines", accept)
    return reconcile.run("plan")["plan"], calls


def refused(code, command, **options):
    with pytest.raises(BettongError) as error:
        reconcile.run(command, **options)
    assert error.value.code == code


def test_recovery(case):
    pin, calls = case
    assert reconcile.run("inspect")["columns"] == {"records": 3, "reports": 2}
    stop = reconcile.run("investigate", plan=pin, checkpoint_only=True)
    assert not calls and "verdicts" not in stop
    result = reconcile.run("investigate", plan=pin, resume=stop["checkpoint"])
    assert "groups" not in result and result["qualification"] == "pending"
    assert result["verdicts"] == {"SAT": 1, "UNSAT": 1, "UNKNOWN": 1}
    proof = result["proof"]
    assert proof["verified"] == proof["eligible"] == proof["attempted"] == proof["selected"] == 2
    assert proof["groups"] == 3 and proof["inapplicable"] == 1
    digest = result["evidence"]
    assert reconcile.run("investigate", plan=pin, retry=digest)["mode"] == "retry"
    assert len(calls) == 1 and all(len(batch) >= 2 for batch in calls)
    fresh = reconcile.run("investigate", plan=pin)
    assert fresh["evidence"] == digest and len(calls) == 2 and all(len(batch) >= 2 for batch in calls)
    replay = reconcile.run("verify", plan=pin, evidence=digest, details=True)
    assert replay["mode"] == "replayed" and len(calls) == 3 and all(len(batch) >= 2 for batch in calls)
    groups = replay["groups"]
    assert groups["A"]["difference"] == "0"
    assert groups["B"]["difference"] == "-1"
    assert groups["C"]["duplicates"] == ["01"] and groups["C"]["missing"] == ["02"]
    assert groups["C"]["difference"] is None
    root = Path.cwd() / (".bettong-" + pin)
    agreement = reconcile._asset(root / stop["checkpoint"], stop["checkpoint"])
    assert agreement["groups"]["B"] == {"records": [[4, "01", "4"], [5, "02", "5"]], "reports": [[3, "10"]]}


@pytest.mark.parametrize("key", ["groups", "ids", "basis"])
def test_pause_before_outcomes(case, key):
    pin, calls = case
    spec = SPEC.copy()
    del spec[key]
    Path("reconcile.json").write_text(json.dumps(spec))
    Path("widgets.csv").unlink()
    refused("population_required", "plan")
    refused("population_required", "investigate", plan=pin)
    assert not calls and not Path(".bettong-" + pin).exists()


@pytest.mark.parametrize("change", ["input", "rule", "pin", "checkpoint"])
def test_refuse_drift(case, change):
    pin, calls = case
    checkpoint = reconcile.run("investigate", plan=pin, checkpoint_only=True)["checkpoint"]
    if change == "input":
        Path("reports.csv").write_text("group,total\nA,9\n")
    elif change == "rule":
        Path("reconcile.json").write_text(json.dumps({**SPEC, "ids": ["01"]}))
    elif change == "pin":
        pin = "f" * 64
    else:
        (Path(".bettong-" + pin) / checkpoint / "assets" / (checkpoint + ".json")).write_bytes(b"{}")
    refused(
        "object_corrupt" if change == "checkpoint" else "reconciliation_mismatch",
        "investigate",
        plan=pin,
        resume=checkpoint,
    )
    assert not calls


@pytest.mark.parametrize("change", ["difference", "questions", "plan", "checkpoint"])
def test_replay_rejects_resealed_result(case, change):
    pin, _ = case
    digest = reconcile.run("investigate", plan=pin)["evidence"]
    root = Path.cwd() / (".bettong-" + pin)
    raw = reconcile._asset(root / digest, digest)
    if change in ("plan", "checkpoint"):
        raw[change] = "0" * 64
    else:
        raw["results"]["B"][change] = "0" if change == "difference" else []
    alternate = reconcile._save(root, raw)
    refused("reconciliation_mismatch", "verify", plan=pin, evidence=alternate)
    refused("reconciliation_mismatch", "investigate", plan=pin, retry=alternate)
    assert reconcile.run("verify", plan=pin, evidence=digest)["evidence"] == digest


def test_disagreement_and_proof_rejection(case, monkeypatch):
    pin, _ = case
    with monkeypatch.context() as patch:
        patch.setattr(reconcile.reconcile_reference, "read_table", lambda *_: [["wrong"]])
        refused("reconciliation_mismatch", "investigate", plan=pin)
    monkeypatch.setattr(reconcile_rules, "check_lines", lambda *args: [False])
    refused("reconciliation_unverified", "investigate", plan=pin)


def test_refuse_exhaustion_and_invalid_rows(case, monkeypatch):
    pin, calls = case
    with monkeypatch.context() as patch:
        patch.setattr(reconcile, "_MAX_ASSET", 1)
        refused("budget_exceeded", "investigate", plan=pin)
    assert not calls
    Path("widgets.csv").write_text("group,id,amount\ngroup,id,amount\n")
    refused("reconciliation_invalid", "inspect")
    refused("reconciliation_invalid", "investigate", plan=pin, resume="a", retry="b")


def test_structure_without_population(case):
    _, calls = case
    Path("reconcile.json").write_text(json.dumps({k: SPEC[k] for k in ("records", "reports")}))
    assert "exploratory" not in reconcile.run("inspect")
    assert reconcile.run("inspect", details=True)["exploratory"]["records"] == {"rows": 6, "empty_cells": 0}
    refused("population_required", "plan")
    assert not calls


def test_proof_failure_modes(case, monkeypatch):
    from bettong import leanbridge

    pin, _ = case
    monkeypatch.setattr(reconcile_rules, "check_lines", leanbridge.check_lines)
    monkeypatch.setattr(leanbridge, "_run", lambda *_: (None, b""))
    refused("reconciliation_timeout", "investigate", plan=pin)
    monkeypatch.setattr(leanbridge, "_run", lambda *_: (1, b""))
    refused("redecider_failed", "investigate", plan=pin)
    monkeypatch.setattr(reconcile_rules, "file_sha256", lambda _: "0" * 64)
    refused("reconciliation_unverified", "investigate", plan=pin)
    assert len(list(Path(".bettong-" + pin).iterdir())) == 1


def test_missing_checker(case, monkeypatch):
    pin, _ = case

    def missing(_):
        raise FileNotFoundError

    monkeypatch.setattr(reconcile_rules, "file_sha256", missing)
    refused("redecider_missing", "investigate", plan=pin)


def test_group_provenance(case):
    pin, _ = case
    result = reconcile.run("investigate", plan=pin, details=True)
    b = result["groups"]["B"]
    assert b["operands"]["reports"] == [[3, "10"]]
    assert b["operands"]["records"] == [[4, "01", "4"], [5, "02", "5"]]
    assert b["reported"] == "10" and b["recomputed"] == "9"
    assert b["proof_reference"] == {"group": "B", "asset": result["evidence"]}
    assert result["sources"]["records"] == file_sha256(Path("widgets.csv"))
    assert result["sources"]["reports"] == file_sha256(Path("reports.csv"))


def test_json_and_compressed_edition(case):
    import gzip
    import zipfile

    _, calls = case
    records = [
        {"group": group, "id": key, "amount": int(amount)}
        for group, key, amount in (
            line.split(",") for line in Path("widgets.csv").read_text().splitlines()[1:]
        )
    ]
    content = json.dumps({"data": {"items": records}}).encode()
    Path("widgets.json.gz").write_bytes(gzip.compress(content, mtime=0))
    with zipfile.ZipFile("batch.zip", "w") as archive:
        archive.writestr(
            "reports.jsonl", "".join(json.dumps({"group": g, "total": 10}) + "\n" for g in "ABC")
        )
    spec = {
        **SPEC,
        "records": "widgets.json.gz",
        "reports": "batch.zip",
        "members": {"reports": "reports.jsonl"},
        "paths": {"records": ["data", "items"]},
    }
    Path("reconcile.json").write_text(json.dumps(spec))
    pin = reconcile.run("plan")["plan"]
    result = reconcile.run("investigate", plan=pin, details=True)
    assert result["groups"]["B"]["operands"] == {
        "records": [[2, "01", "4"], [3, "02", "5"]],
        "reports": [[2, "10"]],
    }
    assert result["groups"]["C"]["missing"] == ["02"]
    replay = reconcile.run("verify", plan=pin, evidence=result["evidence"])
    assert replay["proof"]["verified"] == 2 and len(calls) == 2 and all(len(batch) >= 2 for batch in calls)
    Path("widgets.json.gz").write_bytes(gzip.compress(content, mtime=12))
    refused("reconciliation_mismatch", "verify", plan=pin, evidence=result["evidence"])
    with zipfile.ZipFile("batch.zip", "a") as archive:
        archive.writestr("other.csv", gzip.compress(b"widget", mtime=0))
    refused("reconciliation_invalid", "plan")
    assert len(calls) == 2 and all(len(batch) >= 2 for batch in calls)
    Path("batch.zip").write_bytes(b"corrupt")
    refused("reconciliation_invalid", "inspect")


@pytest.mark.parametrize(
    "text",
    [
        '[{"id":"01","id":"01"}]',
        '[{"group":"A","id":"01","amount":null}]',
        '[{"group":"A","id":1,"amount":5}]',
        "[{}]",
    ],
)
def test_invalid_json_does_not_judge(case, text):
    _, calls = case
    Path("widgets.json").write_text(text)
    Path("reconcile.json").write_text(json.dumps({**SPEC, "records": "widgets.json"}))
    refused("reconciliation_invalid", "investigate", plan=reconcile.run("plan")["plan"])
    assert not calls


def test_tsv_and_declaration_mapping(case):
    Path("widgets.tsv").write_text('batch\tkey\tcount\tmemo\nA\t01\t4\t"line\nbreak"\nA\t02\t6\t\n')
    Path("reports.tsv").write_text("batch\treported\nA\t10\n")
    spec = {
        **SPEC,
        "groups": ["A"],
        "records": "widgets.tsv",
        "reports": "reports.tsv",
        "delimiter": "\t",
        "columns": {"group": "batch", "id": "key", "amount": "count", "total": "reported"},
    }
    Path("reconcile.json").write_text(json.dumps(spec))
    result = reconcile.run("investigate", plan=reconcile.run("plan")["plan"], details=True)
    assert result["groups"]["A"]["verdict"] == "SAT"
    assert result["groups"]["A"]["operands"]["records"][-1] == [3, "02", "6"]


def test_revision_replays_both_pins_and_preserves_old(case, monkeypatch, capsys):
    from bettong.cli import main

    _, calls = case
    parent = Path.cwd()

    def edition(name, key):
        folder = parent / name
        folder.mkdir()
        monkeypatch.chdir(folder)
        Path("widgets.csv").write_text(f"group,id,amount\nA,01,5\nA,{key},5\n")
        Path("reports.csv").write_text("group,total\nA,10\n")
        Path("reconcile.json").write_text(json.dumps({**SPEC, "groups": ["A"]}))
        pin = reconcile.run("plan")["plan"]
        return [name, pin, reconcile.run("investigate", plan=pin)["evidence"]]

    old = edition("old", "02")
    new = edition("new", "01")
    monkeypatch.chdir(parent)
    args = ["compare", "--before", *old, "--after", *new]
    assert main(args) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["counts"]["outcomes_changed"] == 1 and "groups" not in data
    assert main([*args, "--block-on", "UNKNOWN", "--details"]) == 3
    assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "revision_blocked"
    assert main(["compare", "--before", *new, "--after", *old, "--block-on", "UNKNOWN"]) == 0
    assert len(calls) == 4 and all(len(batch) == 1 for batch in calls)
    refused("reconciliation_invalid", "verify", directory="..", plan=old[1], evidence=old[2])


def test_parquet_verified_before_native_decode(case):
    from test_reconcile_parquet import export

    rows = [line.split(",") for line in Path("widgets.csv").read_text().splitlines()]
    Path("widgets.parquet").write_bytes(export(rows[0], rows[1:], group_size=2))
    spec = {
        **SPEC,
        "records": "widgets.parquet",
        "exports": {"records": {"file": "widgets.csv", "group_size": 2}},
    }
    Path("reconcile.json").write_text(json.dumps(spec))
    pin = reconcile.run("plan")["plan"]
    result = reconcile.run("investigate", plan=pin, details=True)
    assert result["groups"]["B"]["difference"] == "-1" and result["proof"]["verified"] == 2
    assert result["groups"]["C"]["duplicates"] == ["01"]
    Path("widgets.csv").write_text("group,id,amount\nA,01,6\n")
    refused("reconciliation_mismatch", "verify", plan=pin, evidence=result["evidence"])
    refused("reconciliation_invalid", "inspect")


def test_sheet_two_file_proof_and_refusal(case):
    import zipfile

    from test_reconcile_sheet import workbook

    parts = workbook()
    sheet = "xl/worksheets/sheet1.xml"
    parts[sheet] = (
        parts[sheet]
        .replace(b">Widget<", b">group<")
        .replace(b">Color<", b">total<")
        .replace(b">Cog<", b">A<")
        .replace(b">Blue<", b">10<")
    )
    with zipfile.ZipFile("reports.xlsx", "w") as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    spec = {
        **SPEC,
        "reports": "reports.xlsx",
        "sheets": {
            "reports": {
                "name": "Widgets",
                "header": 1,
                "range": "A1:B2",
                "namespace": "http://schemas.example/",
            }
        },
    }
    Path("reconcile.json").write_text(json.dumps(spec))
    pin = reconcile.run("plan")["plan"]
    result = reconcile.run("investigate", plan=pin, details=True)
    assert result["groups"]["A"]["verdict"] == "SAT"
    assert result["groups"]["B"]["verdict"] == "UNKNOWN"
    assert result["proof"]["verified"] == 1
    spec["sheets"]["reports"]["range"] = "A1:B5"
    Path("reconcile.json").write_text(json.dumps(spec))
    refused("reconciliation_invalid", "inspect")


@pytest.mark.parametrize("corrupt", ["null", "group"])
def test_malformed_retry_never_runs_solver_or_checker(case, monkeypatch, corrupt):
    pin, calls = case
    root = Path.cwd() / (".bettong-" + pin)
    digest = reconcile.run("investigate", plan=pin)["evidence"]
    raw = reconcile._asset(root / digest, digest)
    if corrupt == "null":
        raw["results"] = None
    else:
        raw["results"]["B"] = None
    alternate = reconcile._save(root, raw)
    calls.clear()
    monkeypatch.setattr(reconcile_rules, "decide", lambda *a, **k: pytest.fail("solver invoked"))
    refused("reconciliation_mismatch", "investigate", plan=pin, retry=alternate)
    assert not calls


def test_competing_save_and_failed_stage_leave_no_duplicate(tmp_path, monkeypatch):
    save = Path.rename
    obj = {"schema": "test", "value": "widget"}

    def publish_first(staging, target):
        with monkeypatch.context() as patch:
            patch.setattr(Path, "rename", save)
            reconcile._save(tmp_path, obj)
        raise FileExistsError

    monkeypatch.setattr(Path, "rename", publish_first)
    digest = reconcile._save(tmp_path, obj)
    assert reconcile._asset(tmp_path / digest, digest) == obj
    assert list(tmp_path.iterdir()) == [tmp_path / digest]

    def fail(staging, target):
        raise OSError

    monkeypatch.setattr(Path, "rename", fail)
    with pytest.raises(OSError):
        reconcile._save(tmp_path, {"other": 1})
    assert list(tmp_path.iterdir()) == [tmp_path / digest]


@pytest.mark.parametrize(
    ("claim", "reported", "value"),
    [("count", "2", "2"), ("mean", "4.5", "9/2"), ("min", "4", "4"), ("max", "5", "5")],
)
def test_declared_aggregates_require_population_and_exact_proofs(case, claim, reported, value):
    Path("reconcile.json").write_text(json.dumps({**SPEC, "claim": claim}))
    Path("reports.csv").write_text(f"group,total\nA,0\nB,{reported}\nC,5\n")
    pin = reconcile.run("plan")["plan"]
    result = reconcile.run("investigate", plan=pin, details=True)
    assert result["groups"]["B"]["recomputed"] == value
    assert result["groups"]["B"]["verdict"] == "SAT"
    assert result["groups"]["A"]["verdict"] == "UNSAT"
    assert result["groups"]["C"]["verdict"] == "UNKNOWN"
    assert reconcile.run("verify", plan=pin, evidence=result["evidence"])["proof"]["verified"] == 2


def test_reject_undeclared_aggregate(case):
    Path("reconcile.json").write_text(json.dumps({**SPEC, "claim": "ratio"}))
    refused("reconciliation_invalid", "plan")


def test_mapping_uniqueness_is_per_table(case):
    columns = {"group": "group", "id": "id", "amount": "value", "total": "value"}
    Path("widgets.csv").write_text("group,id,value\nA,01,4\nA,02,6\n")
    Path("reports.csv").write_text("group,value\nA,10\n")
    spec = {**SPEC, "groups": ["A"], "columns": columns}
    Path("reconcile.json").write_text(json.dumps(spec))
    pin = reconcile.run("plan")["plan"]
    assert reconcile.run("investigate", plan=pin)["verdicts"] == {"SAT": 1}
    for key in ("id", "amount", "total"):
        spec["columns"] = {**columns, key: "group"}
        Path("reconcile.json").write_text(json.dumps(spec))
        refused("reconciliation_invalid", "plan")


def test_compare_detects_changed_parquet_reference_bytes(case):
    from test_reconcile_parquet import export

    from bettong.reconcile_compare import compare

    reference = Path("widgets.csv")
    rows = [line.split(",") for line in reference.read_text().splitlines()]
    Path("widgets.parquet").write_bytes(export(rows[0], rows[1:], group_size=2))
    spec = {
        **SPEC,
        "records": "widgets.parquet",
        "exports": {"records": {"file": "widgets.csv", "group_size": 2}},
    }
    Path("reconcile.json").write_text(json.dumps(spec))

    def replay():
        pin = reconcile.run("plan")["plan"]
        digest = reconcile.run("investigate", plan=pin)["evidence"]
        return reconcile.run("verify", plan=pin, evidence=digest, details=True)

    before = replay()
    reference.write_bytes(reference.read_bytes().replace(b"\n", b"\r\n"))
    after = replay()
    comparison = compare(before, after, False)
    assert comparison["counts"]["groups_changed"] == 0
    assert comparison["changed_factors"] == ["sources"]
    assert after["sources"]["records_export"] == file_sha256(reference)


def test_suite_preflight_and_fresh_handoff(case, monkeypatch, capsys):
    from bettong.cli import main
    from bettong.reconcile_suite import investigate_verified

    _, calls = case
    for name in ("first", "second"):
        Path(name).mkdir()
        for filename in ("widgets.csv", "reports.csv"):
            (Path(name) / filename).write_bytes(Path(filename).read_bytes())
    suite = {
        "profile": "suite",
        "shared": {"base": SPEC},
        "jobs": [{"dir": "first", "use": "base", "spec": {}}, {"dir": "second", "use": "base", "spec": {}}],
    }

    def save():
        Path("reconcile.json").write_text(json.dumps(suite))

    save()
    plan = reconcile.run("plan")
    assert len(plan["jobs"]) == 2 and not calls
    pin = plan["plan"]
    assert main(["investigate", "--plan", pin, "--verify", "--details"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["mode"] == "replayed" and data["qualification"] == "pending"
    assert len(calls) == 4 and calls[:2] == calls[2:]
    assert data["jobs"][1]["groups"]["B"]["difference"] == "-1"
    assert data["jobs"][0]["groups"]["C"]["verdict"] == "UNKNOWN"
    assert "replay" not in data["jobs"][0]
    assert data == investigate_verified(pin, True)
    replay = reconcile.run("verify", plan=pin, evidence=data["evidence"])
    assert replay["mode"] == "replayed" and all(r["mode"] == "replayed" for r in replay["jobs"])
    assert "groups" not in replay["jobs"][0]
    refused("reconciliation_mismatch", "verify", plan=pin, evidence="a" * 64)
    calls.clear()
    suite["jobs"].reverse()
    save()
    refused("reconciliation_mismatch", "investigate", plan=pin)
    suite["jobs"][1] = {"dir": "first", "spec": {"records": "widgets.csv", "reports": "reports.csv"}}
    save()
    refused("population_required", "investigate", plan=pin)
    assert not calls


def test_replay_does_not_accept_a_previous_result(case, monkeypatch):
    from bettong.reconcile_suite import investigate_verified

    pin, calls = case

    def reject_second(command, timeout, lines):
        calls.append(lines)
        return [len(calls) == 1] * len(lines)

    monkeypatch.setattr(reconcile_rules, "check_lines", reject_second)
    with pytest.raises(BettongError) as err:
        investigate_verified(pin, False)
    assert err.value.code == "reconciliation_unverified" and len(calls) == 2


@pytest.mark.parametrize(
    "bad",
    [
        [],
        [{"dir": "..", "spec": {}}],
        [{"dir": "A", "spec": {}}, {"dir": "a", "spec": {}}],
        [{"dir": "a", "use": "missing", "spec": {}}],
        [{"dir": "a", "spec": {}}] * 9,
        [{"dir": "a", "spec": {"basis": "override"}, "use": "base"}],
    ],
)
def test_bad_suite(case, bad):
    manifest = {"profile": "suite", "jobs": bad}
    if bad and bad[0].get("use") == "base":
        manifest["shared"] = {"base": {"basis": "exact"}}
    Path("reconcile.json").write_text(json.dumps(manifest))
    refused("reconciliation_invalid", "plan")


@pytest.mark.parametrize("topic", ["tables", "balance", "suite", "revision", "census"])
def test_short_guidance(topic, capsys):
    from bettong.cli import main

    assert main(["capabilities", "--task", topic]) == 0
    streams = capsys.readouterr()
    assert len((streams.out + streams.err).encode()) < 3000
    assert "--verify" in json.loads(streams.out)["data"]["workflow"]


def test_mixed_guide_is_self_contained(case):
    from bettong.reconcile_guide import guide

    recipe = guide("suite")["recipe"]
    manifest, _ = json.JSONDecoder().raw_decode(recipe[recipe.index("{") :])
    Path("one").mkdir()
    Path("two").mkdir()
    Path("one/rows.csv").write_text("group,id,amount\nA,01,4\n")
    Path("one/totals.csv").write_text("group,total\nA,4\n")
    for name in ("first.json", "next.json"):
        Path("two", name).write_text('{"flow":{}}')
    Path("reconcile.json").write_text(json.dumps(manifest))
    assert len(reconcile.run("plan")["jobs"]) == 2
    assert all(
        field in recipe for field in ("paths.records", "delimiter", "sheets.reports", "exports.records")
    )
