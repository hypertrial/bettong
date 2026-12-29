import copy
import json
from pathlib import Path

import pytest
from test_reconcile_balance import SPEC, period
from test_reconcile_balance import case as case

from bettong.canonical import digest_of, sha256_hex
from bettong.reconcile_crossbalance import check


@pytest.fixture
def example(tmp_path):
    source = {"studies": [{"flow": {"groups": [{"id": "A"}, {"id": "B"}], "periods": [period()]}}]}
    raw = json.dumps(source).encode()
    (tmp_path / "source.json").write_bytes(raw)
    binding = {"spec": copy.deepcopy(SPEC), "source": sha256_hex(raw)}
    entries = []
    for group in ("A", "B"):
        loc = ["studies", 0, "flow", "periods", 0]
        entries.append(
            {
                "locator": loc,
                "group": group,
                "gaps": [],
                "inequality": {
                    "verdict": "SAT",
                    "proof": "accepted",
                    "difference": "-3" if group == "A" else "-2",
                },
                "balance": {"verdict": "SAT", "proof": "accepted", "difference": "0"},
            }
        )
    result = {
        "mode": "replayed",
        "plan": digest_of(binding),
        "independent_review": "pending",
        "qualification": "pending",
        "parents": [{"locator": ["studies", 0, "flow"], "gaps": [], "units": entries}],
    }
    return tmp_path, source, binding, result


def test_reconstruction_and_mutations(example):
    folder, source, binding, result = example
    check(folder, binding, result)
    for mutate in (
        lambda r: r["parents"][0]["units"].pop(),
        lambda r: r["parents"][0]["units"][0].update(group="B"),
        lambda r: r["parents"][0]["units"][0]["balance"].update(difference="1"),
        lambda r: r["parents"][0]["units"][0]["inequality"].update(verdict="UNSAT"),
        lambda r: r.update(independent_review="accepted"),
    ):
        changed = copy.deepcopy(result)
        mutate(changed)
        with pytest.raises(ValueError, match="reconstruction failed"):
            check(folder, binding, changed)
    (folder / "source.json").write_text("{}")
    with pytest.raises(ValueError):
        check(folder, binding, result)


def test_gap_does_not_permit_decisive_outcome(example):
    folder, source, binding, result = example
    source["studies"][0]["flow"]["periods"][0]["reasons"][0]["items"].pop()
    raw = json.dumps(source).encode()
    (folder / "source.json").write_bytes(raw)
    binding["source"] = sha256_hex(raw)
    result["plan"] = digest_of(binding)
    with pytest.raises(ValueError):
        check(folder, binding, result)
    result["parents"][0]["units"][0]["gaps"] = [{"reason": "item_cardinality"}]
    result["parents"][0]["units"][0]["balance"] = {
        "verdict": "UNKNOWN",
        "proof": "inapplicable",
        "difference": None,
    }
    check(folder, binding, result)


def test_actual_fresh_replay(case):
    from bettong import reconcile

    bindings = []
    plan = reconcile.run("plan", bindings=bindings)
    observed = reconcile.run("investigate", plan=plan["plan"], details=True)
    replay = reconcile.run("verify", plan=plan["plan"], evidence=observed["evidence"], details=True)
    check(Path.cwd(), bindings[-1], replay)


def test_batch_replay_and_gap(case):
    from bettong import reconcile

    source, spec, _ = case
    Path("other.json").write_text(json.dumps(source))
    spec["source"] = ["source.json", "other.json"]
    spec["parents"] = [{"path": [i, "studies", 0], "groups": ["A", "B"]} for i in range(2)]
    # Batch declarations require one parent per document; each document carries the flow root.
    for name in spec["source"]:
        Path(name).write_text(json.dumps(source["studies"][0]))
    spec["parents"] = [{"path": [i], "groups": ["A", "B"]} for i in range(2)]
    Path("reconcile.json").write_text(json.dumps(spec))
    bindings = []
    plan = reconcile.run("plan", bindings=bindings)
    observed = reconcile.run("investigate", plan=plan["plan"], details=True)
    replay = reconcile.run("verify", plan=plan["plan"], evidence=observed["evidence"], details=True)
    check(Path.cwd(), bindings[-1], replay)
    replay["parents"][1]["units"].pop()
    with pytest.raises(ValueError):
        check(Path.cwd(), bindings[-1], replay)


def test_verdict_cannot_hide_eligible_check(example):
    folder, _, binding, result = example
    for relation in ("inequality", "balance"):
        for verdict in ("UNKNOWN", "INAPPLICABLE"):
            changed = copy.deepcopy(result)
            changed["parents"][0]["units"][0][relation] = {
                "verdict": verdict,
                "proof": "inapplicable",
                "difference": None,
            }
            with pytest.raises(ValueError):
                check(folder, binding, changed)


@pytest.mark.parametrize("terms", [None, [], "invalid"])
def test_term_states_are_preserved(case, terms):
    from bettong import reconcile

    source, _, _ = case
    p = source["studies"][0]["flow"]["periods"][0]
    if terms is None:
        del p["reasons"]
    else:
        p["reasons"] = terms
    Path("source.json").write_text(json.dumps(source))
    bindings = []
    plan = reconcile.run("plan", bindings=bindings)
    observed = reconcile.run("investigate", plan=plan["plan"], details=True)
    replay = reconcile.run("verify", plan=plan["plan"], evidence=observed["evidence"], details=True)
    check(Path.cwd(), bindings[-1], replay)
    verdict = "UNKNOWN" if terms == "invalid" else "INAPPLICABLE"
    assert all(unit["balance"]["verdict"] == verdict for unit in replay["parents"][0]["units"])
    replay["parents"][0]["units"][0]["balance"] = {"verdict": "SAT", "proof": "accepted", "difference": "0"}
    with pytest.raises(ValueError):
        check(Path.cwd(), bindings[-1], replay)


@pytest.mark.parametrize("field", ["group", "milestone", "value"])
def test_numeric_lexemes_are_not_string_identities_or_values(case, field):
    from bettong import reconcile

    source, spec, _ = case
    flow = source["studies"][0]["flow"]
    if field == "group":
        spec["parents"][0]["groups"][0] = "1"
        flow["groups"][0]["id"] = 1
        for milestone in flow["periods"][0]["milestones"]:
            for item in milestone["items"]:
                if item["group"] == "A":
                    item["group"] = "1"
        for item in flow["periods"][0]["reasons"][0]["items"]:
            if item["group"] == "A":
                item["group"] = "1"
    elif field == "milestone":
        spec["mapping"]["start"] = "1"
        flow["periods"][0]["milestones"][0]["kind"] = 1
    else:
        flow["periods"][0]["milestones"][0]["items"][1]["count"] = 10
    Path("source.json").write_text(json.dumps(source))
    Path("reconcile.json").write_text(json.dumps(spec))
    bindings = []
    plan = reconcile.run("plan", bindings=bindings)
    observed = reconcile.run("investigate", plan=plan["plan"], details=True)
    replay = reconcile.run("verify", plan=plan["plan"], evidence=observed["evidence"], details=True)
    check(Path.cwd(), bindings[-1], replay)
    first = replay["parents"][0]["units"][0]
    assert first["inequality"]["verdict"] == "UNKNOWN"
    first["inequality"] = {"verdict": "SAT", "proof": "accepted", "difference": "-3"}
    with pytest.raises(ValueError):
        check(Path.cwd(), bindings[-1], replay)
