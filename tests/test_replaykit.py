"""Replay kits: round trips, every tamper refused, and builds that fail.

Assertions use error codes only. write_kit lays a
kit out by hand, so a forged kit has a consistent SHA256SUMS and only the inner checks can refuse it. The replays
with run_solver use the real Z3 and must fail, not skip, when it is missing.
"""

import copy
import hashlib
import itertools
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from instances import DIGEST_A, FEED_URL, TIMESTAMP, example_facts, second_reader, with_value

from bettong import evidence, replaykit
from bettong.audit import FRAME_KIND, build_audit
from bettong.canonical import canonical_json_bytes, digest_of, seal_record, sha256_hex
from bettong.errors import BettongError, PolicyDeniedError, PreconditionError
from bettong.evidence import build_evidence
from bettong.publication import build_manifest, derive_publication, evidence_rows
from bettong.replaykit import build_replay_kit, verify_replay_kit
from bettong.schemas import validate_instance
from bettong.solver import Verdict, run_solver
from bettong.testing import (
    EMPTY,
    FEASIBLE,
    INFEASIBLE,
    FakeSolver,
    claim_result,
    exploratory_contract,
    frozen_contract,
    observations,
    unit_rows,
)

Parts = dict[str, Any]  # the keyword arguments of build_replay_kit

SUMS = "SHA256SUMS"
CASES = {"widget-1": FEASIBLE, "widget-2": INFEASIBLE, "widget-3": EMPTY}
CONTRACT = frozen_contract()
STATED = [
    "evidence_replayed",
    "second_reader_agrees",
    "regression_passed",
    "coverage_met",
    "contradictions_reviewed",
]


MADE_BY = {
    "package": "bettong",
    "version": "2.0.0",
    "git_revision": "synthetic-revision",
    "actor": {"role": "operator", "agent_id": "agent-operator", "session_id": "session-audit"},
}


def make_record(
    unit: str, contract: dict[str, Any] = CONTRACT, case: Any = None, **claim_changes: Any
) -> dict[str, Any]:
    case = case or CASES[unit]
    source = {
        "id": unit,
        "url": f"{FEED_URL}/{unit}",
        "sha256": digest_of(observations(*case)),
        "ref": "row 1",
    }
    return build_evidence(
        contract=contract,
        claim={**claim_result(*case, unit_ref=unit), **claim_changes},
        reported={"published.mean": case[0]},
        source=source,
        subject={"ref": unit, "grain": {}},
        rows=held_rows(case, unit, source["sha256"]),
    )


def held_rows(case: Any, unit: str, sha256: str) -> dict[str, list[dict[str, Any]]]:
    """What a record holds of the rows of a case."""
    tables = unit_rows(observations(*case, unit_ref=unit))
    return {
        table: [{**row, "source_sha256": sha256} for row in tables.get(table, ())]
        for table in ("published", "readings")
    }


def packed(records: list[Any]) -> list[list[Any]]:
    """Two packs of up to two records, then the rest."""
    return [pack for pack in (records[:2], records[2:]) if pack]


def flat(parts: Parts) -> list[Any]:
    return [record for pack in parts["evidence"] for record in pack]


def pack_bytes(pack: list[Any]) -> bytes:
    return b"".join(canonical_json_bytes(record) + b"\n" for record in pack)


def entry(pack: list[Any]) -> dict[str, Any]:
    """What an index says of a pack, without checking it."""
    return {
        "claim_id": pack[0]["subject"]["grain"]["claim_id"],
        "first": pack[0]["subject"]["ref"],
        "last": pack[-1]["subject"]["ref"],
        "records": len(pack),
        "sha256": sha256_hex(pack_bytes(pack)),
    }


def evidenced(audit: dict[str, Any]) -> dict[str, Any]:
    """audit with the inputs that the pipeline gives it: the digests of the rows and of the evidence index."""
    index = {"made_by": audit["made_by"], "observations": DIGEST_A, "packs": audit["packs"]}
    return {**audit, "inputs": {"observations": DIGEST_A, "evidence": digest_of(index)}}


def relisted(parts: Parts, evidence: list[list[Any]]) -> Parts:
    """parts with other packs, listed in the audit as a careful forger would list them."""
    audit = evidenced({**parts["audit"], "packs": [entry(pack) for pack in evidence]})
    return {**parts, "evidence": evidence, "audit": audit}


def attest(manifest: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "schema": "bettong.attestation/3",
        "subject_digest": manifest["claim_digest"],
        "actor": {"role": "verifier", "agent_id": "agent-verifier", "session_id": "session-verifier"},
        "statements": STATED,
        "finding_counts": {},
        "ledger_ref": "seq:1",
        "at": TIMESTAMP,
        **changes,
    }


def make_parts(
    contract: dict[str, Any] = CONTRACT,
    records: list[Any] | None = None,
    missing: int = 0,
    status: str = "candidate",
) -> Parts:
    """A promoted investigation: contract, audit, packs of evidence, manifest and attestation that all agree."""
    records = records or [make_record(unit, contract) for unit in CASES]
    evidence = packed(records)
    refs = [(r["subject"]["grain"]["claim_id"], r["subject"]["ref"]) for r in records]
    refs += [("mean", f"absent-{n}") for n in range(missing)]
    audit = build_audit(
        contract=contract,
        example=example_facts(contract),
        frame={"kind": FRAME_KIND[contract["mode"]], "window": "synthetic window"},
        evidence=evidence,
        expected_refs=refs,
        inputs={},
        made_by=MADE_BY,
        second_reader=second_reader(contract, refs, records),
    )
    audit = evidenced(audit)
    _, files = derive_publication(evidence_rows(evidence), contract["publication"]["csv_columns"])
    sources = [{key: r["source"][key] for key in ("id", "url", "sha256")} for r in records]
    manifest = build_manifest(
        contract=contract,
        status=status,
        fields={"result": "1 of 3 published means disagree"},
        sources=sources,
        files={"evidence.csv": sha256_hex(files["evidence.csv"]), "figure.svg": DIGEST_A},
        audit=audit,
    )
    parts = {"contract": contract, "audit": audit, "evidence": evidence, "manifest": manifest}
    return attested(parts)


def attested(parts: Parts, **changes: Any) -> Parts:
    """parts promoted with a fresh attestation of its manifest. changes replace fields of the attestation."""
    attestation = attest(parts["manifest"], **changes)
    manifest = {**parts["manifest"], "status": "promoted", "attestation": digest_of(attestation)}
    return {**parts, "manifest": manifest, "attestation": attestation}


def bare(parts: Parts) -> Parts:
    return {name: parts[name] for name in ("contract", "audit", "evidence")}


def write_sums(folder: Path) -> None:
    names = sorted(
        p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file() and p.name != SUMS
    )
    lines = [f"{hashlib.sha256((folder / name).read_bytes()).hexdigest()}  {name}\n" for name in names]
    (folder / SUMS).write_bytes("".join(lines).encode())


def write_kit(folder: Path, parts: Parts) -> Path:
    """Write the kit of parts by hand, without a single check."""
    (folder / "evidence").mkdir(parents=True)
    named = {f"{name}.json": document for name, document in parts.items() if name != "evidence"}
    for name, document in named.items():
        text = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        (folder / name).write_text(text, encoding="utf-8")
    for pack in parts["evidence"]:
        data = pack_bytes(pack)
        (folder / "evidence" / f"{sha256_hex(data)}.jsonl").write_bytes(data)
    write_sums(folder)
    return folder


def content(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def refusal(call: Callable[[], Any], code: str) -> BettongError:
    with pytest.raises(BettongError) as info:
        call()
    assert info.value.code == code
    assert info.value.next_action
    return info.value


@pytest.fixture
def kit(tmp_path: Path) -> Path:
    return write_kit(tmp_path / "kit", make_parts())


# round trips


@pytest.mark.parametrize(
    "absent", [("manifest", "attestation"), ("attestation",), ()], ids=["bare", "candidate", "promoted"]
)
def test_a_kit_round_trips_with_the_real_solver(tmp_path: Path, absent: tuple[str, ...]) -> None:
    parts = make_parts()
    if absent == ("attestation",):
        parts["manifest"] |= {"status": "candidate", "attestation": None}
    parts = {name: value for name, value in parts.items() if name not in absent}
    before = copy.deepcopy(parts)
    out = tmp_path / "new" / "kit"
    digests = build_replay_kit(out, **parts)
    assert parts == before
    assert content(out) == content(write_kit(tmp_path / "by-hand", parts))

    result = verify_replay_kit(out, solver=run_solver)
    assert (result.verified, result.inconclusive) == (2, 1)
    assert result.fully_replayed  # the UNAVAILABLE record was never decisive
    assert result.claims == parts["audit"]["claims"]
    assert [{k: v for k, v in item.items() if k != "detail"} for item in result.unverified] == [
        {
            "claim_id": "mean",
            "unit_ref": "widget-3",
            "digest": flat(parts)[2]["digest"],
            "recorded": "UNAVAILABLE",
            "status": "inconclusive",
            "verdict": "UNAVAILABLE",
        }
    ]

    bound = parts.get("manifest", {})
    assert (result.claim_digest, result.status) == (bound.get("claim_digest"), bound.get("status"))

    # The check any reader can make with hashlib alone.
    listed = [line.split("  ") for line in (out / SUMS).read_text(encoding="utf-8").splitlines()]
    assert [(name, digest) for digest, name in listed] == list(digests.items())
    assert [name for _, name in listed] == sorted(set(content(out)) - {SUMS})
    assert all(hashlib.sha256((out / name).read_bytes()).hexdigest() == digest for digest, name in listed)


def test_without_a_solver_nothing_is_verified(kit: Path) -> None:
    result = verify_replay_kit(kit)
    assert (result.verified, result.inconclusive) == (0, 3)
    assert {(r["status"], r["verdict"]) for r in result.unverified} == {("inconclusive", "UNAVAILABLE")}
    assert [r["recorded"] for r in result.unverified] == ["SAT", "UNSAT", "UNAVAILABLE"]
    assert not result.fully_replayed
    assert result.blocking == result.unverified[0]
    assert all(r["detail"] for r in result.unverified)


def test_an_undecided_replay_verifies_nothing_and_gets_the_contract_timeout(kit: Path) -> None:
    assert not verify_replay_kit(kit, solver=FakeSolver([Verdict.SAT, Verdict.UNKNOWN])).fully_replayed
    solver = FakeSolver([Verdict.TIMEOUT, Verdict.UNKNOWN])
    result = verify_replay_kit(kit, solver=solver)
    assert (result.verified, result.inconclusive) == (0, 3)
    assert [r["verdict"] for r in result.unverified] == ["TIMEOUT", "UNKNOWN", "UNAVAILABLE"]
    assert [timeout for _, timeout in solver.calls] == [CONTRACT["solver"]["timeout_seconds"]] * 2


@pytest.mark.parametrize("kind", ["exact", "lean-input"])
def test_the_labs_adapter_replays_its_own_payloads(tmp_path: Path, kind: str) -> None:
    def adapter(record: Any) -> Verdict:
        published, _, mean = record["derivation"]["payload"].partition(" = ")
        return Verdict.SAT if published == mean else Verdict.UNSAT

    payloads = {"widget-1": "2 = 2", "widget-2": "5/2 = 2"}
    records = [make_record(u, derivation={"kind": kind, "payload": p}) for u, p in payloads.items()]
    build_replay_kit(tmp_path / "kit", **make_parts(records=[*records, make_record("widget-3")]))
    result = verify_replay_kit(tmp_path / "kit", adapter=adapter)
    assert (result.verified, result.inconclusive) == (2, 1)
    assert verify_replay_kit(tmp_path / "kit", solver=run_solver).verified == 0
    refusal(lambda: verify_replay_kit(tmp_path / "kit", adapter=lambda _: Verdict.SAT), "verdict_mismatch")


def test_the_same_packs_give_identical_bytes_and_packs_out_of_order_are_refused(tmp_path: Path) -> None:
    parts = make_parts()
    build_replay_kit(tmp_path / "one", **parts)
    build_replay_kit(tmp_path / "two", **{**parts, "evidence": iter(parts["evidence"])})  # read once
    assert content(tmp_path / "one") == content(tmp_path / "two")
    records = flat(parts)
    for order in list(itertools.permutations(records))[1:]:
        for forged in ({**parts, "evidence": packed(list(order))}, relisted(parts, packed(list(order)))):
            refusal(lambda f=forged: build_replay_kit(tmp_path / "built", **f), "kit_audit_mismatch")
            assert not (tmp_path / "built").exists()
    swapped = relisted(parts, parts["evidence"][::-1])
    refusal(lambda: verify_replay_kit(write_kit(tmp_path / "swapped", swapped)), "kit_audit_mismatch")


def test_a_pack_given_twice_is_refused(tmp_path: Path) -> None:
    parts = make_parts()
    twice = {**parts, "evidence": [*parts["evidence"], parts["evidence"][0]]}
    refusal(lambda: build_replay_kit(tmp_path / "built", **twice), "kit_audit_mismatch")
    listed = {**parts["audit"], "packs": [*parts["audit"]["packs"], parts["audit"]["packs"][0]]}
    by_hand = write_kit(tmp_path / "by-hand", {**parts, "audit": listed})
    refusal(lambda: verify_replay_kit(by_hand), "kit_audit_mismatch")


@pytest.mark.parametrize(
    "bound, value", [("MAX_LINE_BYTES", 400), ("MAX_PACK_BYTES", 400), ("MAX_PACK_LINES", 1)]
)
def test_a_hostile_size_is_refused_before_anything_is_parsed(
    kit: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bound: str, value: int
) -> None:
    monkeypatch.setattr(replaykit, bound, value)
    parsed: list[Any] = []
    monkeypatch.setattr(replaykit, "loads_strict", parsed.append)
    refusal(lambda: verify_replay_kit(kit), "kit_too_large")
    assert not parsed
    monkeypatch.undo()
    monkeypatch.setattr(replaykit, bound, value)
    refusal(lambda: build_replay_kit(tmp_path / "built", **make_parts()), "kit_too_large")
    assert not (tmp_path / "built").exists()


@pytest.mark.parametrize(
    "spoil",
    [lambda data: data[:-1], lambda data: data + b"\n", lambda data: b"\n" + data, lambda data: b""],
    ids=["no final line break", "blank line at the end", "blank line first", "empty"],
)
def test_a_file_that_is_no_pack_is_refused(kit: Path, spoil: Callable[[bytes], bytes]) -> None:
    path = evidence_file(kit)
    data = spoil(path.read_bytes())
    path.unlink()
    (kit / "evidence" / f"{sha256_hex(data)}.jsonl").write_bytes(data)
    write_sums(kit)
    refusal(lambda: verify_replay_kit(kit), "kit_audit_mismatch")


def test_a_pack_that_changes_while_it_is_verified_is_refused(kit: Path) -> None:
    last = kit / "evidence" / f"{make_parts()['audit']['packs'][-1]['sha256']}.jsonl"

    def changing(payload: str, timeout: int) -> Any:
        last.write_bytes(last.read_bytes().replace(b"widget-3", b"widget-4"))
        return run_solver(payload, timeout)

    refusal(lambda: verify_replay_kit(kit, solver=changing), "kit_digest_mismatch")


# forgeries: SHA256SUMS fits, so an inner check must refuse them, and a build must too


def audit_with(path: list[str | int], value: Any) -> Callable[[Parts], Parts]:
    return lambda parts: {**parts, "audit": with_value(parts["audit"], path, value)}


def counts_with(changes: dict[str, int], expected: int | None = None) -> Callable[[Parts], Parts]:
    """Change the counts of the audit, total and claim "mean" alike, and its frame when expected is given."""

    def edit(parts: Parts) -> Parts:
        audit = copy.deepcopy(parts["audit"])
        audit["counts"] |= changes
        audit["claims"]["mean"] |= changes
        if expected is not None:
            audit["frame"]["expected"]["mean"] = expected
        return {**parts, "audit": audit}

    return edit


def pack_with(field: str, value: Any) -> Callable[[Parts], Parts]:
    """Say something else of the first pack in the audit."""
    return audit_with(["packs", 0, field], value)


def listed_with(change: Callable[[list[Any]], list[Any]]) -> Callable[[Parts], Parts]:
    return lambda parts: {**parts, "audit": {**parts["audit"], "packs": change(parts["audit"]["packs"])}}


def record_with(path: list[str], value: Any, *, follow: bool = True) -> Callable[[Parts], Parts]:
    """Edit widget-2's record and seal it again. With follow the audit's packs are changed to fit it."""

    def edit(parts: Parts) -> Parts:
        records = flat(parts)
        records[1] = seal_record(with_value(records[1], path, value))
        if follow:
            return relisted(bare(parts), packed(records))
        return {**bare(parts), "evidence": packed(records)}

    return edit


def manifest_with(sealed: bool = True, **changes: Any) -> Callable[[Parts], Parts]:
    """Edit the manifest of a candidate, with a claim digest that fits when sealed."""

    def edit(parts: Parts) -> Parts:
        manifest = {**parts["manifest"], "status": "candidate", "attestation": None, **changes}
        claimed = {k: v for k, v in manifest.items() if k not in ("status", "attestation", "claim_digest")}
        if sealed:
            manifest["claim_digest"] = digest_of(claimed)
        return {**bare(parts), "manifest": manifest}

    return edit


def attestation_with(**changes: Any) -> Callable[[Parts], Parts]:
    return lambda parts: attested(parts, **changes)


def actor_with(**changes: str) -> Callable[[Parts], Parts]:
    return attestation_with(actor={**attest({"claim_digest": ""})["actor"], **changes})


def without_part(name: str) -> Callable[[Parts], Parts]:
    return lambda parts: {key: value for key, value in parts.items() if key != name}


def contract_with(**changes: Any) -> Callable[[Parts], Parts]:
    return lambda parts: {**parts, "contract": {**parts["contract"], **changes}}


def part_of(name: str, **changes: Any) -> Callable[[Parts], Parts]:
    """Take one part from the same investigation made under another contract."""

    def edit(parts: Parts) -> Parts:
        other = make_parts(frozen_contract(**changes))[name]
        return relisted(parts, other) if name == "evidence" else {**parts, name: other}

    return edit


def second_record_for_a_unit(packs: Callable[[list[Any], Any], list[list[Any]]]) -> Callable[[Parts], Parts]:
    def edit(parts: Parts) -> Parts:
        again = make_record("widget-1", assumptions=["a second look"])
        counts = {"expected": 4, "processed": 4, "compatible": 2}
        counted = counts_with(counts, expected=4)(bare(parts))
        return relisted(counted, packs(flat(parts), again))

    return edit


def uncited(position: int, **changes: str) -> Callable[[Parts], Parts]:
    """Cite something else than the source of one record."""

    def edit(parts: Parts) -> Parts:
        sources = copy.deepcopy(parts["manifest"]["sources"])
        sources[position] |= changes
        return manifest_with(sources=sources)(parts)

    return edit


OTHER = {"investigation": "other-widgets"}
RESEALED = frozen_contract(question="Do they agree at all?")
FORGERIES: dict[str, tuple[str, Callable[[Parts], Parts]]] = {
    "audit pack digest": ("kit_audit_mismatch", pack_with("sha256", DIGEST_A)),
    "audit pack records": ("kit_audit_mismatch", pack_with("records", 3)),
    "audit pack first unit": ("kit_audit_mismatch", pack_with("first", "widget-0")),
    "audit pack last unit": ("kit_audit_mismatch", pack_with("last", "widget-9")),
    "audit pack claim": ("kit_audit_mismatch", pack_with("claim_id", "other")),
    "audit packs reversed": ("kit_audit_mismatch", listed_with(lambda packs: packs[::-1])),
    "audit pack dropped": ("kit_audit_mismatch", listed_with(lambda packs: packs[1:])),
    "audit pack added": (
        "kit_audit_mismatch",
        listed_with(lambda packs: [*packs, entry([make_record("widget-1")])]),
    ),
    "audit with another field": ("schema_invalid", audit_with(["note"], "all agree")),
    **{
        f"count {name}": ("kit_audit_mismatch", audit_with(["counts", name], 7))
        for name in ("expected", "processed", "compatible", "contradictory")
        + ("inconclusive", "unavailable", "missing", "blocked")
    },
    "frame size": ("kit_audit_mismatch", audit_with(["frame", "expected", "mean"], 5)),
    "frame of another claim": ("kit_audit_mismatch", audit_with(["frame", "expected", "other"], 0)),
    **{
        f"claim count {name}": ("kit_audit_mismatch", audit_with(["claims", "mean", name], 7))
        for name in ("expected", "compatible", "contradictory")
    },
    "frame below records": (
        "kit_audit_mismatch",
        counts_with({"expected": 2}, expected=2),
    ),
    "record left out of the counts": (
        "kit_audit_mismatch",
        counts_with({"processed": 2, "compatible": 0, "missing": 1}),
    ),
    "record counted twice": (
        "kit_audit_mismatch",
        counts_with({"expected": 4, "processed": 4, "compatible": 2}, expected=4),
    ),
    "evidence dropped": ("kit_audit_mismatch", lambda parts: {**parts, "evidence": parts["evidence"][1:]}),
    "pack added": (
        "kit_audit_mismatch",
        lambda parts: {
            **parts,
            "evidence": [*parts["evidence"], [make_record("widget-1", assumptions=["x"])]],
        },
    ),
    "evidence resealed": (
        "kit_audit_mismatch",
        record_with(["reported", "published.mean"], "2", follow=False),
    ),
    "two records for a unit in one pack": (
        "duplicate_unit",
        second_record_for_a_unit(lambda records, again: [[records[0], again], records[1:]]),
    ),
    "two records for a unit in two packs": (
        "duplicate_unit",
        second_record_for_a_unit(lambda records, again: [records[:1], [again], records[1:]]),
    ),
    "overlapping packs": (
        "kit_audit_mismatch",
        second_record_for_a_unit(lambda records, again: [records[:2], [again, records[2]]]),
    ),
    "contract edited": ("contract_drift", contract_with(question="Do they agree at all?")),
    "contract resealed": ("contract_mismatch", lambda parts: {**parts, "contract": RESEALED}),
    "audit of another version": ("contract_mismatch", part_of("audit", version=2)),
    "audit of another investigation": ("contract_mismatch", part_of("audit", **OTHER)),
    "audit frame kind": ("contract_mismatch", audit_with(["frame", "kind"], "discovery")),
    "audit investigation": ("contract_mismatch", audit_with(["investigation"], "other-widgets")),
    "evidence of another version": ("contract_mismatch", part_of("evidence", version=2)),
    "evidence of another investigation": ("contract_mismatch", part_of("evidence", **OTHER)),
    "evidence version": ("contract_mismatch", record_with(["contract", "version"], 2)),
    "evidence investigation": ("contract_mismatch", record_with(["investigation"], "other-widgets")),
    "evidence contract digest": ("contract_mismatch", record_with(["contract", "content_sha256"], DIGEST_A)),
    "manifest of another version": ("contract_mismatch", part_of("manifest", version=2)),
    "manifest of another investigation": ("contract_mismatch", part_of("manifest", **OTHER)),
    "evidence unsealed": (
        "seal_mismatch",
        lambda parts: relisted(
            parts, packed([with_value(r, ["reported", "published.mean"], "9") for r in flat(parts)])
        ),
    ),
    "evidence payload": ("payload_mismatch", record_with(["derivation", "payload"], "(assert true)")),
    "evidence url": ("source_invalid", record_with(["source", "url"], FEED_URL + "?token=hunter2")),
    "claim digest": ("claim_digest_mismatch", manifest_with(sealed=False, claim_digest=DIGEST_A)),
    "manifest text": ("claim_digest_mismatch", manifest_with(sealed=False, result="0 of 3 disagree")),
    "manifest csv": ("csv_mismatch", manifest_with(files={"evidence.csv": DIGEST_A})),
    "manifest status": ("status_not_allowed", manifest_with(status="preliminary")),
    "source id uncited": ("kit_source_uncited", uncited(0, id="another-source")),
    "source url uncited": ("kit_source_uncited", uncited(0, url=FEED_URL)),
    "source digest uncited": ("kit_source_uncited", uncited(2, sha256=DIGEST_A)),
    "no source cited": ("kit_source_uncited", manifest_with(sources=[])),
    "attestation missing": ("kit_missing_file", without_part("attestation")),
    "manifest missing": ("kit_missing_file", without_part("manifest")),
    "attestation about another claim": (
        "attestation_subject_mismatch",
        attestation_with(subject_digest=DIGEST_A),
    ),
    "another attestation named": (
        "attestation_mismatch",
        lambda parts: {**parts, "attestation": attest(parts["manifest"], ledger_ref="seq:2")},
    ),
    **{f"attested by {role}": ("not_verifier", actor_with(role=role)) for role in ("operator", "falsifier")},
    "attested by the maker of the evidence": ("same_session", actor_with(session_id="session-audit")),
    "statement missing": ("attestation_incomplete", attestation_with(statements=STATED[1:])),
}


@pytest.mark.parametrize(("code", "forge"), FORGERIES.values(), ids=FORGERIES)
def test_a_forged_kit_with_fitting_sums_is_refused_and_cannot_be_built(
    tmp_path: Path, code: str, forge: Callable[[Parts], Parts]
) -> None:
    forged = forge(make_parts())
    by_hand = write_kit(tmp_path / "by-hand", forged)
    error = refusal(lambda: verify_replay_kit(by_hand, solver=run_solver), code)
    assert isinstance(error, PolicyDeniedError) == (code in ("not_verifier", "same_session"))
    refusal(lambda: build_replay_kit(tmp_path / "built", **forged), code)
    assert not (tmp_path / "built").exists()


def unqualified(gate: str) -> Parts:
    """A consistent investigation, promoted by hand although its audit fails exactly one gate."""
    if gate == "missing_units":
        promotion = {**CONTRACT["promotion"], "min_coverage": "1/2"}
        return make_parts(frozen_contract(promotion=promotion), missing=1)
    if gate == "below_minimum":
        return make_parts(frozen_contract(promotion={**CONTRACT["promotion"], "min_coverage": "1"}))
    if gate == "claim_without_a_record":  # a second claim that no record is about
        claims = [
            *CONTRACT["claims"],
            {**CONTRACT["claims"][0], "id": "other", "description": "No record."},
        ]
        expected = {name: {"widget-1": "SAT"} for name in ("mean", "other")}
        regression = {**CONTRACT["regression"], "expected": expected}
        contract = frozen_contract(claims=claims, regression=regression)
        return make_parts(
            contract, records=[make_record(unit, contract) for unit in ("widget-1", "widget-2")]
        )
    if gate == "blocked_units":
        third = make_record("widget-3", verdict="ERROR")
    else:  # rows that hold the numbers, since without them UNKNOWN cannot be
        third = make_record("widget-3", case=FEASIBLE, verdict="UNKNOWN")
    return make_parts(records=[*map(make_record, ("widget-1", "widget-2")), third])


@pytest.mark.parametrize(
    "gate",
    [
        "missing_units",
        "below_minimum",
        "blocked_units",
        "inconclusive_overrun",
        "claim_without_a_record",
    ],
)
def test_a_failed_gate_is_refused_whenever_an_attestation_is_supplied_whatever_the_status(
    tmp_path: Path, gate: str
) -> None:
    parts = unqualified(gate)
    covered = ("below_minimum", "claim_without_a_record")
    code = "claim_coverage_below_minimum" if gate in covered else gate
    for status in ("candidate", "attested", "promoted", "retired"):
        forged = {**parts, "manifest": {**parts["manifest"], "status": status}}
        error = refusal(lambda f=forged: build_replay_kit(tmp_path / "built", **f), "kit_not_qualified")
        assert error.message.endswith(f": {code}")
        by_hand = write_kit(tmp_path / f"by-hand-{status}", forged)
        refusal(lambda k=by_hand: verify_replay_kit(k), "kit_not_qualified")
    candidate = {**parts["manifest"], "status": "candidate", "attestation": None}
    build_replay_kit(tmp_path / "candidate", **{**bare(parts), "manifest": candidate})
    build_replay_kit(tmp_path / "bare", **bare(parts))
    assert verify_replay_kit(tmp_path / "candidate").inconclusive == len(flat(parts))
    assert verify_replay_kit(tmp_path / "bare").inconclusive == len(flat(parts))


def test_an_exploratory_kit_is_refused_when_attested_and_accepted_without_the_attestation(
    tmp_path: Path,
) -> None:
    """The audit passes, so only the exploratory mode fails a gate: attested, the kit is refused, and without the
    attestation a preliminary manifest is an allowed kit."""
    parts = make_parts(exploratory_contract(), status="preliminary")
    preliminary = {**parts["manifest"], "status": "preliminary"}
    attested_kit = {**parts, "manifest": preliminary}
    error = refusal(lambda: build_replay_kit(tmp_path / "built", **attested_kit), "kit_not_qualified")
    assert error.message.endswith(": exploratory_not_promotable")
    refusal(lambda: verify_replay_kit(write_kit(tmp_path / "by-hand", attested_kit)), "kit_not_qualified")
    build_replay_kit(tmp_path / "bare", **{**bare(parts), "manifest": {**preliminary, "attestation": None}})
    assert verify_replay_kit(tmp_path / "bare").inconclusive == len(flat(parts))


@pytest.mark.parametrize(
    ("unit", "changes"),
    [
        ("widget-2", {"verdict": "SAT"}),
        ("widget-1", {"verdict": "UNSAT"}),
        ("widget-1", {"derivation": {"kind": "smtlib", "payload": "(assert false)"}}),
    ],
)
def test_a_payload_that_gives_another_verdict_is_refused(
    tmp_path: Path, unit: str, changes: dict[str, Any]
) -> None:
    records = [make_record(name, **(changes if name == unit else {})) for name in CASES]
    build_replay_kit(tmp_path / "kit", **make_parts(records=records))
    refusal(lambda: verify_replay_kit(tmp_path / "kit", solver=run_solver), "verdict_mismatch")
    assert verify_replay_kit(tmp_path / "kit").verified == 0


# tampering with the folder


def evidence_file(kit: Path) -> Path:
    return min((kit / "evidence").iterdir())


FILES: dict[str, Callable[[Path], Path]] = {
    **{name: lambda kit, name=name: kit / f"{name}.json" for name in ("contract", "audit", "manifest")},
    "attestation": lambda kit: kit / "attestation.json",
    "evidence": evidence_file,
}


@pytest.mark.parametrize("find", FILES.values(), ids=FILES)
def test_any_edited_file_is_refused(kit: Path, find: Callable[[Path], Path]) -> None:
    path = find(kit)
    path.write_bytes(path.read_bytes() + b"\n")
    refusal(lambda: verify_replay_kit(kit), "kit_digest_mismatch")


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("contract", "kit_missing_file"),
        ("audit", "kit_missing_file"),
        ("manifest", "kit_missing_file"),
        ("attestation", "kit_missing_file"),
        ("evidence", "kit_audit_mismatch"),
    ],
)
def test_a_removed_file_is_refused_even_when_the_sums_forget_it(kit: Path, name: str, code: str) -> None:
    FILES[name](kit).unlink()
    refusal(lambda: verify_replay_kit(kit), "kit_missing_file")
    write_sums(kit)
    refusal(lambda: verify_replay_kit(kit), code)


# A kit whose csv shows no value: only the claim digest, which covers the evidence and the audit's frame and
# counts, can notice an edit that is sealed again. The manifest and the attestation are left as they were.

NARROW = frozen_contract(
    publication={"csv_columns": ["unit_ref", "claim_id", "verdict"], "allow_preliminary": False}
)
PAYLOAD = "(assert false)"
RECORD_EDITS: dict[str, list[tuple[list[str | int], Any]]] = {
    "reported": [(["reported", "published.mean"], "3")],
    "recomputed": [(["recomputed", "mean"], "3")],
    "subclaims": [(["subclaims", 0, "detail"], "three readings")],
    "assumptions": [(["assumptions"], ["a second look"])],
    "derivation payload": [
        (["derivation", "payload"], PAYLOAD),
        (["derivation", "payload_ref"], sha256_hex(PAYLOAD.encode("utf-8"))),
    ],
    "rows": [(["rows"], {"published": []})],
    "source ref": [(["source", "ref"], "row 2")],
    "subject grain": [(["subject", "grain", "day"], "2026-01-01")],
}


def widget_2_resealed(*edits: tuple[list[str | int], Any]) -> Callable[[Parts], Parts]:
    """Edit the record of widget-2, seal it again and list its pack in the audit."""

    def edit(parts: Parts) -> Parts:
        records = flat(parts)
        record = {key: value for key, value in records[1].items() if key != "digest"}
        for path, value in edits:
            record = with_value(record, path, value)
        records[1] = seal_record(record)
        return relisted(parts, packed(records))

    return edit


# What the record says against its own rows is refused as that, before the audit is compared.
AGAINST_ITS_ROWS = {
    "reported": "verdict_mismatch",
    "rows": "rows_invalid",
    "source ref": "evidence_inconsistent",
    "subject grain": "evidence_inconsistent",
}
NARROW_FORGERIES: dict[str, tuple[str, Callable[[Parts], Parts]]] = {
    **{
        f"resealed {name}": (AGAINST_ITS_ROWS.get(name, "audit_mismatch"), widget_2_resealed(*edits))
        for name, edits in RECORD_EDITS.items()
    },
    "counts and frame, consistently": (
        "contract_mismatch",  # the second reader expected fewer pairs
        counts_with({"expected": 4, "missing": 1}, expected=4),
    ),
    "frame window": ("audit_mismatch", audit_with(["frame", "window"], "another window")),
}


@pytest.mark.parametrize(("code", "forge"), NARROW_FORGERIES.values(), ids=NARROW_FORGERIES)
def test_a_resealed_edit_that_the_csv_cannot_show_is_refused(
    tmp_path: Path, code: str, forge: Callable[[Parts], Parts]
) -> None:
    parts = make_parts(NARROW)
    verify_replay_kit(write_kit(tmp_path / "intact", parts))
    forged = forge(parts)
    by_hand = write_kit(tmp_path / "by-hand", forged)
    refusal(lambda: verify_replay_kit(by_hand, solver=run_solver), code)
    refusal(lambda: build_replay_kit(tmp_path / "built", **forged), code)
    assert not (tmp_path / "built").exists()


@pytest.mark.parametrize(
    "path, value",
    [(["made_by", "actor", "session_id"], "session-other"), (["made_by", "git_revision"], "other-revision")],
    ids=["another session", "another revision"],
)
def test_another_maker_is_refused_unless_the_evidence_input_is_redone(
    tmp_path: Path, path: list[str | int], value: str
) -> None:
    """The claim digest leaves out audit.made_by, and audit.inputs holds it. A forger who redoes both, with a
    session that is not the attester's, is the documented limit.
    """
    changed = audit_with(path, value)(make_parts(NARROW))
    refusal(lambda: verify_replay_kit(write_kit(tmp_path / "changed", changed)), "kit_audit_mismatch")
    refusal(lambda: build_replay_kit(tmp_path / "built", **changed), "kit_audit_mismatch")
    forged = {**changed, "audit": evidenced(changed["audit"])}
    result = verify_replay_kit(write_kit(tmp_path / "kit", forged), solver=run_solver)
    assert (result.verified, result.inconclusive) == (2, 1)


@pytest.mark.parametrize("attested_too", [True, False], ids=["attested", "no attestation"])
@pytest.mark.parametrize(
    "inputs", [{}, {"observations": DIGEST_A, "evidence": DIGEST_A}], ids=["none", "another"]
)
def test_a_kit_must_name_the_digest_of_its_evidence_index(
    tmp_path: Path, inputs: dict[str, str], attested_too: bool
) -> None:
    parts = make_parts(NARROW) if attested_too else bare(make_parts(NARROW))
    forged = {**parts, "audit": {**parts["audit"], "inputs": inputs}}
    refusal(lambda: verify_replay_kit(write_kit(tmp_path / "kit", forged)), "kit_audit_mismatch")


def test_a_kit_without_usable_sums_is_refused(kit: Path) -> None:
    (kit / SUMS).write_bytes(b"\xff\n")
    refusal(lambda: verify_replay_kit(kit), "kit_sums_invalid")
    (kit / SUMS).write_bytes(b"")
    refusal(lambda: verify_replay_kit(kit), "kit_missing_file")
    (kit / SUMS).unlink()
    refusal(lambda: verify_replay_kit(kit), "kit_missing_file")


def test_a_listed_file_must_exist_and_a_required_one_must_be_listed(kit: Path) -> None:
    lines = (kit / SUMS).read_text().splitlines(keepends=True)
    for name in ("audit.json", "contract.json"):
        (kit / SUMS).write_text("".join(line for line in lines if name not in line))
        refusal(lambda: verify_replay_kit(kit), "kit_missing_file")
    (kit / SUMS).write_text("".join(line for line in lines if "manifest.json" not in line))
    refusal(lambda: verify_replay_kit(kit), "kit_unlisted_file")


@pytest.mark.parametrize(
    "name",
    [
        "notes.txt",
        ".DS_Store",
        "notes.json",
        "audit2.json",
        "evidence/notes.txt",
        f"evidence/{DIGEST_A}.json",
        f"evidence/{DIGEST_A}.jsonl",
    ],
)
def test_an_added_file_is_refused(kit: Path, name: str) -> None:
    (kit / name).write_bytes(b"{}")
    refusal(lambda: verify_replay_kit(kit), "kit_unlisted_file")
    write_sums(kit)
    refusal(
        lambda: verify_replay_kit(kit),
        "kit_audit_mismatch" if name.endswith(".jsonl") else "kit_sums_invalid",
    )


def test_an_added_pack_named_after_itself_is_refused(kit: Path) -> None:
    data = pack_bytes([make_record("widget-1", assumptions=["not listed"])])
    (kit / "evidence" / f"{sha256_hex(data)}.jsonl").write_bytes(data)
    refusal(lambda: verify_replay_kit(kit), "kit_unlisted_file")
    write_sums(kit)
    refusal(lambda: verify_replay_kit(kit), "kit_audit_mismatch")


@pytest.mark.parametrize("name", ["extra", "evidence/extra", "evidence/evidence"])
def test_an_added_folder_is_refused(kit: Path, name: str) -> None:
    (kit / name).mkdir(parents=True)
    refusal(lambda: verify_replay_kit(kit), "kit_unlisted_file")


def test_a_renamed_evidence_file_is_refused(kit: Path) -> None:
    evidence_file(kit).rename(kit / "evidence" / f"{DIGEST_A}.jsonl")
    refusal(lambda: verify_replay_kit(kit), "kit_missing_file")
    write_sums(kit)
    refusal(lambda: verify_replay_kit(kit), "kit_audit_mismatch")


SUMS_EDITS: dict[str, Callable[[list[str]], list[str]]] = {
    "listed twice": lambda lines: [lines[0], *lines],
    "listed twice with another digest": lambda lines: [DIGEST_A + lines[0][64:], *lines],
    "unsorted": lambda lines: [lines[1], lines[0], *lines[2:]],
    "no final line break": lambda lines: [*lines[:-1], lines[-1].rstrip("\n")],
    "carriage returns": lambda lines: [line.replace("\n", "\r\n") for line in lines],
    "blank line": lambda lines: [*lines, "\n"],
    "comment": lambda lines: ["# kit\n", *lines],
    "upper-case digest": lambda lines: [lines[0][:64].upper() + lines[0][64:], *lines[1:]],
    "one space": lambda lines: [lines[0].replace("  ", " "), *lines[1:]],
    "itself listed": lambda lines: [f"{DIGEST_A}  {SUMS}\n", *lines],
    **{
        f"path {prefix}": lambda lines, prefix=prefix: sorted(
            [*lines, lines[0][:66] + prefix + "audit.json\n"], key=lambda line: line[66:]
        )
        for prefix in ("../", "./", "evidence/../", "/", "..\\")
    },
}


@pytest.mark.parametrize("edit", SUMS_EDITS.values(), ids=SUMS_EDITS)
def test_malformed_sums_are_refused(kit: Path, edit: Callable[[list[str]], list[str]]) -> None:
    (kit.parent / "audit.json").write_bytes((kit / "audit.json").read_bytes())  # what "../" would reach
    lines = (kit / SUMS).read_bytes().decode().splitlines(keepends=True)
    assert lines[0].endswith("  attestation.json\n")
    (kit / SUMS).write_bytes("".join(edit(lines)).encode())
    refusal(lambda: verify_replay_kit(kit), "kit_sums_invalid")


@pytest.mark.parametrize("name", ["audit.json", "evidence", SUMS, ""], ids=["file", "folder", "sums", "root"])
def test_a_symlink_is_refused_although_its_target_is_intact(kit: Path, name: str) -> None:
    path, target = kit / name, kit.parent / "moved"
    path.rename(target)
    path.symlink_to(target)
    refusal(lambda: verify_replay_kit(kit), "kit_path_unsafe")


def test_a_special_or_absent_kit_path_is_refused(kit: Path) -> None:
    os.mkfifo(kit / "pipe")
    refusal(lambda: verify_replay_kit(kit), "kit_path_unsafe")
    refusal(lambda: verify_replay_kit(kit / "audit.json"), "kit_path_unsafe")
    assert isinstance(refusal(lambda: verify_replay_kit(kit / "absent"), "file_missing"), PreconditionError)


def test_an_unreadable_folder_is_reported(kit: Path) -> None:
    (kit / "evidence").chmod(0)
    try:
        refusal(lambda: verify_replay_kit(kit), "file_unreadable")
    finally:
        (kit / "evidence").chmod(0o700)


@pytest.mark.parametrize(
    ("data", "code"),
    [(b"null", "schema_invalid"), (b'{"a":1,"a":1}', "invalid_json"), (b"\xff", "invalid_json")],
)
@pytest.mark.parametrize("name", ["attestation", "manifest"])
def test_a_document_that_is_no_document_is_refused(kit: Path, name: str, data: bytes, code: str) -> None:
    FILES[name](kit).write_bytes(data)
    write_sums(kit)
    refusal(lambda: verify_replay_kit(kit), code)


# building


@pytest.mark.parametrize("kind", ["folder", "hidden", "file", "symlink", "dangling"])
def test_an_occupied_path_is_refused_and_left_alone(tmp_path: Path, kind: str) -> None:
    out, target = tmp_path / "kit", tmp_path / "target"
    if kind in ("folder", "hidden"):
        out.mkdir()
        (out / (".keep" if kind == "hidden" else "notes.txt")).write_bytes(b"mine")
    elif kind == "file":
        out.write_bytes(b"mine")
    else:
        out.symlink_to(target)
        if kind == "symlink":
            target.mkdir()

    def state() -> list[Any]:
        paths = sorted(tmp_path.rglob("*"))
        return [(path, path.is_symlink(), path.is_file() and path.read_bytes()) for path in paths]

    before = state()
    error = refusal(lambda: build_replay_kit(out, **make_parts()), "kit_not_empty")
    assert isinstance(error, PreconditionError)
    assert state() == before


def test_an_empty_folder_is_accepted_and_an_impossible_path_reported(tmp_path: Path) -> None:
    (tmp_path / "kit").mkdir()
    build_replay_kit(tmp_path / "kit", **make_parts())
    verify_replay_kit(tmp_path / "kit")
    below_a_file = tmp_path / "kit" / "audit.json" / "kit"
    assert isinstance(
        refusal(lambda: build_replay_kit(below_a_file, **make_parts()), "write_failed"), PreconditionError
    )


def test_a_failure_at_any_write_leaves_nothing_that_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parts, syncs = make_parts(), itertools.count()
    failing: int | None = None

    # Every file is synced once before it is renamed into place and its directory once after.
    def fsync(_: int) -> None:
        if next(syncs) == failing:
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", fsync)
    build_replay_kit(tmp_path / "whole", **parts)
    total = next(syncs)
    assert total == 2 * len(content(tmp_path / "whole"))
    for failing in range(total):
        syncs, out = itertools.count(), tmp_path / str(failing)
        refusal(lambda out=out: build_replay_kit(out, **parts), "write_failed")
        refusal(lambda out=out: verify_replay_kit(out), "kit_missing_file")


def test_an_interrupted_build_leaves_nothing_that_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def replace(source: Path, target: Path, rename: Any = os.replace) -> None:
        rename(source, target)
        if Path(target).name == SUMS:
            raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(KeyboardInterrupt):
        build_replay_kit(tmp_path / "kit", **make_parts())
    refusal(lambda: verify_replay_kit(tmp_path / "kit"), "kit_missing_file")


# fully_replayed: at least one record verified, and every record with a recorded SAT or UNSAT verified.


@pytest.mark.parametrize(
    ("units", "answers", "replayed"),
    [
        pytest.param(list(CASES), ["SAT", "UNSAT"], True, id="every-decisive-record-verified"),
        pytest.param(["widget-1"], ["SAT"], True, id="one-decisive-record-verified"),
        pytest.param(["widget-3"], [], False, id="nothing-decisive"),
        pytest.param([], [], False, id="no-records"),
        pytest.param(list(CASES), ["SAT", "UNKNOWN"], False, id="one-decisive-undecided"),
        pytest.param(list(CASES), ["UNKNOWN", "UNKNOWN"], False, id="all-decisive-undecided"),
    ],
)
def test_a_kit_is_fully_replayed_only_when_every_decisive_record_is_verified_and_one_is(
    tmp_path: Path, units: list[str], answers: list[str], replayed: bool
) -> None:
    parts = bare(make_parts())
    records = [make_record(unit) for unit in units]
    evidence = packed(records)
    audit = build_audit(
        contract=CONTRACT,
        example=example_facts(CONTRACT),
        frame={"kind": "confirmation", "window": "synthetic window"},
        evidence=evidence,
        expected_refs=[("mean", unit) for unit in CASES],
        inputs={},
        made_by=MADE_BY,
        second_reader=second_reader(CONTRACT, [("mean", unit) for unit in CASES], records),
    )
    audit = evidenced(audit)
    build_replay_kit(tmp_path / "kit", **{**parts, "evidence": evidence, "audit": audit})
    solver = FakeSolver([Verdict(answer) for answer in answers])
    result = verify_replay_kit(tmp_path / "kit", solver=solver)
    assert result.fully_replayed is replayed
    assert result.verified + result.inconclusive == len(records)


def test_a_result_lists_the_first_twenty_unverified_and_still_finds_a_later_decisive_one(
    tmp_path: Path,
) -> None:
    records = [make_record(f"unit-{number:02}", case=EMPTY) for number in range(25)]
    records.append(make_record("unit-99", case=FEASIBLE))
    build_replay_kit(tmp_path / "kit", **bare(make_parts(records=records)))
    result = verify_replay_kit(tmp_path / "kit")
    assert (result.verified, result.inconclusive) == (0, 26)
    assert [item["unit_ref"] for item in result.unverified] == [f"unit-{number:02}" for number in range(20)]
    assert result.blocking is not None and result.blocking["unit_ref"] == "unit-99"
    assert not result.fully_replayed


def test_a_line_that_is_no_record_is_refused_before_the_next_is_parsed(tmp_path: Path) -> None:
    data = b"[[]]\nnot json\n"
    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence" / f"{sha256_hex(data)}.jsonl").write_bytes(data)
    packs = replaykit.kit_packs(tmp_path, {"packs": [{"sha256": sha256_hex(data)}]})
    refusal(lambda: list(packs), "schema_invalid")


def test_the_schema_of_a_kit_record_is_checked_once(kit: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checked: list[str] = []

    def counting(kind: str, instance: Any) -> None:
        checked.extend([kind] if kind == "evidence" else [])
        validate_instance(kind, instance)

    monkeypatch.setattr(replaykit, "validate_instance", counting)
    monkeypatch.setattr(evidence, "validate_instance", counting)
    result = verify_replay_kit(kit, solver=run_solver)
    assert len(checked) == result.verified + result.inconclusive


@pytest.mark.parametrize("edit", ["verdicts", "rows"])
def test_a_kit_without_a_manifest_holds_the_second_readers_counts_to_the_audit(
    tmp_path: Path, edit: str
) -> None:
    parts = make_parts()
    del parts["manifest"], parts["attestation"]
    verify_replay_kit(write_kit(tmp_path / "honest", parts))
    block = parts["audit"]["second_reader"]
    if edit == "rows":
        counted = {**block, "rows": dict.fromkeys(block["rows"], 0)}
    else:
        said = block["verdicts"]["mean"]
        counted = {**block, "verdicts": {"mean": {**said, "agreed": said["agreed"] + 1}}}
    parts["audit"] = {**parts["audit"], "second_reader": counted}
    refusal(lambda: verify_replay_kit(write_kit(tmp_path / "kit", parts)), "audit_mismatch")


def test_attestation_counts_must_match_even_after_resealing(tmp_path: Path) -> None:
    parts = attested(make_parts(), finding_counts={"undecided": 1})
    kit = write_kit(tmp_path / "miscounted", parts)
    refusal(lambda: verify_replay_kit(kit), "attestation_mismatch")


@pytest.mark.parametrize("change", [{"counts": {"rule-holds": 1}}, {"digest": "f" * 64}])
def test_review_totals_and_digest_must_match_published_history(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    from bettong.publication import claim_digest_for

    parts = make_parts()
    manifest = parts["manifest"]
    manifest["reviews"].update(change)
    manifest["claim_digest"] = claim_digest_for(manifest)
    kit = write_kit(tmp_path / "miscounted", attested(parts))
    refusal(lambda: verify_replay_kit(kit), "review_mismatch")
