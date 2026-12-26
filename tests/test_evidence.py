"""Evidence: sealing, offline replay, tampering, population mismatch, refusals and URL redaction.

Assertions use error codes only. The replays with
run_solver use the real Z3 and must fail, not skip, when it is missing.
"""

import copy
import json
import traceback
from collections.abc import Callable, Mapping
from copy import deepcopy
from typing import Any

import pytest
from instances import DIGEST_A, DIGEST_B, DIGEST_C, FEED_URL, contract, evidence, with_value, without

from bettong.canonical import canonical_json_bytes, loads_strict, seal_record, sha256_hex, verify_seal
from bettong.contracts import contract_content_sha256
from bettong.errors import BettongError, PreconditionError
from bettong.evidence import (
    build_checked_evidence,
    build_evidence,
    check_evidence,
    checked_packs,
    public_url,
    replay_evidence,
)
from bettong.solver import DECISIVE, FakeSolver, SolverResult, Verdict, run_solver

SECRET = "hunter2"
# Two records exist. Each payload asserts that the published count equals them.
COMPATIBLE = "(declare-const n Int)(assert (= n 2))(assert (= n (+ 1 1)))(check-sat)"
CONTRADICTORY = "(declare-const n Int)(assert (= n 3))(assert (= n (+ 1 1)))(check-sat)"
ADAPTER_KINDS = ["exact", "lean-input"]


def two_claims() -> dict[str, Any]:
    """Contract with a second claim, "mean"."""
    document = contract()
    document["claims"].append({**document["claims"][0], "id": "mean"})
    return document


def claim(**changes: Any) -> dict[str, Any]:
    return {
        "unit_ref": "widgets-day-1",
        "claim_id": "count",
        "verdict": "SAT",
        "recomputed": {"count": "2"},
        "subclaims": [{"id": "count", "verdict": "SAT", "detail": "two records"}],
        "assumptions": ["synthetic records"],
        "derivation": {"kind": "smtlib", "payload": COMPATIBLE},
        "population": {"expected": 2, "observed": 2},
        **changes,
    }


ROWS = {"published": [{"ref": "row 1", "source_sha256": DIGEST_B, "values": {"count": "2"}}]}


def arguments(**changes: Any) -> dict[str, Any]:
    return {
        "contract": two_claims(),
        "claim": claim(),
        "reported": {"count": "2"},
        "source": {"id": "feed", "url": FEED_URL, "sha256": DIGEST_B, "ref": "row 1"},
        "subject": {"ref": "widgets-day-1", "grain": {"day": "2026-01-01"}},
        "rows": deepcopy(ROWS),
        **changes,
    }


def build(**claim_changes: Any) -> dict[str, Any]:
    return build_evidence(**arguments(claim=claim(**claim_changes)))


def refusal(call: Callable[[], Any], code: str) -> BettongError:
    with pytest.raises(BettongError) as info:
        call()
    assert info.value.code == code
    return info.value


def assert_inconclusive(record: Mapping[str, Any], verdict: Verdict, **tools: Any) -> None:
    result = replay_evidence(record, **tools)
    assert (result.status, result.verdict) == ("inconclusive", verdict)
    assert result.verdict not in DECISIVE


def test_record_carries_the_claim_and_is_stamped_from_the_contract() -> None:
    document = with_value(two_claims(), ("version",), 3)
    document = with_value(document, ("mode",), "frozen")
    expected = {"count": {"unit": "SAT"}, "mean": {"unit": "SAT"}}
    document = with_value(document, ("regression", "expected"), expected)
    document["content_sha256"] = contract_content_sha256(document)
    record = build_evidence(**arguments(contract=document))
    assert verify_seal(record)
    assert record == {
        "schema": "bettong.evidence/6",
        "late": [],
        "dropped": [],
        "with_late": "SAT",
        "digest": record["digest"],
        "investigation": document["investigation"],
        "contract": {"version": 3, "content_sha256": document["content_sha256"]},
        "source": arguments()["source"],
        "subject": {"ref": "widgets-day-1", "grain": {"day": "2026-01-01", "claim_id": "count"}},
        **{key: value for key, value in claim().items() if key in evidence()},
        "reported": {"count": "2"},
        "derivation": {
            "kind": "smtlib",
            "payload": COMPATIBLE,
            "payload_ref": sha256_hex(COMPATIBLE.encode()),
        },
        "rows": ROWS,
    }
    document["question"] = "Altered after the freeze?"
    refusal(lambda: build_evidence(**arguments(contract=document)), "contract_drift")


@pytest.mark.parametrize(
    ("verdict", "payload"), [("SAT", COMPATIBLE), ("UNSAT", CONTRADICTORY)], ids=["SAT", "UNSAT"]
)
def test_sealed_record_replays_after_a_json_round_trip(verdict: str, payload: str) -> None:
    built = build(verdict=verdict, derivation={"kind": "smtlib", "payload": payload})
    record = loads_strict(canonical_json_bytes(built))
    fake = FakeSolver({payload: Verdict(verdict)})
    for solver in (fake, run_solver):
        result = replay_evidence(record, solver=solver, timeout_seconds=7)
        assert (result.status, result.verdict) == ("verified", verdict)
    assert fake.calls == [(payload, 7)]


def test_the_shared_evidence_fixture_replays() -> None:
    assert replay_evidence(evidence(), solver=run_solver).status == "verified"


@pytest.mark.parametrize("kind", ["smtlib", *ADAPTER_KINDS])
@pytest.mark.parametrize("derived", list(Verdict))
@pytest.mark.parametrize("recorded", list(Verdict))
def test_only_a_rederived_equal_decisive_verdict_verifies(
    recorded: Verdict, derived: Verdict, kind: str
) -> None:
    record = build(verdict=recorded.value, derivation={"kind": kind, "payload": COMPATIBLE})
    # Only the tool for the record's kind may be asked: the other one would give the recorded verdict.
    if kind == "smtlib":
        tools: dict[str, Any] = {"solver": FakeSolver([derived]), "adapter": lambda _: recorded}
    else:
        tools = {"solver": FakeSolver([recorded]), "adapter": lambda _: derived}
    if recorded not in DECISIVE:
        assert_inconclusive(record, recorded, **tools)
    elif derived not in DECISIVE:
        assert_inconclusive(record, derived, **tools)
    elif derived == recorded:
        assert replay_evidence(record, **tools).status == "verified"
    else:
        refusal(lambda: replay_evidence(record, **tools), "verdict_mismatch")


@pytest.mark.parametrize("kind", ["smtlib", *ADAPTER_KINDS])
def test_replay_without_the_needed_tool_is_unavailable(kind: str) -> None:
    record = build(derivation={"kind": kind, "payload": COMPATIBLE})
    solver = FakeSolver([Verdict.SAT])
    wrong_tool = {"adapter": lambda _: Verdict.SAT} if kind == "smtlib" else {"solver": solver}
    assert_inconclusive(record, Verdict.UNAVAILABLE)
    assert_inconclusive(record, Verdict.UNAVAILABLE, **wrong_tool)
    assert solver.calls == []
    refusal(lambda: replay_evidence(record, timeout_seconds=0), "invalid_timeout")


@pytest.mark.parametrize("answer", ["SAT", True, None])
def test_an_answer_that_is_no_verdict_verifies_nothing(answer: Any) -> None:
    exact = build(derivation={"kind": "exact", "payload": "1 + 1 = 2"})
    assert_inconclusive(exact, Verdict.ERROR, adapter=lambda _: answer)
    assert_inconclusive(build(), Verdict.ERROR, solver=lambda *_: SolverResult(answer))


def test_a_crashing_tool_is_an_error_and_its_message_is_withheld() -> None:
    def crash(*_: Any) -> Any:
        raise RuntimeError(SECRET)

    exact = build(derivation={"kind": "exact", "payload": "1 + 1 = 2"})
    cases: list[tuple[dict[str, Any], dict[str, Any]]] = [
        (exact, {"adapter": crash}),
        (build(), {"solver": crash}),
    ]
    for record, tools in cases:
        assert_inconclusive(record, Verdict.ERROR, **tools)
        assert SECRET not in replay_evidence(record, **tools).detail


def test_a_missing_solver_binary_fails_instead_of_skipping() -> None:
    def missing(*_: Any) -> Any:
        raise PreconditionError("no solver", code="solver_missing")

    refusal(lambda: replay_evidence(build(), solver=missing), "solver_missing")


ALTERATIONS: list[tuple[tuple[str | int, ...], Any]] = [
    (("digest",), DIGEST_A),
    (("investigation",), "other-demo"),
    (("contract", "version"), 2),
    (("contract", "content_sha256"), DIGEST_A),
    (("source", "sha256"), DIGEST_A),
    (("subject", "grain", "claim_id"), "mean"),
    (("reported", "count"), "3"),
    (("recomputed", "count"), None),
    (("verdict",), "UNSAT"),
    (("with_late",), "UNSAT"),
    (("late",), ["lab"]),
    (("dropped",), [DIGEST_A]),
    (("subclaims", 0, "verdict"), "UNSAT"),
    (("assumptions",), []),
    (("derivation", "payload"), CONTRADICTORY),
    (("rows",), {}),
]


def test_alterations_reach_every_field() -> None:
    assert {path[0] for path, _ in ALTERATIONS} == set(build()) - {"schema"}  # schema is a constant


@pytest.mark.parametrize(("path", "value"), ALTERATIONS, ids=lambda item: str(item)[:40])
def test_an_unsealed_alteration_is_refused_before_any_solver_call(
    path: tuple[str | int, ...], value: Any
) -> None:
    solver = FakeSolver([Verdict.SAT])
    altered = with_value(build(), path, value)
    refusal(lambda: replay_evidence(altered, solver=solver), "seal_mismatch")
    assert solver.calls == []


def _population_row(verdict: str) -> dict[str, str]:
    return {"id": "population", "verdict": verdict, "detail": ""}


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"derivation": {"payload": CONTRADICTORY}}, "payload_mismatch"),
        (
            {"derivation": {"payload": CONTRADICTORY, "payload_ref": sha256_hex(CONTRADICTORY.encode())}},
            "verdict_mismatch",
        ),
        ({"derivation": {"payload": "", "payload_ref": sha256_hex(b"")}}, "evidence_inconsistent"),
        ({"verdict": "UNSAT"}, "verdict_mismatch"),
        ({"subclaims": [_population_row("UNKNOWN")]}, "evidence_inconsistent"),
        ({"subclaims": [_population_row("SAT")]}, "evidence_inconsistent"),
        ({"subject": {"grain": {"day": "2026-01-01"}}}, "evidence_inconsistent"),
        ({"verdict": "UNKNOWN", "subject": {"grain": {}}}, "evidence_inconsistent"),
        ({"reported": {"count": 2}}, "schema_invalid"),
    ],
)
def test_a_resealed_forgery_is_refused(changes: dict[str, Any], code: str) -> None:
    record = build()
    for key, value in changes.items():
        record[key] = {**record[key], **value} if isinstance(value, dict) else value
    forged = seal_record(record)
    assert verify_seal(forged)
    refusal(lambda: replay_evidence(forged, solver=run_solver), code)


def test_the_adapter_gets_a_copy_of_the_whole_record() -> None:
    record = build(derivation={"kind": "exact", "payload": "1 + 1 = 2"})
    before = copy.deepcopy(record)
    seen: list[Any] = []

    def meddle(received: Any) -> Verdict:
        seen.append(copy.deepcopy(received))
        received["verdict"] = "UNSAT"
        received["subject"]["grain"].clear()
        received["subclaims"].clear()
        return Verdict.SAT

    assert replay_evidence(record, adapter=meddle).verdict == "SAT"
    assert seen == [before]
    assert record == before


@pytest.mark.parametrize(
    "extra",
    [
        {"derivation": {"kind": "smtlib", "payload": COMPATIBLE, "hunter2": ""}},
        {"derivation": {"kind": "smtlib", "payload": COMPATIBLE, "payload_ref": DIGEST_C}},
        {"subclaims": [{"id": "count", "verdict": "SAT", "detail": "", "hunter2": ""}]},
    ],
    ids=["derivation", "payload ref", "subclaim"],
)
def test_an_extra_key_is_refused_without_naming_it(extra: dict[str, Any]) -> None:
    error = refusal(lambda: build(**extra), "claim_invalid")
    assert "hunter2" not in str(error.to_dict()) and "payload_ref" not in str(error.to_dict())


@pytest.mark.parametrize("counts", [(41, 37), (37, 41), (41, 0), (0, 41)])
@pytest.mark.parametrize("verdict", list(Verdict))
def test_population_mismatch_decides_nothing_and_never_changes_no_data(
    verdict: Verdict, counts: tuple[int, int]
) -> None:
    expected, observed = counts
    record = build(verdict=verdict.value, population={"expected": expected, "observed": observed})
    kept = verdict.value if verdict in ("ERROR", "UNAVAILABLE") else "UNKNOWN"
    assert record["verdict"] == kept
    *others, row = record["subclaims"]
    assert others == claim()["subclaims"]
    assert (row["id"], row["verdict"]) == ("population", "UNKNOWN")
    assert row["detail"] == f"expected {expected}, observed {observed}"
    assert_inconclusive(record, Verdict(kept), solver=FakeSolver([Verdict.SAT]))


def test_an_empty_unit_can_be_recorded_as_unavailable() -> None:
    empty = {"expected": 0, "observed": 0}
    record = build(verdict="UNAVAILABLE", population=empty, derivation={"kind": "exact", "payload": ""})
    assert record["verdict"] == "UNAVAILABLE"
    assert record["subclaims"] == claim()["subclaims"]


@pytest.mark.parametrize(
    "changes",
    [
        {"verdict": "MAYBE"},
        {"claim_id": "median"},
        {"unit_ref": "widgets-day-2"},
        {"reported": {"count": "3"}},  # the published values are not the checker's to state
        {"tolerances_applied": ["exact"]},
        {"subclaims": [_population_row("SAT")]},
        {"derivation": {"kind": "smtlib", "payload": ""}},
        {"derivation": {"kind": "smtlib", "payload": " \n"}},
        {"derivation": {"kind": "smtlib"}},
        {"population": {"expected": 0, "observed": 0}},
        {"verdict": "UNSAT", "population": {"expected": 0, "observed": 0}},
        {"population": {"expected": -1, "observed": -1}},
        {"population": {"expected": True, "observed": True}},
        {"population": {"expected": 2.0, "observed": 2.0}},
        {"population": {"expected": "2", "observed": "2"}},
        {"population": {"expected": 2}},
        {"population": {"expected": 2, "observed": 2, "skipped": 0}},
        {"population": None},
    ],
    ids=str,
)
def test_an_unusable_claim_result_is_refused(changes: dict[str, Any]) -> None:
    refusal(lambda: build(**changes), "claim_invalid")


@pytest.mark.parametrize("field", list(claim()))
def test_every_claim_result_field_is_required(field: str) -> None:
    refusal(lambda: build_evidence(**arguments(claim=without(claim(), (field,)))), "claim_invalid")


CHECK_FORGERIES = [
    ({"derivation": {"payload": CONTRADICTORY}}, "payload_mismatch"),
    ({"derivation": {"payload": "", "payload_ref": sha256_hex(b"")}}, "evidence_inconsistent"),
    ({"subclaims": [_population_row("SAT")]}, "evidence_inconsistent"),
    ({"subclaims": [_population_row("UNKNOWN")]}, "evidence_inconsistent"),
    ({"subject": {"grain": {"day": "2026-01-01"}}}, "evidence_inconsistent"),
    ({"verdict": "UNKNOWN", "subject": {"grain": {}}}, "evidence_inconsistent"),
    ({"reported": {"count": 2}}, "schema_invalid"),
]


def test_check_evidence_accepts_sealed_records_of_every_kind() -> None:
    check_evidence(build())
    check_evidence(build(population={"expected": 2, "observed": 1}))  # UNKNOWN with its population row


@pytest.mark.parametrize(("changes", "code"), CHECK_FORGERIES)
def test_check_evidence_refuses_integrity_faults_without_deriving(changes: dict[str, Any], code: str) -> None:
    record = build()
    for key, value in changes.items():
        record[key] = {**record[key], **value} if isinstance(value, dict) else value
    forged = seal_record(record)
    refusal(lambda: check_evidence(forged), code)


def test_a_grain_may_repeat_the_claim_but_not_name_another() -> None:
    subject = {"ref": "widgets-day-1", "grain": {"claim_id": "count"}}
    assert build_evidence(**arguments(subject=subject))["subject"] == subject
    other = with_value(subject, ("grain", "claim_id"), "mean")
    refusal(lambda: build_evidence(**arguments(subject=other)), "claim_invalid")


@pytest.mark.parametrize(
    "url", [f"{FEED_URL}?token={SECRET}", f"{FEED_URL}#{SECRET}", f"{FEED_URL}?a=1#{SECRET}"]
)
def test_url_query_and_fragment_never_reach_the_record_or_an_error(url: str) -> None:
    source = {**arguments()["source"], "url": url}
    record = build_evidence(**arguments(source=source))
    assert record["source"]["url"] == FEED_URL
    assert SECRET not in json.dumps(record)
    broken = {**source, "sha256": "short"}
    error = refusal(lambda: build_evidence(**arguments(source=broken)), "schema_invalid")
    assert SECRET not in json.dumps(error.to_dict())


@pytest.mark.parametrize(
    ("url", "public"),
    [
        (FEED_URL, FEED_URL),
        ("https://feed.widgets.example", "https://feed.widgets.example"),
        (f"https://feed.widgets.example?{SECRET}", "https://feed.widgets.example"),
        (f"https://feed.widgets.example:443/a?b#{SECRET}", "https://feed.widgets.example:443/a"),
        ("local:feed_1.v-2", "local:feed_1.v-2"),
    ],
)
def test_public_url_accepts_https_and_local_labels(url: str, public: str) -> None:
    assert public_url(url) == public
    source = {**arguments()["source"], "url": url}
    assert build_evidence(**arguments(source=source))["source"]["url"] == public


BAD_AUTHORITIES = [
    f"user:{SECRET}@feed.example",
    f"{SECRET}@feed.example",
    f"user:{SECRET}%40feed.example",
    f"[{SECRET}]",  # urlsplit repeats this host in its own error
    f"feed.example:{SECRET}",
    "feed.example:",
    "feed.example:8443",
    "feed.example.",
    "feed..example",
    "feed .example",
    "192.0.2.1",
    "192.0.2.1:443",
    "[2001:db8::1]",
    "0xc0000201",
    "192.0.2.0x1",
    "",
]


@pytest.mark.parametrize(
    "url",
    [
        *[f"https://{authority}/{SECRET}" for authority in BAD_AUTHORITIES],
        f"https:\\\\user:{SECRET}@feed.example/",
        f"https:/user:{SECRET}@feed.example/",
        f"https:{'/' * 4}user:{SECRET}@feed.example/",
        f"user:{SECRET}@feed.example/records",
        f"//feed.example/{SECRET}",
        f"http://feed.example/{SECRET}",
        f" https://feed.example/{SECRET}",
        f"https://feed.example/{SECRET}\n",
        f"https://feed.example/a {SECRET}",
        f"https://feed.example/a?b {SECRET}",
        f"/data/{SECRET}",
        f"local:../{SECRET}",
        f"local:{SECRET}\n",
        f"local:{SECRET}?a",
        "local:",
        "",
        None,
    ],
)
def test_any_other_url_is_refused_without_repeating_it(url: Any) -> None:
    source = {**arguments()["source"], "url": url}
    for call in (lambda: public_url(url), lambda: build_evidence(**arguments(source=source))):
        error = refusal(call, "source_invalid")
        assert SECRET not in json.dumps(error.to_dict())
        assert SECRET not in "".join(traceback.format_exception(error))  # a chained error would repeat it


@pytest.mark.parametrize("source", [None, [], "feed", {}])
def test_a_source_that_is_no_mapping_or_has_no_url_is_refused(source: Any) -> None:
    refusal(lambda: build_evidence(**arguments(source=source)), "source_invalid")


@pytest.mark.parametrize("rows", [DIGEST_C, 5, [1]], ids=repr)
def test_rows_must_be_a_mapping(rows: Any) -> None:
    refusal(lambda: build_evidence(**arguments(rows=rows)), "claim_invalid")


def test_missing_values_stay_null_and_numbers_are_refused() -> None:
    values = {"count": None, "mean": "0"}
    record = build_evidence(**arguments(reported=values, claim=claim(recomputed=values)))
    assert record["reported"] == record["recomputed"] == values
    refusal(lambda: build_evidence(**arguments(reported={"count": 0})), "schema_invalid")
    refusal(lambda: build(recomputed={"count": 0.5}), "schema_invalid")


def test_arguments_are_neither_changed_nor_shared() -> None:
    given = arguments(claim=claim(population={"expected": 3, "observed": 2}))
    before = copy.deepcopy(given)
    record = build_evidence(**given)
    assert given == before
    given["reported"]["count"] = "9"
    given["claim"]["subclaims"][0]["verdict"] = "UNSAT"
    given["subject"]["grain"]["day"] = "2026-01-02"
    given["rows"]["published"].clear()
    assert verify_seal(record)


def test_a_record_says_nothing_about_who_made_it() -> None:
    first = build_evidence(**arguments())
    again = build_evidence(**arguments())
    assert first == again
    assert "validator" not in first


def test_a_pack_that_passed_does_not_let_a_changed_one_skip_the_schema() -> None:
    record = build()
    list(checked_packs([[record]]))
    list(checked_packs([[record]]))  # records given as objects are checked in full again
    unknown = seal_record({**{k: v for k, v in record.items() if k != "digest"}, "note": "x"})
    refusal(lambda: list(checked_packs([[unknown]])), "schema_invalid")
    altered = {**record, "verdict": "UNSAT"}
    refusal(lambda: list(checked_packs([[altered]])), "seal_mismatch")


def test_late_lab_replay_checks_the_suppressed_verdict() -> None:
    args = arguments()
    record = build_checked_evidence(
        **args, content_sha256=contract_content_sha256(args["contract"]), late=["lab"]
    )
    assert (record["verdict"], record["with_late"], record["late"]) == ("UNKNOWN", "SAT", ["lab"])
    assert replay_evidence(record, solver=run_solver).verdict == Verdict.UNKNOWN
    forged = seal_record({**record, "with_late": "UNSAT"})
    refusal(lambda: replay_evidence(forged, solver=run_solver), "verdict_mismatch")
    forged = seal_record({**record, "verdict": "UNSAT"})
    refusal(lambda: replay_evidence(forged, solver=run_solver), "verdict_mismatch")
