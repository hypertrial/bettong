"""The bounded first-edition judge preserves review coverage and independence."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from test_review_selection import contract, record

from bettong import findings
from bettong.canonical import digest_of
from bettong.errors import BettongError
from bettong.review import select_entries


@pytest.fixture
def case():
    policy = contract()
    population = [record(i, reason="fits_wider", late=True, gap=True) for i in range(101)]
    entries = select_entries(policy, iter(population))
    assert any(e["group"] == 101 for e in entries)
    units = {e["unit"] for e in entries if e["unit"] is not None}
    selected = [r for r in population if r["subject"]["ref"] in units]
    assert len(selected) < len(population)
    assets = {digest_of(entries): entries}
    events = []

    def add(session, targets, kind="rule-holds", answer=None):
        items = [{"entry": e["entry"], "finding": kind, "target": deepcopy(e)} for e in targets]
        if answer is not None:
            for item in items:
                item["answers"] = answer
        key = digest_of(items)
        assets[key] = items
        event = {
            "hash": digest_of([session, len(events)]),
            "phase": "review_contradictions",
            "status": "ok",
            "actor": {"role": "falsifier", "session_id": session},
            "inputs": {"review": digest_of(entries)},
            "outputs": {"findings": key},
        }
        events.append(event)
        return digest_of([event["hash"], items[0]])

    return SimpleNamespace(
        contract=policy,
        population=population,
        entries=entries,
        selected=selected,
        assets=assets,
        events=events,
        add=add,
        store=SimpleNamespace(get_asset=assets.__getitem__),
    )


def judge(case, *, records=None, entries=None, actor="attester"):
    return findings.judge_first_hourly(
        case.store,
        case.events,
        case.contract,
        iter(case.selected if records is None else records),
        case.entries if entries is None else entries,
        actor=actor,
    )


def test_complete_overlapping_groups_match_full_population_judgment(case):
    case.add("reviewer", case.entries)
    expected = findings.judge(
        case.store,
        case.events,
        case.contract,
        iter(case.population),
        case.entries,
        restricted=False,
        actor="attester",
    )
    assert judge(case) == expected
    assert expected["counts"]["rule-holds"] == len(case.entries)


@pytest.mark.parametrize("votes", [0, 1, 2])
def test_adverse_ruling_needs_two_other_sessions(case, votes):
    target = case.entries[0]
    adverse = case.add("adverse", [target], "source-changed")
    case.add("coverage", case.entries)
    for n in range(votes):
        case.add(f"answer-{n}", [target], answer=adverse)
    if votes < 2:
        with pytest.raises(BettongError) as error:
            judge(case)
        assert error.value.code == "contradiction_in_doubt"
    else:
        assert judge(case) == findings.judge(
            case.store,
            case.events,
            case.contract,
            iter(case.population),
            case.entries,
            restricted=False,
            actor="attester",
        )


def test_two_answers_from_same_session_do_not_clear(case):
    target = case.entries[0]
    adverse = case.add("adverse", [target], "undecided")
    case.add("coverage", case.entries)
    case.add("answer", [target], answer=adverse)
    case.add("answer", [target], answer=adverse)
    with pytest.raises(BettongError) as error:
        judge(case)
    assert error.value.code == "contradiction_in_doubt"


def test_incomplete_review_coverage_blocks(case):
    case.add("reviewer", case.entries[:-1])
    with pytest.raises(BettongError) as error:
        judge(case)
    assert error.value.code == "contradictions_unreviewed"


@pytest.mark.parametrize("fault", ["missing", "duplicate", "changed", "unselected"])
def test_records_must_match_every_selected_individual_once(case, fault):
    case.add("reviewer", case.entries)
    records = deepcopy(case.selected)
    if fault == "missing":
        records.pop()
    elif fault == "duplicate":
        records.append(deepcopy(records[0]))
    elif fault == "changed":
        records[0]["rows"]["tank"][0]["values"]["total"] = "9.00"
    else:
        selected = {r["subject"]["ref"] for r in records}
        records.append(next(r for r in case.population if r["subject"]["ref"] not in selected))
    with pytest.raises(BettongError) as error:
        judge(case, records=records)
    assert error.value.code == "findings_missing"


def test_reviewer_cannot_attest(case):
    case.add("reviewer", case.entries)
    with pytest.raises(BettongError) as error:
        judge(case, actor="reviewer")
    assert error.value.code == "same_session"


@pytest.mark.parametrize(
    "fault", ["prior_selection", "duplicate_entry", "changed_entry", "correction", "rule"]
)
def test_stale_selection_and_unsupported_history_fail_closed(case, fault):
    case.add("reviewer", case.entries)
    entries = deepcopy(case.entries)
    if fault == "prior_selection":
        case.events[0]["inputs"]["review"] = "stale"
    elif fault == "duplicate_entry":
        entries.append(deepcopy(entries[0]))
    elif fault == "changed_entry":
        entries[0]["bases"] = ["changed"]
    elif fault == "correction":
        case.contract["replaces"] = [{"finding": "older"}]
    else:
        case.events.append({"status": "ok", "phase": "record_finding"})
    with pytest.raises(BettongError) as error:
        judge(case, entries=entries)
    assert error.value.code == "findings_missing"
