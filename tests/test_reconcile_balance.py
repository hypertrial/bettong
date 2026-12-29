"""Synthetic controls for nested, per-period group reconciliation."""

import copy
import json
from pathlib import Path

import pytest

from bettong import reconcile, reconcile_balance
from bettong.canonical import file_sha256
from bettong.errors import BettongError

MAPPING = {
    "parent_path": ["flow"],
    "groups": "groups",
    "group_id": "id",
    "periods": "periods",
    "milestones": "milestones",
    "milestone_kind": "kind",
    "start": "started",
    "end": "finished",
    "milestone_items": "items",
    "terms": "reasons",
    "term_id": "id",
    "term_items": "items",
    "item_group": "group",
    "value": "count",
    "unit_field": "units",
    "unit_value": "people",
}
SPEC = {
    "profile": "nested-balance",
    "source": "source.json",
    "basis": "The declared counts are exact people counts.",
    "parents": [{"path": ["studies", 0], "groups": ["A", "B"]}],
    "mapping": MAPPING,
}


def item(group, count, **extra):
    return {"group": group, "count": str(count), **extra}


def period(a=(10, 7, 3), b=(8, 6, 2)):
    # Deliberately reverse the order in each list to exercise matching by ID.
    return {
        "milestones": [
            {"kind": "started", "items": [item("B", b[0]), item("A", a[0])]},
            {"kind": "finished", "items": [item("A", a[1]), item("B", b[1])]},
        ],
        "reasons": [{"id": "withdrawn", "items": [item("B", b[2]), item("A", a[2])]}],
    }


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = {"studies": [{"flow": {"groups": [{"id": "A"}, {"id": "B"}], "periods": [period()]}}]}
    spec = copy.deepcopy(SPEC)
    Path("source.json").write_text(json.dumps(source))
    Path("reconcile.json").write_text(json.dumps(spec))
    checker = Path(__file__)
    monkeypatch.setattr(reconcile, "_environment", lambda: ({"checker": file_sha256(checker)}, checker))
    calls = []

    def accept(command, seconds, questions):
        calls.append(questions)
        return [True] * len(questions)

    monkeypatch.setattr(reconcile_balance, "check_lines", accept)
    return source, spec, calls


def write_source(source):
    Path("source.json").write_text(json.dumps(source))


def write_spec(spec):
    Path("reconcile.json").write_text(json.dumps(spec))


def investigate():
    pin = reconcile.run("plan")["plan"]
    return pin, reconcile.run("investigate", plan=pin, details=True)


def refused(code, command, **options):
    with pytest.raises(BettongError) as error:
        reconcile.run(command, **options)
    assert error.value.code == code


def units(result):
    return {
        (tuple(unit["locator"]), unit["group"]): unit
        for parent in result["parents"]
        for unit in parent["units"]
    }


def test_ids_and_periods_are_independent_with_replay(case):
    source, _, _ = case
    source["studies"][0]["flow"]["periods"].append(period(a=(10, 7, 2), b=(8, 6, 3)))
    write_source(source)
    pin, result = investigate()
    by_key = units(result)
    loc0 = ("studies", 0, "flow", "periods", 0)
    loc1 = ("studies", 0, "flow", "periods", 1)
    assert set(by_key) == {(loc0, "A"), (loc0, "B"), (loc1, "A"), (loc1, "B")}
    for key in [(loc0, "A"), (loc0, "B")]:
        assert by_key[key]["inequality"]["verdict"] == "SAT"
        assert by_key[key]["balance"]["verdict"] == "SAT"
    # The two discrepancies cancel in aggregate, but neither unit is balanced.
    assert by_key[(loc1, "A")]["balance"]["verdict"] == "UNSAT"
    assert by_key[(loc1, "B")]["balance"]["verdict"] == "UNSAT"
    assert by_key[(loc1, "A")]["balance"]["difference"] == "-1"
    assert by_key[(loc1, "B")]["balance"]["difference"] == "1"
    replay = reconcile.run("verify", plan=pin, evidence=result["evidence"], details=True)
    assert units(replay) == by_key


def test_no_terms_inapplicable_but_missing_reason_is_unknown(case):
    source, _, _ = case
    first = source["studies"][0]["flow"]["periods"][0]
    first["reasons"] = []
    second = period()
    second["reasons"][0]["items"] = [item("B", 2)]
    source["studies"][0]["flow"]["periods"].append(second)
    write_source(source)
    _, result = investigate()
    by_key = units(result)
    loc0 = ("studies", 0, "flow", "periods", 0)
    loc1 = ("studies", 0, "flow", "periods", 1)
    assert by_key[(loc0, "A")]["balance"]["verdict"] == "INAPPLICABLE"
    assert by_key[(loc0, "A")]["inequality"]["verdict"] == "SAT"
    assert by_key[(loc1, "A")]["balance"]["verdict"] == "UNKNOWN"
    assert by_key[(loc1, "A")]["inequality"]["verdict"] == "SAT"
    assert by_key[(loc1, "B")]["balance"]["verdict"] == "SAT"


def test_order_and_balance_are_separate_checks(case):
    source, _, _ = case
    # Completion exceeds start; each check retains its own decision and evidence.
    p = source["studies"][0]["flow"]["periods"][0]
    p["milestones"][0]["items"][1]["count"] = "5"
    p["milestones"][1]["items"][0]["count"] = "6"
    p["reasons"][0]["items"][1]["count"] = "0"
    write_source(source)
    _, result = investigate()
    a = next(u for u in units(result).values() if u["group"] == "A")
    assert a["inequality"]["verdict"] == "UNSAT"
    assert a["balance"]["verdict"] == "UNSAT"
    assert a["balance"]["difference"] == "1"


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "nonparticipant"])
def test_ambiguous_operands_are_retained_without_decisive_proofs(case, mutation):
    source, _, _ = case
    flow = source["studies"][0]["flow"]
    if mutation == "nonparticipant":
        flow["units"] = "visits"
    else:
        items = flow["periods"][0]["milestones"][0]["items"]
        if mutation == "missing":
            items.pop(1)
        else:
            items.append(copy.deepcopy(items[1]))
    write_source(source)
    _, result = investigate()
    a = next(u for u in units(result).values() if u["group"] == "A")
    assert a["gaps"]
    assert a["inequality"]["verdict"] == "UNKNOWN"
    assert a["balance"]["verdict"] == "UNKNOWN"


def test_empty_periods_are_accounted_for(case):
    source, _, _ = case
    source["studies"][0]["flow"]["periods"] = []
    write_source(source)
    _, result = investigate()
    assert result["parents"][0]["units"] == []
    assert result["parents"][0]["gaps"]


@pytest.mark.parametrize("field", ["parents", "basis"])
def test_population_required_before_read_or_calculation(case, field):
    _, spec, calls = case
    del spec[field]
    write_spec(spec)
    Path("source.json").unlink()
    refused("population_required", "plan")
    assert not calls


def test_source_and_rule_drift_refuse_replay(case):
    source, spec, calls = case
    pin, result = investigate()
    evidence = result["evidence"]
    calls.clear()
    source["studies"][0]["flow"]["periods"][0]["milestones"][0]["items"][0]["count"] = "99"
    write_source(source)
    refused("reconciliation_mismatch", "verify", plan=pin, evidence=evidence)
    assert not calls
    spec["basis"] = "A changed declaration."
    write_spec(spec)
    refused("reconciliation_mismatch", "verify", plan=pin, evidence=evidence)
    assert not calls


def test_resealed_decision_is_refused_on_replay(case):
    pin, result = investigate()
    root = Path.cwd() / (".bettong-" + pin)
    evidence = reconcile._asset(root / result["evidence"], result["evidence"])
    evidence["parents"][0]["units"][0]["balance"]["difference"] = "4"
    forged = reconcile._save(root, evidence)
    refused("reconciliation_mismatch", "verify", plan=pin, evidence=forged)
    assert reconcile.run("verify", plan=pin, evidence=result["evidence"])["evidence"] == result["evidence"]


def test_rejected_checker_cannot_claim_a_proof(case, monkeypatch):
    monkeypatch.setattr(
        reconcile_balance, "check_lines", lambda command, seconds, questions: [False] * len(questions)
    )
    pin = reconcile.run("plan")["plan"]
    refused("reconciliation_unverified", "investigate", plan=pin)


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "extra"])
def test_declared_group_population_must_match_source(case, mutation):
    source, _, _ = case
    groups = source["studies"][0]["flow"]["groups"]
    if mutation == "missing":
        groups.pop()
    elif mutation == "duplicate":
        groups.append({"id": "A"})
    else:
        groups.append({"id": "C"})
    write_source(source)
    _, result = investigate()
    assert result["parents"][0]["gaps"]
    assert all(unit["inequality"]["verdict"] == "UNKNOWN" for unit in units(result).values())
    assert all(unit["balance"]["verdict"] == "UNKNOWN" for unit in units(result).values())


def test_extra_reason_group_is_not_silently_discarded(case):
    source, _, _ = case
    source["studies"][0]["flow"]["periods"][0]["reasons"][0]["items"].append(item("C", 9))
    write_source(source)
    _, result = investigate()
    parent = result["parents"][0]
    assert parent["gaps"] or any(unit["gaps"] for unit in parent["units"])


def test_invalid_period_retains_all_groups_and_later_period_is_independent(case):
    source, _, _ = case
    source["studies"][0]["flow"]["periods"] = [None, period()]
    write_source(source)
    _, result = investigate()
    by_key = units(result)
    first = ("studies", 0, "flow", "periods", 0)
    second = ("studies", 0, "flow", "periods", 1)
    for group in ("A", "B"):
        assert by_key[(first, group)]["inequality"]["verdict"] == "UNKNOWN"
        assert by_key[(first, group)]["balance"]["verdict"] == "UNKNOWN"
        assert by_key[(first, group)]["gaps"][0]["state"] == "null"
        assert by_key[(second, group)]["inequality"]["verdict"] == "SAT"
        assert by_key[(second, group)]["balance"]["verdict"] == "SAT"


def test_expanded_gap_budget_refuses_before_proof(case):
    source, spec, calls = case
    groups = [f"G{i}" for i in range(32)]
    spec["parents"][0]["groups"] = groups
    flow = source["studies"][0]["flow"]
    flow["groups"] = [{"id": group} for group in groups]
    flow["periods"][0]["milestones"][0]["items"] = [item(f"extra{i}", 1) for i in range(256)]
    write_spec(spec)
    write_source(source)
    pin = reconcile.run("plan")["plan"]
    refused("reconciliation_unverified", "investigate", plan=pin)
    assert not calls


def test_oversized_term_identity_is_unresolved(case):
    source, _, _ = case
    source["studies"][0]["flow"]["periods"][0]["reasons"][0]["id"] = "x" * 10000
    write_source(source)
    _, result = investigate()
    for unit in units(result).values():
        assert unit["inequality"]["verdict"] == "SAT"
        assert unit["balance"]["verdict"] == "UNKNOWN"
        assert any(g["reason"] == "term_identity" for g in unit["gaps"])


def test_nested_profile_refuses_directory_verification(case):
    with pytest.raises(BettongError) as error:
        reconcile_balance.run(
            "verify",
            plan="a" * 64,
            evidence="b" * 64,
            details=False,
            checkpoint_only=False,
            resume=None,
            retry=None,
            directory="old",
        )
    assert error.value.code == "reconciliation_invalid"


@pytest.mark.parametrize("kind", ["unit", "milestone"])
def test_numeric_tokens_do_not_match_text_selectors(case, kind):
    source, spec, calls = case
    flow = source["studies"][0]["flow"]
    if kind == "unit":
        flow["units"] = 1
        spec["mapping"]["unit_value"] = "1"
    else:
        flow["periods"][0]["milestones"][0]["kind"] = 1
        spec["mapping"]["start"] = "1"
    write_source(source)
    write_spec(spec)
    _, result = investigate()
    assert result["verdicts"] == {"UNKNOWN": 4}
    assert not calls


def test_distinct_nested_source_states_and_duplicate_locations(case):
    source, _, _ = case
    repeated = period()
    repeated["milestones"].append(repeated["milestones"][0])
    source["studies"][0]["flow"]["periods"] = [
        {},
        {"milestones": None, "reasons": None},
        {"milestones": [], "reasons": []},
        repeated,
    ]
    write_source(source)
    _, result = investigate()
    rows = result["parents"][0]["units"][::2]
    for field in ("milestones_state", "terms_state"):
        assert [row[field] for row in rows] == ["missing", "null", "empty", "present"]
    assert [loc[-1] for loc in rows[3]["gaps"][0]["occurrences"]] == [0, 2]


def test_checker_overrun_rejects_result_before_next_relation(case, monkeypatch):
    from types import SimpleNamespace

    now = [0.0]
    calls = []

    def slow_check(command, seconds, questions):
        calls.append(seconds)
        now[0] += 121
        return [True] * len(questions)

    monkeypatch.setattr(reconcile_balance, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr("bettong.reconcile_rules.time", reconcile_balance.time)
    monkeypatch.setattr(reconcile_balance, "check_lines", slow_check)
    refused("budget_exceeded", "investigate", plan=reconcile.run("plan")["plan"])
    assert calls == [60]


@pytest.mark.parametrize(
    "a,b",
    [("milestones", "terms"), ("groups", "periods"), ("term_id", "term_items"), ("unit_field", "groups")],
)
def test_overlapping_sibling_fields_are_refused_before_planning(case, a, b):
    _, spec, calls = case
    spec["mapping"][a] = spec["mapping"][b]
    write_spec(spec)
    refused("reconciliation_invalid", "plan")
    assert not calls


@pytest.fixture
def grouped(case):
    source, spec, calls = case
    Path("first.json").write_text(json.dumps(source["studies"][0]))
    second = copy.deepcopy(source["studies"][0])
    second["flow"]["periods"][0] = period(a=(10, 7, 2))
    Path("second.json").write_text(json.dumps(second))
    spec["source"] = ["first.json", "second.json"]
    spec["parents"] = [{"path": [i], "groups": ["A", "B"]} for i in range(2)]
    write_spec(spec)
    return spec, calls


def test_grouped_sources_compact_details_certificates_and_replay(grouped):
    pin, result = investigate()
    by_key = units(result)
    assert set(by_key) == {((i, "flow", "periods", 0), group) for i in (0, 1) for group in ("A", "B")}
    assert by_key[((0, "flow", "periods", 0), "A")]["balance"]["verdict"] == "SAT"
    assert by_key[((1, "flow", "periods", 0), "A")]["balance"]["difference"] == "-1"
    for unit in by_key.values():
        assert set(unit) == {"group", "locator", "gaps", "inequality", "balance"}
        for name in ("inequality", "balance"):
            assert {"verdict", "difference", "proof"} <= unit[name].keys()
            assert "questions" not in unit[name]
    root = Path.cwd() / (".bettong-" + pin)
    evidence = reconcile._asset(root / result["evidence"], result["evidence"])
    for parent in evidence["parents"]:
        for unit in parent["units"]:
            assert unit["inequality"]["questions"] and unit["balance"]["questions"]
    replay = reconcile.run("verify", plan=pin, evidence=result["evidence"], details=True)
    assert units(replay) == by_key


def test_grouped_source_order_and_bytes_bound_to_plan(grouped):
    spec, calls = grouped
    pin, result = investigate()
    spec["source"].reverse()
    write_spec(spec)
    refused("reconciliation_mismatch", "verify", plan=pin, evidence=result["evidence"])
    assert reconcile.run("plan")["plan"] != pin
    spec["source"].reverse()
    write_spec(spec)
    Path("second.json").write_text(Path("second.json").read_text() + " ")
    calls.clear()
    refused("reconciliation_mismatch", "verify", plan=pin, evidence=result["evidence"])
    assert not calls


@pytest.mark.parametrize(
    "sources",
    [
        [],
        ["first.json", "FIRST.JSON"],
        [str(Path("..") / "bad.json")],
        ["first.json", "missing.json"],
        ["first.json"] * 33,
    ],
)
def test_grouped_invalid_source_roster_refused(grouped, sources):
    spec, calls = grouped
    spec["source"] = sources
    write_spec(spec)
    refused("reconciliation_invalid", "plan")
    assert not calls


@pytest.mark.parametrize("paths", [[[0]], [[0], [2]], [[0, "flow"], [1]], [[1]]])
def test_grouped_incomplete_population_refused(grouped, paths):
    spec, calls = grouped
    spec["parents"] = [{"path": path, "groups": ["A", "B"]} for path in paths]
    write_spec(spec)
    refused("population_required", "plan")
    assert not calls


def test_grouped_combined_bytes_budget(grouped):
    _, calls = grouped
    Path("first.json").write_bytes(b" " * (1 << 20) + b"{}")
    Path("second.json").write_bytes(b" " * (1 << 20) + b"{}")
    refused("budget_exceeded", "plan")
    assert not calls


def test_grouped_duplicate_parent_is_invalid(grouped):
    spec, calls = grouped
    spec["parents"] = [{"path": [0], "groups": ["A", "B"]}] * 2
    write_spec(spec)
    refused("reconciliation_invalid", "plan")
    assert not calls


def test_grouped_malformed_json_is_invalid(grouped):
    _, calls = grouped
    Path("second.json").write_text("{invalid}")
    refused("reconciliation_invalid", "plan")
    assert not calls


def test_single_file_array_uses_ordinal_and_compact_details(grouped):
    spec, _ = grouped
    spec["source"] = ["first.json"]
    spec["parents"] = spec["parents"][:1]
    write_spec(spec)
    _, result = investigate()
    assert set(units(result)) == {((0, "flow", "periods", 0), "A"), ((0, "flow", "periods", 0), "B")}
    assert all(
        set(unit) == {"group", "locator", "gaps", "inequality", "balance"} for unit in units(result).values()
    )


def test_explicit_document_roster_for_batch(grouped):
    from bettong.reconcile_suite import investigate_verified

    spec, calls = grouped
    spec["document_groups"] = spec.pop("parents")[0]["groups"]
    Path("reconcile.json").write_text(json.dumps(spec))
    pin = reconcile.run("plan")["plan"]
    result = investigate_verified(pin, True)
    assert result["parents"] and len(calls) == 2 and calls[0] == calls[1]
    assert result["proof"]["verified"] > 0
    spec["parents"] = []
    Path("reconcile.json").write_text(json.dumps(spec))
    refused("reconciliation_invalid", "plan")


def test_private_report_retains_exact_terms_and_positions(case):
    from bettong.reconcile_handoff import finding, freeze
    from bettong.reconcile_suite import investigate_verified

    pin = freeze(False)["plan"]
    response = investigate_verified(pin, True, handoff=True)
    assert response["findings"] == 2
    unit = finding(pin, response["evidence"], "0")["finding"]
    assert unit["group"] == "A"
    assert unit["start"][0]["locator"][-2:] == [1, "count"]
    assert unit["balance"]["difference"] == "0"
    assert "milestones" in Path(response["report"]["path"]).read_text()


@pytest.mark.parametrize(
    "part,index,position", [("milestones", 0, 1), ("milestones", 1, 0), ("reasons", 0, 1)]
)
@pytest.mark.parametrize("invalid", [None, 42, "boxes", "absent"])
def test_scoped_item_units_pause_before_calculation(case, part, index, position, invalid):
    from bettong.reconcile_suite import investigate_verified

    source, spec, calls = case
    spec["mapping"].update(item_unit_field="measure", item_unit_value="crates")
    p = source["studies"][0]["flow"]["periods"][0]
    for row in p["milestones"] + p["reasons"]:
        for entry in row["items"]:
            entry["measure"] = "crates"
    write_source(source)
    write_spec(spec)
    pin = reconcile.run("plan")["plan"]
    target = p[part][index]["items"][position]
    assert target["group"] == "A"
    if invalid == "absent":
        del target["measure"]
    else:
        target["measure"] = invalid
    write_source(source)
    refused("reconciliation_mismatch", "investigate", plan=pin)
    assert not calls
    new = reconcile.run("plan")["plan"]
    data = investigate_verified(new, True, handoff=True)
    a, b = data["parents"][0]["units"]
    assert a["inequality"][0] == ("SAT" if part == "reasons" else "UNKNOWN")
    assert a["balance"] == ["UNKNOWN", None]
    assert a["gaps"][0]["locator"][-5:] == [part, index, "items", position, "measure"]
    assert b["balance"][0] == b["inequality"][0] == "SAT"
    assert data["proof"]["verified"] == (3 if part == "reasons" else 2)


@pytest.mark.parametrize(
    "fields",
    [
        {"item_unit_field": "units"},
        {"item_unit_value": "kg"},
        {"item_unit_field": "count", "item_unit_value": "kg"},
    ],
)
def test_unit_roles_must_be_complete_and_distinct(case, fields):
    _, spec, _ = case
    spec["mapping"].update(fields)
    write_spec(spec)
    refused("reconciliation_invalid", "plan")


def test_batch_summary_keeps_operands_and_addresses_original_findings(grouped):
    from bettong.reconcile_handoff import finding
    from bettong.reconcile_suite import investigate_verified

    pin = reconcile.run("plan")["plan"]
    result = investigate_verified(pin, False, handoff=True, summary=True)
    entry = next(row for row in result["preview"] if row.get("group") == "A" and row["locator"][0] == 1)
    assert entry["start"] == ["10"] and entry["end"] == ["7"]
    assert [row[1] for row in entry["terms"]] == ["2"]
    assert entry["end+terms-start"] == ["UNSAT", "-1"]
    full = finding(pin, result["evidence"], str(entry["index"]))["finding"]
    assert full["terms"][0]["value"] == "2" and full["terms"][0]["locator"][0] == 1
    assert full["locator"] == entry["locator"]
    assert "questions" not in full["balance"]
    assert result["omitted_entries"] == 0


def test_handoff_cannot_use_an_unbound_batch_asset(grouped, monkeypatch):
    from bettong.reconcile_handoff import record, with_operands

    pin, result = investigate()
    fresh = reconcile.run("verify", plan=pin, evidence=result["evidence"], details=True)
    binding = record(pin)
    actual_asset = reconcile._asset

    def changed(*args):
        asset = actual_asset(*args)
        asset["parents"][0]["units"][0]["group"] = "swapped"
        return asset

    monkeypatch.setattr(reconcile, "_asset", changed)
    with pytest.raises(BettongError):
        with_operands(binding, fresh)


def test_multi_batch_handoff_budget_excludes_sealed_certificates(grouped, monkeypatch):
    from bettong.canonical import canonical_json_bytes
    from bettong.reconcile_handoff import record, with_operands

    spec, _ = grouped
    jobs = []
    for name in ("alpha", "beta", "gamma"):
        folder = Path(name)
        folder.mkdir()
        for source in spec["source"]:
            (folder / source).write_bytes(Path(source).read_bytes())
        jobs.append({"dir": name, "spec": spec})
    write_spec({"profile": "suite", "jobs": jobs})
    pin, result = investigate()
    fresh = reconcile.run("verify", plan=pin, evidence=result["evidence"], details=True)
    bindings = record(pin)
    actual = with_operands(bindings, fresh)
    projected = sum(len(canonical_json_bytes(job)) for job in actual["jobs"])
    largest = 0
    full = 0
    for desc, job in zip(jobs, fresh["jobs"], strict=True):
        folder = Path.cwd() / desc["dir"] / (".bettong-" + job["plan"]) / job["evidence"]
        asset = reconcile._asset(folder, job["evidence"])
        largest = max(largest, len(canonical_json_bytes(asset)))
        full += len(canonical_json_bytes(job | {"parents": asset["parents"]}))
    limit = max(largest, projected)
    assert full > limit
    monkeypatch.setattr(reconcile, "_MAX_ASSET", limit)
    assert with_operands(bindings, fresh) == actual
    for job in actual["jobs"]:
        unit = job["parents"][0]["units"][0]
        assert unit["start"] and unit["terms"]
        assert "questions" not in unit["balance"] and "decision" not in unit["inequality"]


def test_scalar_suite_projects_before_budget_for_verified_finding(case, monkeypatch):
    from bettong.canonical import canonical_json_bytes
    from bettong.reconcile_handoff import finding
    from bettong.reconcile_suite import investigate_verified

    _, spec, _ = case
    jobs = []
    for name in ("alpha", "beta", "gamma"):
        folder = Path(name)
        folder.mkdir()
        (folder / spec["source"]).write_bytes(Path(spec["source"]).read_bytes())
        jobs.append({"dir": name, "spec": spec})
    write_spec({"profile": "suite", "jobs": jobs})
    pin, result = investigate()
    options = {"plan": pin, "evidence": result["evidence"], "details": True}
    full = reconcile.run("verify", **options)
    compact = reconcile.run("verify", **options, for_handoff=True)
    projected = sum(len(canonical_json_bytes(job)) for job in compact["jobs"])
    largest = max(
        (
            Path.cwd()
            / d["dir"]
            / (".bettong-" + j["plan"])
            / j["evidence"]
            / "assets"
            / (j["evidence"] + ".json")
        )
        .stat()
        .st_size
        for d, j in zip(jobs, full["jobs"], strict=True)
    )
    limit = max(largest, projected)
    assert limit < sum(len(canonical_json_bytes(job)) for job in full["jobs"])
    assert full["jobs"][0]["parents"][0]["units"][0]["balance"]["questions"]
    monkeypatch.setattr(reconcile, "_MAX_ASSET", limit)
    refused("budget_exceeded", "verify", **options)
    brief = investigate_verified(pin, True)
    assert brief["mode"] == "replayed" and len(brief["jobs"]) == 3
    assert brief["jobs"][0]["parents"][0]["units"][0]["balance"] == ["SAT", "0"]
    selected = finding(pin, result["evidence"], "0")["finding"]
    assert "questions" not in selected["balance"] and selected["start"] and selected["terms"]


@pytest.mark.parametrize("identity", ["", " ", "\t", "\u00a0", " \u2003 ", "withdrawn", " withdrawn "])
def test_term_identity_is_nonblank_distinct_and_exact(case, identity):
    from bettong.reconcile_crossbalance import check
    from bettong.reconcile_suite import investigate_verified

    source, _, _ = case
    periods = source["studies"][0]["flow"]["periods"]
    periods[0]["reasons"].append({"id": identity, "items": [item("A", 0), item("B", 0)]})
    periods.append(period())
    write_source(source)
    bindings = []
    pin = reconcile.run("plan", bindings=bindings)["plan"]
    data = investigate_verified(pin, False, handoff=True, summary=True)
    valid = identity == " withdrawn "
    assert data["verified"] == (8 if valid else 6)
    assert data["local_crosscheck"] == "matched" and data["independent_review"] == "pending"
    replay = reconcile.run("verify", plan=pin, evidence=data["evidence"], details=True)
    check(Path.cwd(), bindings[-1], replay)
    for (loc, _), unit in units(replay).items():
        assert unit["inequality"]["verdict"] == "SAT"
        if loc[-1] == 1 or valid:
            assert unit["balance"]["verdict"] == "SAT" and not unit["gaps"]
            if loc[-1] == 0:
                assert [term["id"] for term in unit["terms"]] == ["withdrawn", identity]
        else:
            assert [g["reason"] for g in unit["gaps"]] == ["term_identity"]
            assert unit["balance"]["verdict"] == "UNKNOWN"
            assert unit["balance"]["proof"] == "inapplicable"
            assert not unit["balance"].get("questions")
    forged = copy.deepcopy(replay)
    forged["parents"][0]["units"][0]["balance"]["verdict"] = "UNKNOWN" if valid else "SAT"
    with pytest.raises(ValueError):
        check(Path.cwd(), bindings[-1], forged)
