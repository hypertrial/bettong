"""Joint mean and maximum claims survive qualification and offline replay."""

import json
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

from lab import Lab, asset
from test_declared import Figure, build_kit, by_unit, decision, every, on, opened, refused_as, rekit

from bettong.canonical import sha256_hex
from bettong.evidence import replay_evidence
from bettong.regression import NegativeControl
from bettong.replaykit import verify_replay_kit
from bettong.rules import compile_rules, decide
from bettong.solver import Verdict, run_solver


def number(name: str) -> dict[str, Any]:
    return {"id": name, "kind": "number", "meaning": name, "unit": "widgets", "whole": False, "missing": [""]}


TABLES = [
    {
        "id": "published",
        "role": "reported",
        "description": "published",
        "key": [],
        "fields": [number("mean"), number("top")],
    },
    {
        "id": "readings",
        "role": "record",
        "description": "readings",
        "row_unit": "observations",
        "key": ["n"],
        "fields": [{"id": "n", "kind": "text", "meaning": "index", "missing": [""]}, number("x")],
    },
]
EQUATIONS = [
    {"left": [{"field": "published.mean"}], "is": "=", "right": [{"mean": "readings.x"}]},
    {"left": [{"field": "published.top"}], "is": "=", "right": [{"max": "readings.x"}]},
]


def claim(equations: list[dict[str, Any]]) -> dict[str, Any]:
    used = {"readings.x": {"radius": {"constant": "1/2"}}}
    for equation in equations:
        used[equation["left"][0]["field"]] = {"radius": {"constant": "0"}, "exact_because": "exact"}
    return {
        "id": "joint",
        "description": "joint",
        "population_id": "widgets",
        "check": "linear",
        "expect": {"readings": {"keys": [["0"], ["1"]]}},
        "readings": [
            {"id": "both", "description": "both", "uses": used, "unknowns": {}, "equations": equations}
        ],
    }


def rows(unit: str, mean: str) -> list[dict[str, Any]]:
    return [
        {
            "unit_ref": unit,
            "table": "published",
            "ref": f"{unit} published",
            "values": {"mean": mean, "top": "1.5"},
        },
        *[
            {"unit_ref": unit, "table": "readings", "ref": f"{unit} {n}", "values": {"n": n, "x": "1"}}
            for n in ("0", "1")
        ],
    ]


class Reader:
    def expected_units(self, contract: dict[str, Any]) -> list[tuple[str, str]]:
        return [("joint", "fits"), ("joint", "contradiction")]

    def decode(self, path: Path, contract: dict[str, Any]) -> Any:
        yield from json.loads(path.read_text(encoding="utf-8"))


def control(unit: str, mean: str, verdict: Verdict) -> NegativeControl:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows(unit, mean):
        grouped.setdefault(row["table"], []).append({"ref": row["ref"], "values": row["values"]})
    return NegativeControl(unit, "joint", unit, grouped, verdict)


def test_joint_mean_and_maximum_qualify_promote_and_replay(tmp_path: Path) -> None:
    raw = rows("fits", "1.0") + rows("contradiction", "0.5")
    golden = rows("gold-fits", "1.0") + rows("gold-contradiction", "0.5")
    for equation in EQUATIONS:
        rules = compile_rules(TABLES, [claim([equation])])
        unit = {
            "published": [{"mean": "0.5", "top": "1.5"}],
            "readings": [{"n": "0", "x": "1"}, {"n": "1", "x": "1"}],
        }
        assert decide(rules, "joint", unit, timeout_seconds=30)["verdict"] == "SAT"

    root = tmp_path / "lab"
    root.mkdir()
    lab = Lab(
        root,
        tables=TABLES,
        claims=[claim(EQUATIONS)],
        second={"units": "read"},
        regression={
            "golden_ref": "golden.json",
            "golden_sha256": sha256_hex(json.dumps(golden).encode()),
            "expected": {"joint": {"gold-fits": "SAT", "gold-contradiction": "UNSAT"}},
        },
        publication={"csv_columns": ["claim_id", "unit_ref", "verdict"], "allow_preliminary": False},
    )
    lab.golden_path.write_text(json.dumps(golden), encoding="utf-8")
    lab.archive_path.write_text(json.dumps(raw), encoding="utf-8")
    lab.requests = [{"source_id": "archive", "path": str(lab.archive_path)}]
    lab.adapters = {
        "reader": Reader(),
        "checker": None,
        "solver": run_solver,
        "formatter": Figure(),
        "controls": (
            control("control-fits", "1.0", Verdict.SAT),
            control("control-contradiction", "0.5", Verdict.UNSAT),
        ),
    }
    lab.reach("promote_publication")
    with opened(lab) as run:
        records = by_unit(every(run), "joint")
        contract = deepcopy(run.contract)
        assert asset(run, "qualification")
    assert {name: record["verdict"] for name, record in records.items()} == {
        "fits": "SAT",
        "contradiction": "UNSAT",
    }
    for record in records.values():
        assert decision(record)["readings"][0]["certificate"] is not None
        assert replay_evidence(record, contract=contract).status == "verified"
    kit = build_kit(lab, tmp_path / "kit")
    result = verify_replay_kit(kit, workers=1)
    assert (result.verified, result.inconclusive, result.fully_replayed) == (2, 0, True)
    code = (
        "import sys; sys.modules['z3'] = None\nfrom pathlib import Path\n"
        "from bettong.replaykit import verify_replay_kit\n"
        "r = verify_replay_kit(Path(sys.argv[1]), workers=1)\n"
        "print(r.verified, r.inconclusive, r.fully_replayed)\n"
    )
    done = subprocess.run([sys.executable, "-c", code, str(kit)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["2", "0", "True"]

    def changed_row(record: dict[str, Any], _: Any) -> None:
        record["rows"]["published"][0]["values"]["mean"] = "1.0"

    def changed_certificate(record: dict[str, Any], honest: Any) -> None:
        payload = decision(record)
        payload["readings"][0]["certificate"] = decision(honest["fits"])["readings"][0]["certificate"]
        from test_declared import with_decision

        with_decision(record, payload)

    bare = tmp_path / "bare"
    shutil.copytree(kit, bare)
    (bare / "manifest.json").unlink()
    (bare / "attestation.json").unlink()
    for name, change in (("row", changed_row), ("certificate", changed_certificate)):
        fake = rekit(bare, tmp_path / name, on(("joint", "contradiction"), change, records))
        refused_as("verdict_mismatch", lambda fake=fake: verify_replay_kit(fake, workers=1))
