"""Correction review requires new coverage and preserves relevant prior rulings."""

from copy import deepcopy

import pytest
import test_stream_findings as base

from bettong import findings
from bettong.contracts import contract_content_sha256
from bettong.errors import BettongError
from bettong.review import row_hash

case = base.case


def setup_history(case, *, adverse=False):
    target = next(e for e in case.entries if e["unit"] is not None)
    answer = case.add("original-reviewer", [target], "undecided" if adverse else "rule-holds")
    terminal = {
        "seq": len(case.events) + 1,
        "hash": "transition",
        "phase": "check_population",
        "status": "ok",
        "inputs": {"contract": contract_content_sha256(case.contract)},
        "outputs": {"stream_transition": "transition-digest"},
        "actor": {"role": "operator", "session_id": "operator"},
    }
    case.events.append(terminal)
    rec = next(r for r in case.population if r["subject"]["ref"] == target["unit"])
    return target, answer, terminal, {target["unit"]: row_hash(rec)}


def adjudicate(case, terminal, rows, *, actor="attester", records=None, entries=None):
    return findings.judge_corrected_hourly(
        case.store,
        case.events,
        case.contract,
        case.selected if records is None else records,
        case.entries if entries is None else entries,
        actor=actor,
        terminal=terminal,
        historical_rows=rows,
    )


def refused(code, case, terminal, rows, **kwargs):
    with pytest.raises(BettongError) as exc:
        adjudicate(case, terminal, rows, **kwargs)
    assert exc.value.code == code


def test_prior_coverage_never_substitutes_for_corrected_review(case):
    _, _, terminal, rows = setup_history(case)
    refused("contradictions_unreviewed", case, terminal, rows)
    case.add("corrected-reviewer", case.entries)
    result = adjudicate(case, terminal, rows)
    assert result["current"]["counts"]["rule-holds"] == len(case.entries)
    assert result["counts"]["rule-holds"] == len(case.entries) + 1


@pytest.mark.parametrize("votes", [0, 1, 2])
def test_adverse_history_requires_two_distinct_answers(case, votes):
    target, answer, terminal, rows = setup_history(case, adverse=True)
    case.add("corrected-reviewer", case.entries)
    for i in range(votes):
        case.add(f"answer-{i}", [target], answer=answer)
    if votes < 2:
        refused("contradiction_in_doubt", case, terminal, rows)
    else:
        result = adjudicate(case, terminal, rows)
        assert any(x["finding"] == "undecided" and x["cleared"] for x in result["history"])


def test_former_contradiction_still_matters_when_absent_from_current_selection(case):
    target, _, terminal, rows = setup_history(case, adverse=True)
    # The previously reviewed unit is now SAT and has no selected individual entries.
    entries = [e for e in case.entries if e["unit"] != target["unit"]]
    records = [r for r in case.selected if r["subject"]["ref"] != target["unit"]]
    case.add("corrected-reviewer", entries)
    # Fixture review events must bind the current rebuilt selection.
    from bettong.canonical import digest_of

    event = case.events[-1]
    event["inputs"]["review"] = digest_of(entries)
    case.assets[digest_of(entries)] = entries
    refused("contradiction_in_doubt", case, terminal, rows, records=records, entries=entries)
    refused("findings_missing", case, terminal, {}, records=records, entries=entries)


@pytest.mark.parametrize(
    "fault", ["phase", "hash", "contract", "transition", "missing-row", "extra-row", "row-mismatch"]
)
def test_terminal_and_historical_identity_fail_closed(case, fault):
    target, _, terminal, rows = setup_history(case)
    case.add("corrected-reviewer", case.entries)
    supplied = deepcopy(terminal)
    if fault == "phase":
        terminal["phase"] = "qualify_investigation"
    elif fault == "hash":
        supplied["hash"] = "wrong"
    elif fault == "contract":
        terminal["inputs"]["contract"] = "wrong"
    elif fault == "transition":
        terminal["outputs"].clear()
    elif fault == "missing-row":
        rows.clear()
    elif fault == "extra-row":
        rows["unknown"] = "x"
    else:
        rows[target["unit"]] = "wrong"
    refused("findings_missing", case, supplied, rows)


def test_prior_reviewer_cannot_attest_correction(case):
    _, _, terminal, rows = setup_history(case)
    case.add("corrected-reviewer", case.entries)
    refused("same_session", case, terminal, rows, actor="original-reviewer")


def test_duplicate_votes_from_one_session_do_not_clear_prior_finding(case):
    target, answer, terminal, rows = setup_history(case, adverse=True)
    case.add("corrected-reviewer", case.entries)
    case.add("answer", [target], answer=answer)
    case.add("answer", [target], answer=answer)
    refused("contradiction_in_doubt", case, terminal, rows)


def test_current_reviewer_cannot_attest_correction(case):
    _, _, terminal, rows = setup_history(case)
    case.add("corrected-reviewer", case.entries)
    refused("same_session", case, terminal, rows, actor="corrected-reviewer")
