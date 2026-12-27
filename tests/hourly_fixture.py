"""Build the frozen synthetic hourly input and its independent integer oracle."""

import csv
import datetime
import hashlib
import json
import random
from pathlib import Path

SEED = 731
CORRECTED_DAY = random.Random(SEED).randrange(10, 100)


def generate(root: Path) -> dict[str, str]:
    inventory = {}
    for edition in ("original", "corrected"):
        folder = root / edition
        folder.mkdir(parents=True, exist_ok=True)
        hourly, daily, truth = [], [], []
        for day in range(100):
            date = (datetime.date(2023, 1, 1) + datetime.timedelta(days=day)).isoformat()
            values = ["10.0"] * 24
            flags = ["V"] * 24
            mean = maximum = "10.0"
            if day == 0:
                mean = maximum = "10.1"
            if day == 1:
                mean = maximum = "10.2"
            if day == 2:
                mean = maximum = "11.0"
            if day == 3:
                flags[0] = "X"
            if day == 4:
                values[0], values[1], values[2], values[3] = "-999", "", "80.0", "90.0"
                flags[2], flags[3], flags[4] = "I", "C", "E"
            if day == CORRECTED_DAY and edition == "corrected":
                values[0] = "20.0"
            daily.append(["S", date, mean, maximum])
            hourly.extend(
                [
                    ["S", date, f"{hour:02}", value, flag]
                    for hour, (value, flag) in enumerate(zip(values, flags, strict=True))
                ]
            )
            kept = [
                int(v.replace(".", ""))
                for v, f in zip(values, flags, strict=True)
                if v not in ("", "-999") and f in ("V", "E")
            ]
            for claim, published in (("daily-max", maximum), ("daily-mean", mean)):
                unit = f"S/{date}"
                if "X" in flags:
                    truth.append(
                        [
                            unit,
                            claim,
                            "UNKNOWN",
                            "unlisted_code",
                            "undecided",
                            "unlisted_code",
                            "",
                            "",
                            "",
                            "",
                        ]
                    )
                    continue
                target = int(published.replace(".", ""))
                difference = (
                    abs(target * len(kept) - sum(kept)) if claim == "daily-mean" else abs(target - max(kept))
                )
                scale = len(kept) if claim == "daily-mean" else 1
                if difference <= scale:
                    truth.append([unit, claim, "SAT", "", "fits", "", "", "", "", ""])
                else:
                    wider = "fits" if difference <= 2 * scale else "fails"
                    truth.append(
                        [
                            unit,
                            claim,
                            "UNSAT",
                            "",
                            "fails",
                            "",
                            wider,
                            "",
                            "fits_wider" if wider == "fits" else "",
                            "",
                        ]
                    )
        for name, header, rows in (
            ("sites.csv", ["site", "first_date", "days"], [["S", "2023-01-01", "100"]]),
            ("daily.csv", ["site", "date", "daily_mean", "daily_max"], daily),
            ("hourly.csv", ["site", "date", "hour", "value", "flag"], hourly),
        ):
            with (folder / name).open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream, lineterminator="\n")
                writer.writerow(header)
                writer.writerows(rows)
        truth.sort(key=lambda row: (row[1], row[0]))
        (folder / "truth.json").write_text(json.dumps(truth, separators=(",", ":")) + "\n", encoding="utf-8")
        for path in sorted(folder.iterdir()):
            inventory[f"{edition}/{path.name}"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return inventory
