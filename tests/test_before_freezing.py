"""The gate before a freeze, and dates and the worked example in a run, against one small invented lab.

The manual, the rule and every case below were worked out by hand. Nothing here replaces the pipeline's check for a
worked example, so every freeze meets the real one.
"""

import copy
import json
import shutil
import sys
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from bettong import pipeline
from bettong.canonical import canonical_json_bytes, digest_of, file_sha256, seal_record, sha256_hex
from bettong.cli import lab_main, main
from bettong.contracts import contract_content_sha256, rules_digest, validate_contract
from bettong.documents import compile_contract
from bettong.errors import BettongError
from bettong.evidence import check_held
from bettong.exact import format_rational, parse_rational, smt_real
from bettong.ledger import Actor, Ledger
from bettong.pipeline import Adapters, Run
from bettong.regression import NegativeControl
from bettong.replaykit import _build_replay_kit, verify_replay_kit
from bettong.solver import Verdict, run_solver
from bettong.testing import exploratory_contract
from bettong.wording import for_author

Row = dict[str, Any]
SLUG = "synthetic-crates"
AUTHOR = Actor("scaffolder", "crate-author", "author-session")
OPERATOR = Actor("operator", "crate-operator", "operator-session")

# The manual, in three documents. Its numbers, codes, dates and sentences are unlike anything else, so that a leak
# of one shows.
DOCUMENTS = {
    "general": (
        "Crate depot manual, general part.\n"
        "1. Each crate has one slip with the day, the net weight and the heaviest parcel of the crate.\n"
        "2. Each parcel has its own line with the day, a number, a weight in grams and a mark.\n"
        "3. The heaviest parcel on the slip is the largest weight of all parcels of the crate.\n"
        "4. A line marked ok counts for the net weight and a line marked zzdummy is a test weight that does not. "
        "The manual does not explain any other mark.\n"
        "5. Weights are printed as measured, without rounding. The word zzvoid means that there is no value. "
        "A parcel weighs at most 86423.5 grams.\n",
        "2001-03-11",
        "2043-08-23",
    ),
    "early": (
        "First edition.\nThe net weight on the slip is the sum of the weights of the counted parcels.\n",
        "2001-03-11",
        "2001-07-19",
    ),
    "late": (
        "Second edition.\nThe net weight on the slip is the sum of the weights of the counted parcels plus a crate "
        "allowance of 4817.0625 grams.\nThe heliotrope tariff is settled at midsummer every year.\n",
        "2001-07-20",
        None,
    ),
}
EARLY, LATE = "2001-04-05", "2001-09-02"
QUOTES = {
    "general": "The heaviest parcel on the slip is the largest weight",
    "rules": "a line marked zzdummy is a test weight that does not",
    "early": "The net weight on the slip is the sum of the weights",
    "late": "plus a crate allowance of 4817.0625 grams",
}


def cite(document: str, quote: str) -> Row:
    return {"document": document, "quote": QUOTES[quote], "place": "1"}


def number(name: str, **more: Any) -> Row:
    made = {"id": name, "kind": "number", "meaning": name, "unit": "grams", "whole": False}
    return made | {"missing": ["zzvoid"]} | more


def text(name: str) -> Row:
    return {"id": name, "kind": "text", "meaning": name, "missing": []}


TABLES = [
    {
        "id": "slip",
        "role": "reported",
        "description": "The slip of a crate.",
        "key": [],
        "date_field": "day",
        "fields": [text("day"), number("net"), number("top")],
    },
    {
        "id": "parcel",
        "role": "record",
        "description": "One line for each parcel.",
        "key": ["n"],
        "row_unit": "parcels",
        "date_field": "day",
        "fields": [text("day"), text("n"), number("weight", max="86423.5"), text("mark")],
    },
]
COUNTED = {"sum": "parcel.weight", "where": [{"field": "parcel.mark", "keep": ["ok"], "drop": ["zzdummy"]}]}
EXACT = {"radius": {"constant": "0"}}


def linear_reading(name: str, *right: Row, cites: list[Row] | None = None) -> Row:
    made = {"id": name, "description": f"The {name} edition.", "unknowns": {}}
    made["uses"] = {"slip.net": copy.deepcopy(EXACT), "parcel.weight": copy.deepcopy(EXACT)}
    made["equations"] = [{"left": [{"field": "slip.net"}], "is": "=", "right": [*right]}]
    return made | ({"cites": cites} if cites else {})


ALLOWANCE = {"constant": "4817.0625", "unit": "grams*zzcrate/zzcrate"}
CLAIMS = [
    {
        "id": "net",
        "description": "The net weight of a crate follows from its parcels.",
        "population_id": "crates",
        "check": "linear",
        "expect": {"parcel": {"unstated": "The slip gives no number of parcels."}},
        "readings": [
            linear_reading("early", COUNTED, cites=[cite("general", "rules"), cite("early", "early")]),
            linear_reading(
                "late", COUNTED, ALLOWANCE, cites=[cite("general", "rules"), cite("late", "late")]
            ),
        ],
    },
    {
        "id": "heaviest",
        "description": "The heaviest parcel is the largest one.",
        "population_id": "crates",
        "check": "lab",
        "checker_files": [{"path": Path(__file__).name, "sha256": file_sha256(Path(__file__))}],
        "fields": ["slip.top", "parcel.weight"],
        "cites": [cite("general", "general")],
    },
]


# Rows of crates.


def slip(day: str, net: str = "4608.75", top: str = "3407.5") -> Row:
    return {"day": day, "net": net, "top": top}


def parcels(day: str, second: str = "3407.5", third: str = "zzdummy") -> list[Row]:
    found = [("1201.25", "ok"), (second, "ok"), ("2503.5", third)]
    return [{"day": day, "n": str(n), "weight": w, "mark": m} for n, (w, m) in enumerate(found, 1)]


def raw(unit: str, slip_row: Row, lines: list[Row]) -> list[Row]:
    """The rows of one crate as a source file holds them."""
    made = [{"unit_ref": unit, "table": "slip", "ref": "slip", "values": dict(slip_row)}]
    return made + [
        {"unit_ref": unit, "table": "parcel", "ref": f"line {at}", "values": dict(line)}
        for at, line in enumerate(lines)
    ]


def many(unit: str, days: list[str], net: str) -> list[Row]:
    """A crate of len(days) parcels of 100.5 grams each, all counted."""
    lines = [{"day": day, "n": str(at), "weight": "100.5", "mark": "ok"} for at, day in enumerate(days)]
    return raw(unit, slip(days[0], net, "100.5"), lines)


POPULATION = (
    raw("u-early-first", slip("2001-03-11"), parcels("2001-03-11"))
    + raw("u-early-last", slip("2001-07-19", "4609"), parcels("2001-07-19"))
    + raw("u-late-first", slip("2001-07-20", "9425.8125"), parcels("2001-07-20"))
    + raw("u-late-last", slip("2043-08-23", "9425.5"), parcels("2043-08-23"))
)
VERDICTS = {"u-early-first": "SAT", "u-early-last": "UNSAT", "u-late-first": "SAT", "u-late-last": "UNSAT"}
GOLDEN = raw("g-1", slip(EARLY), parcels(EARLY)) + raw("g-2", slip(LATE, "9425.5"), parcels(LATE))
GOLDEN += raw("g-3", slip(LATE, "9425.8125"), parcels(LATE))
GOLDEN_EXPECTED = {"net": {"g-1": "SAT", "g-2": "UNSAT", "g-3": "SAT"}, "heaviest": {"g-1": "SAT"}}


# The worked example, by hand. Early: 1201.25 + 3407.5 = 4608.75 = 18435/4 (the test weight does not count).
# Late: 4608.75 + 4817.0625 = 9425.8125 = 150813/16. The heaviest of 1201.25, 3407.5 and 2503.5 is 3407.5.


def sides(left: str, right: str) -> list[Row]:
    return [{name: dict.fromkeys(("value", "low", "high"), found) for name, found in
             (("left", left), ("right", right))}]  # fmt: skip


def outcome(word: str, left: str = "", right: str = "") -> Row:
    return {"outcome": word, "equations": sides(left, right) if left else []}


OUT = outcome("not_effective")


def cases() -> list[tuple[str, str, Row, list[Row], str, Row | None]]:
    """(id, claim, slip, parcels, verdict, readings)"""

    def net(id: str, day: str, stated: str, verdict: str, found: Row, **lines: str) -> Any:
        readings = {"early": found, "late": OUT} if day == EARLY else {"early": OUT, "late": found}
        return (id, "net", slip(day, stated), parcels(day, **lines), verdict, readings)

    def top(id: str, stated: str, verdict: str, **lines: str) -> Any:
        return (id, "heaviest", slip(EARLY, top=stated), parcels(EARLY, **lines), verdict, None)

    unknown = outcome("unknown")
    return [
        net("early-fits", EARLY, "4608.75", "SAT", outcome("fits", "18435/4", "18435/4")),
        net("early-off", EARLY, "4609", "UNSAT", outcome("contradicts", "4609", "18435/4")),
        net("late-fits", LATE, "9425.8125", "SAT", outcome("fits", "150813/16", "150813/16")),
        net("late-off", LATE, "9425.5", "UNSAT", outcome("contradicts", "18851/2", "150813/16")),
        net("net-void", EARLY, "zzvoid", "UNAVAILABLE", unknown),
        net("weight-void", EARLY, "4608.75", "UNKNOWN", unknown, second="zzvoid"),
        net("mark-odd", EARLY, "4608.75", "UNKNOWN", unknown, third="zzodd"),
        top("top-fits", "3407.5", "SAT"),
        top("top-off", "3407.6", "UNSAT"),
        top("top-void", "zzvoid", "UNAVAILABLE"),
        top("top-weight-void", "3407.5", "UNKNOWN", second="zzvoid"),
    ]


def authored_rule() -> Row:
    """The rule as the author states it, without the contract's descriptions, meanings and quotes."""
    tables = copy.deepcopy(TABLES)
    for table in tables:
        del table["description"]
        for field in table["fields"]:
            del field["meaning"]
    claims = copy.deepcopy(CLAIMS)
    for claim in claims:
        del claim["description"], claim["population_id"]
        claim.pop("cites", None)
        claim.pop("checker_files", None)
        for reading in claim.get("readings", ()):
            del reading["cites"], reading["description"]
    claims[0]["readings"][1]["equations"][0]["right"][1]["unit"] = "grams"
    return {"tables": tables, "claims": claims}


def rests(*documents: str) -> list[Row]:
    return [{"document": name, "place": "part 1"} for name in documents]


def worked(file_sha: str) -> Row:
    rests_net = {
        name: {"reading": rests("general", name), "equations": [rests(name)], "unknowns": {}}
        for name in ("early", "late")
    }
    made_cases = []
    for id, claim, slip_row, lines, verdict, readings in cases():
        case = {"id": id, "claim": claim, "unit_ref": f"ex-{id}", "verdict": verdict}
        case["files"] = [{"name": "cases.json", "sha256": file_sha, "origin": "invented"}]
        case["rows"] = {"slip": [slip_row], "parcel": lines}
        made_cases.append(case | ({"readings": readings} if readings else {}))
    return {
        "schema": "bettong.example/1",
        "author": {"agent_id": AUTHOR.agent_id, "session_id": AUTHOR.session_id},
        "documents": {name: {"from": start, "to": end} for name, (_, start, end) in DOCUMENTS.items()},
        "copies_confirmed": list(DOCUMENTS),
        "rule": authored_rule(),
        "rests_on": {"net": rests_net, "heaviest": {"lab": {"reading": rests("general")}}},
        "objections": [],
        "cases": made_cases,
    }


# The lab's code.

SECOND_READER = """\
import json, sys
from fractions import Fraction

options = json.loads(sys.argv[1]) if len(sys.argv) > 2 else {}
with open(sys.argv[-1], encoding="utf-8") as handle:
    job = json.load(handle)
crates = {}
with open(job["output"], "w", encoding="utf-8") as output:

    def write(kind, *body):
        output.write(json.dumps({kind: list(body)}) + "\\n")

    for source in job["sources"]:
        with open(source["path"], encoding="utf-8") as handle:
            for item in json.load(handle):
                values = dict(item["values"])
                if item["unit_ref"] == options.get("turn") and item["table"] == "slip":
                    values["net"] += "0"
                crates.setdefault(item["unit_ref"], {}).setdefault(item["table"], []).append(values)
                write("rows", item["unit_ref"], item["table"], source["sha256"], [values])
    for claim in job["claims"]:
        write("pairs", claim["id"], sorted(crates))
        if claim["check"] != "lab" or not job["verdicts"]:
            continue
        words = {}
        for unit, tables in crates.items():
            top = tables["slip"][0]["top"]
            weights = [line["weight"] for line in tables["parcel"]]
            if top == "zzvoid" or set(weights) == {"zzvoid"}:
                words[unit] = "UNAVAILABLE"
            elif "zzvoid" in weights:
                words[unit] = "UNKNOWN"
            else:
                words[unit] = "SAT" if Fraction(top) == max(map(Fraction, weights)) else "UNSAT"
        write("verdicts", claim["id"], words)
"""


class Reader:
    def __init__(self, units: list[str], turn: Callable[[list[Row]], list[Row]] = list) -> None:
        self.units, self.turn = units, turn

    def expected_units(self, contract: Row) -> list[tuple[str, str]]:
        return [(claim["id"], unit) for claim in contract["claims"] for unit in self.units]

    def decode(self, raw_path: Path, contract: Row) -> Any:
        return self.turn(json.loads(raw_path.read_text(encoding="utf-8")))


class Checker:
    """Is the slip's heaviest parcel the largest of the lines? Keeps the units it was asked about."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def check(self, claim_id: str, unit_ref: str, rows: Row, contract: Row) -> Row:
        self.asked.append(unit_ref)
        said = rows["slip"][0]["values"]["top"]["value"]
        weights = [line["values"]["weight"]["value"] for line in rows["parcel"]]
        known = [parse_rational(w) for w in weights if w is not None]
        payload, largest = "", None
        if said is None or not known:
            verdict = "UNAVAILABLE"
        elif len(known) < len(weights):
            verdict = "UNKNOWN"
        else:
            largest = format_rational(max(known))
            verdict = "SAT" if parse_rational(said) == max(known) else "UNSAT"
            payload = f"(assert (= {smt_real(parse_rational(said))} {smt_real(max(known))}))"
        return {
            "unit_ref": unit_ref,
            "claim_id": claim_id,
            "verdict": verdict,
            "recomputed": {"heaviest": largest},
            "subclaims": [],
            "assumptions": [],
            "derivation": {"kind": "smtlib", "payload": payload},
            "population": {"expected": 1, "observed": 1},
        }


def control(name: str, claim: str, rows: list[Row], expected: Verdict) -> NegativeControl:
    tables: dict[str, list[Row]] = {}
    for row in rows:
        tables.setdefault(row["table"], []).append({"ref": row["ref"], "values": dict(row["values"])})
    return NegativeControl(name, claim, "control", tables, expected)


CONTROLS = (
    control("net off", "net", raw("c", slip(EARLY, "4609"), parcels(EARLY)), Verdict.UNSAT),
    control("top off", "heaviest", raw("c", slip(EARLY, top="3407.6"), parcels(EARLY)), Verdict.UNSAT),
    control("top right", "heaviest", raw("c", slip(LATE), parcels(LATE)), Verdict.SAT),
    control("late net", "net", raw("c", slip(LATE, "9425.8125"), parcels(LATE)), Verdict.SAT),
    control("net undated", "net", raw("c", slip(""), parcels("")), Verdict.UNKNOWN),
    control("top undated", "heaviest", raw("c", slip(""), parcels("")), Verdict.UNKNOWN),
)


def turned(unit: str, change: Callable[[Row], None]) -> Callable[[list[Row]], list[Row]]:
    """A reader's fault: change is applied to the values of every slip row of one unit."""

    def turn(rows: list[Row]) -> list[Row]:
        for row in rows:
            if row["unit_ref"] == unit and row["table"] == "slip":
                change(row["values"])
        return rows

    return turn


# The lab.


class Lab:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.folder = root / "contracts"
        self.path = self.folder / "contract.json"
        self.example_path = self.folder / "example" / "example.json"
        self.cases_path = self.folder / "example" / "cases.json"
        self.golden_path = root / "golden.json"
        self.source_path = root / "source.json"
        self.ledger = Ledger(root / "investigations" / SLUG / "ledger.jsonl")
        self.checker = Checker()

    @classmethod
    def write_new(cls, root: Path) -> "Lab":
        lab = cls(root)
        lab.cases_path.parent.mkdir(parents=True)
        lab.ledger.path.parent.mkdir(parents=True)
        documents = []
        for name, (words, start, end) in DOCUMENTS.items():
            for suffix in ("md", "txt"):
                (lab.folder / f"{name}.{suffix}").write_text(words, encoding="utf-8")
            sha = sha256_hex(words.encode())
            entry = {"id": name, "title": f"Depot manual, {name}", "file": f"{name}.md", "sha256": sha}
            entry |= {"text": f"{name}.txt", "text_sha256": sha, "from": start, "to": end}
            documents.append(entry | ({} if end else {"open_because": "No later edition is out."}))
        rows = []
        for id, _, slip_row, lines, _, _ in cases():
            rows += raw(f"ex-{id}", slip_row, lines)
        lab.cases_path.write_text(json.dumps(rows), encoding="utf-8")
        lab.example_path.write_text(json.dumps(worked(file_sha256(lab.cases_path))), encoding="utf-8")
        (lab.folder / "second.py").write_text(SECOND_READER, encoding="utf-8")
        lab.golden_path.write_text(json.dumps(GOLDEN), encoding="utf-8")
        lab.source_path.write_text(json.dumps(POPULATION), encoding="utf-8")
        contract = exploratory_contract(
            investigation=SLUG,
            question="Do the crate slips agree with their parcels?",
            mode="frozen",
            populations=[{"id": "crates", "description": "Invented crates.", "predicate": "all"}],
            tables=copy.deepcopy(TABLES),
            claims=copy.deepcopy(CLAIMS),
            documents=documents,
            example={"file": "example/example.json", "sha256": file_sha256(lab.example_path)},
            second_reader={
                "command": [sys.executable, "second.py"],
                "files": [{"path": "second.py", "sha256": file_sha256(lab.folder / "second.py")}],
                "timeout_seconds": 60,
            },
            regression={
                "golden_ref": "golden.json",
                "golden_sha256": file_sha256(lab.golden_path),
                "expected": GOLDEN_EXPECTED,
            },
            publication={
                "csv_columns": ["claim_id", "unit_ref", "verdict", "reported.slip.net", "reported.slip.top"],
                "allow_preliminary": True,
            },
        )
        lab.write(contract)
        source = {
            "id": "depot",
            "owner": "synthetic owner",
            "endpoint_hosts": [],
            "terms_url": "https://crates.example/terms",
            "attribution": "Invented crates",
            "credentials": {"type": "none", "ref": ""},
            "freshness": "static",
            "last_reviewed": {"actor": "crate-operator", "at": "2026-01-01T00:00:00Z"},
        }
        registry = {"schema": "bettong.data-sources/1", "sources": [source]}
        (lab.folder / "data-sources.json").write_text(json.dumps(registry), encoding="utf-8")
        return lab

    def copy(self, root: Path) -> "Lab":
        shutil.copytree(self.root, root)
        return Lab(root)

    # The contract and the example.

    def contract(self) -> Row:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def write(self, contract: Row) -> None:
        self.path.write_text(json.dumps(contract), encoding="utf-8")

    def edit(self, change: Callable[[Row], object]) -> None:
        contract = self.contract()
        change(contract)
        self.write(contract)

    def example(self) -> Row:
        return json.loads(self.example_path.read_text(encoding="utf-8"))

    def rework(self, change: Callable[[Row], object]) -> None:
        """Change the example and list its new hash in the contract."""
        example = self.example()
        change(example)
        self.example_path.write_text(json.dumps(example), encoding="utf-8")
        self.edit(lambda c: c["example"].update(sha256=file_sha256(self.example_path)))

    def author(self, session: str) -> Actor:
        self.rework(lambda e: e["author"].update(session_id=session))
        return Actor("scaffolder", AUTHOR.agent_id, session)

    def record(self, actor: Actor = AUTHOR) -> Any:
        return pipeline.record_example(self.path, self.example_path, ledger=self.ledger, actor=actor)

    def forge_record(self, session: str = AUTHOR.session_id) -> None:
        """An ok record_example event that record_example did not write: what freeze checks by itself."""
        contract = self.contract()
        self.event(
            "record_example",
            Actor("scaffolder", AUTHOR.agent_id, session),
            outputs={"example": contract["example"]["sha256"], "rules_digest": rules_digest(contract)},
        )

    def event(self, phase: str, actor: Actor, action: str = "forged", **more: Any) -> None:
        event = {"investigation": SLUG, "phase": phase, "actor": actor.to_dict(), "action": action}
        self.ledger.append({**event, "status": "ok", "inputs": {}, "outputs": {}, "error": None, **more})

    def freeze(self, actor: Actor = OPERATOR) -> Any:
        return pipeline.freeze_contract(self.path, ledger=self.ledger, actor=actor)

    # Runs.

    def open(self, session: str = "operator-session", role: str = "operator", **adapters: Any) -> Run:
        made: dict[str, Any] = {
            "reader": Reader(self.units()),
            "checker": self.checker,
            "controls": CONTROLS,
        }
        return Run.open(
            self.path,
            data_root=self.root / "data",
            ledger_path=self.ledger.path,
            actor=Actor(role, f"crate-{role}", session),
            adapters=Adapters(**made | adapters),
            git_revision="synthetic-revision",
            workers=1,
        )

    def units(self) -> list[str]:
        rows = json.loads(self.source_path.read_text(encoding="utf-8"))
        return sorted({row["unit_ref"] for row in rows})

    def phase(self, run: Run, name: str) -> Any:
        arguments: dict[str, Any] = {
            "register_sources": {"registry_path": self.folder / "data-sources.json"},
            "acquire_sources": {"requests": [{"source_id": "depot", "path": str(self.source_path)}]},
            "build_audit_report": {"window": "synthetic window"},
            "qualify_investigation": {"golden_path": self.golden_path},
            "attest_publication": {"golden_path": self.golden_path},
            "promote_publication": {"publication_dir": self.root / "publication"},
        }
        return getattr(pipeline, name)(run, **arguments.get(name, {}))

    def go(self, last: str = "check_population", **adapters: Any) -> Run:
        """Run every phase not yet run up to last, as the operator. Returns the closed run."""
        order = list(pipeline.PHASES)
        with self.open(**adapters) as run:
            if run.contract["mode"] == "exploratory" and last == "build_publication_candidate":
                order.remove("qualify_investigation")  # an exploratory one needs only the audit
            done = order.index(run.state.phase) if run.state.phase in order else 0
            for name in order[done + 1 : order.index(last) + 1]:
                if name == "review_contradictions":
                    if run.contract["mode"] == "exploratory" or not run.store.get_asset(
                        run.state.digests["review"]
                    ):
                        continue
                    findings = self.root / "test-findings.json"
                    findings.write_text(
                        json.dumps(
                            [
                                {
                                    "entry": item["entry"],
                                    "finding": "rule-holds",
                                    "because": "The manual supports this reading.",
                                    "cites": [cite("general", "general")],
                                }
                                for item in run.store.get_asset(run.state.digests["review"])
                            ]
                        ),
                        encoding="utf-8",
                    )
                    original = run.actor
                    try:
                        run.actor = Actor("falsifier", "crate-reviewer", "review-session")
                        pipeline.review_contradictions(run, findings)
                    finally:
                        run.actor = original
                else:
                    self.phase(run, name)
        return run

    def attest(self, **adapters: Any) -> Run:
        with self.open("verifier-session", "verifier", **adapters) as run:
            self.phase(run, "attest_publication")
        return run


def asset(run: Run, name: str) -> Any:
    return run.store.get_asset(run.state.digests[name])


def records(run: Run) -> dict[tuple[str, str], Row]:
    return {
        (record["subject"]["grain"]["claim_id"], record["subject"]["ref"]): record
        for pack in asset(run, "evidence")["packs"]
        for record in run.store.get_pack(pack["sha256"])
    }


def refused(code: str, call: Callable[..., Any], *args: Any, **options: Any) -> BettongError:
    with pytest.raises(BettongError) as caught:
        call(*args, **options)
    assert caught.value.code == code, caught.value
    return caught.value


@pytest.fixture(scope="module")
def drafted(tmp_path_factory: pytest.TempPathFactory) -> Lab:
    """The honest lab, not recorded and not frozen."""
    return Lab.write_new(tmp_path_factory.mktemp("drafted") / "lab")


@pytest.fixture(scope="module")
def frozen(drafted: Lab, tmp_path_factory: pytest.TempPathFactory) -> Lab:
    lab = drafted.copy(tmp_path_factory.mktemp("frozen") / "lab")
    lab.record()
    lab.freeze()
    return lab


@pytest.fixture(scope="module")
def checked(frozen: Lab, tmp_path_factory: pytest.TempPathFactory) -> Lab:
    lab = frozen.copy(tmp_path_factory.mktemp("checked") / "lab")
    lab.go("check_population")
    return lab


@pytest.fixture(scope="module")
def candidate(checked: Lab, tmp_path_factory: pytest.TempPathFactory) -> Lab:
    lab = checked.copy(tmp_path_factory.mktemp("candidate") / "lab")
    lab.go("build_publication_candidate")
    return lab


@pytest.fixture
def lab(drafted: Lab, tmp_path: Path) -> Lab:
    return drafted.copy(tmp_path / "lab")


# Leaks. Every constant, limit, code, date and quote of the contract is one of these, and so is every number that
# follows from them. Short markers can coincidentally occur inside a ledger digest.

SECRETS = (
    "4817.0625",
    "86423",
    "zzvoid",
    "zzdummy",
    "zzcrate",
    "4608.75",
    "18435",
    "9425.8125",
    "150813",
    "2001-03-11",
    "2001-07-19",
    "2001-07-20",
    "2043-08-23",
    "heaviest parcel on the slip",
    "test weight that does not",
    "sum of the weights",
    "crate allowance",
)
# Values that only the contract of contract_only holds: the author and the manual's reader never state them.
CONTRACT_ONLY = ("31337.0625", "575133", "35945.8125", "97531.5", "qqsecret", "2091-11-27", "heliotrope")


def contract_only(contract: Row) -> None:
    """A contract that holds another constant, limit, code, date and quote than the author found."""
    late = contract["claims"][0]["readings"][1]
    late["equations"][0]["right"][1]["constant"] = "31337.0625"
    late["cites"][1]["quote"] = "The heliotrope tariff is settled at midsummer every year."
    weight = contract["tables"][1]["fields"][2]
    weight["max"] = "97531.5"
    weight["missing"] = ["zzvoid", "qqsecret"]
    document = contract["documents"][2]
    document["to"] = "2091-11-27"
    del document["open_because"]


def assert_clean(secrets: tuple[str, ...], *texts: str, ledgers: tuple[Path, ...] = ()) -> None:
    # Only chain fields of an explicitly identified, fully validated ledger are exempt.
    # Payloads, including digest-looking strings, remain subject to the original search.
    for path in ledgers:
        events = Ledger(path).events()
        for event in events:
            visible = {
                key: "" if key in ("id", "prev_hash", "hash") else value for key, value in event.items()
            }
            texts += (canonical_json_bytes(visible).decode("utf-8"),)
    for found in texts:
        assert not [mark for mark in secrets if mark in found], found


def test_clean_ledger_digest_collision_does_not_hide_payload_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bettong.ledger.utc_now", lambda: "2025-01-01T01:27:26Z")
    ledger = Ledger(tmp_path / "ledger.jsonl")
    event = {
        "investigation": "test",
        "phase": "freeze",
        "actor": {"role": "operator", "agent_id": "a", "session_id": "s"},
        "action": "freeze_contract",
        "status": "ok",
    }
    recorded = ledger.append(event)
    assert "86423" in recorded["hash"]
    assert_clean(("86423",), ledgers=(ledger.path,))

    with pytest.raises(AssertionError):
        assert_clean(("86423",), "a genuine 86423 leak", ledgers=(ledger.path,))

    # A 64-character hex value in untrusted event output is not a ledger chain field.
    ledger.append({**event, "outputs": {"hash": "a" * 30 + "86423" + "b" * 29}})
    with pytest.raises(AssertionError):
        assert_clean(("86423",), ledgers=(ledger.path,))

    # Tampering cannot turn an arbitrary digest-like string into an exemption.
    ledger.path.write_text(ledger.path.read_text().replace(recorded["hash"], "a" * 64, 1))
    with pytest.raises(BettongError):
        assert_clean(("86423",), ledgers=(ledger.path,))


def refusal(
    lab: Lab, capsys: pytest.CaptureFixture[str], code: str, call: Callable[[], Any], secrets: Any = SECRETS
) -> BettongError:
    """call fails with code, and neither the error, the console nor any file it wrote holds a secret. The store's
    raw files and assets are left out: they hold the data by design.
    """
    before = {path: path.read_bytes() for path in lab.root.rglob("*") if path.is_file()}
    capsys.readouterr()
    error = refused(code, call)
    out = capsys.readouterr()
    written = [
        path.read_text(encoding="utf-8", errors="replace")
        for path in lab.root.rglob("*")
        if path.is_file()
        and before.get(path) != path.read_bytes()
        and path.parent.name not in ("raw", "assets")
        and path != lab.ledger.path
    ]
    said = [str(error), json.dumps(error.to_dict()), *getattr(error, "__notes__", [])]
    assert_clean(secrets, *said, out.out, out.err, *written, ledgers=(lab.ledger.path,))
    assert error.__cause__ is None and error.__context__ is None
    return error


# B1: the contract.


def share_no_day(contract: Row) -> None:
    contract["claims"][0]["readings"][0]["cites"].append(cite("late", "late"))


INVALID = {
    "no documents": lambda c: c.update(documents=[]),
    "no example": lambda c: c.update(example={"none_because": "There was no time."}),
    "a document nobody cites": lambda c: c["documents"].append(
        c["documents"][0] | {"id": "spare", "file": "spare.md", "text": "spare.txt"}
    ),
    "a dated table without a date": lambda c: c["tables"][1].pop("date_field"),
    "a date field that is a number": lambda c: c["tables"][1].update(date_field="weight"),
    "documents that share no day": share_no_day,
    "an example above the folder": lambda c: c["example"].update(file="../example.json"),
    "a document above the folder": lambda c: c["documents"][0].update(file="../general.md"),
}


@pytest.mark.parametrize("name", INVALID)
def test_a_contract_that_may_not_be_frozen(lab: Lab, capsys: pytest.CaptureFixture[str], name: str) -> None:
    lab.edit(INVALID[name])
    refusal(lab, capsys, "contract_invalid", lab.freeze)


@pytest.mark.parametrize("claim", ["reading", "lab claim"])
def test_every_reading_and_lab_claim_cites(lab: Lab, capsys: pytest.CaptureFixture[str], claim: str) -> None:
    holder = (lambda c: c["claims"][0]["readings"][0]) if claim == "reading" else lambda c: c["claims"][1]
    lab.edit(lambda c: holder(c).pop("cites"))
    refusal(lab, capsys, "citation_not_found", lab.freeze)


def test_validation_reads_no_file_and_a_table_may_say_why_it_is_undated(drafted: Lab, tmp_path: Path) -> None:
    contract = drafted.contract() | {"mode": "exploratory"}
    contract["tables"][1].pop("date_field")
    contract["tables"][1]["undated_because"] = "A line carries no date of its own."
    validate_contract(contract)  # no folder is named, so no file can have been read
    validate_contract(contract | {"example": {"none_because": "A first look."}})


def test_the_rules_digest_is_of_tables_claims_and_documents_only(drafted: Lab) -> None:
    contract = drafted.contract()
    expected = digest_of({name: contract[name] for name in ("tables", "claims", "documents")})
    assert rules_digest(contract) == expected
    other = contract | {"question": "Another question?", "version": 7, "example": {"none_because": "x"}}
    assert rules_digest(other) == expected
    for part in ("tables", "claims", "documents"):
        assert rules_digest(contract | {part: contract[part][:1]}) != expected


# B3 and B4: the honest freeze, and every refusal by its cause.


def test_the_honest_example_is_recorded_and_the_freeze_names_it(lab: Lab) -> None:
    listed = lab.contract()["example"]["sha256"]
    recorded = lab.record()
    assert recorded.outputs == {"example": listed, "rules_digest": rules_digest(lab.contract())}
    frozen_ = lab.freeze()
    first, second = lab.ledger.events()
    assert (first["phase"], first["actor"]["role"], first["status"]) == ("record_example", "scaffolder", "ok")
    assert "record_example" not in pipeline.PHASES
    assert first["outputs"] == recorded.outputs
    assert second["inputs"]["example"] == listed
    assert frozen_.data["example_event"] == first["seq"]
    assert lab.contract()["content_sha256"] == frozen_.outputs["contract"]


def test_the_ledgers_ok_event_names_the_record_hash(frozen: Lab) -> None:
    first, second = frozen.ledger.events()
    assert second["inputs"]["example_event"] == first["hash"]


def test_a_pinned_version_reads_no_file_again(frozen: Lab, tmp_path: Path) -> None:
    lab = frozen.copy(tmp_path / "lab")
    for path in (lab.example_path, lab.cases_path, lab.folder / "late.txt", lab.folder / "general.md"):
        path.write_text("another file now", encoding="utf-8")
    lab.freeze(Actor("operator", "crate-operator", AUTHOR.session_id))  # nor is anybody's session asked


def append(path: Path) -> None:
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")


def link(path: Path) -> None:
    moved = path.with_name(f"moved-{path.name}")
    path.rename(moved)
    path.symlink_to(moved.name)


@pytest.mark.parametrize("harm", [append, link])
@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("general.md", "document_changed"),
        ("late.txt", "document_changed"),
        ("example/example.json", "example_changed"),
        ("example/cases.json", "example_changed"),
    ],
)
def test_a_changed_or_linked_file(
    lab: Lab, capsys: pytest.CaptureFixture[str], name: str, code: str, harm: Callable[[Path], None]
) -> None:
    lab.record()
    harm(lab.folder / name)
    refusal(lab, capsys, code, lab.freeze)
    if code == "document_changed" or name.endswith("cases.json"):
        refused(code, lab.record)


def cite_nothing(contract: Row) -> None:
    contract["claims"][0]["readings"][1]["cites"][1]["quote"] = "these words stand in no manual at all"


def wrong_constant(lab: Lab) -> None:
    lab.edit(
        lambda c: c["claims"][0]["readings"][1]["equations"][0]["right"][1].update(constant="31337.0625")
    )


def objection(example: Row) -> None:
    example["objections"] = [{"document": "general", "place": "part 5", "text": "Something cannot be said."}]


def drop_case(name: str) -> Callable[[Row], None]:
    def change(example: Row) -> None:
        example["cases"] = [case for case in example["cases"] if case["id"] != name]

    return change


def not_found(example: Row) -> None:
    example["rests_on"]["net"]["late"]["reading"] = "not_found"


def case(example: Row, id: str) -> Row:
    return next(item for item in example["cases"] if item["id"] == id)


# Two causes at once: B4 says which is told.
def document_and_example(lab: Lab) -> None:
    append(lab.folder / "late.md")
    append(lab.cases_path)


def quote_and_example(lab: Lab) -> None:
    lab.edit(cite_nothing)
    append(lab.cases_path)


def example_and_no_record(lab: Lab) -> None:
    append(lab.cases_path)


def no_record_and_mismatch(lab: Lab) -> None:
    wrong_constant(lab)


def session_and_mismatch(lab: Lab) -> None:
    wrong_constant(lab)
    lab.forge_record(OPERATOR.session_id)


def mismatch_and_objection(lab: Lab) -> None:
    lab.rework(objection)
    wrong_constant(lab)
    lab.forge_record()


def wrong_case_and_objection(lab: Lab) -> None:
    lab.rework(objection)
    lab.rework(lambda e: case(e, "early-fits").update(verdict="UNSAT"))
    lab.forge_record()


def objection_and_incomplete(lab: Lab) -> None:
    lab.rework(objection)
    lab.rework(drop_case("late-off"))
    lab.forge_record()


def mismatch_and_incomplete(lab: Lab) -> None:
    lab.rework(drop_case("late-off"))
    lab.rework(lambda e: case(e, "early-fits").update(verdict="UNSAT"))
    lab.forge_record()


@pytest.mark.parametrize(
    ("setup", "code"),
    [
        (document_and_example, "document_changed"),
        (quote_and_example, "citation_not_found"),
        (example_and_no_record, "example_changed"),
        (no_record_and_mismatch, "example_missing"),
        (session_and_mismatch, "same_session"),
        (mismatch_and_objection, "worked_example_mismatch"),
        (wrong_case_and_objection, "worked_example_mismatch"),
        (objection_and_incomplete, "example_objection"),
        (mismatch_and_incomplete, "worked_example_mismatch"),
    ],
)
def test_the_first_cause_of_two_is_told(
    lab: Lab, capsys: pytest.CaptureFixture[str], setup: Callable[[Lab], None], code: str
) -> None:
    setup(lab)
    refusal(lab, capsys, code, lab.freeze)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (objection, "example_objection"),
        (drop_case("late-off"), "example_incomplete"),
        (drop_case("early-fits"), "example_incomplete"),
        (drop_case("top-void"), "example_incomplete"),
        (drop_case("mark-odd"), "example_incomplete"),
        (not_found, "reading_not_supported"),
    ],
)
def test_what_an_example_lacks_or_objects_to(
    lab: Lab, capsys: pytest.CaptureFixture[str], change: Callable[[Row], None], code: str
) -> None:
    lab.rework(change)
    lab.forge_record()
    refusal(lab, capsys, code, lab.freeze)
    failed = lab.ledger.events()[-1]
    assert (failed["status"], failed["error"]["code"]) == ("failed", code)
    assert failed["inputs"]["example"] == lab.contract()["example"]["sha256"]
    assert failed["inputs"]["rules_digest"] == rules_digest(lab.contract())


def test_a_citation_that_is_not_in_the_manual(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    lab.record()
    lab.edit(cite_nothing)
    refusal(lab, capsys, "citation_not_found", lab.freeze)
    lab.record()  # Recording checks the documents but never the contract's quotes.


def test_an_example_recorded_for_an_older_rule(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    lab.record()
    lab.edit(lambda c: c["documents"][0].update(title="Depot manual, general, second printing"))
    refusal(lab, capsys, "example_missing", lab.freeze)
    lab.record()
    lab.freeze()


def test_a_listed_example_other_than_the_recorded_one(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    lab.record()
    lab.rework(lambda e: e["cases"].reverse())
    refusal(lab, capsys, "example_missing", lab.freeze)


def test_a_record_that_failed_is_no_record(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    lab.rework(drop_case("late-off"))
    refused("example_incomplete", lab.record)
    refusal(lab, capsys, "example_missing", lab.freeze)


def test_the_marked_contract_leaks_nothing(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    lab.edit(contract_only)
    secrets = SECRETS + CONTRACT_ONLY
    refusal(lab, capsys, "example_missing", lab.freeze, secrets)
    lab.record()  # nothing is compared with the contract's rule
    assert_clean(secrets, *capsys.readouterr(), ledgers=(lab.ledger.path,))
    as_operator = Actor("operator", AUTHOR.agent_id, AUTHOR.session_id)
    refusal(lab, capsys, "role_not_allowed", lambda: lab.record(Actor("verifier", "a", "s")), secrets)
    error = refusal(lab, capsys, "worked_example_mismatch", lab.freeze, secrets)
    for place in ("claims.net.readings.late.equations", "documents.late.to", "weight.max", "weight.missing"):
        assert place in str(error)
    assert "claims.net.readings.late.equations" in lab.ledger.events()[-1]["error"]["message"]
    refusal(lab, capsys, "same_session", lambda: lab.freeze(as_operator), secrets)
    refused("same_session", lab.record, as_operator)


def test_the_command_shows_no_number_of_the_contract(
    lab: Lab, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    lab.edit(contract_only)
    secrets = SECRETS + CONTRACT_ONLY
    command = ["example", "--contract", str(lab.path), "--json"]
    assert main([*command, "--print"]) == 0
    assert main([*command, "--frame", str(tmp_path / "frame.json")]) == 0
    out = capsys.readouterr()
    frame_ = (tmp_path / "frame.json").read_text(encoding="utf-8")
    assert "WHAT YOU STATE" in out.out
    assert_clean(secrets, out.out, out.err, frame_)

    lab.record()
    capsys.readouterr()
    code = lab_main(
        ["freeze", "--contract", str(lab.path), "--agent-id", "a", "--session-id", "s", "--json"],
        slug=SLUG,
        data_env="CRATES_DATA",
        repo=lab.root,
        adapters=Adapters(reader=Reader([]), checker=lab.checker),
    )
    out = capsys.readouterr()
    assert code != 0 and "worked_example_mismatch" in out.out
    assert_clean(secrets, out.out, out.err, ledgers=(lab.ledger.path,))


def test_the_authors_unit_of_a_constant_is_not_told(drafted: Lab) -> None:
    assert "zzcrate" not in for_author(drafted.contract())


def test_the_command_records_and_a_refused_record_leaves_no_detail(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    lab.rework(lambda e: case(e, "early-off")["readings"]["early"]["equations"][0]["left"].update(value="7"))
    command = ["example", "--contract", str(lab.path), "--example", str(lab.example_path), "--json"]
    command += ["--ledger", str(lab.ledger.path), "--agent-id", AUTHOR.agent_id]
    assert main([*command, "--session-id", AUTHOR.session_id]) != 0
    assert "worked_example_mismatch" in capsys.readouterr().out
    (event,) = lab.ledger.events()
    assert (event["phase"], event["status"]) == ("record_example", "failed")
    assert_clean(SECRETS + ("cases[", "4609"), ledgers=(lab.ledger.path,))


@pytest.mark.parametrize(
    ("actor", "code"),
    [
        (Actor("operator", AUTHOR.agent_id, AUTHOR.session_id), "same_session"),
        (Actor("verifier", AUTHOR.agent_id, AUTHOR.session_id), "role_not_allowed"),
        (Actor("falsifier", AUTHOR.agent_id, AUTHOR.session_id), "role_not_allowed"),
        (Actor("scaffolder", AUTHOR.agent_id, "another-session"), "role_not_allowed"),
        (Actor("scaffolder", "another-agent", AUTHOR.session_id), "role_not_allowed"),
    ],
)
def test_who_may_not_record(lab: Lab, capsys: pytest.CaptureFixture[str], actor: Actor, code: str) -> None:
    refusal(lab, capsys, code, lambda: lab.record(actor))
    (event,) = lab.ledger.events()
    assert (event["phase"], event["status"], event["error"]["code"]) == ("record_example", "failed", code)


def test_an_example_outside_the_folder(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    outside = lab.root / "example.json"
    shutil.copy(lab.example_path, outside)
    call = lambda: pipeline.record_example(lab.path, outside, ledger=lab.ledger, actor=AUTHOR)  # noqa: E731
    refusal(lab, capsys, "example_outside", call)


def test_the_author_may_not_freeze_under_any_role(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    lab.record()
    refusal(lab, capsys, "same_session", lambda: lab.freeze(Actor("operator", "another", AUTHOR.session_id)))


def test_an_author_that_operated_before_may_not_record(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    lab.event("freeze_contract", Actor("operator", "another", AUTHOR.session_id))
    refusal(lab, capsys, "same_session", lab.record)


@pytest.mark.parametrize("status", ["ok", "failed"])
def test_an_author_that_operates_after_recording_is_refused(
    lab: Lab, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    lab.record()
    error = None if status == "ok" else BettongError("x", code="x", next_action="x").to_dict()
    lab.event("acquire_sources", Actor("operator", "another", AUTHOR.session_id), status=status, error=error)
    refusal(lab, capsys, "same_session", lab.freeze)


def test_another_role_of_the_authors_session_is_also_excluded(lab: Lab) -> None:
    lab.event("attest_publication", Actor("verifier", "another", AUTHOR.session_id))
    lab.record()
    refused("same_session", lab.freeze)


def test_the_record_relied_on_is_that_of_the_listed_example(lab: Lab) -> None:
    """Two authors: the session that froze another example is free to be the author of one that is not listed."""
    first = lab.record().outputs["example"]
    second = lab.author("second-author")
    lab.record(second)
    lab.freeze(Actor("operator", "crate-operator", AUTHOR.session_id))  # the first author, not the listed one
    assert first != lab.contract()["example"]["sha256"]


def test_after_a_mismatch_another_example_needs_a_fresh_session(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    honest = lab.contract()
    wrong_constant(lab)
    second = lab.author("second-author")
    lab.record(second)
    lab.author(AUTHOR.session_id)
    lab.record()
    refusal(lab, capsys, "worked_example_mismatch", lab.freeze)
    refused("worked_example_mismatch", lab.freeze)  # the same example again: told the same
    lab.rework(lambda e: e["cases"].reverse())
    lab.record()  # the session that was told the places changes its example
    refusal(lab, capsys, "same_session", lab.freeze)
    lab.record(lab.author("second-author"))  # it had recorded before the mismatch, even if not this example
    refusal(lab, capsys, "same_session", lab.freeze)
    lab.record(lab.author("third-author"))
    refusal(lab, capsys, "worked_example_mismatch", lab.freeze)
    lab.record(lab.author("third-author"))
    refused("worked_example_mismatch", lab.freeze)
    lab.rework(lambda e: e["cases"].append(e["cases"].pop(0)))
    lab.record(lab.author("third-author"))
    refusal(lab, capsys, "same_session", lab.freeze)
    lab.write(honest | {"example": lab.contract()["example"]})
    lab.record(Actor("scaffolder", AUTHOR.agent_id, "third-author"))
    refused("same_session", lab.freeze)  # Correcting the rule cannot erase the earlier mismatch.
    lab.record(lab.author("fourth-author"))
    lab.freeze()


def test_after_a_mismatch_a_corrected_contract_rejects_a_changed_example(lab: Lab) -> None:
    honest = lab.contract()
    wrong_constant(lab)
    lab.record()
    refused("worked_example_mismatch", lab.freeze)
    lab.write(honest)
    refused("example_missing", lab.freeze)  # the record was for the other rule
    lab.rework(lambda e: e["cases"].reverse())
    lab.record()
    refused("same_session", lab.freeze)


# B11 and B12.


def test_numbers_are_held_against_the_authors_own_rule_only(lab: Lab) -> None:
    """The same rule with its sides swapped, scaled by 4 and in another order: other sides, the same rule."""
    quadrupled = [{"constant": "19268.25", "unit": "grams*zzcrate/zzcrate"}]
    for term in (COUNTED, COUNTED, COUNTED, COUNTED):
        quadrupled.append(copy.deepcopy(term))
    early, late_ = (lab.contract()["claims"][0]["readings"][at]["equations"][0] for at in (0, 1))
    early.update(left=early["right"], right=early["left"])
    late_.update(left=quadrupled, right=[{"times": [{"constant": "4", "unit": "1"}], "field": "slip.net"}])

    def change(contract: Row) -> None:
        readings = contract["claims"][0]["readings"]
        readings[0]["equations"], readings[1]["equations"] = [early], [late_]

    lab.edit(change)
    lab.record()
    lab.freeze()


@pytest.mark.parametrize("what", ["a side", "an outcome", "a verdict", "rows"])
def test_a_wrong_case_is_refused_by_record_and_by_freeze(
    lab: Lab, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    def change(example: Row) -> None:
        found = case(example, "late-fits")
        if what == "a side":
            found["readings"]["late"]["equations"][0]["right"]["high"] = "150814/16"
        elif what == "an outcome":
            found["readings"]["late"] = outcome("contradicts", "150813/16", "150813/16")
        elif what == "a verdict":
            found["verdict"] = "UNSAT"
        else:
            found["rows"].pop("parcel")

    lab.rework(change)
    refused("worked_example_mismatch", lab.record)
    assert_clean(SECRETS, ledgers=(lab.ledger.path,))
    lab.forge_record()
    refusal(lab, capsys, "worked_example_mismatch", lab.freeze)


def test_a_case_no_reading_applies_to_is_a_mismatch(lab: Lab) -> None:
    def change(example: Row) -> None:
        found = case(example, "top-fits")
        found["rows"]["slip"][0]["day"] = "2001-03-10"

    lab.rework(change)
    refused("worked_example_mismatch", lab.record)


def test_the_contract_need_not_list_the_example_when_it_is_recorded(lab: Lab) -> None:
    lab.edit(lambda c: c["example"].update(sha256="0" * 64))
    recorded = lab.record()
    lab.edit(lambda c: c["example"].update(sha256=recorded.outputs["example"]))
    lab.freeze()


def test_a_date_field_of_the_author_that_is_no_string(lab: Lab) -> None:
    lab.rework(lambda e: e["rule"]["tables"][0].update(date_field=["day"]))
    refused("example_incomplete", lab.record)


# B5: dates in a run.


def dated(frozen_: Lab, root: Path, rows: list[Row]) -> Lab:
    """A frozen lab whose population is rows."""
    lab = frozen_.copy(root)
    lab.source_path.write_text(json.dumps(rows), encoding="utf-8")
    return lab


def test_the_two_readings_apply_in_their_two_periods_ends_included(checked: Lab) -> None:
    with checked.open() as run:
        found = records(run)
    for unit, verdict in VERDICTS.items():
        assert found["net", unit]["verdict"] == verdict, unit
        assert found["net", unit]["left_out"] == (["late"] if unit.startswith("u-early") else ["early"])
        assert found["heaviest", unit]["left_out"] == []
        assert found["heaviest", unit]["verdict"] == "SAT"


@pytest.mark.parametrize("day", ["2001-03-10", "2043-08-24"])
def test_a_day_outside_every_reading_stops_the_phase_before_it_decides(
    frozen: Lab, tmp_path: Path, capsys: pytest.CaptureFixture[str], day: str
) -> None:
    lab = dated(frozen, tmp_path / "lab", POPULATION + raw("z-out", slip(day, "4608.75"), parcels(day)))
    lab.go("compare_readers")
    with lab.open() as run:
        digest = asset(run, "observations")["packs"][0]["sha256"]
        error = refusal(lab, capsys, "rule_not_effective", lambda: pipeline.check_population(run), (day,))
        assert digest in str(error)
    assert not lab.checker.asked and "evidence" not in run.state.digests
    assert_clean(SECRETS, str(error))


@pytest.mark.parametrize("odd", ["2001-07-20", "2001-03-10"])
def test_one_row_of_24_outside_the_others_period(frozen: Lab, tmp_path: Path, odd: str) -> None:
    days = [EARLY] * 23 + [odd]
    lab = dated(frozen, tmp_path / "lab", many("u-many", days, "2412"))
    error = refused("rule_not_effective", lab.go)
    assert_clean((odd, EARLY, "u-many", "2412"), str(error))


@pytest.mark.parametrize(
    ("days", "left", "verdict"),
    [
        ([EARLY] * 24, ["late"], "SAT"),
        (["20010405"] * 23 + ["2001-07-19T23:59:59"], ["late"], "SAT"),
        ([EARLY] * 23 + [""], ["early", "late"], "UNKNOWN"),
        ([EARLY] * 23 + ["about spring"], ["early", "late"], "UNKNOWN"),
        ([""] * 24, ["early", "late"], "UNKNOWN"),
        # One unreadable date: it cannot be told, whatever another row says.
        (["2001-03-10"] * 23 + ["2001-02-30"], ["early", "late"], "UNKNOWN"),
    ],
)
def test_the_days_of_24_rows(
    frozen: Lab, tmp_path: Path, days: list[str], left: list[str], verdict: str
) -> None:
    lab = dated(frozen, tmp_path / "lab", many("u-many", days, "2412"))
    record = records(lab.go())["net", "u-many"]
    assert (record["left_out"], record["verdict"]) == (left, verdict)
    reason = json.loads(record["derivation"]["payload"])["reason"]
    assert reason == ("no_date" if verdict == "UNKNOWN" else "")


def test_without_a_date_a_lab_claim_is_unknown_and_what_is_unavailable_stays_so(
    frozen: Lab, tmp_path: Path
) -> None:
    rows = raw("u-blank", slip(""), parcels("")) + raw("u-void", slip("", "zzvoid", "zzvoid"), parcels(""))
    found = records(dated(frozen, tmp_path / "lab", rows).go())
    for claim in ("net", "heaviest"):
        assert found[claim, "u-blank"]["verdict"] == "UNKNOWN"
        assert found[claim, "u-void"]["verdict"] == "UNAVAILABLE"
    assert found["heaviest", "u-blank"]["left_out"] == ["lab"]
    assert "data:no_date" in [item["id"] for item in found["heaviest", "u-blank"]["subclaims"]]


def test_an_evidence_record_is_held_against_the_days_of_its_rows(checked: Lab) -> None:
    with checked.open() as run:
        found = records(run)
    rules = compile_contract(checked.contract())
    for key in (("net", "u-early-last"), ("heaviest", "u-early-last")):
        check_held(found[key], rules)
        for forged in (["early"], [], None):
            made = {k: v for k, v in found[key].items() if k not in ("left_out", "digest")}
            made |= {} if forged is None else {"left_out": forged}
            if made.get("left_out") == found[key]["left_out"]:
                continue
            refused("evidence_inconsistent", check_held, seal_record(made), rules)


@pytest.mark.parametrize("where", ["golden", "control"])
def test_golden_units_and_controls_follow_the_days_too(checked: Lab, tmp_path: Path, where: str) -> None:
    lab = checked.copy(tmp_path / "lab")
    lab.go("build_audit_report")
    undated = control("undated", "net", raw("c", slip(""), parcels("")), Verdict.SAT)
    refused("not_qualified", lab.go, "qualify_investigation", controls=(*CONTROLS, undated))
    outside = raw("g-out", slip("2043-08-24"), parcels("2043-08-24"))
    adapters: Row = {}
    if where == "control":
        adapters["controls"] = (*CONTROLS, control("late day", "net", outside, Verdict.SAT))
    else:  # the golden file is pinned: its unit g-1 is given other days by the reader
        adapters["reader"] = Reader(
            lab.units(), turned("g-1", lambda values: values.update(day="2043-08-24"))
        )
    refused("rule_not_effective", lab.go, "qualify_investigation", **adapters)


# B6: the example in a run.


@pytest.mark.parametrize("side", ["reader", "second_reader"])
def test_raw_files_that_give_other_rows_than_the_cases(
    lab: Lab, capsys: pytest.CaptureFixture[str], side: str
) -> None:
    if side == "second_reader":
        lab.edit(lambda c: c["second_reader"]["command"].append(json.dumps({"turn": "ex-early-off"})))
    lab.record()
    lab.freeze()
    adapters = {}
    if side == "reader":
        turn = turned("ex-early-off", lambda values: values.update(net="4609.0"))
        adapters["reader"] = Reader(lab.units(), turn)
    lab.go("validate_population")
    with lab.open(**adapters) as run:
        error = refusal(lab, capsys, "worked_example_mismatch", lambda: pipeline.compare_readers(run))
    assert f"side {side}" in str(error) and "cases[1]" in str(error)
    other = "second_reader" if side == "reader" else "side reader"
    assert other not in str(error)
    assert "second" not in run.state.digests
    event = lab.ledger.events()[-1]
    assert event["inputs"]["example_file"] == lab.contract()["example"]["sha256"]


@pytest.mark.parametrize(
    "harm",
    [
        lambda rows: rows + raw("ex-nobody", slip(EARLY), parcels(EARLY)),  # a unit that no case names
        lambda rows: [row for row in rows if row["ref"] != "line 2" or row["unit_ref"] != "ex-early-off"],
        lambda rows: rows + raw("ex-early-off", slip(EARLY, "4609"), []),  # a row twice
    ],
)
def test_a_row_more_or_less_than_the_cases(lab: Lab, harm: Callable[[list[Row]], list[Row]]) -> None:
    rows = harm(json.loads(lab.cases_path.read_text(encoding="utf-8")))
    lab.cases_path.write_text(json.dumps(rows), encoding="utf-8")
    sha = file_sha256(lab.cases_path)

    def relist(example: Row) -> None:
        for item in example["cases"]:
            item["files"][0]["sha256"] = sha

    lab.rework(relist)
    lab.record()  # record and freeze do not decode the files
    lab.freeze()
    refused("worked_example_mismatch", lab.go, "compare_readers")


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("general.md", "document_changed"),
        ("early.txt", "document_changed"),
        ("example/example.json", "example_changed"),
        ("example/cases.json", "example_changed"),
    ],
)
def test_a_file_changed_after_the_freeze_stops_the_phases_that_read_it(
    frozen: Lab, checked: Lab, candidate: Lab, tmp_path: Path, name: str, code: str
) -> None:
    compare = frozen.copy(tmp_path / "compare")
    compare.go("validate_population")
    append(compare.folder / name)
    refused(code, compare.go, "compare_readers")

    qualify = checked.copy(tmp_path / "qualify")
    append(qualify.folder / name)
    qualify.go("build_audit_report")  # reads none of them
    refused(code, qualify.go, "qualify_investigation")

    attest = candidate.copy(tmp_path / "attest")
    append(attest.folder / name)
    refused(code, attest.attest)


def test_attestation_needs_the_record_of_the_example(lab: Lab) -> None:
    lab.record()
    sealed = pipeline._sealed(lab.contract())  # a freeze that no record stands behind
    lab.ledger = Ledger(lab.root / "investigations" / SLUG / "forged.jsonl")
    lab.write(sealed)
    pinned = {"contract": sealed["content_sha256"]}
    lab.event("freeze_contract", OPERATOR, "freeze version 1", outputs=pinned)
    refused("example_missing", lab.go, "check_population")


def stamp(lab: Lab) -> None:
    """Give a contract its content hash without a freeze, which would make an exploratory one frozen."""
    lab.edit(lambda c: c.update(content_sha256=contract_content_sha256(c)))


@pytest.mark.parametrize("claim", ["net", "heaviest"])
def test_qualification_decides_every_case(lab: Lab, claim: str) -> None:
    """An exploratory contract with an example does the same without the freeze."""
    lab.edit(lambda c: c.update(mode="exploratory"))
    if claim == "net":  # nothing has held the contract against the example
        wrong_constant(lab)
    stamp(lab)

    class Turned(Checker):
        def check(self, claim_id: str, unit_ref: str, rows: Row, contract: Row) -> Row:
            made = super().check(claim_id, unit_ref, rows, contract)
            return made | {"verdict": "UNKNOWN"} if unit_ref == "ex-top-fits" else made

    if claim == "heaviest":
        lab.checker = Turned()
    lab.go("build_audit_report")
    error = refused("worked_example_mismatch", lab.go, "qualify_investigation")
    assert ("cases[2]" if claim == "net" else "cases[7]") in str(error)
    assert lab.ledger.events()[-1]["inputs"]["example_file"] == lab.contract()["example"]["sha256"]
    assert_clean(SECRETS + CONTRACT_ONLY, str(error), ledgers=(lab.ledger.path,))


def test_the_cases_are_charged_and_attestation_does_not_run_them_again(
    candidate: Lab, tmp_path: Path
) -> None:
    lab = candidate.copy(tmp_path / "lab")
    lab.checker = Checker()
    turn = turned("ex-early-off", lambda values: values.update(net="1"))
    lab.attest(reader=Reader(lab.units(), turn))
    assert not [unit for unit in lab.checker.asked if unit.startswith("ex-")]


def add_cases(lab: Lab) -> None:
    """One more case of each claim, with the rows of another, before the example is recorded."""
    rows = json.loads(lab.cases_path.read_text(encoding="utf-8"))
    copies = {"ex-early-fits": "more-net", "ex-top-fits": "more-top"}
    rows += [row | {"unit_ref": copies[row["unit_ref"]]} for row in rows if row["unit_ref"] in copies]
    lab.cases_path.write_text(json.dumps(rows), encoding="utf-8")
    sha = file_sha256(lab.cases_path)

    def change(example: Row) -> None:
        for old, new in copies.items():
            example["cases"].append(case(example, old.removeprefix("ex-")) | {"id": new, "unit_ref": new})
        for item in example["cases"]:
            item["files"] = [item["files"][0] | {"sha256": sha}]

    lab.rework(change)


def test_the_cases_are_decided_and_charged_at_qualification(checked: Lab, lab: Lab, tmp_path: Path) -> None:
    add_cases(lab)
    lab.record()
    lab.freeze()
    spent = []
    for name, found in (("base", checked.copy(tmp_path / "base")), ("more", lab)):
        before = found.go("build_audit_report").state.counters["solver_calls"]
        found.checker = Checker()
        spent.append(found.go("qualify_investigation").state.counters["solver_calls"] - before)
        cases_asked = {unit for unit in found.checker.asked if unit.startswith(("ex-", "more-"))}
        assert {"ex-top-fits", "ex-top-off", "ex-top-void", "ex-top-weight-void"} <= cases_asked, name
    # One lab case is one call of the solver, and one linear case at least one more.
    assert spent[1] >= spent[0] + 2


# B7 and the honest whole.


def test_the_honest_whole_from_freeze_to_a_verified_kit(
    candidate: Lab, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lab = candidate.copy(tmp_path / "lab")
    lab.attest()
    with lab.open() as run:
        (lab.root / "publication").mkdir()
        lab.phase(run, "promote_publication")
        audit, manifest = asset(run, "audit"), asset(run, "attested")
    documents = lab.contract()["documents"]
    kept = ("id", "title", "sha256", "text_sha256", "from", "to")
    assert [{k: found[k] for k in kept} for found in audit["documents"]] == [
        {k: entry[k] for k in kept} for entry in documents
    ]
    example = audit["example"]
    assert (example["sha256"], example["cases"]) == (lab.contract()["example"]["sha256"], 11)
    assert (example["other_session"], example["refused"], example["no_near_miss"]) == (True, [], 0)
    assert_clean((AUTHOR.session_id, AUTHOR.agent_id), json.dumps(audit), json.dumps(manifest))

    kit = tmp_path / "kit"
    with lab.open("session-kit") as run:
        pipeline.export_kit(run, kit, workers=1)
    result = verify_replay_kit(kit, solver=run_solver, workers=1)
    assert result.verified == 6 + 2 and result.blocking is None and not result.unverified
    held = [path.name for path in kit.rglob("*") if path.is_file()]
    assert not [name for name in held if name.endswith((".md", ".txt", ".py")) or "example" in name]
    assert QUOTES["late"] in (kit / "contract.json").read_text(encoding="utf-8")
    capsys.readouterr()
    assert main(["replay", str(kit), "--workers", "1", "--json"]) == 0
    assert "worked example" in json.loads(capsys.readouterr().out)["data"]["unchecked_note"]


@pytest.mark.parametrize("claim", ["net", "heaviest"])
def test_a_kit_works_the_days_out_again(checked: Lab, tmp_path: Path, claim: str) -> None:
    lab = checked.copy(tmp_path / "lab")
    with lab.open() as run:
        lab.phase(run, "build_audit_report")
        audit = asset(run, "audit")
        packs = [run.store.get_pack(pack["sha256"]) for pack in asset(run, "evidence")["packs"]]

    def kit(name: str, audit_: Row, packs_: list[list[Row]]) -> Any:
        if name == "honest":
            with lab.open("session-kit") as current:
                pipeline.export_kit(current, tmp_path / name, workers=1)
        else:
            _build_replay_kit(
                tmp_path / name,
                contract=run.contract,
                audit=audit_,
                evidence=packs_,
                workers=1,
                guard=nullcontext,
            )
        return verify_replay_kit(tmp_path / name, solver=run_solver, workers=1)

    assert kit("honest", audit, packs).blocking is None

    def forge(record: Row) -> Row:
        if record["subject"]["ref"] != "u-early-last" or record["subject"]["grain"]["claim_id"] != claim:
            return record
        other = ["early"] if claim == "net" else ["lab"]
        return seal_record({k: v for k, v in record.items() if k != "digest"} | {"left_out": other})

    forged = [[forge(record) for record in pack] for pack in packs]
    assert forged != packs
    listed = copy.deepcopy(audit)
    for entry, old, new in zip(listed["packs"], packs, forged, strict=True):
        assert entry["sha256"] == sha256_hex(b"".join(canonical_json_bytes(r) + b"\n" for r in old))
        entry["sha256"] = sha256_hex(b"".join(canonical_json_bytes(r) + b"\n" for r in new))
    index = {"made_by": listed["made_by"], "packs": listed["packs"]}
    index["observations"] = listed["inputs"]["observations"]
    listed["inputs"]["evidence"] = digest_of(index)
    refused("evidence_inconsistent", kit, "forged", listed, forged)


def test_the_audit_counts_the_refused_freezes_and_names_their_places_only(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    honest = lab.contract()
    lab.edit(contract_only)
    lab.record()
    refused("worked_example_mismatch", lab.freeze)
    lab.write(honest)
    lab.record()  # the unchanged example, after the contract was corrected
    lab.freeze()
    found = asset(lab.go("build_audit_report"), "audit")["example"]["refused"]
    assert [item["code"] for item in found] == ["worked_example_mismatch"]
    assert "claims.net.readings.late.equations" in found[0]["detail"]
    assert_clean(SECRETS + CONTRACT_ONLY, json.dumps(found))


def test_an_exploratory_contract_without_an_example_can_not_be_promoted(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    lab.edit(lambda c: c.update(mode="exploratory", example={"none_because": "A first look."}))
    refused("contract_invalid", lab.freeze)  # frozen, it would need one
    stamp(lab)
    lab.ledger = Ledger(lab.root / "investigations" / SLUG / "exploratory.jsonl")
    lab.go("build_publication_candidate")
    refused("exploratory_not_promotable", lab.attest)
    assert not [event for event in lab.ledger.events() if event["phase"] == "record_example"]


def test_corrected_contract_accepts_the_original_example(lab: Lab) -> None:
    honest = lab.contract()
    wrong_constant(lab)
    lab.record()
    refused("worked_example_mismatch", lab.freeze)
    lab.write(honest)
    lab.record()
    lab.freeze()


def test_record_example_does_not_check_contract_quotes(lab: Lab) -> None:
    lab.edit(
        lambda c: c["claims"][0]["readings"][0]["cites"][0].update(quote="A sentence absent from the manual.")
    )
    lab.record()
    refused("citation_not_found", lab.freeze)


@pytest.mark.parametrize("content, code", [("{", "invalid_json"), ("{}", "schema_invalid")])
def test_record_example_refuses_a_broken_example(lab: Lab, content: str, code: str) -> None:
    lab.example_path.write_text(content, encoding="utf-8")
    refused(code, lab.record)


def test_author_cannot_start_a_later_phase(frozen: Lab, tmp_path: Path) -> None:
    lab = frozen.copy(tmp_path / "author")
    with lab.open(AUTHOR.session_id) as run:
        refused("same_session", lab.phase, run, "register_sources")


def test_refused_role_attempt_does_not_disqualify_author(lab: Lab) -> None:
    refused("role_not_allowed", lab.record, Actor("verifier", AUTHOR.agent_id, AUTHOR.session_id))
    lab.record()
    lab.freeze()


@pytest.mark.parametrize("change", ["missing", "zero", "same_session"])
def test_gate_requires_worked_example_facts(checked: Lab, tmp_path: Path, change: str) -> None:
    from bettong.audit import gate_failures

    lab = checked.copy(tmp_path / "gate")
    audit = asset(lab.go("build_audit_report"), "audit")
    if change == "missing":
        audit["example"] = {"sha256": audit["example"]["sha256"]}
    elif change == "zero":
        audit["example"]["cases"] = 0
    else:
        audit["example"]["other_session"] = False
    assert gate_failures(audit, lab.contract(), audit["claims"])


@pytest.mark.parametrize(
    "field, value", [("cases", 999), ("reviewers", ["invented reviewer note"]), ("no_near_miss", 99)]
)
def test_attestation_recomputes_facts_even_if_audit_and_asset_agree(
    candidate: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: Any
) -> None:
    lab = candidate.copy(tmp_path / "forged")
    original_load = pipeline._load

    def forged_load(run: Run, name: str) -> Any:
        result = original_load(run, name)
        if name in ("example", "audit"):
            result = copy.deepcopy(result)
            facts = result if name == "example" else result["example"]
            facts[field] = value
        return result

    # Replace both assets consistently, so merely rebuilding the audit from the asset cannot detect the forgery.
    monkeypatch.setattr(pipeline, "_load", forged_load)
    refused("audit_mismatch", lab.attest)


def test_attestation_rechecks_author_independence_after_candidate(candidate: Lab, tmp_path: Path) -> None:
    lab = candidate.copy(tmp_path / "late-author")
    lab.event("register_sources", Actor("operator", "other", AUTHOR.session_id))
    refused("same_session", lab.attest)


@pytest.mark.parametrize("phase", ["compare_readers", "qualify_investigation"])
def test_any_phase_mismatch_disqualifies_a_later_changed_example(lab: Lab, phase: str) -> None:
    lab.record()
    error = BettongError("case mismatch", code="worked_example_mismatch", next_action="Correct it.")
    lab.event(phase, OPERATOR, status="failed", error=error.to_dict(), inputs={"example_file": "1" * 64})
    lab.rework(lambda example: example["cases"].reverse())
    lab.record()
    refused("same_session", lab.freeze)


def test_failed_own_check_is_not_a_contract_mismatch(lab: Lab) -> None:
    original = lab.example()
    lab.rework(drop_case("early-fits"))
    refused("example_incomplete", lab.record)
    lab.rework(lambda example: example.update(original))
    lab.record()
    lab.freeze()


def test_refused_author_phase_attempt_does_not_poison_attestation(frozen: Lab, tmp_path: Path) -> None:
    lab = frozen.copy(tmp_path / "author-attempt")
    with lab.open(AUTHOR.session_id) as run:
        refused("same_session", lab.phase, run, "register_sources")
    lab.go("build_publication_candidate")
    lab.attest()


def test_undated_golden_unit_cannot_match_a_decisive_expected_verdict(checked: Lab, tmp_path: Path) -> None:
    lab = checked.copy(tmp_path / "undated-golden")
    lab.go("build_audit_report")
    reader = Reader(lab.units(), turned("g-1", lambda values: values.update(day="")))
    refused("not_qualified", lab.go, "qualify_investigation", reader=reader)


def test_interrupted_record_is_retryable_and_can_be_retried(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = pipeline.own_problems

    def interrupted(example: Row) -> Any:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "own_problems", interrupted)
        with pytest.raises(KeyboardInterrupt):
            lab.record()
    error = lab.ledger.events()[-1]["error"]
    assert (error["code"], error["retryable"]) == ("interrupted", True)
    assert pipeline.own_problems is original
    lab.record()
    lab.freeze()


def test_corrected_contract_promotes_after_original_example_is_rerecorded(lab: Lab) -> None:
    honest = lab.contract()
    wrong_constant(lab)
    lab.record()
    refused("worked_example_mismatch", lab.freeze)
    lab.write(honest)
    lab.record()
    lab.freeze()
    lab.go("build_publication_candidate")
    lab.attest()
    (lab.root / "publication").mkdir()
    with lab.open() as run:
        lab.phase(run, "promote_publication")
        assert run.store.get_pointer("latest") is not None


def test_real_example_promotion_resumes_after_publication_write_interrupt(
    candidate: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = candidate.copy(tmp_path / "resume")
    lab.attest()
    (lab.root / "publication").mkdir()
    original = pipeline.write_atomic

    def interrupted(path: Path, data: bytes) -> Any:
        if path.parent == lab.root / "publication":
            raise KeyboardInterrupt
        return original(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "write_atomic", interrupted)
        with lab.open() as run, pytest.raises(KeyboardInterrupt):
            lab.phase(run, "promote_publication")
    events = [event for event in lab.ledger.events() if event["phase"] == "promote_publication"]
    assert len([event for event in events if event["status"] == "ok"]) == 1
    with lab.open() as run:
        lab.phase(run, "promote_publication")
        assert run.store.get_pointer("latest") is not None
    promoted = [
        event
        for event in lab.ledger.events()
        if event["phase"] == "promote_publication" and event["status"] == "ok"
    ]
    assert {event["outputs"]["edition"] for event in promoted} == {events[0]["outputs"]["edition"]}
    assert list((lab.root / "publication").iterdir())


@pytest.mark.parametrize(
    "kind, code",
    [
        ("objection", "example_objection"),
        ("author", "same_session"),
        ("wrong_number", "worked_example_mismatch"),
        ("missing", "example_incomplete"),
    ],
)
def test_attestation_rejects_forged_freeze_with_a_record_hash(lab: Lab, kind: str, code: str) -> None:
    if kind == "objection":
        lab.rework(objection)
    elif kind == "author":
        lab.rework(lambda example: example["author"].update(session_id="different-author"))
    elif kind == "wrong_number":
        lab.rework(
            lambda example: case(example, "late-fits")["readings"]["late"]["equations"][0]["right"].update(
                high="150814/16"
            )
        )
    else:
        rows = json.loads(lab.cases_path.read_text(encoding="utf-8"))
        rows = [row for row in rows if row["unit_ref"] != "ex-early-fits"]
        lab.cases_path.write_text(json.dumps(rows), encoding="utf-8")
        sha = file_sha256(lab.cases_path)

        def remove_and_rehash(example: Row) -> None:
            drop_case("early-fits")(example)
            for item in example["cases"]:
                item["files"][0]["sha256"] = sha

        lab.rework(remove_and_rehash)
    lab.forge_record()
    record = lab.ledger.events()[-1]
    sealed = pipeline._sealed(lab.contract())
    lab.write(sealed)
    lab.event(
        "freeze_contract",
        OPERATOR,
        "freeze version 1",
        inputs={
            "example_event": record["hash"],
            "example": sealed["example"]["sha256"],
            "rules_digest": rules_digest(sealed),
        },
        outputs={"contract": sealed["content_sha256"]},
    )
    lab.go("build_publication_candidate")
    refused(code, lab.attest)
