"""Adversarial checks for independently pinned population reviews."""

import hashlib
from dataclasses import asdict

import pytest

from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import BettongError
from bettong.ledger import Actor
from bettong.population import Projection, Search
from bettong.population_review import check_review

OPERATOR = Actor("operator", "operator-agent", "operator-session")
VERIFIER = Actor("verifier", "verifier-agent", "verifier-session")
REVIEWER = Actor("falsifier", "reviewer-agent", "reviewer-session")
SPEC = Search("a" * 64, Projection("b" * 64, 40, 2), Projection("c" * 64, 80, 4), 2, (0,), 1000)
HEAD = "d" * 64
LABELS = ("inventory", "coverage", "decoding", "coordinates", "findings", "controls")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def counts(rows):
    return dict(
        projection_rows=rows,
        raw_total=rows + 1,
        retained=rows,
        excluded=1,
        unexplained=0,
        exclusion_reasons={"incomplete": 1},
    )


@pytest.fixture
def case():
    coverage = dict(
        schema="bettong.population.coverage/2",
        targets=counts(2),
        candidates=counts(4),
        documented_gaps=["one documented gap"],
    )
    evidence = {label: label.encode() for label in LABELS}
    evidence["coverage"] = canonical_json_bytes(coverage)
    record = dict(
        schema="bettong.population.review/1",
        investigation="widget-study",
        candidate_head=HEAD,
        contract=digest_of({"schema": "bettong.population/1", **asdict(SPEC)}),
        provenance=SPEC.provenance,
        targets=asdict(SPEC.targets),
        candidates=asdict(SPEC.candidates),
        reviewer=REVIEWER.to_dict(),
        decision="PASS",
        evidence={name: sha(data) for name, data in evidence.items()},
    )
    return record, evidence, coverage


def invoke(case, *, raw=None, trusted=None, **kwargs):
    record, evidence, _ = case
    raw = canonical_json_bytes(record) if raw is None else raw
    args = dict(
        spec=SPEC,
        investigation="widget-study",
        candidate_head=HEAD,
        operator=OPERATOR,
        verifier=VERIFIER,
        reviewer=REVIEWER,
        evidence=evidence,
    )
    args.update(kwargs)
    return check_review(raw, sha(raw) if trusted is None else trusted, **args)


def refused(case, **kwargs):
    with pytest.raises(BettongError) as exc:
        invoke(case, **kwargs)
    assert exc.value.code == "population_invalid"


def set_coverage(case):
    record, evidence, coverage = case
    evidence["coverage"] = canonical_json_bytes(coverage)
    record["evidence"]["coverage"] = sha(evidence["coverage"])


def test_valid_review_returns_external_trusted_digest(case):
    raw = canonical_json_bytes(case[0])
    assert invoke(case, raw=raw, trusted=sha(raw)) == sha(raw)


@pytest.mark.parametrize("trusted", ["0" * 64, "A" * 64, "a" * 63, "", None, 123])
def test_invalid_or_wrong_trusted_pin(case, trusted):
    if trusted is None:
        with pytest.raises(BettongError) as exc:
            check_review(
                b"{}",
                None,
                spec=SPEC,
                investigation="widget-study",
                candidate_head=HEAD,
                operator=OPERATOR,
                verifier=VERIFIER,
                reviewer=REVIEWER,
                evidence=case[1],
            )
        assert exc.value.code == "population_invalid"
    else:
        refused(case, trusted=trusted)


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema", "bettong.population.review/2"),
        ("investigation", "other"),
        ("candidate_head", "e" * 64),
        ("contract", "f" * 64),
        ("provenance", "f" * 64),
        ("decision", "FAIL"),
        ("decision", True),
        ("targets", {}),
        ("candidates", []),
        ("reviewer", {"role": "falsifier", "agent_id": "other", "session_id": "reviewer-session"}),
    ],
)
def test_resigned_review_rejects_substituted_bindings(case, field, value):
    case[0][field] = value
    refused(case)


@pytest.mark.parametrize(
    "field",
    [
        "schema",
        "investigation",
        "candidate_head",
        "contract",
        "provenance",
        "targets",
        "candidates",
        "reviewer",
        "decision",
        "evidence",
    ],
)
def test_required_record_fields_cannot_be_omitted(case, field):
    del case[0][field]
    refused(case)


def test_extra_record_field_and_noncanonical_or_duplicate_json_are_refused(case):
    case[0]["extra"] = 1
    refused(case)
    refused(case, raw=b'{ "schema": "bettong.population.review/1" }')
    refused(case, raw=b'{"schema":1,"schema":2}')
    refused(case, raw=b"[]")


@pytest.mark.parametrize("label", LABELS)
def test_missing_or_changed_evidence_is_refused(case, label):
    data = case[1].pop(label)
    refused(case)
    case[1][label] = data + b"x"
    refused(case)
    case[1][label] = b""
    case[0]["evidence"][label] = sha(b"")
    refused(case)


@pytest.mark.parametrize("value", [None, [], "digest", True, 0])
def test_bad_evidence_map_types(case, value):
    refused(case, evidence=value)


def test_extra_or_nonbytes_evidence_and_unexpected_pin(case):
    case[1]["extra"] = b"x"
    refused(case)
    del case[1]["extra"]
    case[1]["inventory"] = bytearray(b"inventory")
    refused(case)
    case[1]["inventory"] = b"inventory"
    case[0]["evidence"]["inventory"] = "A" * 64
    refused(case)


@pytest.mark.parametrize(
    "actor,role",
    [
        (Actor("operator", "operator-agent", "operator-session"), "verifier"),
        (Actor("verifier", "operator-agent", "fresh"), "verifier"),
        (Actor("verifier", "fresh", "operator-session"), "verifier"),
        (Actor("falsifier", "verifier-agent", "fresh"), "reviewer"),
        (Actor("falsifier", "fresh", "verifier-session"), "reviewer"),
        (Actor("falsifier", "bad\nagent", "fresh"), "reviewer"),
    ],
)
def test_actor_role_and_independence(case, actor, role):
    refused(case, **{role: actor})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"investigation": "other"},
        {"investigation": ""},
        {"candidate_head": "e" * 64},
        {"candidate_head": "bad"},
        {"spec": None},
        {"reviewer": None},
    ],
)
def test_wrong_external_context(case, kwargs):
    refused(case, **kwargs)


@pytest.mark.parametrize("population", ["targets", "candidates"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("projection_rows", 0),
        ("retained", 0),
        ("raw_total", 0),
        ("excluded", -1),
        ("unexplained", 1),
        ("raw_total", True),
        ("retained", "2"),
        ("excluded", 2**63),
    ],
)
def test_coverage_arithmetic_and_types(case, population, field, value):
    case[2][population][field] = value
    set_coverage(case)
    refused(case)


@pytest.mark.parametrize("gaps", [[""], ["same", "same"], [1], "gap", ["bad\ntext"]])
def test_documented_gaps_must_be_unique_nonempty_strings(case, gaps):
    case[2]["documented_gaps"] = gaps
    set_coverage(case)
    refused(case)


def test_bare_recount_is_not_a_review(case):
    raw = canonical_json_bytes(case[2])
    refused(case, raw=raw)


def test_coverage_cannot_change_between_hash_and_validation(case):
    record, evidence, _ = case
    invalid = b"not valid coverage"
    record["evidence"]["coverage"] = sha(invalid)

    class ChangingEvidence(dict):
        def __init__(self, original):
            super().__init__(original)
            self.lookups = 0

        def __getitem__(self, key):
            if key == "coverage":
                self.lookups += 1
                if self.lookups == 1:
                    return invalid
            return super().__getitem__(key)

    refused(case, evidence=ChangingEvidence(evidence))


@pytest.mark.parametrize("gap", [" ", "   "])
def test_whitespace_only_documented_gap_is_refused(case, gap):
    case[2]["documented_gaps"] = [gap]
    set_coverage(case)
    refused(case)


@pytest.mark.parametrize(
    "actor",
    [
        Actor("falsifier", " ", "reviewer-session"),
        Actor("falsifier", "reviewer-agent", "   "),
    ],
)
def test_whitespace_only_actor_identity_is_refused(case, actor):
    case[0]["reviewer"] = actor.to_dict()
    refused(case, reviewer=actor)


@pytest.mark.parametrize("population", ["targets", "candidates"])
@pytest.mark.parametrize(
    "reasons",
    [
        {},
        {"incomplete": 2},
        {"incomplete": True},
        {"incomplete": 0},
        {"incomplete": -1},
        {"incomplete": 2**63},
        {"": 1},
        {"   ": 1},
        {"bad\nname": 1},
        {"x" * 257: 1},
        {"incomplete": "1"},
        [],
        None,
    ],
)
def test_exclusion_reasons_fail_closed(case, population, reasons):
    case[2][population]["exclusion_reasons"] = reasons
    set_coverage(case)
    refused(case)


def test_exclusion_reasons_are_required_even_for_zero(case):
    counts_ = case[2]["targets"]
    counts_["raw_total"] = counts_["retained"]
    counts_["excluded"] = 0
    del counts_["exclusion_reasons"]
    set_coverage(case)
    refused(case)


def test_zero_exclusions_and_empty_reasons_are_valid(case):
    for population in ("targets", "candidates"):
        counts_ = case[2][population]
        counts_["raw_total"] = counts_["retained"]
        counts_["excluded"] = 0
        counts_["exclusion_reasons"] = {}
    set_coverage(case)
    assert invoke(case) == sha(canonical_json_bytes(case[0]))


@pytest.mark.parametrize("number,valid", [(1024, True), (1025, False)])
def test_exclusion_reason_count_boundary(case, number, valid):
    counts_ = case[2]["targets"]
    counts_["excluded"] = number
    counts_["raw_total"] = counts_["retained"] + number
    counts_["exclusion_reasons"] = {f"reason-{i}": 1 for i in range(number)}
    set_coverage(case)
    if valid:
        assert invoke(case) == sha(canonical_json_bytes(case[0]))
    else:
        refused(case)


def test_rejects_legacy_coverage_even_with_current_categories(case):
    case[2]["schema"] = "bettong.population.coverage/1"
    set_coverage(case)
    refused(case)
