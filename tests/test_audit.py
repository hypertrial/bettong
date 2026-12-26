"""Audit reports: recounts from evidence packs, build_audit, the coverage gate and headline replication.

Expected values are written out by hand, not taken from audit.py.
Evidence records are the synthetic instance builder, sealed with seal_record. Assertions use error codes only.
"""

import copy
import random
from collections.abc import Callable
from typing import Any

import pytest
from instances import DIGEST_B, contract, evidence, with_value, without

from bettong import audit
from bettong.canonical import seal_record
from bettong.contracts import contract_content_sha256
from bettong.errors import BettongError
from bettong.evidence import checked_packs

MADE_BY = {
    "package": "bettong",
    "version": "2.0.0",
    "git_revision": "synthetic-revision",
    "actor": {"role": "operator", "agent_id": "agent-operator", "session_id": "session-operator-1"},
}
FRAME = {"kind": "confirmation", "window": "synthetic window"}
COUNT_NAMES = (
    "expected",
    "processed",
    "compatible",
    "contradictory",
    "inconclusive",
    "unavailable",
    "missing",
    "blocked",
)
BUCKET_OF = {
    "SAT": "compatible",
    "UNSAT": "contradictory",
    "UNKNOWN": "inconclusive",
    "TIMEOUT": "inconclusive",
    "UNAVAILABLE": "unavailable",
    "ERROR": "blocked",
}
BUCKETS = ("compatible", "contradictory", "inconclusive", "unavailable", "blocked")
CLAIM = "count"  # the claim of the instance contract and of the instance evidence


def pairs(*units: str) -> list[tuple[str, str]]:
    return [(CLAIM, unit) for unit in units]


REFS = pairs("u1", "u2", "u3")
BASE_VERDICTS = {"u1": "SAT", "u2": "UNSAT", "u3": "UNKNOWN"}  # two of three decided: coverage 2/3


def refused(code: str, call: Callable[[], object]) -> None:
    with pytest.raises(BettongError) as caught:
        call()
    assert caught.value.code == code


def contract_at(minimum: str) -> dict[str, Any]:
    return with_value(contract(), ["promotion", "min_coverage"], minimum)


def sealed(unit: str, verdict: Any, contract_hash: str) -> dict[str, Any]:
    record = without(evidence(), ["digest"])
    record = with_value(record, ["subject", "ref"], unit)
    record = with_value(record, ["verdict"], verdict)
    record = with_value(record, ["contract", "content_sha256"], contract_hash)
    return seal_record(record)


def records(doc: dict[str, Any], verdicts: dict[str, Any]) -> list[dict[str, Any]]:
    digest = contract_content_sha256(doc)
    return [sealed(unit, verdict, digest) for unit, verdict in sorted(verdicts.items())]


def packs(doc: dict[str, Any], verdicts: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """The evidence of one claim as one pack, or none."""
    return [records(doc, verdicts)] if verdicts else []


def assemble(
    doc: dict[str, Any],
    evidence_packs: list[list[dict[str, Any]]],
    refs: list[tuple[str, str]],
    frame: dict[str, Any] = FRAME,
    inputs: dict[str, str] | None = None,
) -> dict[str, Any]:
    return audit.build_audit(
        contract=doc,
        frame=frame,
        evidence=evidence_packs,
        expected_refs=refs,
        inputs={"feed": DIGEST_B} if inputs is None else inputs,
        made_by=MADE_BY,
    )


def build(
    doc: dict[str, Any], verdicts: dict[str, str], refs: list[tuple[str, str]] = REFS
) -> dict[str, Any]:
    return assemble(doc, packs(doc, verdicts), refs)


def check(
    report: dict[str, Any],
    doc: dict[str, Any],
    refs: list[tuple[str, str]] = REFS,
    verdicts: dict[str, str] | None = None,
) -> None:
    """check_coverage with the evidence that report was built from, made again."""
    made_under = contract_at("2/3")
    made_under = doc if report["contract_content_sha256"] == contract_content_sha256(doc) else made_under
    audit.check_coverage(
        report, doc, packs(made_under, BASE_VERDICTS if verdicts is None else verdicts), refs
    )


def recounted(
    evidence_packs: list[list[dict[str, Any]]], refs: list[tuple[str, str]] = REFS
) -> dict[str, int]:
    doc = contract_at("2/3")
    return audit.recount_frame(doc, checked_packs(evidence_packs, contract=doc), refs)[CLAIM]


@pytest.fixture
def base() -> tuple[dict[str, Any], dict[str, Any]]:
    """Contract with minimum 2/3 and its audit: one compatible, one contradictory, one inconclusive unit."""
    doc = contract_at("2/3")
    return doc, build(doc, BASE_VERDICTS)


# tally


@pytest.mark.parametrize(("verdict", "bucket"), BUCKET_OF.items())
def test_each_verdict_counts_once_in_its_bucket(verdict: str, bucket: str) -> None:
    counts = recounted(packs(contract_at("2/3"), {"u1": verdict}))
    want = dict.fromkeys(COUNT_NAMES, 0) | {"expected": 3, "processed": 1, "missing": 2, bucket: 1}
    want["check"] = "lab"
    assert counts == want


def test_a_recount_reports_units_without_a_record_as_missing() -> None:
    frame = pairs(*(f"u{i}" for i in range(5)))
    counts = recounted(packs(contract_at("2/3"), {"u0": "SAT", "u4": "UNSAT"}), frame)
    assert (counts["expected"], counts["processed"], counts["missing"]) == (5, 2, 3)


def test_category_sum_invariant_over_seeded_mixes() -> None:
    rng = random.Random(20261225)
    doc = contract_at("2/3")
    for _ in range(100):
        frame = pairs(*(f"u{i}" for i in range(rng.randint(0, 12))))
        verdicts = {
            unit: rng.choice(list(BUCKET_OF)) for _, unit in rng.sample(frame, rng.randint(0, len(frame)))
        }
        counts = recounted(packs(doc, verdicts), frame)
        assert counts["expected"] == len(frame)
        assert counts["processed"] == len(verdicts)
        assert counts["missing"] == len(frame) - len(verdicts)
        assert counts["expected"] == sum(counts[name] for name in BUCKETS) + counts["missing"]
        for bucket in BUCKETS:
            assert counts[bucket] == sum(BUCKET_OF[verdict] == bucket for verdict in verdicts.values())


def test_a_recount_refuses_duplicates_and_records_outside_the_frame() -> None:
    doc = contract_at("2/3")
    (first,) = records(doc, {"u1": "SAT"})
    refused("duplicate_unit", lambda: recounted([[first, first]]))
    refused("duplicate_unit", lambda: recounted([[first], [first]]))
    refused("duplicate_unit", lambda: recounted([], pairs("u1", "u1")))
    refused("out_of_frame", lambda: recounted(packs(doc, {"u9": "SAT"})))
    refused("evidence_mismatch", lambda: recounted([records(doc, {"u2": "SAT"}), [first]]))
    refused("evidence_mismatch", lambda: recounted([records(doc, {"u1": "SAT", "u2": "SAT"})[::-1]]))
    refused("evidence_mismatch", lambda: recounted([[]]))


@pytest.mark.parametrize("verdict", ["OK", "sat", "", None, 1, True])
def test_a_record_with_an_unknown_verdict_is_refused(verdict: Any) -> None:
    refused("schema_invalid", lambda: recounted(packs(contract_at("2/3"), {"u1": verdict})))


# build_audit


def test_packs_are_listed_and_the_frame_takes_the_expected_count() -> None:
    doc = contract_at("2/3")
    stale = {**FRAME, "expected": {CLAIM: 99}}
    report = assemble(
        doc,
        [records(doc, {"u1": "SAT"}), records(doc, {"u3": "UNSAT"})],
        pairs("u3", "u2", "u1"),
        frame=stale,
        inputs={},
    )
    assert [(item["claim_id"], item["first"], item["last"], item["records"]) for item in report["packs"]] == [
        (CLAIM, "u1", "u1", 1),
        (CLAIM, "u3", "u3", 1),
    ]
    assert report["frame"] == {**FRAME, "expected": {CLAIM: 3}}
    assert report["claims"] == {CLAIM: report["counts"] | {"check": "lab"}}
    assert report["counts"]["expected"] == 3
    assert report["contract_content_sha256"] == contract_content_sha256(doc)
    assert report["made_by"] == MADE_BY


@pytest.mark.parametrize(
    ("tamper", "code"),
    [
        pytest.param(lambda r: r.update(verdict="UNSAT"), "seal_mismatch", id="edited-after-sealing"),
        pytest.param(lambda r: r.pop("digest"), "schema_invalid", id="digest-removed"),
    ],
)
def test_broken_seal_is_refused(tamper: Callable[[dict[str, Any]], None], code: str) -> None:
    doc = contract_at("2/3")
    record = sealed("u1", "SAT", contract_content_sha256(doc))
    tamper(record)
    refused(code, lambda: assemble(doc, [[record]], pairs("u1"), inputs={}))


def test_resealed_population_forgery_is_refused_not_counted() -> None:
    doc = contract_at("2/3")
    forged = without(sealed("u1", "UNKNOWN", contract_content_sha256(doc)), ["digest"])
    forged["subclaims"].append({"id": "population", "verdict": "UNKNOWN", "detail": "expected 2, observed 1"})
    forged["verdict"] = "SAT"
    refused(
        "evidence_inconsistent",
        lambda: assemble(doc, [[seal_record(forged)]], pairs("u1"), inputs={}),
    )


def test_record_missing_fields_is_refused_not_a_crash() -> None:
    doc = contract_at("2/3")
    partial = seal_record({"contract": {"content_sha256": contract_content_sha256(doc)}})
    refused("schema_invalid", lambda: assemble(doc, [[partial]], pairs("u1"), inputs={}))


def test_evidence_from_another_contract_is_refused() -> None:
    doc = contract_at("2/3")
    other = with_value(doc, ["question"], "A different question?")
    record = sealed("u1", "SAT", contract_content_sha256(other))
    refused("contract_mismatch", lambda: assemble(doc, [[record]], pairs("u1"), inputs={}))


@pytest.mark.parametrize(
    ("verdicts", "refs", "code"),
    [
        pytest.param({"u1": "SAT", "u2": "SAT"}, pairs("u1"), "out_of_frame", id="unit-outside-frame"),
        pytest.param({"u1": "SAT"}, pairs("u1", "u1"), "duplicate_unit", id="repeated-expected-unit"),
        pytest.param({"u1": "OK"}, pairs("u1"), "schema_invalid", id="unknown-verdict"),
        pytest.param({"u1": "SAT"}, [("other", "u1")], "out_of_frame", id="claim-outside-contract"),
    ],
)
def test_frame_and_verdict_failures_pass_through(
    verdicts: dict[str, str], refs: list[tuple[str, str]], code: str
) -> None:
    doc = contract_at("2/3")
    refused(code, lambda: build(doc, verdicts, refs))


def test_frame_kind_outside_the_schema_is_refused() -> None:
    doc = contract_at("2/3")
    refused(
        "schema_invalid",
        lambda: assemble(doc, packs(doc, {"u1": "SAT"}), pairs("u1"), frame={**FRAME, "kind": "bogus"}),
    )


def test_each_contract_mode_has_its_own_frame_kind() -> None:
    assert audit.FRAME_KIND == {
        "exploratory": "discovery",
        "frozen": "confirmation",
        "prospective": "prospective",
    }


def test_build_audit_does_not_mutate_its_arguments() -> None:
    doc = contract_at("2/3")
    evidence_packs = packs(doc, {"u1": "SAT", "u2": "UNSAT"})
    inputs = {"feed": DIGEST_B}
    frozen = copy.deepcopy((doc, FRAME, evidence_packs, inputs, MADE_BY))
    report = assemble(doc, evidence_packs, pairs("u1", "u2"), inputs=inputs)
    assert (doc, FRAME, evidence_packs, inputs, MADE_BY) == frozen
    report["inputs"]["feed"] = "f" * 64
    assert inputs == {"feed": DIGEST_B}


# check_coverage


def test_untouched_audit_passes(base: tuple[dict[str, Any], dict[str, Any]]) -> None:
    doc, report = base
    check(report, doc)


@pytest.mark.parametrize("name", COUNT_NAMES)
def test_each_altered_stored_count_is_caught(base: tuple[dict[str, Any], dict[str, Any]], name: str) -> None:
    doc, report = base
    tampered = copy.deepcopy(report)
    tampered["counts"][name] += 1
    refused("count_mismatch", lambda: check(tampered, doc))


@pytest.mark.parametrize("delta", [1, -1])
def test_altered_frame_expected_is_caught(base: tuple[dict[str, Any], dict[str, Any]], delta: int) -> None:
    doc, report = base
    tampered = copy.deepcopy(report)
    tampered["frame"]["expected"][CLAIM] += delta
    refused("count_mismatch", lambda: check(tampered, doc))


def test_inflated_counts_that_would_pass_the_gate_are_still_caught(
    base: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    doc, report = base
    tampered = copy.deepcopy(report)
    tampered["counts"].update(compatible=2, inconclusive=0)  # 3/3 would pass; the records say 2/3
    refused("count_mismatch", lambda: check(tampered, doc))


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"claim_id": "other"}, id="claim"),
        pytest.param({"first": "u0"}, id="first"),
        pytest.param({"last": "u9"}, id="last"),
        pytest.param({"records": 4}, id="records"),
        pytest.param({"sha256": "a" * 64}, id="sha256"),
    ],
)
def test_a_pack_entry_that_lies_is_refused(
    base: tuple[dict[str, Any], dict[str, Any]], change: dict[str, Any]
) -> None:
    doc, report = base
    tampered = copy.deepcopy(report)
    tampered["packs"][0].update(change)
    refused("evidence_mismatch", lambda: check(tampered, doc))


def test_a_pack_listed_twice_or_not_at_all_is_refused(
    base: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    doc, report = base
    twice = {**report, "packs": report["packs"] * 2}
    refused("evidence_mismatch", lambda: check(twice, doc))
    refused("evidence_mismatch", lambda: check({**report, "packs": []}, doc))
    refused("evidence_mismatch", lambda: check(report, doc, verdicts={}))


def test_changed_records_are_not_those_the_audit_lists(
    base: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    doc, report = base
    refused("evidence_mismatch", lambda: check(report, doc, verdicts=BASE_VERDICTS | {"u3": "UNSAT"}))


def test_a_record_outside_the_frame_is_refused(base: tuple[dict[str, Any], dict[str, Any]]) -> None:
    doc, report = base
    refused("out_of_frame", lambda: check(report, doc, pairs("u1", "u2")))


def test_frame_larger_than_the_audit_is_a_count_mismatch(base: tuple[dict[str, Any], dict[str, Any]]) -> None:
    doc, report = base
    refused("count_mismatch", lambda: check(report, doc, pairs("u1", "u2", "u3", "u4")))


def test_repeated_expected_unit_is_refused(base: tuple[dict[str, Any], dict[str, Any]]) -> None:
    doc, report = base
    refused("duplicate_unit", lambda: check(report, doc, pairs("u1", "u1", "u2", "u3")))


def test_gap_lowers_coverage_below_the_minimum() -> None:
    one = {"u1": "SAT"}  # u2 and u3 have no record: coverage 1/3
    exact, above = contract_at("1/3"), contract_at("34/100")
    check(build(exact, one), exact, verdicts=one)
    refused("claim_coverage_below_minimum", lambda: check(build(above, one), above, verdicts=one))


def test_audit_checked_under_another_contract_is_refused(
    base: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    doc, report = base
    other = with_value(doc, ["question"], "A different question?")
    refused("contract_mismatch", lambda: check(report, other))


def test_lowering_the_minimum_after_the_audit_is_refused(base: tuple[dict[str, Any], dict[str, Any]]) -> None:
    doc, report = base
    lowered = with_value(doc, ["promotion", "min_coverage"], "0")
    refused("contract_mismatch", lambda: check(report, lowered))


def test_tampered_contract_hash_in_the_audit_is_refused(base: tuple[dict[str, Any], dict[str, Any]]) -> None:
    doc, report = base
    tampered = copy.deepcopy(report)
    tampered["contract_content_sha256"] = "f" * 64
    refused(
        "contract_mismatch",
        lambda: audit.check_coverage(tampered, doc, packs(doc, BASE_VERDICTS), REFS),
    )


@pytest.mark.parametrize(
    ("minimum", "passes"),
    [
        pytest.param("2/3", True, id="exactly-at"),
        pytest.param("4/6", True, id="exactly-at-unreduced"),
        pytest.param("65/100", True, id="just-below"),
        pytest.param("67/100", False, id="just-above"),
        # 2/3 minus 3.3e-21: a float comparison agrees with exact arithmetic here
        pytest.param("66666666666666666666/100000000000000000000", True, id="just-below-by-tiny-margin"),
        # 2/3 plus 3.3e-21: both sides round to the same float, so a float comparison wrongly passes
        pytest.param("66666666666666666667/100000000000000000000", False, id="just-above-by-tiny-margin"),
    ],
)
def test_minimum_is_compared_exactly(minimum: str, passes: bool) -> None:
    doc = contract_at(minimum)
    report = build(doc, BASE_VERDICTS)
    frozen = frozen_at(minimum, max_inconclusive=1)
    assert failed(build(frozen, BASE_VERDICTS), frozen) == (
        [] if passes else ["claim_coverage_below_minimum"]
    )
    if passes:
        check(report, doc)
    else:
        refused("claim_coverage_below_minimum", lambda: check(report, doc))


@pytest.mark.parametrize(
    ("verdict", "counts"),
    [
        pytest.param("SAT", True, id="compatible"),
        pytest.param("UNSAT", True, id="contradictory"),
        pytest.param("UNAVAILABLE", False, id="unavailable"),
        pytest.param("UNKNOWN", False, id="unknown"),
        pytest.param("TIMEOUT", False, id="timeout"),
        pytest.param("ERROR", False, id="error"),
    ],
)
def test_only_compatible_and_contradictory_units_count(verdict: str, counts: bool) -> None:
    for minimum, passes in (("2/3", True), ("67/100", counts), ("1", counts)):
        doc = contract_at(minimum)
        verdicts = {"u1": "SAT", "u2": "UNSAT", "u3": verdict}
        report = build(doc, verdicts)
        if passes:
            check(report, doc, verdicts=verdicts)
        else:
            refused(
                "claim_coverage_below_minimum",
                lambda d=doc, r=report, v=verdicts: check(r, d, verdicts=v),
            )


def test_contradictions_never_lower_coverage() -> None:
    doc = contract_at("1")
    verdicts = {"u1": "UNSAT", "u2": "UNSAT", "u3": "UNSAT"}
    check(build(doc, verdicts), doc, verdicts=verdicts)


def test_unavailable_unit_lowers_coverage_below_a_full_minimum() -> None:
    doc = contract_at("1")
    verdicts = {"u1": "SAT", "u2": "UNSAT", "u3": "UNAVAILABLE"}
    report = build(doc, verdicts)
    refused("claim_coverage_below_minimum", lambda: check(report, doc, verdicts=verdicts))


def test_empty_frame_with_a_positive_minimum_is_refused() -> None:
    doc = contract_at("2/3")
    report = build(doc, {}, refs=[])
    refused("claim_coverage_below_minimum", lambda: check(report, doc, [], verdicts={}))


# check_headline


def test_matching_headline_passes(base: tuple[dict[str, Any], dict[str, Any]]) -> None:
    claims = base[1]["claims"]
    audit.check_headline(claims, {CLAIM: {"expected": 3, "compatible": 1, "contradictory": 1}})
    counted = {name: claims[CLAIM][name] for name in audit.COUNT_NAMES}
    audit.check_headline(claims, {CLAIM: {**counted, "processed": 3}})


@pytest.mark.parametrize(
    "independent",
    [
        pytest.param({"expected": 4, "compatible": 1, "contradictory": 1}, id="expected-differs"),
        pytest.param({"expected": 3, "compatible": 2, "contradictory": 1}, id="compatible-differs"),
        pytest.param({"expected": 3, "compatible": 1, "contradictory": 0}, id="contradictory-differs"),
        pytest.param({"expected": 3, "compatible": 1}, id="contradictory-missing"),
        pytest.param({"compatible": 1, "contradictory": 1}, id="expected-missing"),
        pytest.param({"expected": 3, "contradictory": 1}, id="compatible-missing"),
        pytest.param({"expected": 3, "compatible": 1, "contradictory": 1, "bogus": 0}, id="unknown-key"),
        pytest.param({"expected": 3, "compatible": True, "contradictory": 1}, id="bool-equal-to-count"),
        pytest.param({"expected": 3.0, "compatible": 1, "contradictory": 1}, id="float-equal-to-count"),
        pytest.param({"expected": 3, "compatible": 1, "contradictory": 1, "blocked": False}, id="bool-zero"),
        pytest.param({"expected": 3, "compatible": 1, "contradictory": 1, "inconclusive": "1"}, id="string"),
    ],
)
def test_headline_mismatch_is_refused(
    base: tuple[dict[str, Any], dict[str, Any]], independent: dict[str, Any]
) -> None:
    refused("replication_mismatch", lambda: audit.check_headline(base[1]["claims"], {CLAIM: independent}))


@pytest.mark.parametrize(
    "independent",
    [
        pytest.param({}, id="claim-missing"),
        pytest.param({CLAIM: 3}, id="counts-not-a-mapping"),
        pytest.param({"expected": 3, "compatible": 1, "contradictory": 1}, id="totals-without-claims"),
        pytest.param(
            {CLAIM: {"expected": 3, "compatible": 1, "contradictory": 1}, "hunter2": {}}, id="extra"
        ),
    ],
)
def test_a_recount_of_other_claims_is_refused(
    base: tuple[dict[str, Any], dict[str, Any]], independent: dict[str, Any]
) -> None:
    with pytest.raises(BettongError) as caught:
        audit.check_headline(base[1]["claims"], independent)
    assert caught.value.code == "replication_mismatch"
    assert "hunter2" not in str(vars(caught.value))


def test_a_headline_refusal_does_not_quote_unknown_names(base: tuple[dict[str, Any], dict[str, Any]]) -> None:
    counts = {"expected": 3, "compatible": 2, "contradictory": 1, "hunter2": 0}
    with pytest.raises(BettongError) as caught:
        audit.check_headline(base[1]["claims"], {CLAIM: counts})
    assert f"{CLAIM}.compatible" in caught.value.message
    assert "hunter2" not in str(vars(caught.value))


# audit_failures


def frozen_at(minimum: str, max_inconclusive: int = 0) -> dict[str, Any]:
    document = with_value(contract_at(minimum), ["promotion", "max_inconclusive"], max_inconclusive)
    document["mode"] = "frozen"  # FRAME is the frame of a frozen contract
    return {**document, "content_sha256": contract_content_sha256(document)}


def failed(report: dict[str, Any], doc: dict[str, Any], verdicts: dict[str, str] | None = None) -> list[str]:
    evidence_packs = packs(doc, BASE_VERDICTS if verdicts is None else verdicts)
    before = copy.deepcopy((report, doc, evidence_packs))
    failures = audit.audit_failures(report, doc, evidence_packs)
    assert (report, doc, evidence_packs) == before
    assert all(set(failure) == {"code", "next_action"} and failure["next_action"] for failure in failures)
    return sorted(failure["code"] for failure in failures)


@pytest.mark.parametrize(
    ("minimum", "verdicts", "refs", "codes"),
    [
        ("2/3", {"u1": "SAT", "u2": "UNSAT", "u3": "UNAVAILABLE"}, REFS, []),
        ("1", {"u1": "UNSAT", "u2": "UNSAT", "u3": "UNSAT"}, REFS, []),
        ("2/3", {"u1": "SAT", "u2": "SAT"}, REFS, ["missing_units"]),
        ("2/3", {"u1": "SAT", "u2": "SAT", "u3": "ERROR"}, REFS, ["blocked_units"]),
        ("2/3", {"u1": "SAT", "u2": "SAT", "u3": "TIMEOUT"}, REFS, ["inconclusive_overrun"]),
        ("1", {"u1": "SAT", "u2": "SAT", "u3": "UNAVAILABLE"}, REFS, ["claim_coverage_below_minimum"]),
        ("0", {}, [], ["claim_coverage_below_minimum", "missing_units"]),
        (
            "1",
            {"u1": "ERROR", "u2": "UNKNOWN"},
            REFS,
            ["blocked_units", "claim_coverage_below_minimum", "inconclusive_overrun", "missing_units"],
        ),
    ],
)
def test_every_failed_gate_is_listed(
    minimum: str, verdicts: dict[str, str], refs: list[tuple[str, str]], codes: list[str]
) -> None:
    doc = frozen_at(minimum)
    assert failed(build(doc, verdicts, refs), doc, verdicts) == codes


def test_inconclusive_units_are_allowed_up_to_the_maximum() -> None:
    for allowed, codes in ((1, []), (0, ["inconclusive_overrun"])):
        doc = frozen_at("2/3", allowed)
        assert failed(build(doc, BASE_VERDICTS), doc) == codes


@pytest.mark.parametrize(
    ("path", "value", "codes"),
    [
        (["counts", "compatible"], 2, ["count_mismatch"]),
        (["counts", "blocked"], 1, ["count_mismatch"]),  # the stored counts are never what is judged
        (["frame", "expected", CLAIM], 2, ["count_mismatch"]),
        (["claims", CLAIM, "compatible"], 2, ["count_mismatch"]),
        (["packs", 0, "claim_id"], "extra", ["evidence_mismatch"]),
        (
            ["frame", "expected", CLAIM],
            10**5000,
            ["claim_coverage_below_minimum", "count_mismatch", "missing_units"],
        ),
        (["frame", "kind"], "discovery", ["contract_mismatch"]),
        (["investigation"], "other-widgets", ["contract_mismatch"]),
        (["contract_content_sha256"], DIGEST_B, ["contract_mismatch"]),
        (["packs", 0, "records"], 2, ["evidence_mismatch"]),
    ],
    ids=lambda value: str(value)[:40] if not isinstance(value, int) else "number",
)
def test_an_edited_audit_is_recounted_and_never_raises(
    path: list[str | int], value: Any, codes: list[str]
) -> None:
    doc = frozen_at("2/3", 1)
    assert failed(with_value(build(doc, BASE_VERDICTS), path, value), doc) == codes


def test_a_frame_shrunk_to_hide_a_record_does_not_pass() -> None:
    doc = frozen_at("2/3", 1)
    report = with_value(build(doc, BASE_VERDICTS), ["frame", "expected", CLAIM], 2)
    assert "count_mismatch" in failed(with_value(report, ["counts", "expected"], 2), doc)
