"""A small synthetic lab for pipeline tests: adapters, controls, registry, and a Lab that opens runs.

Two sources hold three widgets: "feed" is downloaded through a stub, "archive" is a local file. Together they
give one SAT, one UNSAT and one UNAVAILABLE unit. widget-4 is expected but has no data, except in a publishable
lab, which also pins a golden file and has a formatter.

Every Lab's contract names second_program.py, copied beside it, as its second reader.
"""

import contextlib
import copy
import json
import os
import shutil
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from instances import example_facts

from bettong import ledger, pipeline
from bettong.canonical import sha256_hex
from bettong.contracts import contract_content_sha256
from bettong.errors import BettongError
from bettong.leanbridge import LeanBridge
from bettong.ledger import Actor, Ledger, RunState
from bettong.pipeline import Adapters, PhaseResult, Run
from bettong.regression import NegativeControl
from bettong.solver import SolverResult, Verdict
from bettong.testing import (
    EMPTY,
    FEASIBLE,
    INFEASIBLE,
    FakeSolver,
    StubResponse,
    StubTransport,
    claim_result,
    exploratory_contract,
    observations,
    unit_rows,
)

CASES = {"widget-1": FEASIBLE, "widget-2": INFEASIBLE, "widget-3": EMPTY}
UNITS = [*CASES, "widget-4"]
VERDICTS = {"widget-1": "SAT", "widget-2": "UNSAT", "widget-3": "UNAVAILABLE"}
SOURCES = {"feed": ("widget-1", "widget-2"), "archive": ("widget-3",)}
FEED_URL = "https://widgets.example/feed.json"
GOLDEN = {"golden-1": ("1", ("1",)), "golden-2": ("2", ("1",))}
SECOND = Path(__file__).with_name("second_program.py")
# For an exploratory lab whose reader changes or invents rows, which no other program could read the same way.
NO_SECOND = {"none_because": "This lab's reader makes its rows up, so no other program can read them."}
Rows = list[dict[str, Any]]


def pairs(units: Sequence[str], claim_id: str = "mean") -> list[tuple[str, str]]:
    """The expected pairs of one claim over units."""
    return [(claim_id, unit) for unit in units]


class Reader:
    """Reads a source file: a JSON object that maps each unit to its published mean and readings."""

    def expected_units(self, contract: dict[str, Any]) -> list[tuple[str, str]]:
        return pairs(UNITS)

    def decode(self, raw_path: Path, contract: dict[str, Any]) -> Any:
        for unit, case in json.loads(raw_path.read_text(encoding="utf-8")).items():
            yield from observations(*case, unit_ref=unit)


class Checker:
    """A correct checker for the rows of Reader. It skips readings without a value."""

    def check(self, claim_id: str, unit_ref: str, rows: Any, contract: dict[str, Any]) -> dict[str, Any]:
        readings = [row["values"]["reading"]["value"] for row in rows["readings"]]
        published = rows["published"][0]["values"]["mean"]["value"]
        values = [value for value in readings if value is not None]
        return dict(claim_result(published, values, unit_ref=unit_ref, claim_id=claim_id))


class Formatter:
    """Counts contradictions in the text, and draws one line of text per unit."""

    figure_name = "figure.svg"

    def derive_fields(self, rows: Iterable[dict[str, str]]) -> dict[str, str]:
        found = [row["verdict"] for row in rows]
        return {
            "result": f"{found.count('UNSAT')} of {len(found)} published means disagree",
            "figure_alt": "Verdicts",
        }

    def regenerate_figure(self, out_path: Path, rows: Iterable[dict[str, str]]) -> None:
        lines = "".join(f"<text>{row['unit_ref']} {row['verdict']}</text>" for row in rows)
        out_path.write_text(f"<svg>{lines}</svg>", encoding="utf-8")


def patched(base: type, **methods: Any) -> Any:
    """An instance of base with some methods replaced. Each replacement takes self first."""
    return type(base.__name__, (base,), methods)()


def reading(change: Callable[[Rows], Rows]) -> Any:
    """A reader that applies change to the observations of each file."""
    return patched(
        Reader, decode=lambda self, path, contract: change(list(Reader.decode(self, path, contract)))
    )


def claiming(change: Callable[[dict[str, Any]], dict[str, Any]]) -> Any:
    """A checker that merges change(result) into each correct result."""

    def check(self: Any, *args: Any) -> dict[str, Any]:
        result = Checker.check(self, *args)
        return {**result, **change(result)}

    return patched(Checker, check=check)


class Scripted(FakeSolver):
    """A FakeSolver that claims to be the contract's engine. The pipeline refuses the honest one."""

    def __call__(self, smtlib: str, timeout_seconds: float) -> SolverResult:
        return replace(super().__call__(smtlib, timeout_seconds), engine="z3")


def fake_solver() -> Scripted:
    """A solver that knows the right verdict of every case, and answers ERROR to any other payload."""
    claims = [claim_result(*case) for case in (CASES | GOLDEN).values()]
    return Scripted({claim["derivation"]["payload"]: Verdict(claim["verdict"]) for claim in claims})


def control(name: str, case: tuple[str | None, Sequence[str]], expected: Verdict) -> NegativeControl:
    """A control whose rows have the shape of Reader's."""
    return NegativeControl(name, "mean", "widget-1", unit_rows(observations(*case)), expected)


CONTROLS = (
    control("contradiction", INFEASIBLE, Verdict.UNSAT),
    control("consistent", FEASIBLE, Verdict.SAT),
)


def adapters(**changes: Any) -> Adapters:
    """The lab's adapters. changes replace fields."""
    defaults = {"reader": Reader(), "checker": Checker(), "solver": fake_solver(), "controls": CONTROLS}
    return Adapters(**{**defaults, **changes})


def registry(**endpoint_hosts: list[str]) -> dict[str, Any]:
    """A data-sources registry of SOURCES. endpoint_hosts replace the hosts of a source."""
    hosts = {"feed": ["widgets.example"], "archive": [], **endpoint_hosts}
    return {
        "schema": "bettong.data-sources/1",
        "sources": [
            {
                "id": source_id,
                "owner": "synthetic owner",
                "endpoint_hosts": names,
                "terms_url": "https://widgets.example/terms",
                "attribution": "Synthetic widgets",
                "credentials": {"type": "none", "ref": ""},
                "freshness": "static",
                "last_reviewed": {"actor": "agent-operator", "at": "2026-01-01T00:00:00Z"},
            }
            for source_id, names in hosts.items()
        ],
    }


def source_bytes(source_id: str) -> bytes:
    """The content of one of SOURCES."""
    return json.dumps({unit: CASES[unit] for unit in SOURCES[source_id]}).encode()


def write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def second_reader(folder: Path, *, timeout: int = 60, **options: Any) -> dict[str, Any]:
    """The contract's second_reader: a copy of second_program.py in folder, started with this interpreter.
    options are those the program takes (units, pairs, verdicts).
    """
    data = SECOND.read_bytes()
    (folder / "second.py").write_bytes(data)
    command = [sys.executable, "second.py"]
    command += [json.dumps(options)] if options else []
    files = [{"path": "second.py", "sha256": sha256_hex(data)}]
    return {"command": command, "files": files, "timeout_seconds": timeout}


MANUAL = "Every published number of a unit is worked out from the records of that unit.\n"
# The example of a sourced contract. It is no worked example: importing this module lets it pass the checks of one,
# also in the processes that tests start, so that the tests of everything else need none. test_freeze_example.py
# works a real example and meets the checks.
STAND_IN = {"file": "stand-in/example.json", "sha256": sha256_hex(b"{}")}
_has_example = pipeline._has_example
pipeline._has_example = lambda contract: contract["example"] != STAND_IN and _has_example(contract)

_worked_facts = pipeline._worked_facts


pipeline._worked_facts = lambda run: (
    example_facts(run.contract) if run.contract["example"] == STAND_IN else _worked_facts(run)
)


# The synthetic labs exercise several checker implementations, including replacements that fail on purpose.
CHECKERS = [
    {"path": name, "sha256": sha256_hex(Path(__file__).with_name(name).read_bytes())}
    for name in (
        "lab.py",
        "test_declared.py",
        "test_tables.py",
        "test_pairs.py",
        "test_evidence_packs.py",
        "test_streaming.py",
        "test_lab_cli.py",
        "test_pipeline_population.py",
    )
]


def sourced(folder: Path, contract: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a draft contract with what a freeze needs beside its rule: a manual written to folder, a
    quote of it on every reading and lab claim, which are undated, and STAND_IN for the worked example.
    """
    for name in ("manual.pdf", "manual.txt"):
        (folder / name).write_text(MANUAL, encoding="utf-8")
    (folder / STAND_IN["file"]).parent.mkdir(exist_ok=True)  # "check" takes a *.json beside it for a contract
    (folder / STAND_IN["file"]).write_bytes(b"{}")
    sha256 = sha256_hex(MANUAL.encode("utf-8"))
    manual = {"id": "manual", "title": "Lab manual", "file": "manual.pdf", "sha256": sha256}
    manual |= {"text": "manual.txt", "text_sha256": sha256, "from": "2000-01-01", "to": "2999-12-31"}
    made = copy.deepcopy(contract) | {"documents": [manual], "example": dict(STAND_IN)}
    cite = {"document": "manual", "quote": " ".join(MANUAL.split()[:8]), "place": "1"}
    for claim in made["claims"]:
        if claim["check"] == "lab" and claim.get("checker_files", [{}])[0].get("sha256") in (None, "0" * 64):
            claim["checker_files"] = copy.deepcopy(CHECKERS)
        claim.setdefault("undated_because", "the lab's records carry no date")
        for part in claim.get("readings", [claim]):
            part.setdefault("cites", [dict(cite)])
    return made


def sealed(folder: Path, **changes: Any) -> dict[str, Any]:
    """Return sourced(folder, exploratory_contract(**changes)) as a freeze seals it: in frozen mode unless changes
    set mode, and stamped.
    """
    made = sourced(folder, exploratory_contract(**{"mode": "frozen", **changes}))
    return {**made, "content_sha256": contract_content_sha256(made)}


class Lab:
    """One investigation in a folder: contract, registry, a local source file, ledger and data root.

    The contract is exploratory_contract(**changes), frozen in place and in the ledger unless freeze is False.
    Unless changes give second_reader, it is second_reader(root, **second).
    """

    def __init__(
        self, root: Path, *, freeze: bool = True, second: Mapping[str, Any] | None = None, **changes: Any
    ) -> None:
        self._place(root)
        self.publication_dir.mkdir()
        self.adapters: dict[str, Any] = {}  # what replaces the default adapters in every run
        changes.setdefault("second_reader", second_reader(root, **(second or {})))
        write_json(self.contract_path, sourced(root, exploratory_contract(**changes)))
        write_json(self.registry_path, registry())
        self.archive_path.write_bytes(source_bytes("archive"))
        if freeze:
            self.freeze()

    def _place(self, root: Path) -> None:
        self.root = root
        self.contract_path = root / "contract.json"
        self.registry_path = root / "data-sources.json"
        self.archive_path = root / "archive.json"
        self.golden_path = root / "golden.json"
        self.data_root = root / "data"
        self.publication_dir = root / "publication"
        self.ledger = Ledger(root / "ledger.jsonl")
        self.requests: list[dict[str, Any]] = [
            {"source_id": "feed", "url": FEED_URL},
            {"source_id": "archive", "path": str(self.archive_path)},
        ]

    def copy(self, root: Path) -> "Lab":
        """This lab with everything it has done so far, in a new folder."""
        shutil.copytree(self.root, root)
        twin = copy.copy(self)
        twin._place(root)
        twin.adapters = dict(self.adapters)
        return twin

    def freeze(self, role: str = "operator") -> PhaseResult:
        actor = Actor(role, f"agent-{role}", "session-freeze")
        return pipeline.freeze_contract(self.contract_path, ledger=self.ledger, actor=actor)

    def open(self, session: str = "session-1", *, role: str = "operator", **changes: Any) -> Run:
        """Open a run in the given session. changes replace adapters. Use it in a with statement."""
        return Run.open(
            self.contract_path,
            data_root=self.data_root,
            ledger_path=self.ledger.path,
            actor=Actor(role, f"agent-{role}", session),
            adapters=adapters(**{**self.adapters, **changes}),
            git_revision="synthetic-revision",
        )

    def phase(self, run: Run, name: str, **options: Any) -> PhaseResult:
        """Run one phase with the lab's inputs. options replace its keyword arguments."""
        arguments: dict[str, tuple[Any, ...]] = {
            "register_sources": (self.registry_path,),
            "acquire_sources": (self.requests,),
        }
        defaults: dict[str, dict[str, Any]] = {
            "acquire_sources": {"transport": StubTransport(StubResponse(source_bytes("feed")))},
            "build_audit_report": {"window": "synthetic window"},
            "qualify_investigation": {"golden_path": self.golden_path},
            "attest_publication": {"golden_path": self.golden_path},
            "promote_publication": {"publication_dir": self.publication_dir},
            "open_correction": {"reason": "synthetic reason"},
        }
        if name == "review_contradictions" and not options:
            requested = asset(run, "review") if "review" in run.state.digests else []
            # This helper models a separate test session. The production phase always needs explicit rulings.
            findings = self.root / "test-findings.json"
            findings.write_text(
                json.dumps(
                    [
                        {
                            "entry": item["entry"],
                            "finding": "rule-holds",
                            "because": "The synthetic test manual supports this reading.",
                            "cites": [
                                {"document": "manual", "place": "1", "quote": " ".join(MANUAL.split()[:8])}
                            ],
                        }
                        for item in requested
                    ]
                )
            )
            return pipeline.review_contradictions(run, findings)
        phase = getattr(pipeline, name)
        return phase(run, *arguments.get(name, ()), **{**defaults.get(name, {}), **options})

    def advance(self, run: Run, last: str) -> PhaseResult:
        """Run every phase after the one in the state, up to and including last. Returns the last result."""
        order = list(pipeline.PHASES)
        done = order.index(run.state.phase) if run.state.phase in order else 0
        for name in order[done + 1 : order.index(last) + 1]:
            if (
                run.contract["mode"] == "exploratory"
                and last == "build_publication_candidate"
                and name == "qualify_investigation"
            ):
                continue
            if name == "review_contradictions":
                if run.contract["mode"] == "exploratory" or not asset(run, "review"):
                    result = PhaseResult(name, {}, {})
                    continue
                original = run.actor
                try:
                    run.actor = Actor("falsifier", "test-reviewer", "session-review")
                    result = self.phase(run, name)
                finally:
                    run.actor = original
            else:
                result = self.phase(run, name)
        return result

    def reach(self, last: str, **changes: Any) -> None:
        """Run the phases left up to last: a verifier's session attests, session-1 does the rest."""
        order = list(pipeline.PHASES)
        for stop in ("build_publication_candidate", "attest_publication", "promote_publication"):
            stop = min(stop, last, key=order.index)
            with self.open(**(VERIFIER if stop == "attest_publication" else {}), **changes) as run:
                if run.state.phase not in order[order.index(stop) :]:
                    self.advance(run, stop)
            if stop == last:
                return


VERIFIER = {"session": "session-verifier", "role": "verifier"}


def golden_regression(second: str = "UNSAT") -> dict[str, Any]:
    """The contract's regression section for GOLDEN, expecting SAT of golden-1 and second of golden-2."""
    sha256 = sha256_hex(json.dumps(GOLDEN).encode())
    expected = {"mean": {"golden-1": "SAT", "golden-2": second}}
    return {"golden_ref": "golden.json", "golden_sha256": sha256, "expected": expected}


def publishable(root: Path, **changes: Any) -> Lab:
    """A frozen Lab that can be promoted: every unit has data, a golden file is pinned, a formatter is set."""
    changes = {"regression": golden_regression(), "second": {"units": list(CASES)}, **changes}
    lab = Lab(root, **changes)
    write_json(lab.golden_path, GOLDEN)
    reader = patched(Reader, expected_units=lambda self, contract: pairs(list(CASES)))
    lab.adapters = {"reader": reader, "formatter": Formatter()}
    return lab


# The fake re-decider: a script that answers the unit named on its stdin, from a JSON file of answers that a test can
# rewrite between phases. "HANG" makes it sleep past the contract's timeout. Other units get UNAVAILABLE.
REDECIDER = """\
import json, sys, time
from pathlib import Path

answers = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
answer = answers.get(sys.stdin.read().strip(), "UNAVAILABLE")
if answer == "HANG":
    time.sleep(60)
print(answer)
"""
DECIDED = {
    "widget-1": "SAT",
    "widget-2": "UNSAT",
    "widget-3": "UNAVAILABLE",
    "golden-1": "SAT",
    "golden-2": "UNSAT",
}


class UnitLean:
    """The LeanAdapter of the fake re-decider. It sends the claim's unit, and records every claim it was given."""

    def __init__(self) -> None:
        self.claims: list[dict[str, Any]] = []

    def serialize(self, claim: Mapping[str, Any]) -> str:
        self.claims.append(copy.deepcopy(dict(claim)))
        return claim["unit_ref"]

    def parse(self, stdout: str) -> Verdict:
        return Verdict(stdout.strip())


def answer(root: Path, answers: Mapping[str, str]) -> None:
    """Change what the fake re-decider in root answers from now on."""
    (root / "answers.json").write_text(json.dumps(dict(answers)), encoding="utf-8")


def write_redecider(root: Path, answers: Mapping[str, str] = DECIDED) -> list[str]:
    """Write the fake re-decider in root, answering from answers, and return its command. The command's binary is a
    shell wrapper, so deleting it makes the re-decider missing (redecider_missing), as a lab's binary would be.
    """
    body, binary = root / "redecider.py", root / "redecider"
    body.write_text(REDECIDER, encoding="utf-8")
    binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{body}" "$@"\n', encoding="utf-8")
    binary.chmod(0o755)
    answer(root, answers)
    return [str(binary), str(root / "answers.json")]


def independent(command: Sequence[str], timeout: float = 10, **fields: Any) -> dict[str, Any]:
    """The contract's solver with engine lean: command, pinned by the hash of its program."""
    program = Path(shutil.which(command[0]) or command[0])
    pinned = {"required": True, "engine": "lean", "command": list(command), "timeout_seconds": timeout}
    pinned["command_sha256"] = sha256_hex(program.read_bytes()) if program.is_file() else "0" * 64
    return {**exploratory_contract()["solver"], "independent": {**pinned, **fields}}


def lean_lab(root: Path, *, timeout: float = 10, **changes: Any) -> Lab:
    """publishable, whose contract needs the fake re-decider of write_redecider. The lab's lean adapter is a
    LeanBridge for that command, with a UnitLean that records what it is given.
    """
    command = write_redecider(root)
    lab = publishable(root, solver=independent(command, timeout), **changes)
    lab.adapters["lean"] = LeanBridge(command, timeout, UnitLean())
    return lab


OTHER_CLAIM = "other"


def two_claims(root: Path, *, other_unit: str = "widget-2", examined: bool = True) -> Lab:
    """A frozen, publishable lab with two claims: OTHER_CLAIM on other_unit, and "mean" on the other two units.

    With examined False, the reader never yields other_unit, so OTHER_CLAIM has no evidence record. With other_unit
    "widget-3", which has no readings, OTHER_CLAIM has one record and it is UNAVAILABLE.
    """
    (mean,) = exploratory_contract()["claims"]
    claims = [mean, {**mean, "id": OTHER_CLAIM, "description": "The same check, of one unit."}]
    regression = golden_regression()
    regression["expected"] = {name: regression["expected"]["mean"] for name in ("mean", OTHER_CLAIM)}
    promotion = {"min_coverage": "1/2", "max_inconclusive": 1}
    expected = [*pairs([unit for unit in CASES if unit != other_unit]), (OTHER_CLAIM, other_unit)]
    second = {"pairs": expected, "skip": [] if examined else [other_unit]}
    lab = Lab(root, claims=claims, regression=regression, promotion=promotion, second=second)
    write_json(lab.golden_path, GOLDEN)

    def decode(self: Any, path: Path, contract: dict[str, Any]) -> Any:
        for item in Reader.decode(self, path, contract):
            if examined or item["unit_ref"] != other_unit:
                yield item

    reader = patched(Reader, decode=decode, expected_units=lambda self, contract: expected)
    lab.adapters = {"reader": reader, "formatter": Formatter()}
    return lab


def refused(code: str, call: Callable[..., Any], *args: Any, **options: Any) -> BettongError:
    """Return the error of a call that must fail with code."""
    with pytest.raises(BettongError) as caught:
        call(*args, **options)
    assert caught.value.code == code, caught.value
    return caught.value


def raising(error: BaseException) -> Callable[..., Any]:
    """A function that raises error, whatever its arguments."""

    def fail(*_args: Any, **_options: Any) -> Any:
        raise error

    return fail


@contextlib.contextmanager
def remembered_events() -> Iterator[None]:
    """Let the ledger check each distinct event against its schema once. It reads all of them at every step."""
    check, seen = ledger.validate_instance, set()

    def once(kind: str, instance: Any) -> None:
        key = (kind, repr(instance))
        if key not in seen:
            check(kind, instance)
            seen.add(key)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ledger, "validate_instance", once)
        yield


@contextlib.contextmanager
def amiss(lab: "Lab", **options: Any) -> Iterator[None]:
    """While in the block, the second reader of lab (made with second={"more": ...}) takes these options too."""
    (option,) = json.loads(lab.contract_path.read_text(encoding="utf-8"))["second_reader"]["command"][2:]
    path = Path(json.loads(option)["more"])
    write_json(path, options)
    try:
        yield
    finally:
        path.unlink()


def budgets(**changes: int) -> dict[str, int]:
    return {**exploratory_contract()["budgets"], **changes}


def saved(run: Run) -> dict[str, Any]:
    """The state file of a run, open or closed."""
    return json.loads(run.state_path.read_text(encoding="utf-8"))


def asset(run: Run, name: str) -> Any:
    return run.store.get_asset(run.state.digests[name])


def stored_rows(run: Run) -> Rows:
    """The rows in the packs of the asset observations, with their values by field."""
    fields = {table["id"]: [item["id"] for item in table["fields"]] for table in run.contract["tables"]}
    return [
        {
            "unit_ref": unit,
            "table": table,
            "source_sha256": source,
            "ref": ref,
            "values": dict(zip(fields[table], values, strict=True)),
        }
        for pack in asset(run, "observations")["packs"]
        for unit, table, source, ref, values in run.store.get_pack(pack["sha256"])
    ]


def missing_pairs(run: Run) -> list[list[str]]:
    """The pairs that the asset units says have no data."""
    lines = (line for digest in asset(run, "units")["packs"] for line in run.store.get_pack(digest))
    return [[claim_id, unit] for claim_id, unit, present in lines if not present]


def records(run: Run) -> list[dict[str, Any]]:
    """The evidence records in the state, in the order of their packs."""
    return [
        record for pack in asset(run, "evidence")["packs"] for record in run.store.get_pack(pack["sha256"])
    ]


def evidence_packs(run: Run) -> list[list[dict[str, Any]]]:
    """The packs of records in the state."""
    return [run.store.get_pack(pack["sha256"]) for pack in asset(run, "evidence")["packs"]]


def evidence(run: Run) -> dict[str, dict[str, Any]]:
    """The evidence records in the state, by unit."""
    return {record["subject"]["ref"]: record for record in records(run)}


class Killed(BaseException):
    """Stands in for the death of the process."""


def kill_at(patch: pytest.MonkeyPatch, owner: Any, name: str, after: int = 0) -> None:
    """Die at a call of owner.name, the first unless after says how many go through.

    After that no event, state or file replacement is written.
    """
    original, calls = getattr(owner, name), iter(range(after))

    def die(*_args: Any, **_options: Any) -> None:
        for target, method in ((Ledger, "append"), (RunState, "save"), (os, "replace")):
            patch.setattr(target, method, die)
        raise Killed

    def count(*args: Any, **options: Any) -> Any:
        return die() if next(calls, None) is None else original(*args, **options)

    patch.setattr(owner, name, count)


class Clock:
    """Stands in for time.monotonic; only the test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def slow(self, seconds: float, call: Callable[..., Any]) -> Callable[..., Any]:
        """call, but each time it takes that long."""

        def wait(*args: Any, **options: Any) -> Any:
            self.now += seconds
            return call(*args, **options)

        return wait
