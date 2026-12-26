"""Declared ("linear") claims from freeze to kit, under attack.

An invented tank lab: a unit publishes one total (litres, one decimal) and logs a flow rate (litres/hours) each
half hour. Claim "total" is declared; claim "seen" is a lab claim over the same units. Every forgery is resealed
as far as an attacker can: record seal, pack, index, audit, manifest and sums.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from lab import (
    Killed,
    Lab,
    adapters,
    asset,
    independent,
    kill_at,
    refused,
    remembered_events,
    write_json,
)

import bettong.evidence
import bettong.rules
from bettong import pipeline, worker
from bettong.audit import COUNT_FOR, build_audit
from bettong.canonical import canonical_json_bytes, digest_of, seal_record, sha256_hex
from bettong.contracts import contract_content_sha256
from bettong.errors import BettongError
from bettong.evidence import replay_evidence
from bettong.headline import Headline
from bettong.ledger import Actor
from bettong.linear import Answer
from bettong.pipeline import Run
from bettong.publication import build_manifest, derive_publication, evidence_rows
from bettong.regression import NegativeControl
from bettong.replaykit import build_replay_kit, verify_replay_kit
from bettong.solver import Verdict, run_solver
from bettong.testing import claim_result, exploratory_contract

CHECK, AUDIT, QUALIFY = "check_population", "build_audit_report", "qualify_investigation"
CANDIDATE, ATTEST, PROMOTE = "build_publication_candidate", "attest_publication", "promote_publication"
MISMATCH = "verdict_mismatch"
NOT_A_VERDICT = {"SAT": 0, "UNSAT": 0}
Record = dict[str, Any]
Units = Mapping[str, tuple[str, list[Any]]]  # unit: (published total, rates or [key, rate])

UNITS: Units = {
    "u1": ("3.0", ["2", "4"]),  # SAT as half hours
    "u2": ("4.5", ["2", "4"]),  # UNSAT: too high for one reading, too low for the other
    "u3": ("1.0", ["4", "8"]),  # UNSAT: too low
    "u4": ("3.1", ["2", "4"]),  # UNSAT, but fits with twice the radius
    "u5": ("5.0", ["4", "6"]),  # SAT
    "u6": ("", ["2", "4"]),  # no published number
}
VERDICTS = {"u1": "SAT", "u2": "UNSAT", "u3": "UNSAT", "u4": "UNSAT", "u5": "SAT", "u6": "UNAVAILABLE"}
GOLD: Units = {"gold-sat": ("3.0", ["2", "4"]), "gold-unsat": ("9.0", ["2", "4"])}


def _number(id: str, unit: str) -> dict[str, Any]:
    head = {"id": id, "kind": "number", "meaning": id, "unit": unit, "whole": False}
    return head | {"missing": ["", "-999"]}


TANK = {"id": "tank", "role": "reported", "description": "the published total", "key": []}
TANK |= {"fields": [_number("total", "litres")]}
TAG = {"id": "tag", "role": "reported", "description": "only the lab claim reads it", "key": []}
TAG |= {"fields": [_number("level", "litres")]}
LOGS = {"id": "logs", "role": "record", "description": "flow log", "row_unit": "half hours", "key": ["n"]}
LOGS |= {
    "fields": [
        {"id": "n", "kind": "text", "meaning": "half hour", "missing": [""]},
        _number("rate", "litres/hours"),
    ]
}


def flows(id: str, hours: str, radius: Mapping[str, Any] | None = None, kind: str = "sum") -> dict[str, Any]:
    rate = {"radius": {"constant": "0"}, "exact_because": "a set point"}
    if kind == "max":
        rate = {"radius": {"constant": "1/2"}}
    term = {kind: "logs.rate", "times": [{"constant": hours, "unit": "hours"}]}
    return {
        "id": id,
        "description": id,
        "uses": {"tank.total": {"radius": radius or {"printed": 1}}, "logs.rate": rate},
        "unknowns": {},
        "equations": [{"left": [{"field": "tank.total"}], "is": "=", "right": [term]}],
    }


def linear(*readings: dict[str, Any], id: str = "total", expect: Any = None) -> dict[str, Any]:
    head = {"id": id, "description": id, "population_id": "widgets", "check": "linear"}
    logs = expect or {"keys": [["0"], ["1"]]}
    return head | {"expect": {"logs": logs}, "readings": list(readings)}


ONE = linear(flows("half-hours", "1/2"))
TWO = linear(flows("half-hours", "1/2"), flows("whole-hours", "1"))
SEEN = {"id": "seen", "description": "seen", "population_id": "widgets", "check": "lab"}
SEEN |= {"fields": ["tank.total", "logs.rate", "tag.level"]}


def _rows(total: str, rates: list[Any], tagged: bool) -> Iterator[tuple[str, str, dict[str, str]]]:
    yield "tank", "tank", {"total": total}
    if tagged:
        yield "tag", "tag", {"level": "1"}
    for at, item in enumerate(rates):
        n, rate = item if isinstance(item, list) else (str(at), item)
        yield "logs", f"log {at}", {"n": n, "rate": rate}


class Reader:
    def __init__(self, units: Units) -> None:
        self.units = units

    def expected_units(self, contract: dict[str, Any]) -> list[tuple[str, str]]:
        return [(claim["id"], unit) for claim in contract["claims"] for unit in self.units]

    def decode(self, path: Path, contract: dict[str, Any]) -> Iterator[dict[str, Any]]:
        tagged = any(table["id"] == "tag" for table in contract["tables"])
        for unit, (total, rates) in json.loads(path.read_text(encoding="utf-8")).items():
            for table, ref, values in _rows(total, rates, tagged):
                yield {"unit_ref": unit, "table": table, "ref": f"{unit} {ref}", "values": values}


class Checker:
    """The lab claim: the total is the mean of the two rates, which is what two half hours add up to."""

    def check(self, claim_id: str, unit_ref: str, rows: Any, contract: Any) -> Any:
        rates = [row["values"]["rate"]["value"] for row in rows["logs"]]
        total = rows["tank"][0]["values"]["total"]["value"]
        values = [rate for rate in rates if rate is not None]
        return claim_result(total, values, unit_ref=unit_ref, claim_id=claim_id)


class Figure:
    figure_name = "figure.svg"

    def derive_fields(self, rows: Any) -> dict[str, str]:
        return {"result": f"{sum(row['verdict'] == 'UNSAT' for row in rows)} contradictions"}

    def regenerate_figure(self, out_path: Path, rows: Any) -> None:
        out_path.write_text("".join(f"<g>{row['unit_ref']}</g>" for row in rows), encoding="utf-8")


def control(name: str, claim_id: str, total: str, rates: list[str], expected: str) -> NegativeControl:
    rows: dict[str, list[dict[str, Any]]] = {}
    for table, ref, values in _rows(total, rates, False):
        rows.setdefault(table, []).append({"ref": ref, "values": values})
    return NegativeControl(name, claim_id, "control", rows, Verdict(expected))


CONTROLS = (
    control("fits", "total", "3.0", ["2", "4.04"], "SAT"),  # fits only because the total is rounded
    control("contradiction", "total", "3.2", ["2", "4"], "UNSAT"),  # just outside
)


def make(
    root: Path,
    units: Units = UNITS,
    *,
    claims: tuple[dict[str, Any], ...] = (TWO,),
    controls: tuple[NegativeControl, ...] = CONTROLS,
    expected: tuple[str, ...] = ("gold-sat", "gold-unsat"),
    gold: Units = GOLD,
    promotion: tuple[str, int] = ("1/4", 0),
    budget: int = 1000,
    **changes: Any,
) -> Lab:
    """A frozen lab. Without a lab claim it has no checker."""
    mixed = SEEN in claims
    verdicts = {"gold-sat": "SAT", "gold-unsat": "UNSAT"}
    regression = {
        "golden_ref": "golden.json",
        "golden_sha256": sha256_hex(json.dumps(gold).encode()),
        "expected": {claim["id"]: {unit: verdicts[unit] for unit in expected} for claim in claims},
    }
    least, inconclusive = promotion
    root.mkdir(exist_ok=True)
    lab = Lab(
        root,
        claims=list(claims),
        tables=[TANK, LOGS, TAG] if mixed else [TANK, LOGS],
        regression=regression,
        promotion={
            "min_coverage": least,
            "max_inconclusive": inconclusive,
        },
        publication={
            "csv_columns": ["claim_id", "unit_ref", "verdict", "reported.tank.total"],
            "allow_preliminary": False,
        },
        budgets={**exploratory_contract()["budgets"], "max_solver_calls": budget},
        second={"units": "read"},
        **changes,
    )
    write_json(lab.golden_path, gold)
    write_json(lab.archive_path, units)
    lab.requests = [{"source_id": "archive", "path": str(lab.archive_path)}]
    lab.adapters = {
        "reader": Reader(units),
        "checker": Checker() if mixed else None,
        "solver": run_solver,
        "controls": controls,
        "formatter": Figure(),
    }
    return lab


def copied(lab: Lab, root: Path) -> Lab:
    twin = lab.copy(root)
    twin.requests = [{"source_id": "archive", "path": str(twin.archive_path)}]
    return twin


def opened(lab: Lab, workers: int = 1, session: str = "session-1", role: str = "operator") -> Run:
    return Run.open(
        lab.contract_path,
        data_root=lab.data_root,
        ledger_path=lab.ledger.path,
        actor=Actor(role, f"agent-{role}", session),
        adapters=adapters(**lab.adapters),
        git_revision="synthetic-revision",
        workers=workers,
    )


@pytest.fixture(scope="module", autouse=True)
def small_packs() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch, remembered_events():
        patch.setattr(pipeline, "PACK_UNITS", 2)
        yield


@pytest.fixture
def eager(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start workers however few the packs are."""
    monkeypatch.setattr(worker, "_FEW", 1)


Stage = Callable[[str, str], Lab]


@pytest.fixture(scope="module")
def stages(tmp_path_factory: pytest.TempPathFactory) -> Stage:
    made: dict[tuple[str, str], Lab] = {}

    def stage(name: str, last: str) -> Lab:
        if (name, last) not in made:
            claims = (TWO, SEEN) if name == "mixed" else (TWO,)
            made[name, last] = make(tmp_path_factory.mktemp(name), claims=claims)
            made[name, last].reach(last)
        return made[name, last]

    return stage


# Reading and forging


def every(run: Run) -> list[Record]:
    return [r for e in asset(run, "evidence")["packs"] for r in run.store.get_pack(e["sha256"])]


def named(record: Record) -> tuple[str, str]:
    return record["subject"]["grain"]["claim_id"], record["subject"]["ref"]


def by_unit(records: list[Record], claim_id: str = "total") -> dict[str, Record]:
    return {named(r)[1]: r for r in records if named(r)[0] == claim_id}


def decision(record: Record) -> dict[str, Any]:
    return json.loads(record["derivation"]["payload"])


def with_payload(record: Record, payload: str, **derivation: str) -> None:
    record["derivation"] |= {"payload": payload, "payload_ref": sha256_hex(payload.encode()), **derivation}


def with_decision(record: Record, value: Any) -> None:
    with_payload(record, canonical_json_bytes(value).decode())


def redecide(record: Record, change: Callable[[dict[str, Any]], Any]) -> None:
    value = decision(record)
    change(value)
    with_decision(record, value)


Change = Callable[[Record, dict[str, Record]], Any]  # alters a record; also sees the honest ones of its claim


def resealed(record: Record, change: Change, honest: dict[str, Record]) -> Record:
    forged = deepcopy(record)
    change(forged, honest)
    return seal_record(forged)


def forged_packs(
    run: Run, target: tuple[str, str], change: Change
) -> tuple[list[dict[str, Any]], list[list[Record]]]:
    honest = by_unit(every(run), target[0])
    entries, packs = [], []
    for entry in asset(run, "evidence")["packs"]:
        records = [
            resealed(r, change, honest) if named(r) == target else r
            for r in run.store.get_pack(entry["sha256"])
        ]
        packs.append(records)
        digest = run.store.put_pack(map(canonical_json_bytes, records))
        entries.append({**entry, "sha256": digest})
    return entries, packs


def forge(run: Run, phase: str, **outputs: str) -> None:
    """Write an ok event of phase by the run's actor, and a state that fits it."""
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
    run.state.phase = phase
    run.state.digests = {**kept, **outputs}
    run.state.ledger_head = {"seq": event["seq"], "hash": event["hash"]}
    run.state.save(run.state_path)


def forge_check(run: Run, target: tuple[str, str], change: Change) -> str:
    """Put a forged index where check_population left the honest one. Return the forged record's digest."""
    entries, packs = forged_packs(run, target, change)
    forge(run, CHECK, evidence=run.store.put_asset({**asset(run, "evidence"), "packs": entries}))
    return next(r["digest"] for pack in packs for r in pack if named(r) == target)


def forge_candidate(run: Run, target: tuple[str, str], change: Change) -> None:
    """Rewrite evidence, audit and manifest of a candidate, as an operator who skips the checks would."""
    entries, packs = forged_packs(run, target, change)
    index = {**asset(run, "evidence"), "packs": entries}
    evidence_digest = run.store.put_asset(index)
    old = asset(run, "audit")
    audit = build_audit(
        contract=run.contract,
        frame={name: old["frame"][name] for name in ("kind", "window")},
        evidence=packs,
        expected_refs=[tuple(pair) for pair in asset(run, "frame")],
        inputs={**old["inputs"], "evidence": evidence_digest},
        made_by=old["made_by"],
        second_reader=old["second_reader"],
        example=old["example"],
        history=old["headline"]["history"],
    )
    rows = evidence_rows(packs, contract=run.contract, listed=entries)
    columns = run.contract["publication"]["csv_columns"]
    fields, files = derive_publication(rows, columns, Figure(), write=run.store.put_asset_bytes)
    manifest = build_manifest(
        contract=run.contract,
        status="candidate",
        fields=fields,
        sources=asset(run, "sources"),
        files=files,
        audit=audit,
    )
    forge(
        run,
        CANDIDATE,
        evidence=evidence_digest,
        audit=run.store.put_asset(audit),
        manifest=run.store.put_asset(manifest),
        claim=manifest["claim_digest"],
    )


def build_kit(lab: Lab, out: Path, *, manifest: bool = False) -> Path:
    with opened(lab, session="session-kit") as run:
        build_replay_kit(
            out,
            contract=run.contract,
            audit=asset(run, "audit"),
            evidence=[run.store.get_pack(e["sha256"]) for e in asset(run, "evidence")["packs"]],
            manifest=asset(run, "manifest") if manifest else None,
            attestation=asset(run, "attestation")
            if manifest and "attestation" in run.state.digests
            else None,
            workers=1,
        )
    return out


def rekit(
    source: Path,
    out: Path,
    change: Callable[[Record], Record] = lambda r: r,
    *,
    contract: dict[str, Any] | None = None,
    audited: Callable[[dict[str, Any]], Any] = lambda a: None,
) -> Path:
    """A copy of a kit with every record passed through change, and everything that names it written again."""
    shutil.copytree(source, out)
    audit = json.loads((out / "audit.json").read_bytes())
    headline = Headline(contract or json.loads((out / "contract.json").read_bytes()))
    headline_valid = True
    found: dict[str, list[str]] = {}
    for entry in audit["packs"]:
        path = out / "evidence" / f"{entry['sha256']}.jsonl"
        records = [change(json.loads(line)) for line in path.read_bytes().splitlines()]
        for record in records:
            try:
                headline.add(entry["claim_id"], record)
            except BettongError:
                # Invalid decisions are refused before the verifier compares headlines.
                headline_valid = False
        path.unlink()
        data = b"".join(canonical_json_bytes(record) + b"\n" for record in records)
        entry["sha256"] = sha256_hex(data)
        (out / "evidence" / f"{entry['sha256']}.jsonl").write_bytes(data)
        found.setdefault(entry["claim_id"], []).extend(record["verdict"] for record in records)
    for claim_id, verdicts in found.items():
        counts = audit["claims"][claim_id]
        counts |= dict.fromkeys(COUNT_FOR.values(), 0)
        for verdict in verdicts:
            counts[COUNT_FOR[verdict]] += 1
    for name in COUNT_FOR.values():
        audit["counts"][name] = sum(counts[name] for counts in audit["claims"].values())
    if headline_valid:
        audit["headline"]["claims"] = headline.claims
    index = {name: audit[name] for name in ("made_by", "packs")}
    index["observations"] = audit["inputs"]["observations"]
    audit["inputs"]["evidence"] = digest_of(index)
    if contract is not None:
        (out / "contract.json").write_bytes(canonical_json_bytes(contract))
        audit["contract_content_sha256"] = contract_content_sha256(contract)
    audited(audit)
    (out / "audit.json").write_bytes(canonical_json_bytes(audit))
    if (out / "manifest.json").exists():
        old = json.loads((out / "manifest.json").read_bytes())
        manifest = build_manifest(
            contract=contract or json.loads((out / "contract.json").read_bytes()),
            status=old["status"],
            fields={k: old[k] for k in ("subject", "result", "example", "figure_alt", "limitation")},
            sources=old["sources"],
            files=old["files"],
            audit=audit,
        )
        (out / "manifest.json").write_bytes(canonical_json_bytes(manifest))
    names = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    sums = "".join(f"{sha256_hex((out / n).read_bytes())}  {n}\n" for n in names if n != "SHA256SUMS")
    (out / "SHA256SUMS").write_bytes(sums.encode())
    return out


def on(target: tuple[str, str], change: Change, honest: dict[str, Record]) -> Callable[[Record], Record]:
    return lambda r: resealed(r, change, honest) if named(r) == target else r


@pytest.fixture(scope="module")
def audited(stages: Stage, tmp_path_factory: pytest.TempPathFactory) -> tuple[Lab, Path, list[Record]]:
    """The mixed lab after the audit, its bare kit, and its honest records."""
    lab = stages("mixed", AUDIT)
    with opened(lab, session="session-look") as run:
        records = every(run)
    return lab, build_kit(lab, tmp_path_factory.mktemp("kit") / "kit"), records


def unproven(result: Any, claim_id: str = "total") -> int:
    found = getattr(result, "unproven", None)
    if found is None:
        return result.claims[claim_id]["unproven"]
    return found.get(claim_id, 0) if isinstance(found, Mapping) else found


def refused_as(codes: str | set[str], call: Callable[[], Any]) -> None:
    with pytest.raises(BettongError) as caught:
        call()
    assert caught.value.code in ({codes} if isinstance(codes, str) else codes), caught.value


# (1) From freeze to a verified kit


def test_declared_claims_alone_go_from_freeze_to_a_verified_kit_without_a_checker(
    stages: Stage, tmp_path: Path
) -> None:
    lab = stages("solo", PROMOTE)
    with opened(lab, session="session-look") as run:
        records, audit = by_unit(every(run)), asset(run, "audit")
    assert {unit: r["verdict"] for unit, r in records.items()} == VERDICTS
    assert audit["claims"]["total"]["check"] == "linear"
    for unit, record in records.items():
        assert record["derivation"]["kind"] == "declared"
        assert record["derivation"]["payload"] == canonical_json_bytes(decision(record)).decode()
        assert record["recomputed"] in ({}, None)
        assert "refs" not in record
        assert set(record["rows"]) == {"tank", "logs"}
        total, rates = UNITS[unit]
        assert [row["values"]["total"] for row in record["rows"]["tank"]] == [total]
        assert [row["values"]["rate"] for row in record["rows"]["logs"]] == rates
        for row in [*record["rows"]["tank"], *record["rows"]["logs"]]:
            assert set(row) == {"ref", "source_sha256", "values"}
            assert row["source_sha256"] == record["source"]["sha256"]
    assert records["u1"]["reported"] == {"tank.total": "3"}
    assert records["u6"]["reported"] == {"tank.total": None}
    assert decision(records["u4"])["review"] == ["fits_wider"]
    result = verify_replay_kit(build_kit(lab, tmp_path / "kit", manifest=True), workers=1)
    assert (result.verified, result.inconclusive, result.fully_replayed) == (5, 1, True)
    assert unproven(result) == 0


def test_the_kit_verifies_where_z3_cannot_be_imported(audited: Any, tmp_path: Path) -> None:
    _, kit, _ = audited
    code = (
        "import sys; sys.modules['z3'] = None\n"
        "from pathlib import Path\n"
        "from bettong.replaykit import verify_replay_kit\n"
        "r = verify_replay_kit(Path(sys.argv[1]), workers=1)\n"
        "print(r.verified, r.inconclusive)\n"
    )
    done = subprocess.run([sys.executable, "-c", code, str(kit)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["5", "7"]  # the lab claim's six need a solver, and say so


def test_the_audit_says_whose_word_each_claim_is_and_the_claim_digest_covers_it(
    stages: Stage, tmp_path: Path
) -> None:
    lab = copied(stages("mixed", CANDIDATE), tmp_path / "lab")
    with opened(lab) as run:
        audit, manifest = asset(run, "audit"), asset(run, "manifest")
        assert {claim: n["check"] for claim, n in audit["claims"].items()} == {
            "total": "linear",
            "seen": "lab",
        }
        records = by_unit(every(run), "seen")
        assert set(records["u1"]["rows"]) == {"tank", "logs", "tag"}
        assert records["u1"]["derivation"]["kind"] == "smtlib"
        lie = deepcopy(audit)
        lie["claims"]["seen"]["check"] = "linear"
        other = build_manifest(
            contract=run.contract,
            status="candidate",
            fields={k: manifest[k] for k in ("subject", "result", "example", "figure_alt", "limitation")},
            sources=manifest["sources"],
            files=manifest["files"],
            audit=lie,
        )
        assert other["claim_digest"] != manifest["claim_digest"]
        forge(run, AUDIT, audit=run.store.put_asset(lie))
        refused("audit_mismatch", lab.phase, run, QUALIFY)
    lied = rekit(
        build_kit(stages("mixed", AUDIT), tmp_path / "kit"),
        tmp_path / "lied",
        audited=lambda a: a["claims"]["seen"].update(check="linear"),
    )
    refused_as("kit_audit_mismatch", lambda: verify_replay_kit(lied, workers=1))


@pytest.mark.parametrize("workers", [2, 8])
def test_sessions_and_workers_write_the_same_bytes(
    stages: Stage, tmp_path: Path, eager: None, workers: int
) -> None:
    def finish(name: str, count: int, session: str) -> tuple[Any, ...]:
        lab = copied(stages("mixed", "validate_population"), tmp_path / name)
        with opened(lab, count, session) as run:
            lab.advance(run, CANDIDATE)
            manifest, index = asset(run, "manifest"), asset(run, "evidence")
            packs = [run.store.get_pack_bytes(e["sha256"]) for e in index["packs"]]
            csv = run.store.get_asset_bytes(manifest["files"]["evidence.csv"])
            usage = run.usage.solver_calls
            return index["packs"], packs, csv, manifest["claim_digest"], usage

    assert finish("one", 1, "session-1") == finish("many", workers, "session-2")


def test_a_lab_claim_still_needs_its_checker(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab", claims=(TWO, SEEN))
    lab.adapters["checker"] = None
    refused("checker_missing", lab.reach, CHECK)


# (2) Forgeries: what the seal cannot say, the replay must


def _rows_of(unit: str) -> Change:
    """Another unit's rows, with the source line that goes with them."""
    return lambda r, honest: r.update(
        rows=deepcopy(honest[unit]["rows"]), source=dict(honest[unit]["source"])
    )


def _logs(change: Callable[[list[Record]], Any]) -> Change:
    return lambda r, honest: change(r["rows"]["logs"])


def _decided(change: Callable[[dict[str, Any]], Any], **record: Any) -> Change:
    def apply(r: Record, honest: dict[str, Record]) -> None:
        redecide(r, change)
        r.update(record)

    return apply


def _certificate(unit: str, at: int = 0) -> Change:
    def apply(r: Record, honest: dict[str, Record]) -> None:
        theirs = decision(honest[unit])["readings"][at]["certificate"]
        redecide(r, lambda d: d["readings"][at].update(certificate=theirs))

    return apply


def _readings_swapped(r: Record, honest: dict[str, Record]) -> None:
    def swap(value: dict[str, Any]) -> None:
        first, second = value["readings"]
        first["certificate"], second["certificate"] = second["certificate"], first["certificate"]

    redecide(r, swap)


def _decision_of(unit: str) -> Change:
    def apply(r: Record, honest: dict[str, Record]) -> None:
        with_decision(r, decision(honest[unit]))
        r["verdict"] = honest[unit]["verdict"]

    return apply


def _unknown(reason: str) -> Change:
    """Every reading undecided for reason, as a lab that does not like an UNSAT might say."""

    def apply(r: Record, honest: dict[str, Record]) -> None:
        value = decision(r)
        readings = [
            {"id": e["id"], "result": "undecided", "reason": reason, "certificate": None, "wider": None}
            for e in value["readings"]
        ]
        with_decision(r, {"verdict": "UNKNOWN", "reason": reason, "review": [], "readings": readings})
        r["verdict"] = "UNKNOWN"
        r["with_late"] = "UNKNOWN"

    return apply


def _lab_style(r: Record, honest: dict[str, Record]) -> None:
    with_payload(r, "(assert true)", kind="smtlib")
    r["verdict"] = "SAT"


def _other_kind(r: Record, honest: dict[str, Record]) -> None:
    with_payload(r, r["derivation"]["payload"], kind="exact")


def _word_without_a_problem(r: Record, honest: dict[str, Record]) -> None:
    _unknown("timeout")(r, honest)
    r["verdict"] = "UNAVAILABLE"


def _extra_table(r: Record, honest: dict[str, Record]) -> None:
    row = {**r["rows"]["tank"][0], "ref": "u1 tag", "values": {"level": "1"}}
    r["rows"]["tag"] = [row]
    r["source"]["ref"] = row["ref"]  # "tag" sorts first among the reported tables


SHAPE = {MISMATCH, "evidence_inconsistent", "rows_invalid", "schema_invalid"}
FORGED: dict[str, tuple[str, Change, str | set[str]]] = {
    "a row changed": ("u1", _logs(lambda rows: rows[1]["values"].update(rate="5")), MISMATCH),
    "a row dropped": ("u1", _logs(lambda rows: rows.pop()), MISMATCH),
    "a row added": (
        "u1",
        _logs(lambda rows: rows.append({**rows[0], "values": {"n": "2", "rate": "1"}})),
        MISMATCH,
    ),
    "a row repeated": ("u1", _logs(lambda rows: rows.append(rows[0])), MISMATCH),
    "rows of another unit": ("u1", _rows_of("u5"), MISMATCH),
    "one row of another unit": (
        "u1",
        lambda r, honest: r["rows"]["logs"].__setitem__(1, honest["u5"]["rows"]["logs"][1]),
        MISMATCH,
    ),
    "the published row changed": (
        "u2",
        lambda r, honest: r["rows"]["tank"][0]["values"].update(total="3.0"),
        MISMATCH,
    ),
    "no rows at all": ("u1", lambda r, honest: r.update(rows={}), SHAPE),
    "rows of a table the claim does not use": ("u1", _extra_table, SHAPE),
    "the reported value altered": ("u2", lambda r, honest: r.update(reported={"tank.total": "3"}), MISMATCH),
    "the reported value dropped": ("u2", lambda r, honest: r.update(reported={}), MISMATCH),
    "a published value invented": ("u6", lambda r, honest: r.update(reported={"tank.total": "3"}), MISMATCH),
    "a recomputed value invented": ("u1", lambda r, honest: r.update(recomputed={"total": "7"}), SHAPE),
    "the verdict against the decision": ("u2", lambda r, honest: r.update(verdict="SAT"), MISMATCH),
    "both turned round": ("u2", _decided(lambda d: d.update(verdict="SAT"), verdict="SAT"), MISMATCH),
    "true for a certificate": ("u2", _decided(lambda d: d["readings"][0].update(certificate=True)), MISMATCH),
    "true for the decision": ("u2", lambda r, honest: with_payload(r, "true"), MISMATCH),
    "certificate of another unit, UNSAT": ("u2", _certificate("u3"), MISMATCH),
    "certificate of another unit, SAT": ("u1", _certificate("u5"), MISMATCH),
    "certificate of another reading": ("u2", _readings_swapped, MISMATCH),
    "decision of another unit, same verdict": ("u1", _decision_of("u5"), MISMATCH),
    "decision of another unit, other verdict": ("u1", _decision_of("u2"), MISMATCH),
    "review flag removed": ("u4", _decided(lambda d: d.update(review=[])), MISMATCH),
    "review flag invented": ("u2", _decided(lambda d: d.update(review=["fits_wider"])), MISMATCH),
    "too many cases, falsely": ("u2", _unknown("too_many_cases"), MISMATCH),
    "no records, falsely": ("u2", _unknown("no_records"), MISMATCH),
    "unavailable with data": ("u1", lambda r, honest: r.update(verdict="UNAVAILABLE"), MISMATCH),
    "decided without data": ("u6", lambda r, honest: r.update(verdict="UNKNOWN"), MISMATCH),
    "lab kind on a declared claim": ("u2", _lab_style, SHAPE),
    "another kind over the honest decision": ("u1", _other_kind, "evidence_inconsistent"),
    "the source line altered": (
        "u1",
        lambda r, honest: r["source"].update(ref="u1 log 0"),
        "evidence_inconsistent",
    ),
    "a solver's word where the data gives no problem": ("u6", _word_without_a_problem, MISMATCH),
}


@pytest.mark.parametrize("forged", FORGED)
def test_an_offline_kit_refuses_a_forged_record(audited: Any, tmp_path: Path, forged: str) -> None:
    _, kit, records = audited
    unit, change, codes = FORGED[forged]
    fake = rekit(kit, tmp_path / "kit", on(("total", unit), change, by_unit(records)))
    refused_as(codes, lambda: verify_replay_kit(fake, workers=1))


@pytest.mark.parametrize("forged", FORGED)
def test_a_forged_record_does_not_qualify(audited: Any, tmp_path: Path, forged: str) -> None:
    lab = copied(audited[0], tmp_path / "lab")
    unit, change, codes = FORGED[forged]
    with opened(lab) as run:
        forge_check(run, ("total", unit), change)
        refused_as(codes, lambda: (lab.advance(run, AUDIT), lab.phase(run, QUALIFY)))
        assert "qualification" not in run.state.digests


def test_an_unchanged_copy_passes_both_ways(audited: Any, tmp_path: Path) -> None:
    """The control of the two tests above: resealing alone is not what gets refused."""
    source, kit, records = audited
    same = lambda r, honest: None  # noqa: E731
    result = verify_replay_kit(rekit(kit, tmp_path / "kit", on(("total", "u1"), same, by_unit(records))))
    assert (result.verified, unproven(result)) == (5, 0)
    lab = copied(source, tmp_path / "lab")
    with opened(lab) as run:
        forge_check(run, ("total", "u1"), same)
        lab.advance(run, QUALIFY)


def test_a_declared_derivation_on_a_lab_claim_is_refused(audited: Any, tmp_path: Path) -> None:
    lab, kit, records = audited
    theirs = by_unit(records)["u1"]["derivation"]["payload"]

    def declared(r: Record, honest: dict[str, Record]) -> None:
        with_payload(r, theirs, kind="declared")

    fake = rekit(kit, tmp_path / "kit", on(("seen", "u1"), declared, by_unit(records, "seen")))
    refused_as(SHAPE, lambda: verify_replay_kit(fake, workers=1))


@pytest.mark.parametrize("forged", ["a row changed", "review flag removed", "unavailable with data"])
def test_workers_replay_packs_they_already_know(
    audited: Any, tmp_path: Path, eager: None, forged: str
) -> None:
    """The audit's full check of a pack is remembered. That must not stand in for the replay."""
    lab = copied(audited[0], tmp_path / "lab")
    unit, change, codes = FORGED[forged]
    with opened(lab, workers=2) as run:
        forge_check(run, ("total", unit), change)
        lab.advance(run, AUDIT)
        refused_as(codes, lambda: lab.phase(run, QUALIFY))
    fake = rekit(audited[1], tmp_path / "kit", on(("total", unit), change, by_unit(audited[2])))
    refused_as(codes, lambda: verify_replay_kit(fake, workers=2))


@pytest.mark.parametrize("phase", ["replay_evidence_record", "replay_evidence_records"])
def test_replaying_a_forged_record_finds_it(audited: Any, tmp_path: Path, phase: str) -> None:
    lab = copied(audited[0], tmp_path / "lab")
    with opened(lab) as run:
        digest = forge_check(run, ("total", "u1"), FORGED["a row changed"][1])
        options = {"digest": digest} if phase == "replay_evidence_record" else {}
        refused(MISMATCH, lab.phase, run, phase, **options)


def test_one_record_replayed_under_another_contract_is_refused(audited: Any) -> None:
    lab, _, records = audited
    record = by_unit(records)["u1"]
    contract = json.loads(lab.contract_path.read_text(encoding="utf-8"))
    assert replay_evidence(record, contract=contract).status == "verified"
    contract["claims"][0]["readings"][0]["uses"]["tank.total"]["radius"] = {"constant": "10"}
    contract["content_sha256"] = contract_content_sha256(contract)
    refused("contract_mismatch", replay_evidence, record, contract=contract)


def test_names_that_are_not_those_of_the_rows_stop_the_deciding(tmp_path: Path) -> None:
    """validate_population judged from the names of a pack of rows."""
    lab = make(tmp_path / "lab", claims=(ONE,))
    lab.reach("compare_readers")
    with opened(lab) as run:
        (first, *rest) = asset(run, "observations")["packs"]
        lines = run.store.get_pack(first["names"])
        lines[0][1] = ["tank"]
        names = run.store.put_pack(map(canonical_json_bytes, lines))
        fake = {"packs": [{**first, "names": names}, *rest]}
        forge(run, "compare_readers", observations=run.store.put_asset(fake))
        refused("frame_mismatch", lab.phase, run, CHECK)


# A solver's reason is only somebody's word


@pytest.mark.parametrize(
    "reason", ["timeout", "solver_gave_up", "too_many_splits", "number_too_long", "certificate_too_large"]
)
def test_an_offline_kit_counts_a_solvers_reason_as_unproven(
    audited: Any, tmp_path: Path, reason: str
) -> None:
    _, kit, records = audited
    fake = rekit(kit, tmp_path / "kit", on(("total", "u2"), _unknown(reason), by_unit(records)))
    result = verify_replay_kit(fake, workers=1)
    assert (unproven(result), unproven(result, "seen")) == (1, 0)
    assert result.claims["total"]["inconclusive"] == 1
    assert result.verified == 4


def _false_timeout_when_wider(r: Record, honest: dict[str, Record]) -> None:
    def change(value: dict[str, Any]) -> None:
        value["readings"][0]["wider"] = {"result": "undecided", "reason": "timeout", "certificate": None}
        value["review"] = ["wider_undecided"]

    redecide(r, change)


def test_an_offline_kit_counts_a_warning_replaced_by_a_timeout(audited: Any, tmp_path: Path) -> None:
    _, kit, records = audited
    change = on(("total", "u4"), _false_timeout_when_wider, by_unit(records))
    result = verify_replay_kit(rekit(kit, tmp_path / "kit", change), workers=1)
    assert (unproven(result), result.verified) == (1, 5)


WORDS = {
    "UNSAT called a timeout": ("u2", _unknown("timeout")),
    "SAT called given up": ("u1", _unknown("solver_gave_up")),
    "a warning called a timeout": ("u4", _false_timeout_when_wider),
}


@pytest.mark.parametrize("forged", WORDS)
def test_qualification_decides_a_solvers_word_again(audited: Any, tmp_path: Path, forged: str) -> None:
    lab = copied(audited[0], tmp_path / "lab")
    unit, change = WORDS[forged]
    with opened(lab) as run:
        forge_check(run, ("total", unit), change)
        lab.advance(run, AUDIT)
        refused(MISMATCH, lab.phase, run, QUALIFY)


def test_a_word_is_not_saved_by_another_reading_that_runs_out_of_time(
    audited: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """u1 fits as half hours. A lab calls both readings a timeout, and deciding again times out on one."""
    lab = copied(audited[0], tmp_path / "lab")
    real = bettong.rules.solve_problem

    def slow_as_whole_hours(problem: Any, **options: Any) -> Any:
        if problem.equations[0].constant == -6:
            return Answer(Verdict.TIMEOUT, None, "timeout")
        return real(problem, **options)

    with opened(lab) as run:
        digest = forge_check(run, ("total", "u1"), _unknown("timeout"))
        monkeypatch.setattr(bettong.rules, "solve_problem", slow_as_whole_hours)
        refused(MISMATCH, lab.phase, run, "replay_evidence_record", digest=digest)


@pytest.mark.parametrize("forged", [*WORDS, "a row changed"])
def test_attestation_does_not_trust_what_qualification_saw(
    stages: Stage, tmp_path: Path, forged: str
) -> None:
    lab = copied(stages("mixed", CANDIDATE), tmp_path / "lab")
    unit, change = WORDS.get(forged) or FORGED[forged][:2]
    with opened(lab) as run:
        forge_candidate(run, ("total", unit), change)
    with opened(lab, session="session-verifier", role="verifier") as run:
        refused(MISMATCH, lab.phase, run, ATTEST)


# Sources and rules


def _other_source(table: str) -> Change:
    return lambda r, honest: r["rows"][table][0].update(source_sha256="a" * 64)


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("claim_id", ["total", "seen"])
def test_a_row_of_a_source_the_run_did_not_acquire_is_refused(
    audited: Any, tmp_path: Path, eager: None, claim_id: str, workers: int
) -> None:
    lab = copied(audited[0], tmp_path / "lab")
    with opened(lab, workers) as run:
        forge_check(run, (claim_id, "u1"), _other_source("logs"))
        refused("evidence_mismatch", lab.advance, run, AUDIT)


def test_a_row_of_a_source_the_manifest_does_not_cite_is_refused(stages: Stage, tmp_path: Path) -> None:
    lab = stages("mixed", CANDIDATE)
    kit = build_kit(lab, tmp_path / "kit", manifest=True)
    with opened(lab, session="session-look") as run:
        records = by_unit(every(run))
    verify_replay_kit(rekit(kit, tmp_path / "same"), workers=1)
    fake = rekit(kit, tmp_path / "fake", on(("total", "u1"), _other_source("logs"), records))
    refused_as("kit_source_uncited", lambda: verify_replay_kit(fake, workers=1))


def test_rules_changed_under_the_same_version_are_refused(audited: Any, tmp_path: Path) -> None:
    _, kit, _ = audited
    contract = json.loads((kit / "contract.json").read_bytes())
    contract["claims"][0]["readings"][0]["uses"]["tank.total"]["radius"] = {"constant": "10"}
    contract["content_sha256"] = contract_content_sha256(contract)
    kept = rekit(kit, tmp_path / "kept", contract=contract)
    refused_as("contract_mismatch", lambda: verify_replay_kit(kept, workers=1))

    def moved(r: Record) -> Record:
        r["contract"]["content_sha256"] = contract["content_sha256"]
        return seal_record(r)

    fake = rekit(kit, tmp_path / "fake", moved, contract=contract)
    refused_as(MISMATCH, lambda: verify_replay_kit(fake, workers=1))


# (3) and (4) Doubt is never a verdict

DOUBT: dict[str, tuple[str, list[Any], str, str]] = {  # unit: (total, rates, verdict, reason)
    "no-records": ("3.0", [], "UNAVAILABLE", "no_records"),
    "no-number": ("", ["2", "4"], "UNAVAILABLE", "missing_value"),
    "a-code": ("-999", ["2", "4"], "UNAVAILABLE", "missing_value"),
    "all-codes": ("3.0", ["-999", "-999"], "UNAVAILABLE", "missing_value"),
    "one-code": ("3.0", ["2", "-999"], "UNKNOWN", "missing_value"),
    "one-short": ("1.0", ["2"], "UNKNOWN", "unexpected_records"),  # it would fit what is there
    "repeated": ("3.0", [["0", "2"], ["0", "4"]], "UNKNOWN", "repeated_key"),
    "no-decimal": ("3", ["2", "4"], "UNKNOWN", "decimals_unclear"),
    "on-the-edge": ("3.0", ["2", "4.1"], "SAT", ""),  # 3.05
    "past-the-edge": ("3.0", ["2", "4.12"], "UNSAT", ""),  # 3.06
}


def test_every_doubt_is_unknown_or_unavailable_and_proven_by_the_rows(tmp_path: Path) -> None:
    units = {unit: (total, rates) for unit, (total, rates, _, _) in DOUBT.items()}
    lab = make(tmp_path / "lab", units, claims=(ONE,), promotion=("1/10", 10))
    lab.reach(CANDIDATE)
    with opened(lab) as run:
        records = by_unit(every(run))
    found = {unit: (r["verdict"], decision(r)["reason"]) for unit, r in records.items()}
    assert found == {unit: (verdict, reason) for unit, (_, _, verdict, reason) in DOUBT.items()}
    assert records["a-code"]["reported"] == {"tank.total": None}
    result = verify_replay_kit(build_kit(lab, tmp_path / "kit", manifest=True), workers=1)
    assert (result.verified, result.inconclusive, unproven(result)) == (2, 8, 0)


def test_too_many_cases_decides_nothing(tmp_path: Path) -> None:
    peak = linear(flows("peak", "1", {"constant": "0"}, "max"), expect={"unstated": "any number"})
    lab = make(tmp_path / "lab", {"many": ("5.0", ["2"] * 1001)}, claims=(peak,))
    lab.reach(CHECK)
    with opened(lab) as run:
        (record,) = every(run)
    assert (record["verdict"], decision(record)["reason"]) == ("UNKNOWN", "too_many_cases")


def timing_out(patch: pytest.MonkeyPatch, times: float) -> list[int]:
    """Make the first solves end in a timeout. Returns a list that grows with each solve."""
    real, calls = bettong.rules.solve_problem, []

    def solve(problem: Any, **options: Any) -> Any:
        calls.append(1)
        if len(calls) <= times:
            return Answer(Verdict.TIMEOUT, None, "timeout")
        return real(problem, **options)

    patch.setattr(bettong.rules, "solve_problem", solve)
    return calls


def test_a_timeout_under_load_is_decided_once_more(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab = make(tmp_path / "lab", {"u1": UNITS["u1"]}, claims=(ONE,))
    lab.reach("validate_population")
    timing_out(monkeypatch, 1)
    with opened(lab) as run:
        lab.advance(run, CHECK)
        (record,) = every(run)
    assert (record["verdict"], decision(record)["reason"]) == ("SAT", "")


def test_a_solver_that_always_times_out_decides_nothing_and_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = make(tmp_path / "lab", claims=(ONE,))
    lab.reach("validate_population")
    timing_out(monkeypatch, float("inf"))
    with opened(lab) as run:
        lab.advance(run, AUDIT)
        counts = asset(run, "audit")["claims"]["total"]
        assert (counts["compatible"], counts["contradictory"], counts["inconclusive"]) == (0, 0, 5)
        refused("not_qualified", lab.phase, run, QUALIFY)


def failures(lab: Lab) -> set[str]:
    """The codes that qualification of a lab fails with."""
    lab.reach(AUDIT)
    with opened(lab) as run:
        refused("not_qualified", lab.phase, run, QUALIFY)
        digest = lab.ledger.events()[-1]["outputs"]["qualification"]
        return {failure["code"] for failure in run.store.get_asset(digest)["failures"]}


def test_controls_of_declared_claims_need_no_lab_code(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab", claims=(ONE,))
    lab.reach(QUALIFY)
    with opened(lab) as run:
        passed = asset(run, "qualification")["controls"]
    assert [(c["actual"], c["passed"]) for c in passed] == [("SAT", True), ("UNSAT", True)]


@pytest.mark.parametrize(
    "bad",
    [
        control("must contradict", "total", "3.0", ["2", "4"], "UNSAT"),
        control("must fit", "total", "9.0", ["2", "4"], "SAT"),
        control("no number", "total", "", ["2", "4"], "UNSAT"),
    ],
    ids=lambda c: c.name,
)
def test_a_failing_control_blocks(tmp_path: Path, bad: NegativeControl) -> None:
    lab = make(tmp_path / "lab", claims=(ONE,), controls=(*CONTROLS, bad))
    assert failures(lab) == {"negative_control_failed"}


@pytest.mark.parametrize(
    ("missing", "only", "code"),
    [("gold-sat", 1, "negative_control_failed"), ("gold-unsat", 0, "no_negative_controls")],
)
def test_a_claim_needs_both_a_sat_and_an_unsat_check(
    tmp_path: Path, missing: str, only: int, code: str
) -> None:
    kept = tuple(unit for unit in GOLD if unit != missing)
    gold = {unit: GOLD[unit] for unit in kept}
    lab = make(tmp_path / "lab", claims=(ONE,), controls=(CONTROLS[only],), expected=kept, gold=gold)
    lab.reach(AUDIT)
    with opened(lab) as run:
        refused_as({code, "not_qualified"}, lambda: lab.phase(run, QUALIFY))


@pytest.mark.parametrize("radius", ["100", "0"], ids=["too wide", "too tight"])
def test_a_wrong_radius_is_caught_by_the_controls(tmp_path: Path, radius: str) -> None:
    claim = linear(flows("half-hours", "1/2", {"constant": radius}))
    lab = make(tmp_path / "lab", claims=(claim,))
    assert "negative_control_failed" in failures(lab)


@pytest.mark.parametrize(
    "right",
    [
        {"sum": "logs.rate"},  # the half-hour factor left out
        {"count": "logs", "times": [{"constant": "3", "unit": "litres/hours"}]},
    ],
    ids=["no factor", "half hours for hours"],
)
def test_a_missing_half_hour_factor_is_refused_at_freeze(tmp_path: Path, right: dict[str, Any]) -> None:
    claim = deepcopy(ONE)
    claim["readings"][0]["equations"][0]["right"] = [right]
    if "count" in right:
        del claim["readings"][0]["uses"]["logs.rate"]
    refused("rules_invalid", make, tmp_path / "lab", claims=(claim,))


# (5) A stranger's kit


def _wide_point(r: Record, honest: dict[str, Record]) -> None:
    redecide(r, lambda d: d["readings"][0].update(certificate={"point": ["1"] * 400_000}))


def _long_numbers(r: Record, honest: dict[str, Record]) -> None:
    numbers = [f"1/{10**990 + n}" for n in range(1000)]
    redecide(r, lambda d: d["readings"][0].update(certificate={"point": numbers}))


def _many_rows(r: Record, honest: dict[str, Record]) -> None:
    row = r["rows"]["logs"][0]
    r["rows"]["logs"] = [{**row, "values": {"n": str(n), "rate": "2"}} for n in range(100_001)]


@pytest.mark.parametrize("change", [_wide_point, _long_numbers, _many_rows], ids=lambda c: c.__name__[1:])
def test_a_hostile_record_is_refused_quickly(audited: Any, tmp_path: Path, change: Change) -> None:
    _, kit, records = audited
    fake = rekit(kit, tmp_path / "kit", on(("total", "u1"), change, by_unit(records)))
    start = time.monotonic()
    with pytest.raises(BettongError):
        verify_replay_kit(fake, workers=1)
    assert time.monotonic() - start < 10


# (6) The budget of solver calls

FITTING: Units = {f"u{n}": UNITS["u1"] for n in range(6)}  # one solve each; a pack of 2 reserves 1 x 2 x 2


def budgeted(root: Path, budget: int) -> Lab:
    lab = make(root, FITTING, claims=(ONE,), budget=budget)
    lab.reach("validate_population")
    return lab


@pytest.mark.parametrize("budget", [4, 7, 8])
def test_the_solver_budget_ends_the_same_way_with_any_number_of_workers(
    tmp_path: Path, eager: None, budget: int
) -> None:
    def outcome(workers: int) -> tuple[str, int, bool]:
        lab = budgeted(tmp_path / str(workers), budget)
        with opened(lab, workers) as run:
            try:
                lab.advance(run, CHECK)
                code = "ok"
            except BettongError as error:
                code = error.code
            assert run.usage.solver_calls <= budget
            return code, run.usage.solver_calls, "evidence" in run.state.digests

    one = outcome(1)
    assert outcome(8) == one
    # Three packs, one after the other: 0 + 4, then 2 + 4, then 4 + 4.
    assert (one[0], one[2]) == (("ok", True) if budget == 8 else ("budget_exceeded", False))
    assert budget != 8 or one[1] == 6, "settled with the true number"


def test_no_solve_is_started_that_the_budget_does_not_cover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = budgeted(tmp_path / "lab", 7)
    calls = timing_out(monkeypatch, 0)
    with opened(lab) as run:
        refused("budget_exceeded", lab.advance, run, CHECK)
    assert len(calls) == 4, "the third pack was not begun"
    with opened(lab) as run:
        assert run.usage.solver_calls == 4


def test_a_killed_process_leaves_its_reservation_charged(tmp_path: Path) -> None:
    lab = budgeted(tmp_path / "lab", 1000)
    with pytest.MonkeyPatch.context() as patch, pytest.raises((Killed, BettongError)):
        kill_at(patch, bettong.rules, "solve_problem", after=2)  # in the second pack
        with opened(lab) as run:
            lab.advance(run, CHECK)
    with opened(lab) as run:
        assert run.usage.solver_calls >= 2 + 4


# The second checker: a program that speaks the lines of lean/ (bettong-check)

LEAN = Path(__file__).resolve().parents[1] / "lean" / ".lake" / "build" / "bin" / "bettong-check"
# A stand-in that checks each line with the Python checker, and misbehaves on a batch that holds the marker.
STAND_IN = """
import sys, time
sys.path.append(sys.argv[1])
import json
from test_lean_checker import python_answer
lines = sys.stdin.read().splitlines()
with open(sys.argv[2], "a") as log:
    log.write(f"{len(lines)}\\n")
mode, marker = sys.argv[3], sys.argv[4]
answers = ["true" if python_answer(json.loads(line)) else "false" for line in lines]
if any(marker in line for line in lines):
    if mode == "false":
        answers[next(i for i, line in enumerate(lines) if marker in line)] = "false"
    elif mode == "crash":
        sys.exit(3)
    elif mode == "short":
        answers.pop()
    elif mode == "words":
        answers[0] = "yes"
    elif mode == "sleep":
        time.sleep(30)
print(*answers, sep="\\n")
"""
U5 = '"99/20"'  # a limit of the published total of u5, and of no golden unit


def stand_in(root: Path, mode: str = "good", marker: str = U5) -> tuple[list[str], Path]:
    """Return the command of the stand-in, and the file that gets the number of lines of each of its processes."""
    script, log = root / "stand_in.py", root / "processes.txt"
    script.write_text(STAND_IN, encoding="utf-8")
    log.touch()
    return [sys.executable, str(script), str(Path(__file__).parent), str(log), mode, marker], log


def with_second(root: Path, command: list[str], timeout: int = 30) -> Lab:
    root.mkdir(exist_ok=True)
    return make(root, solver=independent(command, timeout))


def certificates(records: list[Record]) -> int:
    decisions = [json.loads(record["derivation"]["payload"]) for record in records]
    parts = [part for d in decisions for entry in d["readings"] for part in (entry, entry["wider"])]
    return sum(part is not None and part["certificate"] is not None for part in parts)


def processes(log: Path) -> list[int]:
    return sorted(int(line) for line in log.read_text(encoding="utf-8").split())


@pytest.mark.parametrize("workers", [1, 8])
def test_the_second_checker_is_asked_every_certificate_once_a_pack(
    tmp_path: Path, eager: None, workers: int
) -> None:
    command, log = stand_in(tmp_path)
    lab = with_second(tmp_path / "lab", command)
    with opened(lab, workers) as run:
        lab.advance(run, AUDIT)
        assert processes(log) == []  # check_population does not ask
        spent = run.usage.solver_calls
        records = every(run)
        packs = [run.store.get_pack(entry["sha256"]) for entry in asset(run, "evidence")["packs"]]
        lab.advance(run, CANDIDATE)
        asked = processes(log)
        # One process for the golden units, and one for each pack of records, wider runs included.
        assert len(asked) == 1 + len(packs) == 4
        for pack in packs:
            asked.remove(certificates(pack))
        assert certificates(records) == 16  # u1 to u5 in two readings, u2 to u4 in both once more
        spent = run.usage.solver_calls - spent
        log.write_text("", encoding="utf-8")
        lab.phase(run, "replay_evidence_records")
        lab.phase(run, "replay_evidence_record", digest=records[0]["digest"])
        assert processes(log) == []
    with opened(lab, workers, "session-2", "verifier") as run:
        lab.phase(run, ATTEST)
    assert len(processes(log)) == 4
    plain = make(tmp_path / "plain")
    with opened(plain) as run:
        plain.advance(run, AUDIT)
        without = run.usage.solver_calls
        plain.advance(run, CANDIDATE)
        # One more for each golden pair and each declared record.
        assert spent - (run.usage.solver_calls - without) == 2 + 6


def test_a_batch_ends_at_its_limit_of_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    command, log = stand_in(tmp_path, "false")
    lab = with_second(tmp_path / "lab", command)
    monkeypatch.setattr(bettong.evidence, "_BATCH_LINES", 2)
    with opened(lab) as run:
        lab.advance(run, AUDIT)
        refused(MISMATCH, lab.advance, run, QUALIFY)
    assert max(processes(log)) == 2 and len(processes(log)) > 4


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("false", MISMATCH),
        ("crash", "redecider_failed"),
        ("short", "redecider_failed"),
        ("words", "redecider_failed"),
        ("sleep", "redecider_failed"),
    ],
)
def test_a_second_checker_that_does_not_accept_stops_qualification(
    tmp_path: Path, eager: None, mode: str, code: str
) -> None:
    command, log = stand_in(tmp_path, mode)
    lab = with_second(tmp_path / "lab", command, timeout=3)
    with opened(lab) as run:
        lab.advance(run, AUDIT)
    errors = []
    for workers in (1, 8):
        twin = copied(lab, tmp_path / f"w{workers}")
        with opened(twin, workers) as run:
            errors.append(refused(code, twin.advance, run, QUALIFY).to_dict())
    assert errors[0] == errors[1]


def test_a_golden_unit_is_checked_by_the_second_checker_too(tmp_path: Path) -> None:
    command, _ = stand_in(tmp_path, "false", '"179/20"')  # the total of gold-unsat
    lab = with_second(tmp_path / "lab", command)
    with opened(lab) as run:
        lab.advance(run, AUDIT)
        refused(MISMATCH, lab.advance, run, QUALIFY)


def test_a_second_checker_that_is_not_there_stops_qualification(tmp_path: Path) -> None:
    lab = with_second(tmp_path / "lab", [str(tmp_path / "absent")])
    with opened(lab) as run:
        lab.advance(run, AUDIT)
        refused("redecider_missing", lab.advance, run, QUALIFY)


def test_attestation_asks_the_second_checker_again(tmp_path: Path) -> None:
    command, _ = stand_in(tmp_path)
    lab = with_second(tmp_path / "lab", command)
    with opened(lab) as run:
        lab.advance(run, CANDIDATE)
    script = Path(command[1])
    script.write_text("raise SystemExit(3)", encoding="utf-8")
    with opened(lab, session="session-2", role="verifier") as run:
        refused("redecider_failed", lab.phase, run, ATTEST)


def test_the_proven_checker_accepts_a_whole_investigation(tmp_path: Path) -> None:
    if not LEAN.is_file():
        reason = f"the Lean checker is not built at {LEAN}; run `make lean`"
        if os.environ.get("BETTONG_LEAN_REQUIRED") == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    lab = with_second(tmp_path / "lab", [str(LEAN)])
    lab.reach(PROMOTE)
