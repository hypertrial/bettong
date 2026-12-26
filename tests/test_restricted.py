"""Restricted evidence stays private; public disclosure is a checked aggregate only."""

import json
from pathlib import Path
from typing import Any

import pytest
from lab import CASES, Formatter, Lab, Reader, asset, pairs, patched, publishable, refused, write_json

from bettong import pipeline
from bettong.canonical import sha256_hex
from bettong.replaykit import verify_replay_kit

MARK = "zq9_private_marker_never_disclose"
LICENCE = "Synthetic private licence"


def private_lab(root: Path, *, minimum: int | None = 5, count: int = 1, document: bool = False) -> Lab:
    """Make count copies of each of the three synthetic cases, with no real data."""
    units = {f"widget-{kind}-{i}": case for kind, case in CASES.items() for i in range(count)}
    lab = publishable(root, freeze=False, second={"units": sorted(units)})
    contract = json.loads(lab.contract_path.read_text())
    contract["invented_fixtures"] = True
    if document:
        contract["documents"][0].update(restricted=True, licence=LICENCE)
        if minimum is not None:
            contract["documents"][0]["disclosure"] = {"min_cell": minimum}
    write_json(lab.contract_path, contract)
    lab.freeze()
    registry = json.loads(lab.registry_path.read_text())
    if not document:
        source = registry["sources"][0]
        source.update(restricted=True, licence=LICENCE)
        if minimum is not None:
            source["disclosure"] = {"min_cell": minimum}
        write_json(lab.registry_path, registry)
    feed = root / "feed.json"
    feed.write_text(json.dumps(units))
    lab.archive_path.write_text("{}")
    lab.requests = [
        {"source_id": "feed", "path": str(feed)},
        {"source_id": "archive", "path": str(lab.archive_path)},
    ]
    lab.adapters["reader"] = patched(Reader, expected_units=lambda self, contract: pairs(sorted(units)))
    lab.publication_dir.chmod(0o700)
    return lab


def private_promote(lab: Lab) -> None:
    lab.reach("attest_publication")
    with lab.open() as run:
        lab.phase(run, "promote_publication", allow_private=True)


@pytest.mark.parametrize("document", [False, True], ids=["source", "document"])
def test_restricted_edition_requires_private_promotion_and_private_kit(
    tmp_path: Path, document: bool
) -> None:
    lab = private_lab(tmp_path, document=document)
    lab.reach("attest_publication")
    with lab.open() as run:
        audit = asset(run, "audit")
        assert audit["restricted"] is True
        assert LICENCE in json.dumps(audit["restrictions"])
        assert asset(run, "manifest")["restricted"] is True
        refused("restricted_source", lab.phase, run, "promote_publication")
        refused("restricted_source", pipeline.export_kit, run, tmp_path / "denied")
        lab.phase(run, "promote_publication", allow_private=True)
        refused("restricted_source", pipeline.export_kit, run, tmp_path / "default-kit")
        kit = tmp_path / "private-kit"
        pipeline.export_kit(run, kit, allow_private=True)
    assert verify_replay_kit(kit).private is True
    assert (kit / "PRIVATE").is_file()
    assert "PRIVATE" in (kit / "SHA256SUMS").read_text()
    (kit / "PRIVATE").write_text("tampered")
    refused("kit_digest_mismatch", verify_replay_kit, kit)
    assert not list(lab.publication_dir.glob("*evidence.csv"))


def test_restricted_paths_never_invoke_lab_formatter_or_leak_marker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lab = private_lab(tmp_path)

    class ForbiddenFormatter(Formatter):
        def derive_fields(self, rows: Any) -> dict[str, str]:
            raise AssertionError(MARK)

        def regenerate_figure(self, out_path: Path, rows: Any) -> None:
            raise AssertionError(MARK)

    lab.adapters["formatter"] = ForbiddenFormatter()
    private_promote(lab)
    with lab.open() as run:
        error = refused("disclosure_denied", pipeline.export_summary, run, tmp_path / "public.json")
        assert MARK not in str(error)
    assert MARK not in capsys.readouterr().err
    assert MARK not in lab.ledger.path.read_text()
    assert all(
        MARK not in p.read_text(errors="replace") for p in lab.publication_dir.iterdir() if p.is_file()
    )


@pytest.mark.parametrize("minimum,count", [(5, 1), (6, 5), (None, 5)])
def test_summary_withholds_small_cells_strict_minimum_and_missing_policy(
    tmp_path: Path, minimum: int | None, count: int
) -> None:
    lab = private_lab(tmp_path, minimum=minimum, count=count)
    private_promote(lab)
    target = tmp_path / "summary.json"
    with lab.open() as run:
        refused("disclosure_denied", pipeline.export_summary, run, target)
    assert not target.exists()


def test_safe_summary_contains_only_aggregate_verdict_totals(tmp_path: Path) -> None:
    lab = private_lab(tmp_path, count=5)
    private_promote(lab)
    target = tmp_path / "summary.json"
    with lab.open() as run:
        pipeline.export_summary(run, target)
    data = json.loads(target.read_text())
    text = target.read_text()
    for forbidden in ("widget-", "mean", LICENCE, MARK, "quote", "source", "claim_id", "unit_ref"):
        assert forbidden not in text
    for verdict in ("SAT", "UNSAT", "UNKNOWN", "TIMEOUT", "ERROR", "UNAVAILABLE"):
        assert verdict in text
    numbers = []

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for child in value.values():
                collect(child)
        elif isinstance(value, int) and not isinstance(value, bool):
            numbers.append(value)

    collect(data)
    assert numbers.count(5) >= 3
    assert 15 in numbers


def test_summary_is_denied_before_promotion(tmp_path: Path) -> None:
    lab = private_lab(tmp_path, count=5)
    lab.reach("attest_publication")
    with lab.open() as run:
        refused("disclosure_denied", pipeline.export_summary, run, tmp_path / "early.json")
    assert not (tmp_path / "early.json").exists()


def test_later_restriction_of_same_bytes_blocks_stale_promotion_and_export(tmp_path: Path) -> None:
    lab = publishable(tmp_path)
    lab.reach("attest_publication")
    original = lab.archive_path.read_bytes()
    saved = lab.contract_path.read_bytes()
    # The later rule must leave the attested state intact and share its ledger.
    new = json.loads(saved)
    new.pop("content_sha256")
    new.update(version=2, mode="exploratory")
    write_json(lab.contract_path, new)
    registry = json.loads(lab.registry_path.read_text())
    registry["sources"][1].update(restricted=True, licence=LICENCE, disclosure={"min_cell": 5})
    write_json(lab.registry_path, registry)
    with lab.open(session="later-acquisition") as run:
        lab.phase(run, "register_sources")
        lab.phase(run, "acquire_sources")
    assert sha256_hex(lab.archive_path.read_bytes()) == sha256_hex(original)
    # Even after another registration removes the label, ledger history remains authoritative.
    del registry["sources"][1]["restricted"]
    del registry["sources"][1]["licence"]
    del registry["sources"][1]["disclosure"]
    write_json(lab.registry_path, registry)
    with lab.open(session="still-later") as run:
        lab.phase(run, "register_sources")
        lab.phase(run, "acquire_sources")
    lab.contract_path.write_bytes(saved)
    with lab.open() as run:
        refused("restricted_source", lab.phase, run, "promote_publication")
        refused("restricted_source", pipeline.export_kit, run, tmp_path / "stale-kit")
    assert not list(lab.publication_dir.iterdir())


def test_strictest_policy_across_restricted_sources_wins(tmp_path: Path) -> None:
    lab = private_lab(tmp_path, minimum=5, count=5)
    registry = json.loads(lab.registry_path.read_text())
    registry["sources"][1].update(
        restricted=True, licence="Another synthetic licence", disclosure={"min_cell": 6}
    )
    write_json(lab.registry_path, registry)
    private_promote(lab)
    target = tmp_path / "strict.json"
    with lab.open() as run:
        refused("disclosure_denied", pipeline.export_summary, run, target)
    assert not target.exists()


def test_prior_edition_results_withhold_corrected_summary_even_if_cells_are_large(tmp_path: Path) -> None:
    lab = private_lab(tmp_path, count=5)
    private_promote(lab)
    with lab.open() as run:
        pipeline.export_summary(run, tmp_path / "first.json")
    with lab.open(session="session-correction") as run:
        lab.phase(run, "open_correction", reason="Synthetic correction")
    private_promote(lab)
    target = tmp_path / "corrected.json"
    with lab.open() as run:
        refused("disclosure_denied", pipeline.export_summary, run, target)
    assert not target.exists()


def test_private_adapter_advice_cannot_reach_the_exception_or_ledger(tmp_path: Path) -> None:
    from bettong.errors import ValidationError

    lab = private_lab(tmp_path)
    lab.reach("acquire_sources")

    def fail(*args: Any) -> None:
        raise ValidationError(MARK, code="bad_row", next_action=f"Fix {MARK}.")

    with lab.open(reader=patched(Reader, decode=fail)) as run:
        error = refused("bad_row", lab.phase, run, "decode_population")
        assert MARK not in json.dumps(error.to_dict())
    assert MARK not in lab.ledger.path.read_text()


def test_restricted_manual_name_is_not_exposed_on_failed_freeze(tmp_path: Path) -> None:
    lab = publishable(tmp_path, freeze=False)
    contract = json.loads(lab.contract_path.read_text())
    contract["invented_fixtures"] = True
    contract["documents"][0].update(restricted=True, licence=LICENCE, file=f"{MARK}.pdf")
    write_json(lab.contract_path, contract)
    error = refused("document_changed", lab.freeze)
    assert MARK not in json.dumps(error.to_dict())
    assert MARK not in lab.ledger.path.read_text()


def test_standalone_replay_respects_the_supplied_contract_without_kit_metadata(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from lab import records

    from bettong.cli import main

    lab = private_lab(tmp_path, document=True)
    lab.reach("check_population")
    with lab.open() as run:
        record = next(item for item in records(run) if item["verdict"] == "UNSAT")
    isolated = tmp_path / "extracted"
    isolated.mkdir()
    path = isolated / "record.json"
    write_json(path, record)
    assert main(["replay", str(path), "--contract", str(lab.contract_path), "--json"]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["data"] == {}
    assert "UNSAT" not in out.out + out.err
