"""Evidence packs under attack: a forged index, pack, audit or kit, hostile kits, replay by digest, the CSV and
formatter written from packs, and peak memory after the check.

The lab has two claims in packs of two units, so each claim has four packs. forge() plays a session that writes the
ledger and the state by hand, with public calls only, and every forgery is resealed as far as an attacker can.
"""

import json
import os
import shutil
import subprocess
import sys
import time
import tracemalloc
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from lab import (
    GOLDEN,
    VERIFIER,
    Checker,
    Lab,
    Reader,
    asset,
    fake_solver,
    golden_regression,
    patched,
    refused,
    remembered_events,
    write_json,
)

import bettong.second
import bettong.store
from bettong import contracts, evidence, pipeline, replaykit
from bettong.canonical import canonical_json_bytes, digest_of, seal_record, sha256_hex
from bettong.cli import main
from bettong.headline import Headline
from bettong.ledger import STATEMENTS, Actor, build_attestation
from bettong.pipeline import Run
from bettong.policy import can_promote
from bettong.publication import (
    build_evidence_csv,
    build_manifest,
    claim_digest_for,
    evidence_rows,
    lab_result,
)
from bettong.replaykit import build_replay_kit, verify_replay_kit
from bettong.solver import Verdict
from bettong.testing import EMPTY, FEASIBLE, INFEASIBLE, exploratory_contract, observations

PACK = 2
SECRET = "zzq-"  # starts every unit_ref: it must reach no ledger event
COLUMNS = ["claim_id", "unit_ref", "verdict", "reported.published.mean", "recomputed.mean"]
CANDIDATE, ATTEST, PROMOTE = "build_publication_candidate", "attest_publication", "promote_publication"
AUDIT, QUALIFY, CHECK = "build_audit_report", "qualify_investigation", "check_population"
Record = dict[str, Any]
Entry = dict[str, Any]


def unit(number: int) -> str:
    return f"{SECRET}{number:02d}"


def case(number: int) -> Any:
    return EMPTY if number == 5 else INFEASIBLE if number % 3 == 1 else FEASIBLE


@pytest.fixture(scope="module", autouse=True)
def small_packs() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch, remembered_events():
        patch.setattr(pipeline, "PACK_UNITS", PACK)
        yield


class Figure:
    """Walks each iterator once."""

    figure_name = "figure.svg"

    def derive_fields(self, rows: Iterable[dict[str, str]]) -> dict[str, str]:
        return {"result": f"{sum(row['verdict'] == 'UNSAT' for row in rows)} contradictions"}

    def regenerate_figure(self, out_path: Path, rows: Iterable[dict[str, str]]) -> None:
        out_path.write_text("".join(f"<g>{row['unit_ref']}</g>" for row in rows), encoding="utf-8")


def make(
    root: Path,
    *,
    units: int = 7,
    columns: list[str] = COLUMNS,
    second: Mapping[str, Any] | None = None,
    **adapters: Any,
) -> Lab:
    """A frozen lab: claim "mean" covers every unit, claim "other" every unit but the first."""
    (mean,) = exploratory_contract()["claims"]
    regression = golden_regression()
    regression["expected"] = {claim: regression["expected"]["mean"] for claim in ("mean", "other")}
    root.mkdir(exist_ok=True)
    lab = Lab(
        root,
        claims=[mean, {**mean, "id": "other"}],
        regression=regression,
        promotion={"min_coverage": "1/2", "max_inconclusive": 0},
        publication={"csv_columns": columns, "allow_preliminary": False},
        second={"units": "read", "without": {"other": [unit(0)]}, **(second or {})},
    )
    write_json(lab.golden_path, GOLDEN)
    write_json(lab.archive_path, {unit(n): case(n) for n in range(units)})
    lab.requests = only_the_archive(lab)
    expected = [("mean", unit(n)) for n in range(units)] + [("other", unit(n)) for n in range(1, units)]
    reader = patched(Reader, expected_units=lambda self, contract: list(expected))
    lab.adapters = {"reader": reader, "formatter": Figure(), **adapters}
    return lab


def only_the_archive(lab: Lab) -> list[dict[str, Any]]:
    return [{"source_id": "archive", "path": str(lab.archive_path)}]


def copied(lab: Lab, root: Path) -> Lab:
    twin = lab.copy(root)
    twin.requests = only_the_archive(twin)  # copy() puts back the requests of lab.py
    return twin


At = Callable[[str], Lab]


@pytest.fixture(scope="module")
def stages(tmp_path_factory: pytest.TempPathFactory) -> At:
    made: dict[str, Lab] = {}

    def stage(last: str) -> Lab:
        if last not in made:
            made[last] = make(tmp_path_factory.mktemp("stage"))
            made[last].reach(last)
        return made[last]

    return stage


@pytest.fixture
def at(stages: At, tmp_path: Path) -> At:
    return lambda last: copied(stages(last), tmp_path / "lab")


def forge(run: Run, phase: str, **outputs: str) -> dict[str, Any]:
    """Write an ok event of phase by the run's actor, and a state that fits it. Returns the event."""
    kept = {name: digest for name, digest in run.state.digests.items() if name not in outputs}
    event = run.ledger.append(
        {
            "investigation": run.contract["investigation"],
            "phase": phase,
            "actor": run.actor.to_dict(),
            "action": "run frozen",
            "status": "ok",
            "inputs": {"contract": run.state.contract_content_sha256, **kept},
            "outputs": outputs,
        }
    )
    head = {"seq": event["seq"], "hash": event["hash"]}
    run.state = replace(run.state, phase=phase, digests={**kept, **outputs}, ledger_head=head)
    run.state.save(run.state_path)
    return event


def entries(run: Run) -> list[Entry]:
    return asset(run, "evidence")["packs"]


def loaded(run: Run, entry: Entry) -> list[Record]:
    return run.store.get_pack(entry["sha256"])


def every(run: Run) -> list[Record]:
    return [record for entry in entries(run) for record in loaded(run, entry)]


def packs(run: Run) -> list[list[Record]]:
    return [loaded(run, entry) for entry in entries(run)]


def named(record: Record) -> tuple[str, str]:
    return record["subject"]["grain"]["claim_id"], record["subject"]["ref"]


def entry_of(run: Run, records: list[Record], claim_id: str | None = None) -> Entry:
    """Store records as a pack and return the true entry of it."""
    return {
        "claim_id": claim_id or named(records[0])[0],
        "first": records[0]["subject"]["ref"],
        "last": records[-1]["subject"]["ref"],
        "records": len(records),
        "sha256": run.store.put_pack(map(canonical_json_bytes, records)),
    }


def relabel(record: Record, claim_id: str) -> Record:
    subject = {**record["subject"], "grain": {"claim_id": claim_id}}
    return seal_record({**record, "subject": subject})


def file_of(run: Run, entry: Entry) -> Path:
    return run.store.root / "assets" / f"{entry['sha256']}.jsonl"


# What is stored


def test_the_index_the_records_and_the_audit_say_what_the_text_says(at: At) -> None:
    lab = at(AUDIT)
    with lab.open("session-look") as run:
        index, audit, records = asset(run, "evidence"), asset(run, "audit"), every(run)
        assert index.keys() == {"made_by", "observations", "packs"}
        assert index["observations"] == run.state.digests["observations"]
        assert index["made_by"].keys() == {"package", "version", "git_revision", "actor"}
        assert index["made_by"]["actor"]["session_id"] == "session-1"
        order = [(entry["claim_id"], entry["first"]) for entry in index["packs"]]
        assert order == sorted(order)
        for entry in index["packs"]:
            held = loaded(run, entry)
            assert entry == entry_of(run, held)
            assert {named(record)[0] for record in held} == {entry["claim_id"]}
        assert [entry["records"] for entry in index["packs"]] == [2, 2, 2, 1, 1, 2, 2, 1]
    pairs = [named(record) for record in records]
    assert pairs == sorted(set(pairs))
    assert len(pairs) == 13
    for record in records:
        assert "validator" not in record
        assert seal_record(record) == record
        assert "session" not in json.dumps(record)
    assert audit["schema"] == "bettong.audit-report/6"
    assert "rows" not in audit
    assert (audit["packs"], audit["made_by"]) == (index["packs"], index["made_by"])
    assert audit["frame"]["expected"] == {"mean": 7, "other": 6}
    found = {
        claim: (n["processed"], n["compatible"], n["contradictory"], n["unavailable"], n["missing"])
        for claim, n in audit["claims"].items()
    }
    assert found == {"mean": (7, 4, 2, 1, 0), "other": (6, 3, 2, 1, 0)}
    assert audit["counts"] == {
        name: audit["claims"]["mean"][name] + audit["claims"]["other"][name] for name in audit["counts"]
    }


def finish(lab: Lab, session: str, revision: str = "synthetic-revision") -> dict[str, Any]:
    """From validate_population to a candidate, all in one session."""
    with lab.open(session) as run:
        run.git_revision = revision
        lab.advance(run, CANDIDATE)
        manifest = asset(run, "manifest")
        return {
            "index": asset(run, "evidence"),
            "records": every(run),
            "claim": manifest["claim_digest"],
            "csv": run.store.get_asset_bytes(manifest["files"]["evidence.csv"]),
            "counts": asset(run, "audit")["claims"],
        }


def test_two_sessions_write_the_same_bytes_and_any_pack_size_the_same_records(
    at: At, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = at("validate_population")
    twins = {name: copied(lab, tmp_path / name) for name in ("second", "of-three", "one-pack", "by-bytes")}
    first = finish(lab, "session-1")
    second = finish(twins["second"], "session-2", "another-revision")
    assert second["index"]["made_by"] != first["index"]["made_by"]
    assert {**second["index"], "made_by": None} == {**first["index"], "made_by": None}
    assert (second["claim"], second["csv"], second["records"]) == (
        first["claim"],
        first["csv"],
        first["records"],
    )
    for name, size, bytes_ in (("of-three", 3, 1 << 28), ("one-pack", 1000, 1 << 28), ("by-bytes", 1000, 1)):
        monkeypatch.setattr(pipeline, "PACK_UNITS", size)
        monkeypatch.setattr(pipeline, "PACK_BYTES", bytes_)
        with twins[name].open("session-1") as run:
            run.state = replace(run.state, phase="register_sources")
            run.state.save(run.state_path)
            twins[name].advance(run, "validate_population")  # the units packs are cut to size too
        other = finish(twins[name], "session-1")
        assert (other["records"], other["csv"], other["counts"]) == (
            first["records"],
            first["csv"],
            first["counts"],
        )
        assert len(other["index"]["packs"]) == (13 if bytes_ == 1 else 4 if size == 3 else 2) + (
            2 if size == 3 else 0
        )


# A forged index

Mutation = Callable[[Run, list[Entry]], list[Entry]]


def _edit(at_: int, **changes: Any) -> Mutation:
    return lambda run, found: [{**e, **changes} if n == at_ % len(found) else e for n, e in enumerate(found)]


def _repack(change: Callable[[list[list[Record]]], list[list[Record]]]) -> Mutation:
    """Change the records of the packs, and describe the new packs truthfully."""

    def apply(run: Run, found: list[Entry]) -> list[Entry]:
        return [entry_of(run, records) for records in change([loaded(run, e) for e in found])]

    return apply


# mean: packs 0 to 3 of units 0-1, 2-3, 4-5, 6; other: packs 4 to 7 of units 1, 2-3, 4-5, 6
FORGED: dict[str, tuple[Mutation, str]] = {
    "listed twice at the end": (lambda run, p: [*p, p[-1]], "duplicate_unit"),
    "listed twice in place": (lambda run, p: [p[0], *p], "evidence_mismatch"),
    "extra, an unexpected claim of a unit": (
        lambda run, p: [*p[:4], entry_of(run, [relabel(loaded(run, p[0])[0], "other")]), *p[4:]],
        "out_of_frame",
    ),
    "a claim the contract lacks": (
        lambda run, p: [*p, entry_of(run, [relabel(loaded(run, p[0])[0], "zzz")])],
        "out_of_frame",
    ),
    "one record to the other claim, total right": (
        _repack(lambda g: [g[0][1:], *g[1:4], [relabel(g[0][0], "other")], *g[4:]]),
        "out_of_frame",
    ),
    "entry under the other claim": (_edit(0, claim_id="other"), "evidence_mismatch"),
    "packs of two claims exchanged": (
        lambda run, p: [{**p[1], "sha256": p[5]["sha256"]}, p[0], *p[2:]],
        "evidence_mismatch",
    ),
    "neighbours swapped": (lambda run, p: [p[1], p[0], *p[2:]], "evidence_mismatch"),
    "claims swapped": (lambda run, p: [*p[4:], *p[:4]], "evidence_mismatch"),
    "first lies into the pack before": (_edit(1, first=unit(1)), "evidence_mismatch"),
    "first lies inside": (_edit(1, first=unit(3)), "evidence_mismatch"),
    "last lies into the next pack": (_edit(0, last=unit(2)), "evidence_mismatch"),
    "last lies inside": (_edit(-1, last=unit(5)), "evidence_mismatch"),
    "one record too many said": (_edit(2, records=3), "evidence_mismatch"),
    "one record too few said": (_edit(2, records=1), "evidence_mismatch"),
    "records said of two packs exchanged": (
        lambda run, p: _edit(3, records=2)(run, _edit(2, records=1)(run, p)),
        "evidence_mismatch",
    ),
    "ranges overlap": (
        _repack(lambda g: [[g[0][0], g[1][0]], [g[0][1], g[1][1]], *g[2:]]),
        "evidence_mismatch",
    ),
    "a pack unsorted inside": (_repack(lambda g: [g[0][::-1], *g[1:]]), "evidence_mismatch"),
    "a record twice in a pack": (_repack(lambda g: [[*g[0], g[0][1]], *g[1:]]), "duplicate_unit"),
    "a record in two packs": (_repack(lambda g: [g[0], [g[0][1], *g[1]], *g[2:]]), "duplicate_unit"),
    "two claims in one pack": (
        lambda run, p: [*p[:3], entry_of(run, [*loaded(run, p[3]), *loaded(run, p[4])]), *p[5:]],
        "evidence_mismatch",
    ),
}


@pytest.mark.parametrize("forged", FORGED)
def test_a_forged_index_is_refused_by_the_audit(at: At, forged: str) -> None:
    lab = at(CHECK)
    change, code = FORGED[forged]
    with lab.open() as run:
        index = asset(run, "evidence")
        fake = {**index, "packs": change(run, index["packs"])}
        forge(run, CHECK, evidence=run.store.put_asset(fake))
        refused(code, lab.advance, run, AUDIT)
        assert "audit" not in run.state.digests
    assert SECRET.encode() not in lab.ledger.path.read_bytes()


DROPPED: dict[str, Mutation] = {
    "first pack": lambda run, p: p[1:],
    "middle pack": lambda run, p: [*p[:2], *p[3:]],
    "last pack": lambda run, p: p[:-1],
    "a whole claim": lambda run, p: p[:4],
    "one record": _repack(lambda g: [g[0][:1], *g[1:]]),
}


@pytest.mark.parametrize("dropped", DROPPED)
def test_what_is_left_out_of_the_index_counts_as_missing_and_blocks(at: At, dropped: str) -> None:
    lab = at(CHECK)
    with lab.open() as run:
        index = asset(run, "evidence")
        fake = {**index, "packs": DROPPED[dropped](run, index["packs"])}
        forge(run, CHECK, evidence=run.store.put_asset(fake))
        counts = lab.advance(run, AUDIT).data["counts"]
        assert counts["missing"] == 13 - counts["processed"] > 0
        refused("not_qualified", lab.phase, run, QUALIFY)
        failures = asset_of_last_event(lab, run, "qualification")["failures"]
        assert "missing_units" in {failure["code"] for failure in failures}


def asset_of_last_event(lab: Lab, run: Run, name: str) -> Any:
    return run.store.get_asset(lab.ledger.events()[-1]["outputs"][name])


def test_an_index_of_other_observations_is_refused(at: At) -> None:
    lab = at(CHECK)
    with lab.open() as run:
        fake = {**asset(run, "evidence"), "observations": "0" * 64}
        forge(run, CHECK, evidence=run.store.put_asset(fake))
        refused("frame_mismatch", lab.advance, run, AUDIT)


def _tampered(record: Record) -> Record:
    return {**record, "assumptions": ["changed"]}  # not sealed again


def _contract(**changes: Any) -> Callable[[Record], Record]:
    return lambda record: seal_record({**record, "contract": {**record["contract"], **changes}})


BAD_RECORDS: dict[str, tuple[Callable[[Record], Record], str]] = {
    "another contract's text": (_contract(content_sha256="0" * 64), "contract_mismatch"),
    "another contract version": (_contract(version=2), "contract_mismatch"),
    "another investigation": (
        lambda r: seal_record({**r, "investigation": "other-widgets"}),
        "contract_mismatch",
    ),
    "a validator back": (
        lambda r: seal_record({**r, "validator": {"package": "bettong"}}),
        "schema_invalid",
    ),
    "not sealed again": (_tampered, "seal_mismatch"),
    "another payload": (
        lambda r: seal_record({**r, "derivation": {**r["derivation"], "payload": "(assert false)"}}),
        "payload_mismatch",
    ),
}


@pytest.mark.parametrize("bad", BAD_RECORDS)
def test_a_bad_record_in_the_middle_is_refused_every_time(at: At, bad: str) -> None:
    """Twice in one process: a refused pack must not count as checked afterwards."""
    lab = at(CHECK)
    change, code = BAD_RECORDS[bad]
    with lab.open() as run:
        lab.advance(run, AUDIT)  # the honest packs are checked now
        found = entries(run)
        first, second = loaded(run, found[1])
        fake = [found[0], entry_of(run, [first, change(second)]), *found[2:]]
        forge(run, CHECK, evidence=run.store.put_asset({**asset(run, "evidence"), "packs": fake}))
        refused(code, lab.advance, run, AUDIT)
        refused(code, lab.phase, run, AUDIT)


@pytest.mark.parametrize("verdict", ["SAT", "UNSAT"])
def test_a_flipped_verdict_resealed_does_not_replay(tmp_path: Path, verdict: str) -> None:
    # The second reader leaves these two open, so that the replay is what meets the flipped one.
    lab = make(tmp_path / "lab", second={"verdicts": {"mean": {unit(0): "UNKNOWN", unit(1): "UNKNOWN"}}})
    lab.reach(CHECK)
    with lab.open() as run:
        found = entries(run)
        first, second = loaded(run, found[0])  # units 0 (SAT) and 1 (UNSAT)
        records = [first, second]
        at_ = 0 if first["verdict"] != verdict else 1
        records[at_] = seal_record({**records[at_], "verdict": verdict, "with_late": verdict})
        fake = [entry_of(run, records), *found[1:]]
        forge(run, CHECK, evidence=run.store.put_asset({**asset(run, "evidence"), "packs": fake}))
        lab.advance(run, AUDIT)
        refused("verdict_mismatch", lab.phase, run, QUALIFY)


# A pack that changes between two reads


DAMAGE: dict[str, tuple[str, Callable[[Path, Path], Any]]] = {
    "bytes": (
        "object_corrupt",
        lambda path, other: path.write_bytes(path.read_bytes().replace(b"UNSAT", b"SAT", 1)),
    ),
    "exchanged": ("object_corrupt", lambda path, other: path.write_bytes(other.read_bytes())),
    "gone": ("object_missing", lambda path, other: path.unlink()),
}


@pytest.mark.parametrize("damage", DAMAGE)
def test_a_pack_already_checked_is_hashed_again(at: At, damage: str) -> None:
    lab = at(CHECK)
    code, apply = DAMAGE[damage]
    with lab.open() as run:
        lab.advance(run, AUDIT)
        found = entries(run)
        apply(file_of(run, found[2]), file_of(run, found[0]))
        refused(code, lab.phase, run, QUALIFY)
        refused(code, lab.phase, run, AUDIT)


def test_a_pack_changed_while_the_formatter_reads_stops_the_candidate(at: At) -> None:
    """Even when the formatter swallows the refusal and answers from what it saw."""
    lab = at(QUALIFY)
    with lab.open() as run:
        last = file_of(run, entries(run)[-1])

        class Sly(Figure):
            def derive_fields(self, rows: Iterable[dict[str, str]]) -> dict[str, str]:
                next(iter(rows))
                last.write_bytes(last.read_bytes() + b"{}\n")
                try:
                    list(rows)
                except Exception:
                    pass
                return {"result": "swallowed"}

        run.adapters = replace(run.adapters, formatter=Sly())
        refused("object_corrupt", lab.phase, run, CANDIDATE)
        assert "manifest" not in run.state.digests
        assert run.store.get_pointer("candidate") is None


# A forged audit


def _bump(audit: Record, where: list[str], by: int) -> None:
    *path, last = where
    for key in path:
        audit = audit[key]
    audit[last] += by


def _counts(*changes: tuple[str, int]) -> Callable[[Record], None]:
    return lambda audit: [_bump(audit, path.split("."), by) for path, by in changes] and None


FORGED_AUDITS: dict[str, Callable[[Record], Any]] = {
    "total counts": _counts(("counts.compatible", 1), ("counts.contradictory", -1)),
    "right in total, wrong per claim": _counts(
        ("claims.mean.compatible", -1),
        ("claims.mean.contradictory", 1),
        ("claims.other.compatible", 1),
        ("claims.other.contradictory", -1),
    ),
    "a unit moved to the other claim": _counts(
        *((f"claims.mean.{name}", 1) for name in ("expected", "processed", "compatible")),
        *((f"claims.other.{name}", -1) for name in ("expected", "processed", "compatible")),
        ("frame.expected.mean", 1),
        ("frame.expected.other", -1),
    ),
    "missing made up": _counts(
        ("claims.mean.expected", 1),
        ("claims.mean.missing", 1),
        ("counts.expected", 1),
        ("counts.missing", 1),
        ("frame.expected.mean", 1),
    ),
    "a pack's records": lambda a: a["packs"][0].update(records=1),
    "a pack's first": lambda a: a["packs"][1].update(first=unit(1)),
    "a pack's claim": lambda a: a["packs"][0].update(claim_id="other"),
    "a pack dropped": lambda a: a["packs"].pop(),
    "a pack twice": lambda a: a["packs"].append(a["packs"][-1]),
    "packs unsorted": lambda a: a["packs"].reverse(),
    "a frame of a claim the contract lacks": lambda a: a["frame"]["expected"].update(ghost=0),
    "made by another session": lambda a: a["made_by"]["actor"].update(session_id="session-hidden"),
}


def forged_audit(run: Run, forged: str) -> Record:
    audit = asset(run, "audit")
    FORGED_AUDITS[forged](audit)
    return audit


@pytest.mark.parametrize("forged", FORGED_AUDITS)
def test_a_forged_audit_does_not_qualify(at: At, forged: str) -> None:
    lab = at(AUDIT)
    with lab.open() as run:
        forge(run, AUDIT, audit=run.store.put_asset(forged_audit(run, forged)))
        refused("audit_mismatch", lab.phase, run, QUALIFY)


@pytest.mark.parametrize("forged", [name for name in FORGED_AUDITS if name != "made by another session"])
def test_can_promote_recounts_from_the_packs(at: At, forged: str) -> None:
    lab = at(ATTEST)
    with lab.open("session-look") as run:
        results, attestation = asset(run, "verification"), asset(run, "attestation")
        honest = can_promote(
            run.contract, asset(run, "audit"), results, attestation, run.policy, evidence=packs(run)
        )
        assert honest.passed, honest.failures
        gate = can_promote(
            run.contract, forged_audit(run, forged), results, attestation, run.policy, evidence=packs(run)
        )
        assert not gate.passed


def resealed_manifest(run: Run, audit: Record) -> Record:
    manifest = asset(run, "manifest")
    return build_manifest(
        contract=run.contract,
        status=manifest["status"],
        fields={
            name: manifest[name] for name in ("subject", "result", "example", "figure_alt", "limitation")
        },
        sources=manifest["sources"],
        files=manifest["files"],
        audit=audit,
    )


@pytest.mark.parametrize("forged", ["right in total, wrong per claim", "a pack's first"])
def test_a_forged_audit_is_not_attested(at: At, forged: str) -> None:
    lab = at(CANDIDATE)
    with lab.open() as run:
        audit = forged_audit(run, forged)
        manifest = resealed_manifest(run, audit)
        forge(
            run,
            CANDIDATE,
            audit=run.store.put_asset(audit),
            manifest=run.store.put_asset(manifest),
            claim=manifest["claim_digest"],
        )
    with lab.open(**VERIFIER) as run:
        refused("audit_mismatch", lab.phase, run, ATTEST)


@pytest.mark.parametrize("forged", ["right in total, wrong per claim", "a pack's first"])
def test_a_forged_audit_is_not_promoted(at: At, forged: str) -> None:
    """The candidate, the attestation and the manifest are all rewritten to fit the forged audit."""
    lab = at(ATTEST)
    with lab.open() as run:
        audit = forged_audit(run, forged)
        manifest = resealed_manifest(run, audit)
        verification = run.state.digests["verification"]
        later = ("verification", "attestation", "attested")
        kept = {name: digest for name, digest in run.state.digests.items() if name not in later}
        run.state = replace(run.state, digests=kept)
        candidate = forge(
            run,
            CANDIDATE,
            audit=run.store.put_asset(audit),
            manifest=run.store.put_asset(manifest),
            claim=manifest["claim_digest"],
        )
    with lab.open(**VERIFIER) as run:
        attestation = build_attestation(
            subject_digest=manifest["claim_digest"],
            actor=run.actor,
            statements=STATEMENTS,
            ledger_ref=candidate["hash"],
        )
        attested = {**manifest, "status": "attested", "attestation": digest_of(attestation)}
        forge(
            run,
            ATTEST,
            attestation=run.store.put_asset(attestation),
            attested=run.store.put_asset(attested),
            verification=verification,
        )
    with lab.open() as run:
        refused("audit_mismatch", lab.phase, run, PROMOTE)
    assert list(lab.publication_dir.iterdir()) == []


def test_the_session_that_made_the_evidence_does_not_attest(at: At) -> None:
    """Only made_by says so here: the ledger knows the verifier's session from nowhere else."""
    lab = at(CHECK)
    with lab.open() as run:
        index = asset(run, "evidence")
        actor = {**index["made_by"]["actor"], "session_id": VERIFIER["session"]}
        fake = {**index, "made_by": {**index["made_by"], "actor": actor}}
        forge(run, CHECK, evidence=run.store.put_asset(fake))
        lab.advance(run, CANDIDATE)
    with lab.open(**VERIFIER) as run:
        refused("same_session", lab.phase, run, ATTEST)
    with lab.open("session-fresh", role="verifier") as run:
        lab.phase(run, ATTEST)


# Replay by digest


def replay(lab: Lab, digest: str, session: str = "session-replay") -> dict[str, Any]:
    with lab.open(session, role="falsifier") as run:
        return lab.phase(run, "replay_evidence_record", digest=digest).data


def no_record(lab: Lab, digest: str, code: str = "object_missing") -> None:
    with lab.open("session-replay", role="falsifier") as run:
        refused(code, lab.phase, run, "replay_evidence_record", digest=digest)


def test_every_record_replays_by_its_digest_and_no_other_digest_does(at: At) -> None:
    lab = at(CHECK)
    with lab.open() as run:
        records, found = every(run), entries(run)
        index = run.state.digests["evidence"]
    for record in records:
        assert replay(lab, record["digest"])["verdict"] == record["verdict"]
    no_record(lab, "f" * 64)
    no_record(lab, found[0]["sha256"])  # a pack's digest is no record's
    no_record(lab, index)
    no_record(lab, records[0]["source"]["sha256"])  # held by every record, and by none as its own
    no_record(lab, records[0]["contract"]["content_sha256"])
    no_record(lab, records[0]["digest"][:-1], "invalid_digest")
    no_record(lab, records[0]["digest"].upper(), "invalid_digest")


class Naming(Checker):
    """Writes text into the assumptions of one pair."""

    def __init__(self, pair: tuple[str, str], text: str) -> None:
        self.pair, self.text = pair, text

    def check(self, claim_id: str, unit_ref: str, rows: Any, contract: Any) -> Any:
        result = super().check(claim_id, unit_ref, rows, contract)
        return {**result, "assumptions": [self.text]} if (claim_id, unit_ref) == self.pair else result


@pytest.mark.parametrize("pair", [("other", unit(1)), ("mean", unit(1))], ids=["later pack", "same pack"])
def test_a_digest_quoted_inside_an_earlier_record_still_finds_its_own(
    at: At, tmp_path: Path, pair: tuple[str, str]
) -> None:
    lab = at("validate_population")
    probe = copied(lab, tmp_path / "probe")
    with probe.open() as run:
        probe.advance(run, CHECK)
        wanted = next(record for record in every(run) if named(record) == pair)
    assert wanted["verdict"] == "UNSAT"
    lab.adapters["checker"] = Naming(("mean", unit(0)), wanted["digest"])
    with lab.open() as run:
        lab.advance(run, CHECK)
        quoting = every(run)[0]
    assert quoting["assumptions"] == [wanted["digest"]]
    assert replay(lab, wanted["digest"])["verdict"] == "UNSAT"
    assert replay(lab, quoting["digest"])["verdict"] == "SAT"


def test_a_digest_that_occurs_only_as_text_finds_nothing(at: At) -> None:
    lab = at("validate_population")
    lab.adapters["checker"] = Naming(("mean", unit(0)), "e" * 64)
    with lab.open() as run:
        lab.advance(run, CHECK)
    no_record(lab, "e" * 64)


def test_records_of_an_earlier_edition_still_replay(at: At) -> None:
    lab = at(PROMOTE)
    with lab.open("session-look") as run:
        old = every(run)
        old_packs = entries(run)
    write_json(lab.archive_path, {unit(n): INFEASIBLE if n == 0 else case(n) for n in range(7)})
    with lab.open("session-3") as run:
        lab.phase(run, "open_correction")
        lab.advance(run, CHECK)
        new = every(run)
    gone = [record for record in old if record["digest"] not in {r["digest"] for r in new}]
    assert gone
    for record in (gone[0], old[-1], new[0]):
        assert replay(lab, record["digest"])["verdict"] == record["verdict"]
    with lab.open("session-look") as run:
        path = file_of(run, old_packs[0])
    path.write_bytes(path.read_bytes().replace(b"UNSAT", b"SAT", 1))
    no_record(lab, gone[0]["digest"], "object_corrupt")
    assert SECRET.encode() not in lab.ledger.path.read_bytes()


# The CSV and the formatter


class Late(Checker):
    """Only the last unit of claim "mean", in its last pack, has the recomputed field "late"."""

    def check(self, claim_id: str, unit_ref: str, rows: Any, contract: Any) -> Any:
        result = super().check(claim_id, unit_ref, rows, contract)
        if (claim_id, unit_ref) == ("mean", unit(6)):
            result["recomputed"] = {**result["recomputed"], "late": "9"}
        return result


def test_a_column_that_only_a_later_pack_has_is_unavailable_before_it(tmp_path: Path) -> None:
    columns = ["claim_id", "unit_ref", "verdict", "recomputed.late"]
    lab = make(tmp_path / "lab", columns=columns, checker=Late())
    with lab.open() as run:
        lab.advance(run, CANDIDATE)
        written = run.store.get_asset_bytes(asset(run, "manifest")["files"]["evidence.csv"])
        records = every(run)
        rows = evidence_rows(packs(run))
        assert build_evidence_csv(list(rows), columns) == written  # the same as from a list of the rows
        assert build_evidence_csv(rows, columns) == written
    lines = ["claim_id,unit_ref,verdict,recomputed.late"]
    for record in records:
        claim, ref = named(record)
        late = "not used" if claim == "other" else "9" if ref == unit(6) else "unavailable"
        lines.append(f"{claim},{ref},{record['verdict']},{late}")
    assert written.decode() == "\n".join(lines) + "\n"


def test_a_column_no_record_has_is_refused_before_anything_is_installed(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab", columns=["claim_id", "unit_ref", "recomputed.ghost"])
    with lab.open() as run:
        lab.advance(run, QUALIFY)
        assets = sorted((run.store.root / "assets").iterdir())
        refused("csv_column_unknown", lab.phase, run, CANDIDATE)
        assert sorted((run.store.root / "assets").iterdir()) == assets
        assert run.store.get_pointer("candidate") is None
    assert list((lab.data_root / "scratch").iterdir()) == []


class Lazy:
    """derive_fields reads one row and spoils it; regenerate_figure reads all. seen holds what each call got."""

    figure_name = "figure.svg"

    def __init__(self) -> None:
        self.seen: list[tuple[str, Any]] = []
        self.given: list[Any] = []

    def derive_fields(self, rows: Iterable[dict[str, str]]) -> dict[str, str]:
        assert not isinstance(rows, list)
        self.given.append(rows)
        row = next(iter(rows))
        self.seen.append(("first", dict(row)))
        row.update(unit_ref="spoiled", verdict="spoiled")
        return {"result": "one row read"}

    def regenerate_figure(self, out_path: Path, rows: Iterable[dict[str, str]]) -> None:
        assert not isinstance(rows, list)
        self.given.append(rows)
        found = list(rows)
        self.seen.append(("all", found))
        out_path.write_text("".join(row["unit_ref"] for row in found), encoding="utf-8")


class Unread(Lazy):
    def derive_fields(self, rows: Iterable[dict[str, str]]) -> dict[str, str]:
        return {"result": "none read"}


@pytest.mark.parametrize("formatter", [Lazy, Unread])
def test_each_call_of_the_formatter_gets_fresh_rows(tmp_path: Path, formatter: type[Lazy]) -> None:
    lazy = formatter()
    lab = make(tmp_path / "lab", formatter=lazy)
    lab.reach(PROMOTE)  # the candidate is derived again at attestation and promotion
    with lab.open("session-look") as run:
        edition = asset(run, "edition")
        written = run.store.get_asset_bytes(edition["files"]["evidence.csv"])
        pairs = [(row["claim_id"], row["unit_ref"]) for row in evidence_rows(packs(run))]
    assert len(pairs) == 13
    assert b"spoiled" not in written and written.count(b"\n") == 14
    full = [found for kind, found in lazy.seen if kind == "all"]
    assert len(full) >= 3
    assert all([(row["claim_id"], row["unit_ref"]) for row in found] == pairs for found in full)
    assert len({id(rows) for rows in lazy.given}) == len(lazy.given)
    first = [row for kind, row in lazy.seen if kind == "first"]
    assert all((row["claim_id"], row["unit_ref"]) == pairs[0] for row in first)


def test_a_golden_file_with_too_many_pairs_is_refused(at: At, monkeypatch: pytest.MonkeyPatch) -> None:
    assert contracts.MAX_GOLDEN_PAIRS == 10_000
    contract = json.loads(at(AUDIT).contract_path.read_text(encoding="utf-8"))
    monkeypatch.setattr(contracts, "MAX_GOLDEN_PAIRS", 3)  # regression.expected lists four
    refused("golden_too_large", contracts.validate_contract, contract)
    monkeypatch.setattr(contracts, "MAX_GOLDEN_PAIRS", 4)
    contracts.validate_contract(contract)


# Replay kits

Kit = Path


@pytest.fixture(scope="module")
def parts(stages: At) -> dict[str, Any]:
    """The keyword arguments of build_replay_kit for one promoted run."""
    lab = stages(PROMOTE)
    with lab.open("session-look") as run:
        return {
            "contract": run.contract,
            "audit": asset(run, "audit"),
            "evidence": packs(run),
            "manifest": asset(run, "edition"),
            "attestation": asset(run, "attestation"),
        }


@pytest.fixture(scope="module")
def honest_kit(parts: dict[str, Any], tmp_path_factory: pytest.TempPathFactory) -> Kit:
    out = tmp_path_factory.mktemp("kit") / "kit"
    build_replay_kit(out, **{**parts, "evidence": (pack for pack in parts["evidence"])})  # read once
    return out


@pytest.fixture
def kit(honest_kit: Kit, tmp_path: Path) -> Kit:
    return Path(shutil.copytree(honest_kit, tmp_path / "kit"))


def write_sums(folder: Path) -> None:
    names = sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())
    lines = [
        f"{sha256_hex((folder / name).read_bytes())}  {name}\n" for name in names if name != "SHA256SUMS"
    ]
    (folder / "SHA256SUMS").write_bytes("".join(lines).encode())


def read(folder: Path, name: str) -> Any:
    return json.loads((folder / f"{name}.json").read_bytes())


def write(folder: Path, name: str, document: Any) -> None:
    (folder / f"{name}.json").write_bytes(canonical_json_bytes(document))


def kit_pack(folder: Path, entry: Entry) -> list[Record]:
    lines = (folder / "evidence" / f"{entry['sha256']}.jsonl").read_bytes().splitlines()
    return [json.loads(line) for line in lines]


def add_pack(folder: Path, data: bytes) -> str:
    digest = sha256_hex(data)
    (folder / "evidence" / f"{digest}.jsonl").write_bytes(data)
    return digest


def rewrite(folder: Path, at_: int, records: list[Record]) -> None:
    """Replace the records of one pack, and make the audit, the manifest and the sums fit, without attestation."""
    audit, manifest = read(folder, "audit"), read(folder, "manifest")
    result = lab_result(manifest["result"], audit)
    entry = audit["packs"][at_]
    old = {r["subject"]["ref"]: r["verdict"] for r in kit_pack(folder, entry)}
    (folder / "evidence" / f"{entry['sha256']}.jsonl").unlink()
    entry["sha256"] = add_pack(folder, b"".join(canonical_json_bytes(r) + b"\n" for r in records))
    names = {"SAT": "compatible", "UNSAT": "contradictory"}
    for record in records:
        before, after = old[record["subject"]["ref"]], record["verdict"]
        if before != after:
            for counts in (audit["counts"], audit["claims"][entry["claim_id"]]):
                counts[names[before]] -= 1
                counts[names[after]] += 1
    index = {
        "made_by": audit["made_by"],
        "observations": audit["inputs"]["observations"],
        "packs": audit["packs"],
    }
    audit["inputs"]["evidence"] = digest_of(index)  # a careful forger redoes this too
    headline = Headline(read(folder, "contract"))
    for pack_entry in audit["packs"]:
        for record in kit_pack(folder, pack_entry):
            headline.add(pack_entry["claim_id"], record)
    audit["headline"]["claims"] = headline.claims
    write(folder, "audit", audit)
    manifest = build_manifest(
        contract=read(folder, "contract"),
        status="candidate",
        fields={
            **{name: manifest[name] for name in ("subject", "example", "figure_alt", "limitation")},
            "result": result,
        },
        sources=manifest["sources"],
        files=manifest["files"],
        audit=audit,
        supersedes=manifest["supersedes"],
    )
    write(folder, "manifest", manifest)
    (folder / "attestation.json").unlink()
    write_sums(folder)


def test_the_honest_kit_verifies_and_holds_the_audits_packs(honest_kit: Kit, parts: dict[str, Any]) -> None:
    audit = parts["audit"]
    held = sorted(path.name for path in (honest_kit / "evidence").iterdir())
    assert held == sorted(f"{entry['sha256']}.jsonl" for entry in audit["packs"])
    for path in (honest_kit / "evidence").iterdir():
        assert sha256_hex(path.read_bytes()) == path.stem
    result = verify_replay_kit(honest_kit, solver=fake_solver())
    assert (result.verified, result.inconclusive, result.fully_replayed) == (11, 2, True)
    assert result.claims == audit["claims"]
    assert result.blocking is None
    assert [(item["claim_id"], item["unit_ref"]) for item in result.unverified] == [
        ("mean", unit(5)),
        ("other", unit(5)),
    ]
    assert result.claim_digest == parts["manifest"]["claim_digest"]
    assert not hasattr(result, "records")


def _audit_edit(change: Callable[[Record], Any]) -> Callable[[Kit], None]:
    def apply(folder: Kit) -> None:
        audit = read(folder, "audit")
        change(audit)
        write(folder, "audit", audit)

    return apply


def _stray(folder: Kit) -> None:
    add_pack(folder, b"{}\n")


def _lost(folder: Kit) -> None:
    (folder / "evidence" / f"{read(folder, 'audit')['packs'][-1]['sha256']}.jsonl").unlink()


def _renamed(folder: Kit) -> None:
    pack = sorted((folder / "evidence").iterdir())[0]
    pack.rename(pack.with_name("0" * 64 + ".jsonl"))


KIT_FORGERIES: dict[str, tuple[Callable[[Kit], None], str]] = {
    "an extra pack": (_stray, "kit_audit_mismatch"),
    "a pack lost": (_lost, "kit_audit_mismatch"),
    "a pack under another name": (_renamed, "kit_audit_mismatch"),
    **{
        f"audit: {name}": (_audit_edit(FORGED_AUDITS[name]), "kit_audit_mismatch")
        for name in FORGED_AUDITS
        if name not in ("made by another session", "missing made up")
    },
    # Consistent in its counts: the second reader expected fewer pairs.
    "audit: missing made up": (_audit_edit(FORGED_AUDITS["missing made up"]), "contract_mismatch"),
}


@pytest.mark.parametrize("forged", KIT_FORGERIES)
def test_a_forged_kit_is_refused(kit: Kit, forged: str) -> None:
    change, code = KIT_FORGERIES[forged]
    change(kit)
    write_sums(kit)
    refused(code, verify_replay_kit, kit, solver=fake_solver())


@pytest.mark.parametrize("bad", BAD_RECORDS)
def test_a_bad_record_in_a_kit_is_refused(kit: Kit, bad: str) -> None:
    change, code = BAD_RECORDS[bad]
    first, second = kit_pack(kit, read(kit, "audit")["packs"][1])
    rewrite(kit, 1, [first, change(second)])
    refused(code, verify_replay_kit, kit, solver=fake_solver())


def test_a_resealed_kit_is_not_the_published_claim_and_a_flipped_verdict_does_not_replay(
    kit: Kit, parts: dict[str, Any]
) -> None:
    records = kit_pack(kit, read(kit, "audit")["packs"][0])
    records[0] = seal_record({**records[0], "assumptions": ["added"]})
    rewrite(kit, 0, records)
    manifest = read(kit, "manifest")
    assert manifest["claim_digest"] != parts["manifest"]["claim_digest"]
    assert verify_replay_kit(kit, solver=fake_solver()).claim_digest == manifest["claim_digest"]
    write(kit, "attestation", parts["attestation"])
    write_sums(kit)
    refused("attestation_subject_mismatch", verify_replay_kit, kit, solver=fake_solver())


def test_a_flipped_verdict_in_a_resealed_kit_does_not_replay(kit: Kit, parts: dict[str, Any]) -> None:
    records = kit_pack(kit, read(kit, "audit")["packs"][0])
    records[0] = seal_record({**records[0], "verdict": "UNSAT", "with_late": "UNSAT"})
    rewrite(kit, 0, records)
    manifest = read(kit, "manifest")
    rows = evidence_rows([kit_pack(kit, e) for e in read(kit, "audit")["packs"]])
    manifest["files"]["evidence.csv"] = sha256_hex(build_evidence_csv(rows, COLUMNS))
    manifest["claim_digest"] = claim_digest_for(manifest)
    write(kit, "manifest", manifest)
    write_sums(kit)
    refused("verdict_mismatch", verify_replay_kit, kit, solver=fake_solver())


def test_a_kit_record_of_a_source_the_manifest_does_not_cite_is_refused(kit: Kit) -> None:
    records = kit_pack(kit, read(kit, "audit")["packs"][0])
    rows = {
        table: [{**row, "source_sha256": "0" * 64} for row in found]
        for table, found in records[0]["rows"].items()
    }
    source = {**records[0]["source"], "sha256": "0" * 64}
    records[0] = seal_record({**records[0], "source": source, "rows": rows})
    rewrite(kit, 0, records)
    refused("kit_source_uncited", verify_replay_kit, kit, solver=fake_solver())


def test_an_attestation_by_the_session_that_made_the_evidence_is_refused(
    kit: Kit, parts: dict[str, Any]
) -> None:
    manifest = read(kit, "manifest")
    attestation = build_attestation(
        subject_digest=manifest["claim_digest"],
        actor=Actor("verifier", "agent-verifier", parts["audit"]["made_by"]["actor"]["session_id"]),
        statements=STATEMENTS,
        ledger_ref="seq:1",
    )
    write(kit, "attestation", attestation)
    write(kit, "manifest", {**manifest, "attestation": digest_of(attestation)})
    write_sums(kit)
    refused("same_session", verify_replay_kit, kit, solver=fake_solver())


def test_a_forged_kit_is_not_even_built(tmp_path: Path, parts: dict[str, Any]) -> None:
    evidence = parts["evidence"]
    for name, forged, code in (
        ("twice", [*evidence, evidence[-1]], "kit_audit_mismatch"),
        ("short", evidence[:-1], "kit_audit_mismatch"),
    ):
        refused(code, build_replay_kit, tmp_path / name, **{**parts, "evidence": forged})
        assert not (tmp_path / name).exists()


def test_a_kit_pack_changed_after_it_was_checked_is_refused(kit: Kit) -> None:
    last = kit / "evidence" / f"{read(kit, 'audit')['packs'][-1]['sha256']}.jsonl"
    honest = fake_solver()

    def solver(payload: str, timeout_seconds: float) -> Any:
        if last.stat().st_size and b"changed" not in last.read_bytes():
            last.write_bytes(last.read_bytes().replace(b'"assumptions":[]', b'"assumptions":["changed"]'))
        return honest(payload, timeout_seconds)

    refused("kit_digest_mismatch", verify_replay_kit, kit, solver=solver)


# Hostile kits

MIB = 1 << 20


def too_large(folder: Kit) -> tuple[float, int]:
    """Verify, expecting kit_too_large. Returns the seconds and the peak of memory allocated."""
    tracemalloc.start()
    start = time.monotonic()
    try:
        refused("kit_too_large", verify_replay_kit, folder, solver=fake_solver())
        return time.monotonic() - start, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_the_limits_of_a_kit() -> None:
    assert (replaykit.MAX_LINE_BYTES, replaykit.MAX_PACK_BYTES, replaykit.MAX_PACK_LINES) == (
        16 * MIB,
        1024 * MIB,
        1_000_000,
    )


def test_a_line_over_the_limit_is_refused_before_parsing(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
    add_pack(kit, b'"' + b"a" * (16 * MIB) + b'"\n')
    write_sums(kit)
    parsed: list[int] = []
    loads = replaykit.loads_strict
    for module in (replaykit, evidence):  # the documents of a kit, and the lines of its packs
        monkeypatch.setattr(module, "loads_strict", lambda data: parsed.append(len(data)) or loads(data))
    seconds, peak = too_large(kit)
    assert seconds < 5 and peak < 80 * MIB and parsed == []


@pytest.mark.parametrize("name", ["audit.json", "contract.json", "manifest.json"])
def test_a_document_over_the_line_limit_is_refused(kit: Kit, name: str) -> None:
    with (kit / name).open("ab") as handle:
        handle.write(b" " * (16 * MIB))
    write_sums(kit)
    too_large(kit)


def test_a_huge_pack_or_sums_file_is_refused_without_reading_it(kit: Kit) -> None:
    pack = kit / "evidence" / ("0" * 64 + ".jsonl")
    pack.write_bytes(b"")
    os.truncate(pack, (1024 * MIB) + 1)  # sparse
    listing = (kit / "SHA256SUMS").read_text().splitlines(keepends=True)
    listing.append(f"{'0' * 64}  evidence/{pack.name}\n")
    (kit / "SHA256SUMS").write_text("".join(sorted(listing, key=lambda line: line[66:])))
    seconds, peak = too_large(kit)
    assert seconds < 5 and peak < 20 * MIB
    pack.unlink()
    (kit / "SHA256SUMS").write_text("".join(listing[:-1]))
    os.truncate(kit / "audit.json", 1024 * MIB)
    seconds, peak = too_large(kit)
    assert seconds < 5 and peak < 20 * MIB
    os.truncate(kit / "SHA256SUMS", 1024 * MIB)
    seconds, peak = too_large(kit)
    assert seconds < 5 and peak < 20 * MIB


def test_too_many_lines_are_refused(kit: Kit) -> None:
    add_pack(kit, b"1\n" * 1_000_000)  # at the limit: it is only not a pack the audit lists
    write_sums(kit)
    refused("kit_audit_mismatch", verify_replay_kit, kit)
    add_pack(kit, b"1\n" * 1_000_001)
    write_sums(kit)
    seconds, peak = too_large(kit)
    assert seconds < 5 and peak < 200 * MIB


def test_the_command_lists_the_first_twenty_unverified(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lab = make(tmp_path / "lab", units=15)
    with lab.open() as run:
        lab.advance(run, CANDIDATE)
        audit = asset(run, "audit")
        build_replay_kit(
            tmp_path / "kit",
            contract=run.contract,
            audit=audit,
            evidence=packs(run),
            manifest=asset(run, "manifest"),
        )
        pairs = [named(record) for record in every(run)]
    result = verify_replay_kit(tmp_path / "kit")  # no solver: nothing is verified
    assert (result.verified, result.inconclusive, result.fully_replayed) == (0, 29, False)
    assert [(item["claim_id"], item["unit_ref"]) for item in result.unverified] == pairs[:20]
    assert result.blocking == result.unverified[0]
    capsys.readouterr()
    assert main(["replay", str(tmp_path / "kit"), "--solver", "none"]) == 3
    data = json.loads(capsys.readouterr().out)["data"]
    assert (data["inconclusive"], len(data["unverified"]), data["claims"]) == (29, 20, audit["claims"])
    assert "records" not in data


class Vague(Checker):
    """Leaves the first 22 units undecided."""

    def check(self, claim_id: str, unit_ref: str, rows: Any, contract: Any) -> Any:
        result = super().check(claim_id, unit_ref, rows, contract)
        return {**result, "verdict": "UNKNOWN"} if unit_ref < unit(22) else result


def test_a_decisive_record_after_twenty_unverified_still_blocks(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab", units=24, checker=Vague())
    write_json(lab.archive_path, {unit(n): INFEASIBLE if n == 23 else FEASIBLE for n in range(24)})
    with lab.open() as run:
        lab.advance(run, AUDIT)
        build_replay_kit(
            tmp_path / "kit", contract=run.contract, audit=asset(run, "audit"), evidence=packs(run)
        )
        unsat = next(record for record in every(run) if record["verdict"] == "UNSAT")
    honest = fake_solver()

    def solver(payload: str, timeout_seconds: float) -> Any:
        found = honest(payload, timeout_seconds)
        refuses = payload == unsat["derivation"]["payload"]
        return replace(found, verdict=Verdict.UNKNOWN) if refuses else found

    result = verify_replay_kit(tmp_path / "kit", solver=solver)
    assert (result.verified, len(result.unverified), result.fully_replayed) == (2, 20, False)
    assert result.blocking is not None and result.blocking["digest"] == unsat["digest"]


# Peak memory after the check, run by hand

MEMORY = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import test_evidence_packs as t
print(json.dumps(t.measure(Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4])))
"""


class Many:
    """units units of one claim, three rows each, all SAT; the golden file is read as it is."""

    def __init__(self, units: int) -> None:
        self.units = units

    def expected_units(self, contract: dict[str, Any]) -> Iterator[tuple[str, str]]:
        return (("mean", f"u{n:07d}") for n in range(self.units))

    def decode(self, path: Path, contract: dict[str, Any]) -> Iterator[dict[str, Any]]:
        found = json.loads(path.read_text(encoding="utf-8"))
        if found:
            yield from Reader().decode(path, contract)
            return
        for n in range(self.units):
            yield from observations(*FEASIBLE, unit_ref=f"u{n * 7919 % self.units:07d}")


class Cheap:
    """Answers the one payload of FEASIBLE and of INFEASIBLE, and keeps no calls."""

    def __init__(self) -> None:
        self.fake = fake_solver()

    def __call__(self, payload: str, timeout_seconds: float) -> Any:
        found = self.fake(payload, timeout_seconds)
        self.fake.calls.clear()
        return found


def large(root: Path, units: int) -> Lab:
    lab = Lab.__new__(Lab)
    lab._place(root)
    lab.requests = only_the_archive(lab)
    lab.adapters = {"reader": Many(units), "solver": Cheap(), "formatter": Figure()}
    return lab


def measure(root: Path, units: int, step: str) -> dict[str, float]:
    """Run one step in this process, and return its seconds and the peak of the process."""
    pipeline.PACK_UNITS = 1000  # ten packs at the small size too
    # Caps small enough that the small size fills the buffers of sorts and of the second reader's packs too.
    bettong.store.MAX_HELD, bettong.second._PACK_BYTES = 2_000, 1 << 16
    import resource

    start = time.monotonic()
    if step == "population":
        root.mkdir()
        changes = {
            "budgets": {
                "max_total_bytes": 10**10,
                "max_objects": 10_000,
                "max_runtime_seconds": 100_000,
                "max_solver_calls": 10**7,
            },
            "regression": golden_regression(),
            "publication": {"csv_columns": ["unit_ref", "verdict"], "allow_preliminary": False},
        }
        lab = Lab(root, second={"units": "read", "many": [units, FEASIBLE]}, **changes)
        write_json(lab.golden_path, GOLDEN)
        write_json(lab.archive_path, {})
        lab = large(root, units)
        with lab.open() as run:
            lab.advance(run, "validate_population")
    elif step == "kit verification":
        assert verify_replay_kit(root / "kit", solver=Cheap()).verified == units
    else:
        lab = large(root, units)
        with lab.open(**(VERIFIER if step == "attestation" else {})) as run:
            if step == "kit build":
                build_replay_kit(
                    root / "kit",
                    contract=run.contract,
                    audit=asset(run, "audit"),
                    evidence=(run.store.get_pack(e["sha256"]) for e in entries(run)),
                    manifest=asset(run, "manifest"),
                )
            else:
                names = {
                    "readers": "compare_readers",
                    "check": CHECK,
                    "audit": AUDIT,
                    "qualification": QUALIFY,
                    "candidate": CANDIDATE,
                    "attestation": ATTEST,
                }
                lab.phase(run, names[step])
    scale = 1 if sys.platform == "darwin" else 1024
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale
    return {"seconds": round(time.monotonic() - start, 1), "peak": peak}


@pytest.mark.skipif(os.environ.get("BETTONG_SLOW") != "1", reason="slow; set BETTONG_SLOW=1")
def test_peak_memory_from_the_check_on_does_not_grow_with_the_population(tmp_path: Path) -> None:
    steps = (
        "population",
        "readers",
        "check",
        "audit",
        "qualification",
        "candidate",
        "attestation",
        "kit build",
    )
    steps += ("kit verification",)
    found: dict[str, dict[int, dict[str, float]]] = {step: {} for step in steps}
    for units in (10_000, 100_000):
        for step in steps:
            command = [sys.executable, "-c", MEMORY, str(Path(__file__).parent)]
            command += [str(tmp_path / str(units)), str(units), step]
            result = subprocess.run(command, capture_output=True, text=True, timeout=3000)
            assert result.returncode == 0, result.stderr
            found[step][units] = json.loads(result.stdout)
            print(step, units, found[step][units], flush=True)
    grown = {step: round(n[100_000]["peak"] / n[10_000]["peak"], 2) for step, n in found.items()}
    print(grown)
    # Up to validate_population the names of all units are held once; test_streaming.py bounds that, with real rows.
    del grown["population"]
    # shortcut: the audit's memory grows with the number of units, about 0.22 MB for each 1,000, about half of it the
    # list of expected pairs. It is bounded by what 90,000 more units may add, not by a ratio; bound the list before
    # populations much over a million.
    del grown["audit"]
    assert found["audit"][100_000]["peak"] - found["audit"][10_000]["peak"] <= 40 * 2**20, found["audit"]
    assert {step: ratio for step, ratio in grown.items() if ratio > 1.3} == {}, found
