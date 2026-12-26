"""Headline totals come from recorded outcomes and survive publication and replay."""

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from lab import asset
from test_declared import AUDIT, CANDIDATE, SEEN, TWO, build_kit, make, opened, refused_as, rekit

from bettong.publication import claim_digest_for
from bettong.replaykit import verify_replay_kit


@pytest.fixture(scope="module")
def candidate(tmp_path_factory: pytest.TempPathFactory) -> Any:
    lab = make(tmp_path_factory.mktemp("headline"))
    lab.reach(CANDIDATE)
    return lab


def test_audit_headline_counts_decisions_and_actual_wider_results(candidate: Any) -> None:
    with opened(candidate, session="headline-audit") as run:
        headline = asset(run, "audit")["headline"]
    claim = headline["claims"]["total"]
    assert {key: claim[key] for key in ("units", "fits", "contradicts", "undecided", "unavailable")} == {
        "units": 6,
        "fits": 2,
        "contradicts": 3,
        "undecided": 0,
        "unavailable": 1,
    }
    assert {key: claim[key] for key in ("firm", "fits_wider", "wider_undecided", "wider_not_checked")} == {
        "firm": 2,
        "fits_wider": 1,
        "wider_undecided": 0,
        "wider_not_checked": 0,
    }
    assert claim["decided_with_gaps"] == 0
    assert "history" in headline


def test_publication_carries_headline_before_the_formatter_text_and_binds_it(candidate: Any) -> None:
    with opened(candidate, session="headline-publication") as run:
        audit, manifest = asset(run, "audit"), asset(run, "manifest")
    assert manifest["headline"] == audit["headline"]
    assert "Bettong knows only the runs in this ledger." in str(manifest)
    assert manifest["result"].index("3 contradictions") > 0
    changed = deepcopy(manifest)
    changed["headline"]["claims"]["total"]["firm"] += 1
    assert claim_digest_for(changed) != manifest["claim_digest"]


def test_kit_recounts_the_headline_and_rejects_tampered_totals(candidate: Any, tmp_path: Path) -> None:
    kit = build_kit(candidate, tmp_path / "kit", manifest=True)
    with opened(candidate, session="headline-kit") as run:
        expected = asset(run, "audit")["headline"]["claims"]["total"]
    result = verify_replay_kit(kit, workers=1)
    for key in ("units", "fits", "contradicts", "undecided", "unavailable", "firm", "fits_wider"):
        assert result.headline["claims"]["total"][key] == expected[key]
    forged = rekit(
        kit, tmp_path / "forged", audited=lambda audit: audit["headline"]["claims"]["total"].update(firm=0)
    )
    refused_as("kit_audit_mismatch", lambda: verify_replay_kit(forged, workers=1))


def test_lab_contradictions_are_never_counted_as_firm(tmp_path: Path) -> None:
    lab = make(tmp_path / "mixed", claims=(TWO, SEEN))
    lab.reach(AUDIT)
    with opened(lab, session="headline-lab") as run:
        claim = asset(run, "audit")["headline"]["claims"]["seen"]
    assert claim["contradicts"] == 3
    assert claim["firm"] == 0
    assert claim["wider_not_checked"] == 3
    assert claim["fits_wider"] == 0
    assert claim["wider_undecided"] == 0


@pytest.mark.parametrize("values", [("2", "-999", "4"), ("2", "bad", "4"), ("2", "3", "4")])
def test_decided_with_gaps_uses_raw_record_cells(values: tuple[str, ...]) -> None:
    from test_declared import LOGS, ONE, TANK

    from bettong.headline import Headline

    headline = Headline({"tables": [TANK, LOGS], "claims": [ONE]})
    headline.add(
        "total",
        {
            "rows": {"logs": [{"values": {"rate": value}} for value in values]},
            "verdict": "SAT",
            "with_late": "SAT",
            "late": [],
            "dropped": [],
            "reported": {"tank.total": "3"},
            "recomputed": {},
            "derivation": {
                "kind": "declared",
                "payload": '{"readings":[{"id":"half-hours","result":"fits"}],"review":[]}',
            },
        },
    )
    assert headline.claims["total"]["decided_with_gaps"] == int(values[1] != "3")
