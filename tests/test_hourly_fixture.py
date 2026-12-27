"""Structural and reproducibility checks for the independent synthetic fixture."""

import csv
import json
from collections import Counter
from pathlib import Path

from hourly_fixture import CORRECTED_DAY, generate


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def test_fixture_reproducible_and_correction_is_one_cell(tmp_path: Path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    assert generate(first) == generate(second)
    original, corrected = first / "original", first / "corrected"
    for edition in (original, corrected):
        sites = read_csv(edition / "sites.csv")
        daily = read_csv(edition / "daily.csv")
        hours = read_csv(edition / "hourly.csv")
        truth = json.loads((edition / "truth.json").read_text())
        assert sites == [{"site": "S", "first_date": "2023-01-01", "days": "100"}]
        assert len(daily) == 100 and len(hours) == 2400 and len(truth) == 200
        assert (daily[0]["date"], daily[-1]["date"]) == ("2023-01-01", "2023-04-10")
        assert [(row["site"], row["date"], row["hour"]) for row in hours] == [
            ("S", row["date"], f"{hour:02}") for row in daily for hour in range(24)
        ]
        assert truth == sorted(truth, key=lambda row: (row[1], row[0]))
        assert Counter(row[1] for row in truth) == {"daily-max": 100, "daily-mean": 100}
        assert all(len(row) == 10 for row in truth)
        assert Counter(row[2] for row in truth)["UNKNOWN"] == 2
        assert any(row[6] == "fits" and row[8] == "fits_wider" for row in truth)
        assert any(row[6] == "fails" for row in truth)
    left, right = read_csv(original / "hourly.csv"), read_csv(corrected / "hourly.csv")
    differences = [(i, a, b) for i, (a, b) in enumerate(zip(left, right, strict=True)) if a != b]
    assert len(differences) == 1
    index, before, after = differences[0]
    assert index == CORRECTED_DAY * 24
    assert before | {"value": "20.0"} == after
    old, new = (
        json.loads((original / "truth.json").read_text()),
        json.loads((corrected / "truth.json").read_text()),
    )
    changed = [(a, b) for a, b in zip(old, new, strict=True) if a != b]
    assert len(changed) == 2 and all(a[2] == "SAT" and b[2] == "UNSAT" for a, b in changed)


def test_inventory_is_frozen(tmp_path: Path) -> None:
    assert generate(tmp_path) == {
        "original/daily.csv": "254cb785d7d59a92cd15abef4d4503de851d5e30fed110a72831aa3a5c9118a9",
        "original/hourly.csv": "044826ecb6f77c61ef736af1433c5868bb22ddd80b67a46b946e7be003077b1f",
        "original/sites.csv": "55a070d4d2640d6e7510883da9f13a926ef8c9371fec5463d64a529899923ff7",
        "original/truth.json": "bf76441647f80c9d809846450b020bd4314591fd6b4651fdaefe7e0675b95b41",
        "corrected/daily.csv": "254cb785d7d59a92cd15abef4d4503de851d5e30fed110a72831aa3a5c9118a9",
        "corrected/hourly.csv": "5a43859310176610458f8ae9c0c75a50d99227675c6d0d611ffc4ade75d2e336",
        "corrected/sites.csv": "55a070d4d2640d6e7510883da9f13a926ef8c9371fec5463d64a529899923ff7",
        "corrected/truth.json": "ee9f200cef723ecdb200a37cb4b4f63de07d3afc9fcd2ad35f128222d0a24c2c",
    }
