"""The population on disk, one pack at a time: the same result for any reader order and bounds, a true index,
every refusal at pack boundaries, damaged packs, scratch files and peak memory.
"""

import json
import os
import random
import signal
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from lab import (
    Checker,
    Lab,
    Scripted,
    asset,
    evidence_packs,
    patched,
    publishable,
    records,
    refused,
    remembered_events,
    sourced,
    write_json,
)

from bettong import pipeline, replaykit
from bettong import store as store_module
from bettong.errors import BettongError
from bettong.replaykit import build_replay_kit
from bettong.solver import Verdict
from bettong.store import Store
from bettong.testing import EMPTY, FEASIBLE, INFEASIBLE, claim_result, exploratory_contract, observations

PACK = 4  # units per pack in these tests
SECRET = "zzq-"  # starts every unit_ref: it must reach no ledger event and no error
CASES = (FEASIBLE, INFEASIBLE, EMPTY)
# the positions that matter with 14 units in packs of 4: 4 + 4 + 4 + 2
POSITIONS = {"first": 0, "pack-end": 3, "pack-start": 4, "middle": 7, "last": 13}
UNITS = [f"{SECRET}{number:02d}" for number in range(14)]
Rows = list[dict[str, Any]]


def _pack_units(patch: pytest.MonkeyPatch, units: int = PACK) -> None:
    patch.setattr(pipeline, "PACK_UNITS", units)


def _unit_cap(patch: pytest.MonkeyPatch, rows: int) -> None:
    patch.setattr(pipeline, "MAX_UNIT_ROWS", rows)


def _sort_bounds(patch: pytest.MonkeyPatch, held: int, merge: int = 64) -> None:
    patch.setattr(store_module, "MAX_HELD", held)
    patch.setattr(store_module, "MAX_MERGE", merge)


@pytest.fixture(scope="module", autouse=True)
def quick_ledger() -> Iterator[None]:
    with remembered_events():
        yield


@pytest.fixture(autouse=True)
def small_packs(monkeypatch: pytest.MonkeyPatch) -> None:
    _pack_units(monkeypatch)


def unit_rows(unit: str, case: int = 0) -> Rows:
    return observations(*CASES[case % 3], unit_ref=unit)


def rows_of(units: list[str]) -> Rows:
    """The rows of units; their cases cycle SAT, UNSAT, UNAVAILABLE."""
    return [row for at, unit in enumerate(units) for row in unit_rows(unit, at)]


class Reader:
    """Each source file is a JSON list of rows. seed shuffles rows and expected pairs, a new order per seed."""

    def __init__(self, expected: list[tuple[str, str]], seed: int | None = None) -> None:
        self.expected, self.seed = expected, seed

    def _order(self, items: list[Any]) -> list[Any]:
        if self.seed is not None:
            random.Random(self.seed).shuffle(items)
        return items

    def expected_units(self, contract: dict[str, Any]) -> list[tuple[str, str]]:
        return self._order(list(self.expected))

    def decode(self, raw_path: Path, contract: dict[str, Any]) -> Iterator[dict[str, Any]]:
        yield from self._order(json.loads(raw_path.read_text(encoding="utf-8")))


def claims_contract(*claim_ids: str) -> dict[str, Any]:
    """Changes to exploratory_contract() for claims that all compare the mean with the readings."""
    (mean,) = exploratory_contract()["claims"]
    return {
        "claims": [{**mean, "id": claim_id} for claim_id in claim_ids],
        "regression": {
            **exploratory_contract()["regression"],
            "expected": {claim_id: {"widget-1": "SAT"} for claim_id in claim_ids},
        },
        "publication": {"csv_columns": ["claim_id", "unit_ref", "verdict"], "allow_preliminary": True},
    }


def make(
    root: Path,
    rows: Rows,
    units: list[str] = UNITS,
    *,
    claims: tuple[str, ...] = ("mean",),
    seed: int | None = None,
    second: Rows | None = None,
    program: dict[str, Any] | None = None,
    **changes: Any,
) -> Lab:
    """An exploratory lab whose reader yields rows from one source file, and second from another. program gives
    options to the second reader's program, which reads the same files and expects units.
    """
    root.mkdir()
    program = {"units": units, **(program or {})}
    lab = Lab(root, freeze=False, second=program, **claims_contract(*claims), **changes)
    write_json(lab.archive_path, rows)  # type: ignore[arg-type]
    lab.requests = [{"source_id": "archive", "path": str(lab.archive_path)}]
    if second is not None:
        other = root / "second.json"
        write_json(other, second)  # type: ignore[arg-type]
        lab.requests.append({"source_id": "feed", "path": str(other)})
    expected = [(claim, unit) for claim in claims for unit in units]
    solver = Scripted(
        {
            claim_result(*case)["derivation"]["payload"]: Verdict(claim_result(*case)["verdict"])
            for case in CASES
        }
    )
    lab.adapters = {"reader": Reader(expected, seed), "solver": solver}
    return lab


# Reading what a run stored


def pack_path(run: Any, digest: str) -> Path:
    return run.store.root / "assets" / f"{digest}.jsonl"


def pack_lines(run: Any, digest: str) -> list[Any]:
    return [json.loads(line) for line in pack_path(run, digest).read_bytes().split(b"\n")[:-1]]


def index(run: Any, name: str = "observations") -> list[dict[str, Any]]:
    return asset(run, name)["packs"]


def digest_of_entry(entry: Any) -> str:
    return entry if isinstance(entry, str) else entry["sha256"]


def parsed(line: Any) -> tuple[str, str, str, str, str]:
    """(unit_ref, table, record key, source_sha256, ref) of a row line, object or list."""
    if isinstance(line, dict):
        unit, table, source, ref = (line[name] for name in ("unit_ref", "table", "source_sha256", "ref"))
        key = line["values"]["n"] if table == "readings" else ""
    else:
        unit, table, source, ref, values = line
        key = values[0] if table == "readings" else ""
    return unit, table, key, source, ref


def pair_lines(run: Any) -> list[list[Any]]:
    return [line for entry in index(run, "units") for line in pack_lines(run, digest_of_entry(entry))]


def verdicts(run: Any) -> dict[tuple[str, str], str]:
    return {(r["subject"]["grain"]["claim_id"], r["subject"]["ref"]): r["verdict"] for r in records(run)}


def _kit_records(made: dict[str, Any]) -> list[bytes]:
    """The record lines of a kit, whatever packs hold them."""
    return sorted(
        line
        for name, data in made["kit"].items()
        if name.startswith("evidence/")
        for line in data.split(b"\n")[:-1]
    )


def scratch(lab: Lab) -> list[Path]:
    return [path for path in (lab.data_root / "scratch").rglob("*") if path.is_file()]


def assert_no_data(lab: Lab, *errors: BettongError) -> None:
    assert SECRET.encode() not in lab.ledger.path.read_bytes()
    for error in errors:
        assert SECRET not in json.dumps(error.to_dict())


def finish(lab: Lab, kit_dir: Path) -> dict[str, Any]:
    """Run to the preliminary manifest and build its kit. Returns everything that must not depend on order."""
    with lab.open() as run:
        lab.advance(run, "build_audit_report")
        lab.phase(run, "build_publication_candidate")
        made = records(run)
        build_replay_kit(
            kit_dir,
            contract=run.contract,
            audit=asset(run, "audit"),
            evidence=evidence_packs(run),
            manifest=asset(run, "manifest"),
        )
        audit = asset(run, "audit")
        digests = dict(run.state.digests)
        # Each session links to its own synced ledger event. Its decisions must have identical inputs.
        marker = next(event for event in lab.ledger.events() if event["phase"] == "results_started")
        assert digests.pop("results_started") == marker["hash"]
        return {
            "digests": digests,
            "lines": [
                line
                for entry in index(run)
                for line in pack_path(run, entry["sha256"]).read_bytes().split(b"\n")[:-1]
            ],
            "pairs": pair_lines(run),
            "records": [record["digest"] for record in made],
            "audit": {
                name: value for name, value in audit.items() if name not in ("inputs", "made_by", "packs")
            },
            "kit": {
                path.relative_to(kit_dir).as_posix(): path.read_bytes()
                for path in sorted(kit_dir.rglob("*"))
                if path.is_file()
            },
        }


# The same result for any order of the reader's rows and any size of the bounds


def mixed_rows() -> tuple[list[str], Rows, Rows]:
    """Units of very different sizes, from two sources, with names that sort by code points only."""
    names = [
        SECRET + tail for tail in ("a", "a\0", "a\0b", "ab", "é", "\uffff", "\U0001f600", "B", "10", "9")
    ]
    first: Rows = []
    second: Rows = []
    for at, unit in enumerate(names):
        rows = unit_rows(unit, at)
        if at == 4:  # one unit much larger than the rows held, its record keys against the order of its refs
            rows = [rows[0]] + [
                {
                    "unit_ref": unit,
                    "table": "readings",
                    "ref": f"r{99 - n}",
                    "values": {"n": str(n), "reading": "2"},
                }
                for n in range(30)
            ]
        first += rows[: len(rows) // 2 + 1]
        second += rows[len(rows) // 2 + 1 :]
    return names, first, second


def test_order_and_bounds_change_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    names, first, second = mixed_rows()
    claims = ("mean", "again")

    def run_one(label: str, seed: int | None) -> dict[str, Any]:
        lab = make(tmp_path / label, first, names, claims=claims, second=second, seed=seed)
        lab.adapters["solver"] = Scripted({})  # the big unit's payload is unknown, and ERROR will do
        made = finish(lab, tmp_path / f"{label}-kit")
        assert scratch(lab) == []
        assert_no_data(lab)
        return made

    base = run_one("base", None)
    for label, seed, held, merge in (("shuffled", 1, 7, 2), ("one-by-one", 2, 1, 2), ("held", 3, 1000, 64)):
        _sort_bounds(monkeypatch, held, merge)
        assert run_one(label, seed) == base, label
    for units in (1, 3, 1000):  # other packs, the same everything else
        _pack_units(monkeypatch, units)
        made = run_one(f"packs-of-{units}", units)
        assert made["lines"] == base["lines"]
        assert made["pairs"] == base["pairs"]
        assert made["records"] == base["records"]
        assert made["audit"] == base["audit"]
        # The audit names the packs' digests, so it, the manifest and the sums differ, and the packs themselves.
        plain = [name for name in base["kit"] if not name.startswith("evidence/")]
        assert [name for name in made["kit"] if not name.startswith("evidence/")] == plain
        assert made["kit"]["contract.json"] == base["kit"]["contract.json"]
        assert _kit_records(made) == _kit_records(base)


def test_index_is_true_and_no_unit_is_split(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    names, first, second = mixed_rows()
    _sort_bounds(monkeypatch, 5, 2)
    lab = make(tmp_path / "lab", first, names, second=second, seed=5)
    with lab.open() as run:
        lab.advance(run, "validate_population")
        observed = asset(run, "observations")
        assert observed.keys() == {"packs"}
        everything: list[tuple[str, str, str, str, str]] = []
        for entry in observed["packs"]:
            assert entry.keys() == {"sha256", "units", "rows", "names"}  # names: a light pack
            rows = [parsed(line) for line in pack_lines(run, entry["sha256"])]
            assert (entry["units"], entry["rows"]) == (len({row[0] for row in rows}), len(rows))
            tables: dict[str, set[str]] = {}
            for row in rows:
                tables.setdefault(row[0], set()).add(row[1])
            assert pack_lines(run, entry["names"]) == [
                [unit, sorted(found)] for unit, found in tables.items()
            ]
            everything += rows
        assert [entry["units"] for entry in observed["packs"]] == [4, 4, 2]
        assert everything == sorted(set(everything))  # unit, table, record key, source, ref
        assert len(everything) == len(first) + len(second)
        units = [
            [parsed(line)[0] for line in pack_lines(run, entry["sha256"])] for entry in observed["packs"]
        ]
        ends = [(found[0], found[-1]) for found in units]
        assert all(last < start for (_, last), (start, _) in zip(ends, ends[1:], strict=False))


def test_a_pack_also_closes_after_the_unit_that_fills_it_with_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "PACK_ROWS", 5)
    lab = make(tmp_path / "lab", rows_of(UNITS), seed=3)  # units of 3, 2 and 1 rows, in turn
    with lab.open() as run:
        lab.advance(run, "check_population")
        assert [(entry["units"], entry["rows"]) for entry in index(run)] == [(2, 5), *[(3, 6)] * 4]
        assert len(records(run)) == len(UNITS)


# Every refusal, at pack boundaries


def stop(lab: Lab, code: str) -> BettongError:
    """Run up to the check, which must fail with code; nothing is left behind but unreferenced packs."""
    with lab.open() as run:
        error = refused(code, lab.advance, run, "check_population")
    assert scratch(lab) == []
    assert_no_data(lab, error)
    assert lab.ledger.events()[-1]["status"] != "ok"
    assert lab.ledger.events()[-1]["outputs"] == {}
    return error


@pytest.mark.parametrize("at", POSITIONS.values(), ids=POSITIONS)
def test_the_same_place_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: int) -> None:
    """Also when the two differ in their record key, so that they are not neighbours in the pack order."""
    _sort_bounds(monkeypatch, 3, 2)
    unit = UNITS[at]
    many = [
        {"unit_ref": unit, "table": "readings", "ref": f"r{n}", "values": {"n": f"{n:02d}", "reading": "2"}}
        for n in range(3, 20)
    ]
    others = [row for row in rows_of(UNITS) if row["unit_ref"] != unit]
    published = unit_rows(unit)[0]
    exact = [*others, published, *many, dict(many[0])]
    apart = [*others, published, *many, {**many[0], "values": {"n": "99", "reading": "7"}}]
    for label, rows in (("exact", exact), ("apart", apart)):
        stop(make(tmp_path / label, rows), "duplicate_record")


def test_the_same_ref_in_another_unit_table_or_source_is_another_place(tmp_path: Path) -> None:
    rows = [{**row, "ref": "r" if row["table"] == "published" else row["ref"]} for row in rows_of(UNITS)]
    rows += [
        {"unit_ref": UNITS[3], "table": "readings", "ref": "r", "values": {"n": "77", "reading": "1"}},
    ]
    second = [{**rows[-1], "values": {"n": "78", "reading": "3"}}]
    lab = make(tmp_path / "lab", rows, second=second)
    with lab.open() as run:
        lab.advance(run, "validate_population")
        assert sum(entry["rows"] for entry in index(run)) == len(rows) + 1


@pytest.mark.parametrize("at", POSITIONS.values(), ids=POSITIONS)
def test_a_unit_with_too_many_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: int) -> None:
    """The cap counts the unit's rows in both tables and from both sources."""
    _sort_bounds(monkeypatch, 4, 2)
    _unit_cap(monkeypatch, 6)
    extra = [
        {"unit_ref": UNITS[at], "table": "readings", "ref": f"x{n}", "values": {"n": f"x{n}", "reading": "2"}}
        for n in range(6 - len(unit_rows(UNITS[at], at)))
    ]
    lab = make(tmp_path / "full", [*rows_of(UNITS), *extra])
    with lab.open() as run:
        lab.advance(run, "validate_population")  # exactly the cap is allowed
    one_more = {"unit_ref": UNITS[at], "table": "readings", "ref": "y", "values": {"n": "y", "reading": "2"}}
    stop(make(tmp_path / "over", [*rows_of(UNITS), *extra], second=[one_more]), "unit_too_large")


@pytest.mark.parametrize("at", [0, 20, -1], ids=["first", "middle", "last"])
def test_a_bad_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: int) -> None:
    _sort_bounds(monkeypatch, 3, 2)
    rows = rows_of(UNITS)
    rows[at] = {**rows[at], "values": {**rows[at]["values"], "extra": SECRET}}
    stop(make(tmp_path / "lab", rows), "observation_invalid")


@pytest.mark.parametrize(
    "stray",
    [SECRET, SECRET + "03x", SECRET + "99"],
    ids=["before-all", "between-packs", "after-all"],
)
def test_a_row_of_a_unit_nobody_expects(tmp_path: Path, stray: str) -> None:
    stop(make(tmp_path / "lab", [*rows_of(UNITS), unit_rows(stray)[1]]), "out_of_frame")


@pytest.mark.parametrize("at", POSITIONS.values(), ids=POSITIONS)
def test_a_row_of_a_table_no_expected_claim_uses(tmp_path: Path, at: int) -> None:
    stray = {"unit_ref": UNITS[at], "table": "extra", "ref": "e", "values": {"mean": "2"}}
    lab = make(tmp_path / "lab", [*rows_of(UNITS), stray])
    write_json(lab.contract_path, sourced(lab.root, extra_contract()))
    lab.adapters["reader"] = Reader([("mean", unit) for unit in UNITS] + [("other", f"{SECRET}zz")])
    stop(lab, "out_of_frame")


@pytest.mark.parametrize("pack", [1, 4, 1000])
def test_missing_pairs_are_counted_and_named_in_pair_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pack: int
) -> None:
    """Units without any row, or with records only, at the start, at pack ends and at the end."""
    _pack_units(monkeypatch, pack)
    bare = {0, 3, 4, 13}  # no rows at all
    records_only = {5, 7}
    rows = [
        row
        for at, unit in enumerate(UNITS)
        for row in unit_rows(unit)
        if at not in bare and (at not in records_only or row["table"] == "readings")
    ]
    claims = ("mean", "again")
    lab = make(tmp_path / "lab", rows, claims=claims, seed=3)
    with lab.open() as run:
        result = lab.phase(run, "register_sources"), lab.phase(run, "acquire_sources")
        result = lab.phase(run, "decode_population"), lab.phase(run, "validate_population")
        assert result[1].data == {"expected": 28, "missing": 12}
        assert asset(run, "units")["expected"] == {"mean": 14, "again": 14}
        assert pair_lines(run) == [
            [claim, unit, at not in bare | records_only]
            for claim in sorted(claims)
            for at, unit in enumerate(UNITS)
        ]
        lab.phase(run, "compare_readers")
        assert lab.phase(run, "check_population").data["missing"] == 12
        sizes = [len(pack_lines(run, digest_of_entry(entry))) for entry in index(run, "units")]
        assert sizes == [min(pack, 28 - start) for start in range(0, 28, pack)]
        present = [unit for at, unit in enumerate(UNITS) if at not in bare | records_only]
        assert sorted(verdicts(run)) == [(claim, unit) for claim in sorted(claims) for unit in present]
        lab.advance(run, "build_audit_report")
        audit = asset(run, "audit")
        assert (audit["counts"]["expected"], audit["counts"]["missing"]) == (28, 12)
    assert_no_data(lab)


def extra_contract() -> dict[str, Any]:
    """Claim "mean" reads table "published", claim "other" reads table "extra"; both read the readings."""
    published, readings = exploratory_contract()["tables"]
    changes = claims_contract("mean", "other")
    changes["tables"] = [published, readings, {**published, "id": "extra"}]
    changes["claims"][1]["fields"] = ["extra.mean", "readings.reading"]
    return exploratory_contract(**changes)


class EitherTable(Checker):
    """Reads the published mean from table "published" or "extra", whichever the claim has."""

    def check(self, claim_id: str, unit: str, rows: Any, contract: Any) -> Any:
        rows = {"published": rows.get("extra"), **rows}
        return super().check(claim_id, unit, rows, contract)


def test_a_pair_is_missing_by_the_reported_tables_of_its_own_claim(tmp_path: Path) -> None:
    extra = [{"unit_ref": unit, "table": "extra", "ref": "e", "values": {"mean": "2"}} for unit in UNITS[::5]]
    lab = make(tmp_path / "lab", [*rows_of(UNITS), *extra], claims=("mean", "other"))
    write_json(lab.contract_path, sourced(lab.root, extra_contract()))
    lab.adapters["checker"] = EitherTable()
    with lab.open() as run:
        lab.advance(run, "check_population")
        want = [("mean", unit) for unit in UNITS] + [("other", unit) for unit in UNITS[::5]]
        assert sorted(verdicts(run)) == want
        assert [(claim, unit) for claim, unit, present in pair_lines(run) if present] == want


def test_many_claims_per_unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Six claims of seven units: a pack of pairs ends inside a claim, and a pack of rows serves all claims."""
    _sort_bounds(monkeypatch, 3, 2)
    units = UNITS[:7]
    claims = tuple(f"c{n}" for n in range(6))
    lab = make(tmp_path / "lab", rows_of(units), units, claims=claims, seed=4)
    with lab.open() as run:
        lab.advance(run, "check_population")
        want = {
            (claim, unit): ("SAT", "UNSAT", "UNAVAILABLE")[at % 3]
            for claim in claims
            for at, unit in enumerate(units)
        }
        assert verdicts(run) == want
        found = [(r["subject"]["grain"]["claim_id"], r["subject"]["ref"]) for r in records(run)]
        assert found == sorted(want)


def test_a_pack_of_rows_and_a_pack_of_records_close_at_the_byte_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = make(tmp_path / "lab", rows_of(UNITS))
    with lab.open() as run:
        lab.advance(run, "validate_population")
        assert len(index(run)) == 4
        monkeypatch.setattr(pipeline, "PACK_BYTES", 1)  # as if every record filled a pack
        lab.advance(run, "build_audit_report")
        assert [entry["records"] for entry in index(run, "evidence")] == [1] * len(UNITS)
        assert [record["subject"]["ref"] for record in records(run)] == sorted(UNITS)
        lab.phase(run, "decode_population")
        assert [entry["units"] for entry in index(run)] == [1] * len(UNITS)


def test_a_record_that_no_kit_would_take_is_refused_when_it_is_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert pipeline.MAX_RECORD_BYTES == replaykit.MAX_LINE_BYTES == 1 << 24
    monkeypatch.setattr(pipeline, "MAX_RECORD_BYTES", 100)
    lab = make(tmp_path / "lab", rows_of(UNITS))
    with lab.open() as run:
        lab.advance(run, "compare_readers")
        error = refused("record_too_large", lab.phase, run, "check_population")
        assert "evidence" not in run.state.digests
    assert_no_data(lab, error)


def test_the_check_reads_one_pack_of_rows_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab = make(tmp_path / "lab", rows_of(UNITS))
    with lab.open() as run:
        lab.advance(run, "compare_readers")
        rows_packs = [entry["sha256"] for entry in index(run)]
        read: list[str] = []
        seen: list[int] = []
        get_pack = Store.get_pack
        monkeypatch.setattr(Store, "get_pack", lambda self, sha: read.append(sha) or get_pack(self, sha))

        def check(self: Any, claim_id: str, unit: str, rows: Any, contract: Any) -> Any:
            seen.append(len(set(read) & set(rows_packs)))
            return Checker().check(claim_id, unit, rows, contract)

        run.adapters = replace(run.adapters, checker=type("Counting", (), {"check": check})())
        lab.phase(run, "check_population")
    assert seen[0] == 1 and seen == sorted(seen) and seen[-1] == len(rows_packs) == 4
    assert [sha for sha in read if sha in rows_packs] == rows_packs  # each once, in order


# Damaged packs and a lying index


@pytest.fixture(scope="module")
def decoded(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Lab]]:
    """A lab that has decoded and one that has validated, both in packs of 4. Use copies."""
    with pytest.MonkeyPatch.context() as patch:
        _pack_units(patch)
        root = tmp_path_factory.mktemp("damage")
        labs = {"validate_population": make(root / "decoded", rows_of(UNITS))}
        with labs["validate_population"].open() as run:
            labs["validate_population"].phase(run, "register_sources")
            labs["validate_population"].phase(run, "acquire_sources")
            labs["validate_population"].phase(run, "decode_population")
        labs["check_population"] = labs["validate_population"].copy(root / "validated")
        with labs["check_population"].open() as run:
            labs["check_population"].phase(run, "validate_population")
            labs["check_population"].phase(run, "compare_readers")
        yield labs


DAMAGE = {
    "corrupt": (
        "object_corrupt",
        lambda path, other: path.write_bytes(path.read_bytes().replace(b"zzq", b"zzr", 1)),
    ),
    "truncated": (
        "object_corrupt",
        lambda path, other: path.write_bytes(path.read_bytes()[: path.read_bytes()[:-1].rindex(b"\n") + 1]),
    ),
    "missing": ("object_missing", lambda path, other: path.unlink()),
    "exchanged": ("object_corrupt", lambda path, other: path.write_bytes(other.read_bytes())),
}


@pytest.mark.parametrize("damage", DAMAGE)
@pytest.mark.parametrize(
    "phase, name",
    [
        ("validate_population", "names"),
        ("check_population", "observations"),
        ("check_population", "names"),
        ("check_population", "units"),
    ],
)
def test_a_damaged_pack_stops_the_next_phase(
    tmp_path: Path, decoded: dict[str, Lab], phase: str, name: str, damage: str
) -> None:
    lab = decoded[phase].copy(tmp_path / "lab")
    code, apply = DAMAGE[damage]
    with lab.open() as run:
        if name == "names":
            packs = [pack_path(run, entry["names"]) for entry in index(run)]
        else:
            packs = [pack_path(run, digest_of_entry(entry)) for entry in index(run, name)]
        apply(packs[-1], packs[0])  # the last: the phase has done most of its work by then
        before = dict(run.state.digests)
        error = refused(code, lab.phase, run, phase)
        assert run.state.digests == before
    assert_no_data(lab, error)


@pytest.mark.parametrize("kind", ["sha256", "names"])
def test_a_second_decode_repairs_a_damaged_pack(tmp_path: Path, decoded: dict[str, Lab], kind: str) -> None:
    lab = decoded["validate_population"].copy(tmp_path / "lab")
    with lab.open() as run:
        first = run.state.digests["observations"]
        path = pack_path(run, index(run)[1][kind])
        intact = path.read_bytes()
        path.write_bytes(intact[:-1])
        lab.phase(run, "decode_population")
        assert (run.state.digests["observations"], path.read_bytes()) == (first, intact)


def _entry(at: int, **changes: Any) -> Any:
    return lambda packs: [{**entry, **changes} if n == at else entry for n, entry in enumerate(packs)]


LIES = {
    "units": _entry(2, units=1),
    "rows": _entry(3, rows=0),
    "reversed": lambda packs: packs[::-1],
    "exchanged": lambda packs: [
        {**packs[0], "sha256": packs[1]["sha256"], "names": packs[1]["names"]},
        {**packs[1], "sha256": packs[0]["sha256"], "names": packs[0]["names"]},
        *packs[2:],
    ],
    "names": lambda packs: [{**packs[0], "names": packs[1]["names"]}, *packs[1:]],
}
# What check_population must refuse. Every other lie must leave the truth as it is.
REFUSED = {"exchanged": "frame_mismatch", "names": "frame_mismatch", "reversed": "frame_mismatch"}


@pytest.mark.parametrize("lie", LIES)
@pytest.mark.parametrize("phase", ["validate_population", "check_population"])
def test_a_lying_index_never_changes_a_result(
    tmp_path: Path, decoded: dict[str, Lab], monkeypatch: pytest.MonkeyPatch, phase: str, lie: str
) -> None:
    """The index is content-addressed; should one lie all the same, the phase refuses or answers the truth."""
    truth_lab = decoded[phase].copy(tmp_path / "truth")
    lab = decoded[phase].copy(tmp_path / "lie")
    with truth_lab.open() as run:
        truth = truth_lab.phase(run, phase)
    with lab.open() as run:
        target = run.state.digests["observations"]
        get_asset = Store.get_asset

        def lying(self: Store, digest: str) -> Any:
            found = get_asset(self, digest)
            return {"packs": LIES[lie](found["packs"])} if digest == target else found

        monkeypatch.setattr(Store, "get_asset", lying)
        if phase == "check_population" and lie in REFUSED:
            refused(REFUSED[lie], lab.phase, run, phase)
            return
        result = lab.phase(run, phase)
        if (phase, lie) == ("validate_population", "names"):  # no rows are read here: the check refuses it
            lab.phase(run, "compare_readers")
            refused("frame_mismatch", lab.phase, run, "check_population")
            return
    assert result.outputs == truth.outputs


# Scratch files, half-finished phases, a killed process


class Failing(Reader):
    """Fails after some rows, noting what is in scratch at that moment."""

    def __init__(self, expected: list[tuple[str, str]], lab: Lab) -> None:
        super().__init__(expected)
        self.lab, self.found = lab, 0

    def decode(self, raw_path: Path, contract: dict[str, Any]) -> Iterator[dict[str, Any]]:
        for number, row in enumerate(super().decode(raw_path, contract)):
            if number == 20:
                self.found = len(scratch(self.lab))
                raise RuntimeError(SECRET)
            yield row


def test_a_reader_that_fails_midway_leaves_no_scratch_and_the_next_run_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sort_bounds(monkeypatch, 3, 2)
    lab = make(tmp_path / "lab", rows_of(UNITS))
    good = lab.adapters["reader"]
    failing = lab.adapters["reader"] = Failing(good.expected, lab)
    error = stop(lab, "adapter_failed")
    assert failing.found > 1, "rows were held in memory instead of going to sorted runs while being read"
    lab.adapters["reader"] = good
    with lab.open("session-2") as run:
        lab.advance(run, "check_population")
        assert len(records(run)) == 14
    assert scratch(lab) == []
    assert_no_data(lab, error)


KILLED = """
import os, signal, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import test_streaming as t
from bettong import pipeline, store
pipeline.PACK_UNITS, store.MAX_HELD = t.PACK, 3
lab = t.reopen(Path(sys.argv[2]))

class Dying(t.Reader):
    def decode(self, path, contract):
        for number, row in enumerate(super().decode(path, contract)):
            if number == 20:
                os.kill(os.getpid(), signal.SIGKILL)
            yield row

lab.adapters["reader"] = Dying(lab.adapters["reader"].expected)
with lab.open() as run:
    lab.phase(run, "decode_population")
"""


def reopen(root: Path) -> Lab:
    """The lab that make(root, rows_of(UNITS)) left, for another process."""
    lab = Lab.__new__(Lab)
    lab._place(root)
    lab.requests = [{"source_id": "archive", "path": str(lab.archive_path)}]
    lab.adapters = {"reader": Reader([("mean", unit) for unit in UNITS])}
    return lab


def test_a_killed_process_leaves_scratch_that_the_next_writer_sweeps(tmp_path: Path) -> None:
    lab = make(tmp_path / "lab", rows_of(UNITS))
    with lab.open() as run:
        lab.phase(run, "register_sources")
        lab.phase(run, "acquire_sources")
    clean = lab.copy(tmp_path / "clean")
    events = len(lab.ledger.events())
    command = [sys.executable, "-c", KILLED, str(Path(__file__).parent), str(lab.root)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert result.returncode == -signal.SIGKILL, result.stderr
    assert scratch(lab), "nothing was on disk when the process died, so there is nothing to sweep"
    assert len(lab.ledger.events()) == events
    with lab.open() as run:
        assert scratch(lab) == []
        lab.phase(run, "decode_population")
        again = run.state.digests["observations"]
    with clean.open() as run:
        clean.phase(run, "decode_population")
        assert run.state.digests["observations"] == again


# Golden rows go through the same packs


@pytest.mark.parametrize("pack", [1, 4000])
def test_golden_and_controls_are_unaffected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pack: int
) -> None:
    _pack_units(monkeypatch, pack)
    _sort_bounds(monkeypatch, 2, 2)
    lab = publishable(tmp_path)
    with lab.open() as run:
        lab.advance(run, "build_audit_report")
        before = dict(run.state.digests)
        result = lab.phase(run, "qualify_investigation")
        assert result.data["failures"] == []
        assert {name: value for name, value in run.state.digests.items() if name != "qualification"} == before
    assert scratch(lab) == []


class Own(str):
    """A text of the reader's own kind: never equal to anything, and it cannot be copied by pickling."""

    __hash__ = str.__hash__

    def __eq__(self, other: object) -> bool:
        return False

    def __reduce__(self) -> str:
        raise TypeError("not for pickling")


def test_golden_rows_hold_none_of_the_readers_objects(tmp_path: Path) -> None:
    def decode(self: Any, path: Path, contract: Any) -> Iterator[dict[str, Any]]:
        for row in type(plain).decode(self, path, contract):
            values = {name: Own(text) for name, text in row["values"].items()}
            yield {**row, "unit_ref": Own(row["unit_ref"]), "ref": Own(row["ref"]), "values": values}

    lab = publishable(tmp_path)
    plain = lab.adapters["reader"]
    lab.adapters["reader"] = patched(type(plain), decode=decode)
    with lab.open() as run:
        lab.advance(run, "build_audit_report")
        assert lab.phase(run, "qualify_investigation").data["failures"] == []


# Peak memory, run by hand


class Undecided(Checker):
    def check(self, claim_id, unit_ref, rows, contract):
        return {**claim_result(*FEASIBLE, unit_ref=unit_ref, claim_id=claim_id), "verdict": "UNKNOWN"}


MEMORY = """
import json, resource, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import test_streaming as t

units = int(sys.argv[3])
budgets = {**t.exploratory_contract()["budgets"], "max_runtime_seconds": 10_000}
many = {"units": "read", "many": [units, ["2", ["2"] * 24]], "timeout": 3600}
lab = t.make(Path(sys.argv[2]), [], [f"u{n:07d}" for n in range(units)], budgets=budgets, program=many)

class Generated(t.Reader):
    def decode(self, path, contract):
        # the units come in a scattered order, so that nothing is sorted already
        for n in range(units):
            unit = f"u{n * 7919 % units:07d}"
            yield {"unit_ref": unit, "table": "published", "ref": "p", "values": {"mean": "2"}}
            for reading in range(1, 25):
                yield {"unit_ref": unit, "table": "readings", "ref": f"r{reading}",
                       "values": {"n": str(reading), "reading": "2"}}

lab.adapters["reader"] = Generated(lab.adapters["reader"].expected)
lab.adapters["checker"] = t.Undecided()
report = {}
with lab.open() as run:
    lab.phase(run, "register_sources")
    lab.phase(run, "acquire_sources")
    scale = 1 if sys.platform == "darwin" else 1024
    for name in ("decode_population", "validate_population", "compare_readers", "check_population"):
        start = time.monotonic()
        lab.phase(run, name)
        report[name] = round(time.monotonic() - start, 1)
        report["peak after " + name] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale
print(json.dumps(report))
"""


@pytest.mark.skipif(os.environ.get("BETTONG_SLOW") != "1", reason="slow; set BETTONG_SLOW=1")
def test_peak_memory_does_not_grow_with_the_population(tmp_path: Path) -> None:
    found = {}
    for units in (10_000, 100_000):
        command = [
            sys.executable,
            "-c",
            MEMORY,
            str(Path(__file__).parent),
            str(tmp_path / str(units)),
            str(units),
        ]
        result = subprocess.run(command, capture_output=True, text=True, timeout=3000)
        assert result.returncode == 0, result.stderr
        found[units] = json.loads(result.stdout)
    print(found)
    small, large = found[10_000], found[100_000]
    assert large["peak after validate_population"] <= 1.3 * small["peak after validate_population"], found
    # The check holds a pack at a time, but the resident size of the process still creeps up with the number of
    # packs, by about 1 kB a unit. Holding their rows would cost over 10 kB a unit.
    grown = large["peak after check_population"] - small["peak after check_population"]
    assert grown <= 1_500 * 90_000, found
