"""Two promises under attack. A pack is checked in full once per session (a Run, or a kit verification) and
afterwards by the hash of the bytes just read: nothing that changes the bytes, the place, the contract or the run may pass on the strength of an
earlier check. And any number of workers gives the same bytes, errors and events, and leaves nothing behind.

The lab is that of test_evidence_packs.py: claims "mean" and "other", units in packs of 2, four packs each.
Workers are started from the first pack on wherever a test says `eager`.
"""

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from lab import (
    VERIFIER,
    Clock,
    Lab,
    Reader,
    adapters,
    amiss,
    asset,
    fake_solver,
    patched,
    refused,
    remembered_events,
    write_json,
)
from test_evidence_packs import (
    BAD_RECORDS,
    COLUMNS,
    FORGED,
    Figure,
    Late,
    copied,
    entries,
    entry_of,
    every,
    file_of,
    forge,
    loaded,
    make,
    packs,
    unit,
    write_sums,
)
from test_lab_cli import FREEZE, OPERATOR, WINDOW, make_lab, verb
from test_pipeline_publication import WRONG_CONTROL
from test_worker import has_children

from bettong import evidence, ledger, pipeline, worker
from bettong.canonical import canonical_json_bytes, seal_record, sha256_hex
from bettong.cli import main
from bettong.errors import BettongError, BlockedError
from bettong.ledger import Actor, RunState
from bettong.pipeline import Run
from bettong.policy import can_promote
from bettong.publication import build_evidence_csv, evidence_rows
from bettong.replaykit import _build_replay_kit, verify_replay_kit
from bettong.store import Store

CHECK, AUDIT, QUALIFY = "check_population", "build_audit_report", "qualify_investigation"
COMPARE = "compare_readers"
CANDIDATE, ATTEST, PROMOTE = "build_publication_candidate", "attest_publication", "promote_publication"
REVIEW = "review_contradictions"
STAGES = ["validate_population", COMPARE, CHECK, AUDIT, QUALIFY, REVIEW, CANDIDATE, ATTEST, PROMOTE]
PACK_UNITS, FEW = pipeline.PACK_UNITS, worker._FEW  # the real ones
TESTS = Path(__file__).parent
Stage = Callable[[str], Lab]


@pytest.fixture(scope="module", autouse=True)
def small_packs() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch, remembered_events():
        patch.setattr(pipeline, "PACK_UNITS", 2)
        patch.setattr(worker, "_FEW", 1 << 30)  # no child to set a lab up: it costs time, and tests nothing
        yield


@pytest.fixture(autouse=True)
def guarded() -> Iterator[None]:
    """A deadline for every test, and no child after it."""
    previous = signal.signal(signal.SIGALRM, lambda *_: pytest.fail("the test did not finish in time"))
    signal.setitimer(signal.ITIMER_REAL, 60, 5)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    assert not has_children(), "a child was left"


@pytest.fixture
def eager(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start workers however few the packs are."""
    monkeypatch.setattr(worker, "_FEW", 1)


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[bytes]]:
    """The worker processes started from now on."""
    found: list[subprocess.Popen[bytes]] = []

    class Spy(subprocess.Popen):  # type: ignore[type-arg]
        def __init__(self, command: Any, *args: Any, **options: Any) -> None:
            super().__init__(command, *args, **options)
            if "serve()" in str(command):
                found.append(self)

    monkeypatch.setattr(subprocess, "Popen", Spy)
    return found


@pytest.fixture(scope="module")
def stages(tmp_path_factory: pytest.TempPathFactory) -> Stage:
    """A lab run up to a phase; "mean" covers 7 units, "other" 6, and one column is only in a later pack."""
    made: dict[str, Lab] = {}

    def stage(last: str) -> Lab:
        for name in STAGES[: STAGES.index(last) + 1]:
            if name not in made:
                root = tmp_path_factory.mktemp("stage")
                if made:
                    lab = copied(list(made.values())[-1], root / "lab")
                else:
                    second = {"more": str(root / "amiss.json")}  # amiss() writes it
                    lab = make(root, columns=[*COLUMNS, "recomputed.late"], checker=Late(), second=second)
                lab.reach(name)
                made[name] = lab
        return made[last]

    return stage


@pytest.fixture
def at(stages: Stage, tmp_path: Path) -> Stage:
    return lambda last: copied(stages(last), tmp_path / "lab")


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


def error_of(call: Callable[..., Any], *args: Any, **options: Any) -> dict[str, Any]:
    with pytest.raises(BettongError) as caught:
        call(*args, **options)
    return caught.value.to_dict()


@contextlib.contextmanager
def rewound(lab: Lab) -> Iterator[None]:
    """Take the ledger and the state back afterwards: every run reads the whole ledger, so it must stay short."""
    kept = [(path, path.read_bytes()) for path in (lab.ledger.path, *(lab.data_root / "state").iterdir())]
    try:
        yield
    finally:
        for path, data in kept:
            path.write_bytes(data)


def scratch(lab: Lab) -> list[Path]:
    return [path for path in (lab.data_root / "scratch").rglob("*") if path.is_file()]


def tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


# Damage to a file that was already checked


def _write(path: Path, data: bytes) -> None:
    path.write_bytes(data)


def _linked(path: Path, other: Path) -> None:
    away = path.parents[2] / "linked-away"
    away.write_bytes(path.read_bytes())  # intact bytes, behind a symlink
    path.unlink()
    path.symlink_to(away)


DAMAGE: dict[str, tuple[str, Callable[[Path, Path], None]]] = {
    "changed": ("object_corrupt", lambda p, o: _write(p, p.read_bytes().replace(b"zzq-", b"zzr-", 1))),
    "truncated": ("object_corrupt", lambda p, o: _write(p, p.read_bytes()[:-10])),
    "extended": ("object_corrupt", lambda p, o: _write(p, p.read_bytes() + b"{}\n")),
    "exchanged": ("object_corrupt", lambda p, o: _write(p, o.read_bytes())),
    "gone": ("object_missing", lambda p, o: p.unlink()),
    "linked": ("store_path_unsafe", _linked),
}


@contextlib.contextmanager
def damaged(path: Path, other: Path, kind: str) -> Iterator[str]:
    intact = path.read_bytes()
    code, apply = DAMAGE[kind]
    apply(path, other)
    try:
        yield code
    finally:
        path.unlink(missing_ok=True)
        path.write_bytes(intact)


@pytest.mark.parametrize(
    "phase", [AUDIT, QUALIFY, CANDIDATE, ATTEST, PROMOTE, "replay_evidence_records", "replay_evidence_record"]
)
def test_a_pack_changed_after_its_full_check_is_refused(at: Stage, phase: str) -> None:
    """The phase succeeds first, so this process knows every pack; then one changes under it."""
    before = {AUDIT: CHECK, QUALIFY: AUDIT, CANDIDATE: REVIEW, ATTEST: CANDIDATE, PROMOTE: CANDIDATE}
    lab = at(before.get(phase, CHECK))
    who = VERIFIER if phase == ATTEST else {}
    if phase == PROMOTE:  # it can succeed only once: another pass over the evidence fills the memory
        with opened(lab, **VERIFIER) as run:
            lab.phase(run, ATTEST)
    with opened(lab, **who) as run:
        found = entries(run)
        path, other = file_of(run, found[2]), file_of(run, found[0])
        options = {"digest": loaded(run, found[2])[-1]["digest"]} if phase.endswith("_record") else {}
        lab.phase(run, "replay_evidence_records" if phase == PROMOTE else phase, **options)
        assert bool(run.workers.remembered) == (phase != "replay_evidence_record"), "not warm"
        for kind in DAMAGE:
            digests = dict(run.state.digests)
            with damaged(path, other, kind) as code:
                refused(code, lab.phase, run, phase, **options)
            assert run.state.digests == digests, kind
            assert lab.ledger.events()[-1]["status"] != "ok", kind
            if phase == PROMOTE:
                assert list(lab.publication_dir.iterdir()) == [], kind
        lab.phase(run, phase, **options)  # it was the damage and nothing else


@pytest.mark.parametrize("phase", [QUALIFY, CANDIDATE, ATTEST, PROMOTE])
def test_a_pack_changed_in_the_middle_of_a_phase_is_refused(at: Stage, phase: str) -> None:
    """Lab code runs between two passes over the packs: the solver while qualifying, else the formatter."""
    lab = at({QUALIFY: AUDIT, CANDIDATE: REVIEW, ATTEST: CANDIDATE, PROMOTE: ATTEST}[phase])
    with opened(lab, **(VERIFIER if phase == ATTEST else {})) as run:
        last = file_of(run, entries(run)[-1])
        intact = last.read_bytes()

        def spoil() -> None:
            last.write_bytes(intact + b"{}\n")

        if phase == QUALIFY:
            honest = fake_solver()

            def solver(*args: Any) -> Any:
                spoil()
                return replace(honest(*args), engine="z3")

            run.adapters = replace(run.adapters, solver=solver)
        else:

            class Sly(Figure):
                def derive_fields(self, rows: Any) -> dict[str, str]:
                    next(iter(rows))
                    spoil()
                    with contextlib.suppress(Exception):
                        list(rows)
                    return {"result": "swallowed"}

            run.adapters = replace(run.adapters, formatter=Sly())
        refused("object_corrupt", lab.phase, run, phase)
        assert lab.ledger.events()[-1]["status"] != "ok"
    assert list(lab.publication_dir.iterdir()) == []


# The kit, checked twice in one process


def kit_parts(run: Run) -> dict[str, Any]:
    return {
        "contract": run.contract,
        "audit": asset(run, "audit"),
        "evidence": packs(run),
        "manifest": asset(run, "edition"),
        "attestation": asset(run, "attestation"),
    }


@pytest.fixture(scope="module")
def kit_of(stages: Stage, tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kit") / "kit"
    with opened(stages(PROMOTE), session="session-look") as run:
        pipeline.export_kit(run, out)
    return out


@pytest.fixture
def kit(kit_of: Path, tmp_path: Path) -> Path:
    return Path(shutil.copytree(kit_of, tmp_path / "kit"))


def kit_files(kit: Path) -> list[Path]:
    audit = json.loads((kit / "audit.json").read_bytes())
    return [kit / "evidence" / f"{entry['sha256']}.jsonl" for entry in audit["packs"]]


KIT_DAMAGE: dict[str, tuple[str, bool]] = {  # the code, and whether SHA256SUMS is written again
    "changed": ("kit_digest_mismatch", False),
    "changed and listed": ("kit_audit_mismatch", True),
    "truncated and listed": ("kit_audit_mismatch", True),
    "exchanged and listed": ("kit_audit_mismatch", True),
    "gone": ("kit_missing_file", False),
    "gone and unlisted": ("kit_audit_mismatch", True),
    "linked": ("kit_path_unsafe", False),
}


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("damage", KIT_DAMAGE)
def test_a_kit_pack_changed_after_its_full_check_is_refused(
    kit: Path, eager: None, damage: str, workers: int
) -> None:
    assert verify_replay_kit(kit, solver=fake_solver(), workers=workers).verified
    files = kit_files(kit)
    code, listed = KIT_DAMAGE[damage]
    DAMAGE[damage.split()[0]][1](files[2], files[0])
    if listed:
        write_sums(kit)
    refused(code, verify_replay_kit, kit, solver=fake_solver(), workers=workers)


@pytest.mark.parametrize("workers", [1, 2])
def test_a_kit_pack_changed_during_the_replay_is_refused(kit: Path, eager: None, workers: int) -> None:
    last = kit_files(kit)[-1]
    honest = fake_solver()

    def solver(*args: Any) -> Any:
        last.write_bytes(last.read_bytes() + b"{}\n")
        return honest(*args)

    refused("kit_digest_mismatch", verify_replay_kit, kit, solver=solver, workers=workers)


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("phase", [AUDIT, "replay_evidence_records"])
def test_a_pack_that_changes_between_two_reads_of_it_is_refused(
    at: Stage, eager: None, monkeypatch: pytest.MonkeyPatch, phase: str, workers: int
) -> None:
    """What takes its place is a sound pack of the same records, so only its digest gives it away."""
    lab = at(CHECK)
    with opened(lab, workers) as run:
        entry = entries(run)[1]
        other = [seal_record({**record, "assumptions": ["other"]}) for record in loaded(run, entry)]
        path, data = file_of(run, entry), b"".join(canonical_json_bytes(r) + b"\n" for r in other)
        read = Store.get_pack_bytes

        def swapped(store: Store, digest: str) -> bytes:
            found = read(store, digest)
            if digest == entry["sha256"]:
                path.write_bytes(data)
            return found

        monkeypatch.setattr(Store, "get_pack_bytes", swapped)
        refused("object_corrupt", lab.phase, run, phase)


def _second(change: Callable[[dict[str, Any]], dict[str, Any]]) -> Any:
    return lambda first, second: [first, change(second)]


def repacked(kit: Path, number: int, change: Callable[[list[bytes]], list[bytes]]) -> None:
    """Other lines for one pack of a kit, under their true digest, with the audit and the sums to fit."""
    audit = json.loads((kit / "audit.json").read_bytes())
    old = kit_files(kit)[number]
    data = b"".join(line + b"\n" for line in change(old.read_bytes().splitlines()))
    old.unlink()
    audit["packs"][number]["sha256"] = sha256_hex(data)
    (kit / "evidence" / f"{sha256_hex(data)}.jsonl").write_bytes(data)
    (kit / "audit.json").write_bytes(canonical_json_bytes(audit))
    write_sums(kit)


def of_records(change: Any) -> Callable[[list[bytes]], list[bytes]]:
    return lambda lines: [canonical_json_bytes(record) for record in change(*map(json.loads, lines))]


KIT_LINES: dict[str, tuple[Callable[[list[bytes]], list[bytes]], str]] = {
    **{
        name: (of_records(_second(BAD_RECORDS[name][0])), BAD_RECORDS[name][1])
        for name in ("another contract's text", "a validator back", "not sealed again", "another payload")
    },
    "not canonical": (lambda lines: [lines[0], b" " + lines[1]], "kit_audit_mismatch"),
    "not a record": (lambda lines: [lines[0], b"1"], "schema_invalid"),
    "out of order": (of_records(lambda a, b: [b, a]), "kit_audit_mismatch"),
    "a record twice": (of_records(lambda a, b: [a, b, b]), "duplicate_unit"),
}


@pytest.mark.parametrize("bad", KIT_LINES)
def test_a_hostile_kit_is_refused_alike_with_1_2_and_8_workers(kit: Path, eager: None, bad: str) -> None:
    change, code = KIT_LINES[bad]
    repacked(kit, 1, change)
    seen = [error_of(verify_replay_kit, kit, solver=fake_solver(), workers=n) for n in (1, 2, 8)]
    assert seen[0]["code"] == code, seen[0]
    assert seen.count(seen[0]) == 3, seen


# The same pack in another place, contract or run


def lies(run: Run, found: list[dict[str, Any]]) -> dict[str, tuple[list[dict[str, Any]], str]]:
    said = {name: (change(run, found), code) for name, (change, code) in FORGED.items()}
    other = [found[0], {**found[1], "sha256": found[2]["sha256"]}, *found[2:]]
    said["the digest of another checked pack"] = (other, "evidence_mismatch")
    nothing = [found[0], {**found[1], "sha256": "0" * 64}, *found[2:]]
    said["the digest of nothing"] = (nothing, "object_missing")
    return said


def audit_of(lab: Lab, index: str, workers: int) -> dict[str, Any]:
    """The error of an audit of the evidence index with this digest, by a run that has checked nothing."""
    with rewound(lab), opened(lab, workers) as run:
        forge(run, CHECK, evidence=index)
        return error_of(lab.advance, run, AUDIT)


def test_checked_packs_listed_otherwise_are_refused_warm_and_cold(at: Stage, eager: None) -> None:
    lab = at(CHECK)
    with opened(lab) as run:
        index = asset(run, "evidence")
        honest = run.state.digests["evidence"]
        said = {
            name: (run.store.put_asset({**index, "packs": listed}), code)
            for name, (listed, code) in lies(run, index["packs"]).items()
        }
    warm: dict[str, list[Any]] = {name: [] for name in said}
    for workers in (1, 2):
        with rewound(lab), opened(lab, workers) as run:
            forge(run, CHECK, evidence=honest)
            lab.advance(run, AUDIT)  # this run now knows the honest packs
            for name, (fake, _) in said.items():
                # A second number of workers for the stated digests only: each case starts its processes.
                if workers > 1 and "digest" not in name:
                    continue
                with rewound(lab):
                    forge(run, CHECK, evidence=fake)
                    warm[name].append(error_of(lab.advance, run, AUDIT))
                run.state = RunState.load(run.state_path)
    for name, (fake, code) in said.items():
        cold = audit_of(lab, fake, 1)  # what a run that knows nothing says
        assert cold["code"] == code, (name, cold)
        assert warm[name] == [cold] * len(warm[name]), (name, warm[name], cold)


def test_a_false_entry_for_a_remembered_pack_is_refused(at: Stage) -> None:
    """The audit compares entries of its own; a replay has only the check of the packs against the index."""
    lab = at(CHECK)
    with opened(lab) as run:
        index = asset(run, "evidence")
        lab.phase(run, "replay_evidence_records")
        for name in (
            "first lies inside",
            "last lies inside",
            "one record too many said",
            "entry under the other claim",
        ):
            change, code = FORGED[name]
            fake = run.store.put_asset({**index, "packs": change(run, index["packs"])})
            with rewound(lab):
                forge(run, CHECK, evidence=fake)
                refused(code, lab.phase, run, "replay_evidence_records")
            run.state = RunState.load(run.state_path)


@pytest.mark.parametrize("warm", [False, True])
def test_a_worker_reads_the_bytes_that_were_hashed(at: Stage, tmp_path: Path, warm: bool) -> None:
    """The file holds another sound pack when the worker reads it, after this process hashed the honest one."""
    with opened(at(CHECK)) as run:
        listed, contract = entries(run), run.contract

        def assuming(word: str) -> list[dict[str, Any]]:
            return [seal_record({**r, "assumptions": [word]}) for r in loaded(run, listed[0])]

        listed = [entry_of(run, assuming("first")), *listed[1:]]
        honest = {e["sha256"]: run.store.get_pack_bytes(e["sha256"]) for e in listed}
        other = tmp_path / "other-pack"
        other.write_bytes(b"".join(canonical_json_bytes(r) + b"\n" for r in assuming("other")))
        assert other.stat().st_size == len(honest[listed[0]["sha256"]]), "only the digest may tell them apart"
        folder = run.store.root / "assets"
        swapped: list[str] = []

        def path(digest: str) -> Path:
            return other if digest in swapped else folder / f"{digest}.jsonl"

        given = evidence.Packs(listed, honest.__getitem__, path)

        def read() -> list[Any]:
            return list(evidence.checked_packs(given, contract=contract, listed=listed, need="counts"))

        if warm:
            read()
        swapped.append(listed[0]["sha256"])
        refused("object_corrupt", read)


def _other_sources(lab: Lab, run: Run) -> None:
    lab.archive_path.write_text(lab.archive_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    run.state = replace(run.state, phase="register_sources")


def _smaller_frame(lab: Lab, run: Run) -> None:
    write_json(
        lab.root / "amiss.json", {"skip": [unit(6)]}
    )  # the second reader leaves out what the reader does
    run.adapters = replace(run.adapters, reader=fewer(lab.adapters["reader"], 6))
    run.state = replace(run.state, phase="acquire_sources")


def two_sources(lab: Lab) -> None:
    """Split the readings, so that each pack of two units names two sources; the first stays as it is."""
    held = json.loads(lab.archive_path.read_text(encoding="utf-8"))
    rest = lab.root / "second.json"
    write_json(lab.archive_path, {u: v for u, v in held.items() if int(u[-2:]) % 2 == 0})
    write_json(rest, {u: v for u, v in held.items() if int(u[-2:]) % 2})
    lab.requests = [*lab.requests, {"source_id": "feed", "path": str(rest)}]


def _other_second_source(lab: Lab, run: Run) -> None:
    rest = lab.root / "second.json"
    rest.write_text(rest.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    run.state = replace(run.state, phase="register_sources")


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (_other_sources, "evidence_mismatch"),
        (_other_second_source, "evidence_mismatch"),
        (_smaller_frame, "out_of_frame"),
    ],
)
def test_a_remembered_pack_is_held_against_what_the_run_has_now(
    at: Stage, tmp_path: Path, eager: None, change: Callable[[Lab, Run], None], code: str
) -> None:
    """One run checks a pack, then makes its population again, and is offered that pack."""
    lab = at(CHECK)
    if change is _smaller_frame:
        second = {"more": str(tmp_path / "small" / "amiss.json")}
        lab = make(tmp_path / "small", columns=[*COLUMNS, "recomputed.late"], checker=Late(), second=second)
        lab.reach(CHECK)
    elif change is _other_second_source:
        lab = make(tmp_path / "two", columns=[*COLUMNS, "recomputed.late"], checker=Late())
        two_sources(lab)
        lab.reach(CHECK)
    with opened(lab, 2) as run:
        lab.advance(run, AUDIT)
        old = entries(run)
        entry = old[3] if change is _smaller_frame else old[0]  # mean: unit 6 alone, or units 0 and 1
        change(lab, run)
        run.state.save(run.state_path)
        lab.advance(run, CHECK)
        index = asset(run, "evidence")
        new = index["packs"]
        listed = [*new[:3], entry, *new[3:]] if change is _smaller_frame else [entry, *new[1:]]
        forge(run, CHECK, evidence=run.store.put_asset({**index, "packs": listed}))
        assert entry["sha256"] in run.workers.remembered
        assert error_of(lab.advance, run, AUDIT)["code"] == code


def fewer(reader: Any, units: int) -> Any:
    """reader, of the first units only."""
    keep = {unit(n) for n in range(units)}
    frame = [("mean", u) for u in sorted(keep)] + [("other", u) for u in sorted(keep - {unit(0)})]

    def decode(self: Any, path: Path, contract: Any) -> Any:
        return (row for row in reader.decode(path, contract) if row["unit_ref"] in keep)

    return patched(type(reader), expected_units=lambda self, contract: list(frame), decode=decode)


def second_lab(root: Path, first: Lab, **changes: Any) -> Lab:
    """A lab like first, a lab of the stages, checked, but for what changes says."""
    command = json.loads(first.contract_path.read_text(encoding="utf-8"))["second_reader"]["command"]
    second = {"more": json.loads(command[2])["more"]}  # the same command, so the same contract
    lab = make(root, columns=[*COLUMNS, "recomputed.late"], checker=Late(), second=second)
    for name, value in changes.items():
        if name == "contract":
            contract = json.loads(lab.contract_path.read_text(encoding="utf-8"))
            contract.pop("content_sha256")
            contract["mode"] = "exploratory"
            contract["claims"][0]["description"] = value
            write_json(lab.contract_path, contract)
            lab.ledger.path.unlink()
            lab.freeze()
        elif name == "archive":  # the same readings, other bytes
            lab.archive_path.write_text(
                lab.archive_path.read_text(encoding="utf-8") + value, encoding="utf-8"
            )
        else:
            lab.adapters["reader"] = fewer(lab.adapters["reader"], value)
    with amiss(first, skip=[unit(changes["units"])]) if "units" in changes else nullcontext():
        lab.reach(CHECK)
    return lab


FOREIGN: dict[str, tuple[dict[str, Any], str]] = {
    "another contract": ({"contract": "Another text."}, "contract_mismatch"),
    "a source this run did not acquire": ({"archive": "\n"}, "evidence_mismatch"),
    "a unit outside this run's frame": ({"units": 6}, "out_of_frame"),
}


@pytest.mark.parametrize("foreign", FOREIGN)
def test_a_pack_checked_in_another_run_is_judged_again_in_this_one(
    at: Stage, tmp_path: Path, eager: None, foreign: str
) -> None:
    """Both labs live in one process. The pack of the first is valid in itself, and was just checked."""
    changes, code = FOREIGN[foreign]
    first = at(CHECK)
    second = second_lab(tmp_path / "second", first, **changes)
    with opened(first) as run:
        first.advance(run, AUDIT)
        found = entries(run)
        # mean, unit 6, alone in its pack; or the whole honest pack of units 0 and 1
        entry = found[3] if "units" in changes else found[0]
        lines = file_of(run, entry).read_bytes().splitlines()
    with opened(second) as run:
        index = asset(run, "evidence")
        run.store.put_pack(lines)
        kept = index["packs"]
        listed = [*kept[:3], entry, *kept[3:]] if "units" in changes else [entry, *kept[1:]]
        fake = run.store.put_asset({**index, "packs": listed})
    with amiss(first, skip=[unit(changes["units"])]) if "units" in changes else nullcontext():
        seen = [audit_of(second, fake, workers) for workers in (1, 1, 2)]
    assert seen[0]["code"] == code, seen[0]
    assert seen.count(seen[0]) == len(seen), seen


# A pack that failed, asked for again


FAILING: dict[str, tuple[Any, str]] = {
    **{
        name: (_second(change), code)
        for name, (change, code) in BAD_RECORDS.items()
        if name not in ("another contract version", "another investigation")
    },
    "out of order": (lambda first, second: [second, first], "evidence_mismatch"),
    "a record twice": (lambda first, second: [first, second, second], "duplicate_unit"),
}


@pytest.mark.parametrize("failing", FAILING)
def test_a_pack_that_failed_is_refused_every_time(at: Stage, eager: None, failing: str) -> None:
    """Every record passes the schema but in one case: what fails later must not have been remembered."""
    change, code = FAILING[failing]
    lab = at(CHECK)
    with opened(lab) as run:
        index = asset(run, "evidence")
        found = index["packs"]
        fake = [found[0], entry_of(run, change(*loaded(run, found[1]))), *found[2:]]
        forge(run, CHECK, evidence=run.store.put_asset({**index, "packs": fake}))
    seen = []
    for workers in (1, 2):
        with opened(lab, workers) as run:
            seen += [error_of(lab.advance, run, AUDIT) for _ in range(2)]
    assert seen[0]["code"] == code, seen[0]
    assert seen.count(seen[0]) == len(seen), seen


# Records given as objects


def warm_parts(lab: Lab) -> dict[str, Any]:
    """What the public functions take, from a run whose packs this process has just checked."""
    with opened(lab, **VERIFIER) as run:
        lab.phase(run, ATTEST)
        parts = {
            "contract": run.contract,
            "audit": asset(run, "audit"),
            "results": asset(run, "verification"),
            "attestation": asset(run, "attestation"),
            "policy": run.policy,
            "listed": entries(run),
            "held": packs(run),
            "digests": [entry["sha256"] for entry in entries(run)],
            "store": run.store,
        }
    return parts


def gate(parts: dict[str, Any], given: Any) -> Any:
    names = ("contract", "audit", "results", "attestation", "policy")
    return can_promote(*(parts[name] for name in names), evidence=given)


def test_public_functions_check_objects_in_full(
    at: Stage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parts = warm_parts(at(CANDIDATE))
    held, listed = parts["held"], parts["listed"]
    assert gate(parts, held).passed

    checked: list[str] = []
    verify = evidence.verify_seal
    monkeypatch.setattr(evidence, "verify_seal", lambda r: checked.append(r["digest"]) or verify(r))
    assert gate(parts, held).passed
    assert set(checked) == {record["digest"] for pack in held for record in pack}
    monkeypatch.setattr(evidence, "verify_seal", verify)

    forged = [[{**held[0][0], "assumptions": ["forged"]}, *held[0][1:]], *held[1:]]  # not sealed again
    found = gate(parts, forged)
    assert not found.passed and {f["code"] for f in found.failures} == {"seal_mismatch"}

    # Packs that state the digest of checked bytes, and give others.
    false = tmp_path / "false-pack"
    false.write_bytes(b"".join(canonical_json_bytes(record) + b"\n" for record in forged[0]))
    honest = {digest: parts["store"].get_pack_bytes(digest) for digest in parts["digests"]}

    def path(digest: str) -> Path:
        return false if digest == listed[0]["sha256"] else parts["store"].root / "assets" / f"{digest}.jsonl"

    def read(digest: str) -> bytes:
        return false.read_bytes() if digest == listed[0]["sha256"] else honest[digest]

    def lying() -> evidence.Packs:
        return evidence.Packs(listed, read, path)

    found = gate(parts, lying())
    assert not found.passed and {f["code"] for f in found.failures} == {"seal_mismatch"}
    contract = parts["contract"]
    refused("seal_mismatch", lambda: list(evidence_rows(forged, contract=contract, listed=listed)))
    refused("seal_mismatch", lambda: list(evidence_rows(lying(), contract=contract, listed=listed)))
    kit = tmp_path / "forged-kit"
    built = error_of(
        _build_replay_kit, kit, contract=contract, audit=parts["audit"], evidence=forged, guard=nullcontext
    )
    assert built["code"] in ("seal_mismatch", "kit_audit_mismatch") and not kit.exists()


def test_objects_that_encode_as_checked_bytes_but_are_not_records_are_refused(at: Stage) -> None:
    """A tuple is written as a list, and the schema does not take it for one."""
    parts = warm_parts(at(CANDIDATE))
    first, *rest = parts["held"]
    odd = [{**first[0], "subclaims": tuple(first[0]["subclaims"])}, *first[1:]]
    assert canonical_json_bytes(odd[0]) == canonical_json_bytes(first[0])
    found = gate(parts, [odd, *rest])
    assert not found.passed and {f["code"] for f in found.failures} == {"schema_invalid"}


def test_rows_are_checked_each_time_they_are_read(at: Stage) -> None:
    held = warm_parts(at(CANDIDATE))["held"]
    rows = evidence_rows(held)
    assert build_evidence_csv(rows, ["unit_ref"])
    held[-1][-1]["assumptions"] = ["changed after the first pass"]
    refused("seal_mismatch", list, rows)


# Once per session, and never for another session or process


def test_a_pack_is_checked_once_in_a_session(at: Stage, monkeypatch: pytest.MonkeyPatch) -> None:
    lab = at(CHECK)
    checked: list[str] = []
    verify = evidence.verify_seal
    with opened(lab) as run:
        total = len(every(run))
        monkeypatch.setattr(evidence, "verify_seal", lambda r: checked.append(r["digest"]) or verify(r))
        lab.advance(run, AUDIT)
        assert len(checked) == total == 13, "a cold run checks each record, and once"
        lab.phase(run, AUDIT)
        lab.phase(run, QUALIFY)
        assert len(checked) == 13
    with opened(lab, session="session-2") as run:
        lab.phase(run, QUALIFY)
    assert len(checked) == 26, "what one session checked does not count for another"


def reopened(root: Path) -> Lab:
    """The lab of the stages that lies in root, as another process opens it."""
    lab = Lab.__new__(Lab)
    lab._place(root)
    frame = [("mean", unit(n)) for n in range(7)] + [("other", unit(n)) for n in range(1, 7)]
    reader = patched(Reader, expected_units=lambda self, contract: list(frame))
    lab.adapters = {"reader": reader, "formatter": Figure(), "checker": Late()}
    return lab


def child(what: str, root: str) -> None:
    """Run in a new process by the tests below. Prints the code of the error, or "ok"."""
    try:
        if what == "attest":
            lab = reopened(Path(root))
            with opened(lab, **VERIFIER) as run:
                lab.phase(run, ATTEST)
        else:
            verify_replay_kit(Path(root), solver=fake_solver())
    except BettongError as error:
        print(error.code)
    else:
        print("ok")


def in_a_new_process(what: str, root: Path) -> str:
    code = (
        f"import sys; sys.path.insert(0, {str(TESTS)!r}); import test_processes as t; t.child(*sys.argv[1:])"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, what, str(root)], capture_output=True, text=True, timeout=40
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def believed(lab: Lab, kit: Path) -> None:
    """Make this process believe a pack with a broken seal, up to a candidate and a kit in session-1."""
    with pytest.MonkeyPatch.context() as patch, opened(lab) as run:
        patch.setattr(evidence, "verify_seal", lambda record: True)
        index = asset(run, "evidence")
        first, second = loaded(run, index["packs"][0])
        fake = [entry_of(run, [first, {**second, "assumptions": ["forged"]}]), *index["packs"][1:]]
        forge(run, CHECK, evidence=run.store.put_asset({**index, "packs": fake}))
        lab.advance(run, CANDIDATE)
        pipeline.export_kit(run, kit, workers=1)


def test_what_the_maker_believes_is_not_taken_over_by_a_new_process(at: Stage, tmp_path: Path) -> None:
    lab, kit = at(CHECK), tmp_path / "forged-kit"
    believed(lab, kit)
    twin = copied(lab, tmp_path / "twin")
    assert in_a_new_process("attest", twin.root) == "seal_mismatch"
    assert in_a_new_process("verify", kit) == "seal_mismatch"


@pytest.mark.parametrize("what", ["attest", "verify"])
def test_what_the_maker_believes_is_not_taken_over_in_the_same_process(
    at: Stage, tmp_path: Path, what: str
) -> None:
    """The verifier's session and a kit verification each do their own full check."""
    lab, kit = at(CHECK), tmp_path / "forged-kit"
    believed(lab, kit)
    if what == "attest":
        with opened(lab, **VERIFIER) as run:
            refused("seal_mismatch", lab.phase, run, ATTEST)
    else:
        refused("seal_mismatch", verify_replay_kit, kit, solver=fake_solver())


def test_an_honest_edition_is_attested_and_verified_in_a_new_process(at: Stage, kit: Path) -> None:
    assert in_a_new_process("attest", at(CANDIDATE).root) == "ok"
    assert in_a_new_process("verify", kit) == "ok"


# Any number of workers


def stored(lab: Lab, run: Run) -> dict[str, Any]:
    state = json.loads(run.state_path.read_text(encoding="utf-8"))
    state["counters"].pop("runtime_seconds")
    return {
        "ledger": lab.ledger.path.read_bytes(),
        "state": state,
        "assets": tree(run.store.root / "assets"),
        "publication": tree(lab.publication_dir),
        "pointers": {p.name: p.read_bytes() for p in lab.data_root.glob("*.json")},
    }


def whole_run(lab: Lab, kit: Path, workers: int, warm: bool, started: list[Any]) -> dict[str, Any]:
    made: dict[str, Any] = {}
    children: dict[str, int] = {}

    def step(name: str, run: Run) -> None:
        if not warm:
            run.workers.remembered.clear()
        before = len(started)
        result = lab.phase(run, name)
        assert not has_children(), name
        children[name] = len(started) - before
        made[name] = (result.outputs, result.data)

    with opened(lab, workers) as run:
        for name in (COMPARE, CHECK, AUDIT, QUALIFY, CANDIDATE):
            if name == CANDIDATE:
                lab.advance(run, REVIEW)
            step(name, run)
    with opened(lab, workers, **VERIFIER) as run:
        step(ATTEST, run)
    with opened(lab, workers) as run:
        step(PROMOTE, run)
        step("replay_evidence_records", run)
        made["stored"] = stored(lab, run)
        before = len(started)
        pipeline.export_kit(run, kit, workers=workers)
        children["kit build"] = len(started) - before
    before = len(started)
    result = verify_replay_kit(kit, solver=fake_solver(), workers=workers)
    children["verify"] = len(started) - before
    made["kit"] = (tree(kit), result)
    made["children"] = children
    return made


def test_any_number_of_workers_writes_the_same(
    stages: Stage, tmp_path: Path, eager: None, started: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ledger, "utc_now", lambda: "2026-01-01T00:00:00Z")
    source = stages("validate_population")
    made = {
        name: whole_run(copied(source, tmp_path / name), tmp_path / f"{name}-kit", workers, warm, started)
        for name, workers, warm in (
            ("one", 1, False),
            ("two", 2, False),
            ("eight", 8, False),
            ("warm", 2, True),
        )
    }
    children = {name: run.pop("children") for name, run in made.items()}
    assert not any(children["one"].values()), "one worker means no child"
    for name in ("two", "eight"):
        for step in (AUDIT, "kit build", "verify"):
            assert children[name][step] > 1, f"nothing ran in parallel in {step}"
    one = made.pop("one")
    for name, run in made.items():
        assert run.keys() == one.keys()
        for part in one:
            assert run[part] == one[part], (name, part)
    everything = [one["stored"]["ledger"], *one["stored"]["assets"].values(), *one["kit"][0].values()]
    assert not any(b"workers" in data for data in everything)
    assert "workers" not in one["stored"]["state"]


class Interleaved(Figure):
    """Walks the rows twice at once, and keeps a walk that it never ends."""

    def __init__(self) -> None:
        self.kept: list[Any] = []

    def derive_fields(self, rows: Any) -> dict[str, str]:
        kept = iter(rows)
        next(kept)
        self.kept.append(kept)
        same = sum(a == b for a, b in zip(rows, rows, strict=True))
        return {"result": f"{same} rows, twice"}


def test_walks_of_the_rows_at_once_give_the_same_with_workers(at: Stage, tmp_path: Path, eager: None) -> None:
    source = at(REVIEW)
    found = []
    for workers in (1, 2):
        lab = copied(source, tmp_path / f"copy-{workers}")
        lab.adapters["formatter"] = Interleaved()
        with opened(lab, workers) as run:
            result = lab.phase(run, CANDIDATE)
            assert not has_children()
            manifest = asset(run, "manifest")
            found.append((result.outputs, manifest["result"]))
    assert found[0] == found[1] and found[0][1].startswith(
        f"Bettong headline: {canonical_json_bytes(manifest['headline']).decode()}. Bettong knows only the runs in this ledger. "
        "13 rows, twice The worked example covers 1 case. The ledger records 0 refused freezes. A second reader "
    )


def test_an_unknown_csv_column_is_refused_alike(tmp_path: Path, eager: None) -> None:
    lab = make(tmp_path / "lab", columns=["claim_id", "unit_ref", "recomputed.ghost"])
    lab.reach(REVIEW)
    seen = []
    for count in (1, 8):
        with opened(lab, count) as run:
            seen.append(error_of(lab.phase, run, CANDIDATE))
    assert seen[0] == seen[1] and seen[0]["code"] == "csv_column_unknown"


def _lines(change: Callable[[list[bytes]], list[bytes]]) -> Callable[[Run, dict[str, Any]], dict[str, Any]]:
    """Other lines for a pack, stored under their true digest: only reading them shows the damage."""

    def apply(run: Run, entry: dict[str, Any]) -> dict[str, Any]:
        data = b"".join(line + b"\n" for line in change(file_of(run, entry).read_bytes().splitlines()))
        digest = run.store.put_asset_bytes(data)
        os.replace(file_of(run, entry).with_name(f"{digest}.zip"), file_of(run, {"sha256": digest}))
        return {**entry, "sha256": digest}

    return apply


def _records(change: Any) -> Callable[[Run, dict[str, Any]], dict[str, Any]]:
    return _lines(lambda lines: [canonical_json_bytes(r) for r in change(*map(json.loads, lines))])


def _foreign_source(first: dict[str, Any], second: dict[str, Any]) -> list[dict[str, Any]]:
    return [first, seal_record({**second, "source": {**second["source"], "sha256": "0" * 64}})]


def _outside_frame(first: dict[str, Any], second: dict[str, Any]) -> list[dict[str, Any]]:
    subject = {**second["subject"], "ref": second["subject"]["ref"] + "x"}
    return [first, seal_record({**second, "subject": subject})]


LINES: dict[str, tuple[Any, str]] = {
    "not canonical": (_lines(lambda lines: [lines[0], b" " + lines[1]]), "object_corrupt"),
    "an empty line": (_lines(lambda lines: [lines[0], b"", lines[1]]), "object_corrupt"),
    "not JSON": (_lines(lambda lines: [lines[0], b"{"]), "invalid_json"),
    "a float": (_lines(lambda lines: [lines[0], b"1.5"]), None),
    "not a record": (_lines(lambda lines: [lines[0], b"1"]), "schema_invalid"),
    "no last newline": (None, "object_corrupt"),
    **{
        name: (_records(_second(change)), code)
        for name, (change, code) in BAD_RECORDS.items()
        if name not in ("another contract version", "another investigation")
    },
    "out of order": (_records(lambda a, b: [b, a]), "evidence_mismatch"),
    "a record twice": (_records(lambda a, b: [a, b, b]), "duplicate_unit"),
    "a source not acquired": (_records(_foreign_source), "evidence_mismatch"),
    "a source under another name": (
        _records(_second(lambda r: seal_record({**r, "source": {**r["source"], "id": "feed"}}))),
        "evidence_mismatch",
    ),
    "a unit outside the frame": (_records(_outside_frame), "out_of_frame"),
    "too large to be a pack": (None, "object_too_large"),
}


def test_damage_gives_the_same_error_with_1_2_and_8_workers(at: Stage, eager: None) -> None:
    """The damaged pack is the second; the packs after it are honest. Damage on disk keeps all eight packs."""
    lab = at(CHECK)
    with opened(lab) as run:
        index = asset(run, "evidence")
        found = index["packs"]
        path, other = file_of(run, found[1]), file_of(run, found[0])

    def outcomes(name: str, counts: tuple[int, ...]) -> None:
        seen = []
        for workers in counts:
            with rewound(lab), opened(lab, workers) as run:
                seen.append(error_of(lab.advance, run, AUDIT))
        assert LINES.get(name, (None, None))[1] in (None, seen[0]["code"]), (name, seen[0])
        assert seen.count(seen[0]) == len(seen), (name, seen)
        assert scratch(lab) == []

    for name, (change, _) in LINES.items():
        with opened(lab) as run:
            entry = found[1]
            if change is not None:
                entry = change(run, entry)
            elif name == "no last newline":
                data = path.read_bytes()[:-1]
                entry = {**entry, "sha256": run.store.put_asset_bytes(data)}
                os.replace(path.with_name(f"{entry['sha256']}.zip"), file_of(run, entry))
            fake = [found[0], entry, *found[4:6]]  # fewer packs, fewer processes to start
            forge(run, CHECK, evidence=run.store.put_asset({**index, "packs": fake}))
        intact = path.read_bytes()
        if name == "too large to be a pack":
            os.truncate(path, (1 << 30) + 1)  # sparse: nothing is written
        outcomes(name, (1, 2, 8))
        if name == "too large to be a pack":
            path.write_bytes(intact)
    with opened(lab) as run:
        forge(run, CHECK, evidence=run.store.put_asset(index))
    for kind in ("changed", "truncated", "exchanged", "gone", "linked"):
        with damaged(path, other, kind) as code:
            with rewound(lab), opened(lab, 1) as run:
                assert error_of(lab.advance, run, AUDIT)["code"] == code
            outcomes(kind, (1, 2, 8))


def test_a_pack_wrong_in_two_ways_names_the_earlier_fault(at: Stage, eager: None) -> None:
    """It repeats the unit that ends the pack before, and its second record has a broken seal."""
    lab = at(CHECK)
    with opened(lab) as run:
        index = asset(run, "evidence")
        found = index["packs"]
        repeated, broken = loaded(run, found[0])[-1], {**loaded(run, found[1])[1], "assumptions": ["x"]}
        fake = [found[0], entry_of(run, [repeated, broken]), *found[2:]]
        forge(run, CHECK, evidence=run.store.put_asset({**index, "packs": fake}))
    seen = []
    for workers in (1, 2, 8):
        with rewound(lab), opened(lab, workers) as run:
            seen.append(error_of(lab.advance, run, AUDIT))
    assert seen[0]["code"] == "duplicate_unit", seen[0]
    assert seen.count(seen[0]) == 3, seen


@pytest.mark.parametrize("later", ["payload", "gone", "listed wrong"])
def test_the_first_bad_pack_wins_over_a_later_one_that_fails_sooner(
    at: Stage, eager: None, later: str
) -> None:
    """The first bad pack holds 120 records and fails at its last one; the next fails at once."""
    lab = at(CHECK)
    with opened(lab) as run:
        index = asset(run, "evidence")
        found = index["packs"]
        first = loaded(run, found[0])[0]
        many = [
            seal_record({**first, "subject": {**first["subject"], "ref": f"{unit(0)}-{n:03d}"}})
            for n in range(120)
        ]
        many[-1] = {**many[-1], "assumptions": ["not sealed again"]}
        big = entry_of(run, many)
        next_one = found[2]
        if later == "payload":
            held = loaded(run, found[2])
            next_one = entry_of(run, [BAD_RECORDS["another payload"][0](held[0]), *held[1:]])
        elif later == "listed wrong":
            next_one = {**next_one, "records": 9}
        else:
            next_one = {**next_one, "sha256": "0" * 64}
        forge(run, CHECK, evidence=run.store.put_asset({**index, "packs": [big, next_one, *found[3:]]}))
    seen = []
    for workers in (1, 2, 8):
        with opened(lab, workers) as run:
            seen.append(error_of(lab.advance, run, AUDIT))
    assert seen[0]["code"] == "seal_mismatch", seen[0]
    assert seen.count(seen[0]) == 3, seen


# A worker that dies, Ctrl-C and the runtime budget


def meanwhile(monkeypatch: pytest.MonkeyPatch, act: Callable[[], None]) -> list[Any]:
    """Call act after the first result of a pool, while the rest is still to do. Returns the results taken."""
    original = worker.Pool.run
    taken: list[Any] = []

    def run(self: Any, name: str, jobs: Any) -> Iterator[Any]:
        for result in original(self, name, jobs):
            taken.append(result)
            if len(taken) == 1:
                act()
            yield result

    monkeypatch.setattr(worker.Pool, "run", run)
    return taken


def interrupt(started: list[Any]) -> None:
    for process in started:  # the terminal sends it to the whole group
        os.kill(process.pid, signal.SIGINT)
    signal.raise_signal(signal.SIGINT)


def kill(started: list[Any]) -> None:
    for process in started:
        process.kill()
        process.wait()


@pytest.mark.parametrize("phase", [AUDIT, CANDIDATE, ATTEST, PROMOTE])
@pytest.mark.parametrize("how", ["killed", "Ctrl-C"])
def test_a_phase_cut_short_records_no_success_and_can_be_repeated(
    at: Stage, eager: None, started: list[Any], monkeypatch: pytest.MonkeyPatch, phase: str, how: str
) -> None:
    lab = at({AUDIT: CHECK, CANDIDATE: REVIEW, ATTEST: CANDIDATE, PROMOTE: ATTEST}[phase])
    who = VERIFIER if phase == ATTEST else {}
    with opened(lab, 2, **who) as run:
        digests = dict(run.state.digests)
        with monkeypatch.context() as patch:
            meanwhile(patch, lambda: (kill if how == "killed" else interrupt)(started))
            if how == "killed":
                error = refused("worker_failed", lab.phase, run, phase)
                assert error.retryable
            else:
                with pytest.raises(KeyboardInterrupt):
                    lab.phase(run, phase)
        assert not has_children() and all(process.returncode is not None for process in started)
        assert scratch(lab) == []
        last = lab.ledger.events()[-1]
        assert (last["phase"], last["outputs"]) == (phase, {}) and last["status"] != "ok"
        assert last["error"]["code"] == ("worker_failed" if how == "killed" else "interrupted")
        assert run.state.digests == digests
        assert list(lab.publication_dir.iterdir()) == []
        lab.phase(run, phase)
        assert lab.ledger.events()[-1]["status"] == "ok"


@pytest.mark.parametrize("how", ["killed", "Ctrl-C"])
def test_a_kit_verification_cut_short_leaves_nothing(
    kit: Path, eager: None, started: list[Any], monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    before = tree(kit)
    with monkeypatch.context() as patch:
        meanwhile(patch, lambda: (kill if how == "killed" else interrupt)(started))
        if how == "killed":
            refused("worker_failed", verify_replay_kit, kit, solver=fake_solver(), workers=2)
        else:
            with pytest.raises(KeyboardInterrupt):
                verify_replay_kit(kit, solver=fake_solver(), workers=2)
    assert started and not has_children()
    assert tree(kit) == before
    assert verify_replay_kit(kit, solver=fake_solver(), workers=2).verified


@pytest.mark.parametrize("how", ["killed", "Ctrl-C"])
def test_a_kit_build_cut_short_writes_nothing(
    at: Stage, tmp_path: Path, eager: None, started: list[Any], monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    out = tmp_path / "kit"
    with opened(at(PROMOTE)) as run:
        with monkeypatch.context() as patch:
            meanwhile(patch, lambda: (kill if how == "killed" else interrupt)(started))
            expected = BettongError if how == "killed" else KeyboardInterrupt
            with pytest.raises(expected) as caught:
                pipeline.export_kit(run, out, workers=2)
        assert how != "killed" or caught.value.code == "worker_failed"
        assert started and not has_children() and not out.exists()
        pipeline.export_kit(run, out, workers=2)
    assert verify_replay_kit(out, solver=fake_solver()).verified


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("phase", [AUDIT, CANDIDATE])
def test_the_budget_of_runtime_ends_while_the_packs_are_read(
    at: Stage, eager: None, started: list[Any], monkeypatch: pytest.MonkeyPatch, phase: str, workers: int
) -> None:
    lab = at({AUDIT: CHECK, CANDIDATE: REVIEW}[phase])
    # A cold module fixture can start workers while preparing earlier phases.
    assert all(process.returncode is not None for process in started)
    assert not has_children()
    started.clear()
    clock = Clock()
    monkeypatch.setattr(pipeline.time, "monotonic", clock)
    with opened(lab, workers) as run:
        digests = dict(run.state.digests)

        def later() -> None:
            clock.now += run.policy.max_runtime_seconds + 1

        taken = meanwhile(monkeypatch, later)
        refused("budget_exceeded", lab.phase, run, phase)
        assert bool(started) == (workers > 1)
        assert len(taken) <= 2, "the budget is looked at between results, not after the last"
        assert not has_children()
        assert run.state.digests == digests
        assert run.usage.runtime_seconds == run.policy.max_runtime_seconds
    assert lab.ledger.events()[-1]["status"] != "ok"
    assert lab.ledger.events()[-1]["outputs"] == {}


def script_body(root: str) -> None:
    """The work of the lab script below: an audit and a kit verification with two workers."""
    spawned: list[Any] = []
    popen = subprocess.Popen

    class Spy(popen):  # type: ignore[type-arg]
        def __init__(self, command: Any, *args: Any, **options: Any) -> None:
            spawned.append("serve()" in str(command))
            super().__init__(command, *args, **options)

    subprocess.Popen = Spy  # type: ignore[misc]
    lab = reopened(Path(root))
    with opened(lab, 2) as run:
        lab.phase(run, AUDIT)
    print(sum(spawned))


def test_a_lab_script_without_a_main_guard_is_not_run_again(at: Stage, tmp_path: Path) -> None:
    lab = at(CHECK)
    log, script = tmp_path / "runs", tmp_path / "lab_script.py"
    script.write_text(
        f"import sys\nsys.path.insert(0, {str(TESTS)!r})\n"
        f"open({str(log)!r}, 'a').write('run\\n')\n"
        "import test_processes\n"
        "test_processes.eagerly()\n"
        f"test_processes.script_body({str(lab.root)!r})\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=40, cwd=tmp_path
    )
    assert done.returncode == 0, done.stderr
    assert int(done.stdout) >= 2, "no worker was started"
    assert log.read_text() == "run\n"


def eagerly() -> None:
    """What the fixture eager does, for a process of its own."""
    worker._FEW = 1


# Who gets workers


@pytest.mark.parametrize("workers", [None, 8])
def test_a_small_population_starts_no_child(
    tmp_path: Path, started: list[Any], monkeypatch: pytest.MonkeyPatch, workers: int | None
) -> None:
    monkeypatch.setattr(pipeline, "PACK_UNITS", PACK_UNITS)  # one pack of rows, and one pack per claim
    monkeypatch.setattr(worker, "_FEW", FEW)
    lab = make(tmp_path / "lab", units=3)
    order = list(pipeline.PHASES)
    for name in order[1 : order.index(PROMOTE) + 1]:
        if name == "review_contradictions":
            with opened(lab, workers, session="session-review", role="falsifier") as run:
                if asset(run, "review"):
                    lab.phase(run, name)
            continue
        with opened(lab, workers, **(VERIFIER if name == ATTEST else {})) as run:
            lab.phase(run, name)
    with opened(lab, workers) as run:
        pipeline.export_kit(run, tmp_path / "kit", workers=workers)
    verify_replay_kit(tmp_path / "kit", solver=fake_solver(), workers=workers)
    assert started == []


def test_replay_of_a_kit_takes_a_number_of_workers(
    kit: Path, eager: None, started: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    found = []
    for workers, more in (("1", False), ("2", True)):
        before = len(started)
        code = main(["replay", str(kit), "--workers", workers, "--json"])
        envelope = json.loads(capsys.readouterr().out)
        found.append((code, envelope["data"], envelope["errors"]))
        assert (len(started) > before) == more, workers
    assert found[0] == found[1]


@pytest.mark.parametrize(("usable", "children"), [(1, 0), (3, 0), (5, 3)])
def test_no_number_means_the_usable_cpus_less_two(
    kit: Path, eager: None, started: list[Any], monkeypatch: pytest.MonkeyPatch, usable: int, children: int
) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: usable)
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(usable)), raising=False)
    verify_replay_kit(kit, solver=fake_solver())
    assert len(started) == children


@pytest.mark.parametrize("workers", [0, -1, True, 2.0, "2", 257])
def test_what_is_no_number_of_workers_is_refused(at: Stage, kit: Path, workers: Any) -> None:
    refused("usage_invalid", opened, at(CHECK), workers)
    refused("usage_invalid", verify_replay_kit, kit, solver=fake_solver(), workers=workers)


@pytest.mark.parametrize(
    "flag",
    ["0", "-1", "two", "257", "000257", "1" * 5000, "１２"],
    ids=["zero", "negative", "text", "high", "padded", "huge", "unicode"],
)
def test_the_command_line_refuses_no_number_of_workers(
    kit: Path, flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["replay", str(kit), "--workers", flag, "--json"]) == 2
    assert [error["code"] for error in json.loads(capsys.readouterr().out)["errors"]] == ["usage_invalid"]


def test_the_labs_verbs_take_a_number_of_workers(tmp_path: Path, eager: None, started: list[Any]) -> None:
    lab = make_lab(tmp_path)
    assert verb(lab, "freeze", *FREEZE).code == 0
    assert verb(lab, "fetch", *OPERATOR, "--workers", "2").code == 0
    done = verb(lab, "audit", *OPERATOR, "--window", WINDOW, "--workers", "1")
    assert done.code == 0 and started == []
    done = verb(lab, "audit", *OPERATOR, "--window", WINDOW, "--workers", "2")
    assert done.code == 0, done.envelope["errors"]
    assert len(started) == 2


@pytest.mark.parametrize("workers", [1, 2])
def test_a_bounded_memory_changes_nothing(
    at: Stage, monkeypatch: pytest.MonkeyPatch, eager: None, workers: int
) -> None:
    monkeypatch.setattr(evidence, "MAX_CHECKED", 3)  # of eight packs
    lab = at(CHECK)
    with opened(lab, workers) as run:
        for phase in (AUDIT, QUALIFY, CANDIDATE):
            if phase == CANDIDATE:
                lab.advance(run, REVIEW)
            lab.phase(run, phase)
            assert len(run.workers.remembered) == 3
    with opened(lab, workers, **VERIFIER) as run:
        lab.phase(run, ATTEST)
        assert len(run.workers.remembered) == 3


# A Ctrl-C while the workers stop, and what is already in hand


@pytest.mark.parametrize("code", ["not_qualified", "object_corrupt"])  # found by the phase, or by a worker
def test_a_ctrl_c_while_the_workers_stop_does_not_hide_a_finding(
    at: Stage, eager: None, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    lab = at(ATTEST)
    terminate, sent = subprocess.Popen.terminate, []

    def interrupted(process: subprocess.Popen[bytes]) -> None:
        if not sent:
            sent.append(process)
            signal.raise_signal(signal.SIGINT)
        terminate(process)

    with opened(lab, 2, session="session-falsifier", role="falsifier") as run:
        path = file_of(run, entries(run)[2])
        intact, before = path.read_bytes(), run.usage.runtime_seconds
        if code == "object_corrupt":
            path.write_bytes(intact + b"\n")
        else:
            lab.adapters["controls"] = WRONG_CONTROL
    with opened(lab, 2, session="session-falsifier", role="falsifier") as run:
        monkeypatch.setattr(subprocess.Popen, "terminate", interrupted)
        with pytest.raises(KeyboardInterrupt):
            lab.phase(run, QUALIFY)
        assert sent, "no worker was stopped"
        assert run.usage.runtime_seconds > before
    assert lab.ledger.events()[-1]["error"]["code"] == code
    path.write_bytes(intact)
    lab.adapters.pop("controls", None)
    with opened(lab) as run:
        refused("attestation_outdated", lab.phase, run, PROMOTE)


@pytest.mark.parametrize("handled_by", ["the caller", "the adapter"])
def test_an_interrupt_is_not_taken_for_an_error_that_was_being_handled(at: Stage, handled_by: str) -> None:
    lab = at(ATTEST)
    kept = dict(lab.adapters)

    def interrupted(*_args: Any) -> Any:
        if handled_by == "the adapter":  # its own error, and Ctrl-C in the fallback
            try:
                raise BlockedError("hunter2", code="not_qualified")
            except BlockedError:
                raise KeyboardInterrupt from None
        raise KeyboardInterrupt

    lab.adapters["reader"] = patched(Reader, expected_units=interrupted)
    with opened(lab, session="session-verifier-x", role="verifier") as run:

        def attest() -> None:
            with pytest.raises(KeyboardInterrupt):
                lab.phase(run, ATTEST)

        if handled_by == "the caller":  # a retry, from inside the handler of the failure before it
            try:
                raise BlockedError("hunter2", code="not_qualified")
            except BlockedError:
                attest()
        else:
            attest()
    assert lab.ledger.events()[-1]["error"]["code"] == "interrupted"
    assert b"hunter2" not in lab.ledger.path.read_bytes()
    lab.adapters = kept
    with opened(lab) as run:
        lab.phase(run, PROMOTE)


def disk_packs(run: Run, listed: list[Any], processes: worker.Workers, **options: Any) -> evidence.Packs:
    def path(digest: str) -> Path:
        return run.store.root / "assets" / f"{digest}.jsonl"

    return evidence.Packs(listed, run.store.get_pack_bytes, path, workers=processes, **options)


def test_a_refused_pack_wins_over_a_budget_that_has_just_run_out(at: Stage, eager: None) -> None:
    with opened(at(CHECK)) as run:
        listed = entries(run)
        first, second = loaded(run, listed[0])
        forged = entry_of(run, [first, {**second, "assumptions": ["forged"]}])  # not sealed again

        def late() -> None:
            raise BlockedError("late", code="budget_exceeded")

        processes = worker.Workers(2)
        given = disk_packs(run, [forged, *listed[1:]], processes, tick=late)
        try:
            refused("seal_mismatch", lambda: list(evidence.checked_packs(given, contract=run.contract)))
        finally:
            processes.close()


def test_packs_that_are_all_known_start_no_worker(at: Stage, eager: None, started: list[Any]) -> None:
    with opened(at(CHECK)) as run:
        processes = worker.Workers(2)
        given = disk_packs(run, entries(run), processes)

        def walk() -> list[Any]:  # records only, as a replay reads them
            return list(evidence.checked_packs(given, contract=run.contract))

        try:
            first = walk()
            assert started
            processes.close()
            started.clear()
            assert walk() == first and not started
        finally:
            processes.close()
