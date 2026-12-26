"""The worked example in the pipeline, with the real one of examples/synthetic-widgets, and dates in a run."""

import hashlib
import importlib.util
import json
import shutil
import sys
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from lab import Lab, refused, second_reader
from test_tables import CLAIMS, DAYS, HOURS, LINEAR, Study, U, day, hour, pairs

from bettong import pipeline
from bettong.canonical import file_sha256, seal_record
from bettong.cli import main
from bettong.documents import compile_contract
from bettong.evidence import check_held, replay_evidence
from bettong.example import expand_example
from bettong.ledger import Actor, Ledger
from bettong.replaykit import verify_replay_kit
from bettong.testing import (
    SyntheticCase,
    claim_result,
    exploratory_contract,
    observations,
    run_synthetic,
    unit_rows,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "synthetic-widgets"
_spec = importlib.util.spec_from_file_location("widgets_lab", EXAMPLE / "lab.py")
assert _spec is not None and _spec.loader is not None
widgets = importlib.util.module_from_spec(_spec)
with pytest.MonkeyPatch.context() as patch:
    patch.setattr(sys, "dont_write_bytecode", True)
    _spec.loader.exec_module(widgets)

AUTHOR = Actor("scaffolder", "widgets-author", "author-session")
OPERATOR = Actor("operator", "widgets-operator", "operator-session")


class Project:
    """A copy of the synthetic example's manual, worked example and contract, not frozen yet."""

    def __init__(self, root: Path) -> None:
        self.folder = root / "contracts"
        shutil.copytree(EXAMPLE / "example", self.folder / "example")
        for name in ("manual.md", "manual.txt", "second_reader.py"):
            shutil.copy(EXAMPLE / name, self.folder / name)
        self.path = self.folder / "contract.json"
        self.example = self.folder / "example" / "example.json"
        self.ledger = Ledger(root / "ledger.jsonl")
        self.draft = widgets.contract()
        self.write()

    def write(self) -> None:
        self.path.write_text(json.dumps(self.draft), encoding="utf-8")

    def rework(self, change: Callable[[dict[str, Any]], object]) -> None:
        """Change the example, and list its new hash in the contract."""
        example = expand_example(json.loads(self.example.read_text(encoding="utf-8")))
        change(example)
        self.example.write_text(json.dumps(example), encoding="utf-8")
        self.draft["example"]["sha256"] = file_sha256(self.example)
        self.write()

    def record(self, actor: Actor = AUTHOR) -> Any:
        return pipeline.record_example(self.path, self.example, ledger=self.ledger, actor=actor)

    def author(self, session: str) -> Actor:
        """Put another author on the example."""
        self.rework(lambda e: e["author"].update(session_id=session))
        return Actor("scaffolder", AUTHOR.agent_id, session)

    def freeze(self, actor: Actor = OPERATOR) -> Any:
        return pipeline.freeze_contract(self.path, ledger=self.ledger, actor=actor)


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project(tmp_path)


def _case(example: dict[str, Any], id: str) -> dict[str, Any]:
    return next(case for case in example["cases"] if case["id"] == id)


def test_the_real_example_is_recorded_and_the_freeze_names_it(project: Project) -> None:
    recorded = project.record()
    frozen = project.freeze()
    assert frozen.data["example_event"] == 1
    first, second = project.ledger.events()
    assert (first["phase"], first["outputs"]) == ("record_example", recorded.outputs)
    assert second["inputs"]["example"] == recorded.outputs["example"]
    assert second["inputs"]["rules_digest"] == recorded.outputs["rules_digest"]
    assert second["inputs"]["example_event"] == first["hash"]


def test_a_freeze_without_a_recorded_example_and_one_recorded_for_another_rule(project: Project) -> None:
    refused("example_missing", project.freeze)
    project.record()
    project.draft["claims"][1]["readings"][0]["cites"][0]["quote"] = project.draft["claims"][0]["cites"][0][
        "quote"
    ]
    project.write()
    refused("example_missing", project.freeze)


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("manual.txt", "document_changed"),
        ("manual.md", "document_changed"),
        ("example/cases.csv", "example_changed"),
    ],
)
def test_a_changed_file_stops_the_freeze(project: Project, name: str, code: str) -> None:
    project.record()
    with (project.folder / name).open("a", encoding="utf-8") as handle:
        handle.write("more\n")
    refused(code, project.freeze)


def test_a_quote_that_is_not_in_the_manual_stops_the_freeze(project: Project) -> None:
    project.draft["claims"][0]["cites"][0]["quote"] = "these words are not in the manual at all"
    project.write()
    refused("citation_not_found", project.freeze)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda c: c.update(documents=[]), "contract_invalid"),
        (lambda c: c.update(example={"none_because": "no time"}), "contract_invalid"),
        (lambda c: c["claims"][0].pop("cites"), "citation_not_found"),
        (lambda c: c["claims"][0].pop("undated_because"), "contract_invalid"),
    ],
)
def test_what_a_contract_that_can_be_promoted_must_hold(project: Project, change: Any, code: str) -> None:
    change(project.draft)
    project.write()
    refused(code, project.freeze)


@pytest.mark.parametrize(
    ("actor", "code"),
    [
        (Actor("operator", "widgets-author", "author-session"), "same_session"),
        (Actor("verifier", "widgets-author", "author-session"), "role_not_allowed"),
        (Actor("scaffolder", "widgets-author", "another-session"), "role_not_allowed"),
    ],
)
def test_who_may_not_record_an_example(project: Project, actor: Actor, code: str) -> None:
    refused(code, project.record, actor)
    assert project.ledger.events()[-1]["status"] == "failed"


def test_record_checks_the_authors_own_work_and_the_ledger_holds_no_detail(project: Project) -> None:
    project.rework(lambda e: _case(e, "mean-fits").update(verdict="UNSAT"))
    error = refused("worked_example_mismatch", project.record)
    assert "verdict" in str(error)
    assert project.ledger.events()[-1]["error"]["message"] == (
        "the example was not recorded: worked_example_mismatch"
    )
    project.rework(lambda e: e["cases"].remove(_case(e, "mean-fits")))
    refused("example_incomplete", project.record)
    outside = project.folder.parent / "example.json"
    shutil.copy(project.example, outside)
    refused(
        "example_outside", pipeline.record_example, project.path, outside, ledger=project.ledger, actor=AUTHOR
    )


def test_the_author_may_not_freeze(project: Project) -> None:
    project.record()
    refused("same_session", project.freeze, Actor("operator", "widgets-operator", AUTHOR.session_id))


def test_a_mismatch_needs_another_author_and_the_audit_counts_the_refusal(project: Project) -> None:
    honest = deepcopy(project.draft)
    right = project.draft["claims"][1]["readings"][0]["equations"][1]["right"]
    right[0] = {"sum": "reading.reading"}
    project.write()
    project.record()
    error = refused("worked_example_mismatch", project.freeze)
    assert "claims.mean.readings.as-published.equations" in str(error)
    assert project.ledger.events()[-1]["error"]["code"] == "worked_example_mismatch"
    project.rework(lambda e: e["cases"].reverse())  # another hash from the session that was told the places
    project.record()
    refused("same_session", project.freeze)
    project.record(project.author("second-author"))
    refused("worked_example_mismatch", project.freeze)  # the gate on sessions is passed
    project.draft = honest | {"example": project.draft["example"]}
    project.write()
    project.record(Actor("scaffolder", AUTHOR.agent_id, "second-author"))
    project.freeze()
    refusals = [e for e in project.ledger.events() if e["error"] and e["phase"] == "freeze_contract"]
    assert [e["error"]["code"] for e in refusals] == [
        "worked_example_mismatch",
        "same_session",
        "worked_example_mismatch",
    ]


def test_an_objection_stops_the_freeze(project: Project) -> None:
    objection = {"document": "manual", "place": "rule 1", "text": "something no table can say"}
    project.rework(lambda e: e.update(objections=[objection]))
    project.record()
    refused("example_objection", project.freeze)


class Run:
    """The phases of the synthetic example, over a frozen project."""

    def __init__(self, project: Project, **adapters: Any) -> None:
        self.lab = Lab.__new__(Lab)
        self.lab._place(project.folder.parent)
        self.lab.contract_path = project.path
        self.lab.ledger = project.ledger
        self.lab.adapters = dict(adapters)
        root = project.folder.parent
        (root / "data-sources.json").write_text(json.dumps(widgets.registry()), encoding="utf-8")
        self.lab.requests = [{"source_id": widgets.SOURCE_ID, "path": str(widgets.SOURCE)}]

    def until(self, last: str, run: Any) -> dict[str, Any]:
        steps: dict[str, dict[str, Any]] = {
            "register_sources": {"registry_path": self.lab.registry_path},
            "acquire_sources": {"requests": self.lab.requests},
            "decode_population": {},
            "validate_population": {},
            "compare_readers": {},
            "check_population": {},
            "build_audit_report": {"window": "synthetic window"},
            "qualify_investigation": {"golden_path": widgets.GOLDEN},
        }
        done = {}
        for name, options in steps.items():
            done[name] = getattr(pipeline, name)(run, **options)
            if name == last:
                break
        return done

    def open(self) -> Any:
        adapters = widgets.adapters()
        return pipeline.Run.open(
            self.lab.contract_path,
            data_root=self.lab.data_root,
            ledger_path=self.lab.ledger.path,
            actor=OPERATOR,
            adapters=pipeline.Adapters(
                **{
                    "reader": adapters.reader,
                    "checker": adapters.checker,
                    "formatter": adapters.formatter,
                    "controls": adapters.controls,
                    **self.lab.adapters,
                }
            ),
            git_revision="synthetic",
        )


def test_the_readers_must_read_the_cases_rows(project: Project) -> None:
    class Drops(widgets.Reader):  # type: ignore[name-defined,misc]
        def decode(self, raw_path: Path, contract: dict[str, Any]) -> Any:
            return (row for row in super().decode(raw_path, contract) if row["ref"] != "line 3")

    project.record()
    project.freeze()
    steps = Run(project, reader=Drops())
    with steps.open() as run:
        error = refused("worked_example_mismatch", steps.until, "compare_readers", run)
    assert "side reader: rows" in str(error) and "side second_reader" not in str(error)


def test_each_verdict_of_the_cases_is_checked_at_qualification_and_the_audit_tells_of_the_example(
    project: Project,
) -> None:
    class Agrees(widgets.Checker):  # type: ignore[name-defined,misc]
        def check(self, claim_id: str, unit_ref: str, rows: Any, contract: Any) -> Any:
            claim = super().check(claim_id, unit_ref, rows, contract)
            return claim | {"verdict": "SAT"} if unit_ref == "ex-max-off" else claim

    project.draft["claims"][0]["checker_files"] = [
        {"path": Path(__file__).name, "sha256": file_sha256(Path(__file__))}
    ]
    project.write()
    project.record()
    project.freeze()
    steps = Run(project, checker=Agrees(), replay=None)
    with steps.open() as run:
        done = steps.until("build_audit_report", run)
        audit = run.store.get_asset(done["build_audit_report"].outputs["audit"])
        assert audit["example"]["cases"] == 12 and audit["example"]["refused"] == []
        assert audit["example"]["other_session"] is True
        assert [entry["id"] for entry in audit["documents"]] == ["manual"]
        assert "session" not in json.dumps([audit["documents"], audit["example"]]).replace(
            "other_session", ""
        )
        refused("worked_example_mismatch", pipeline.qualify_investigation, run, golden_path=widgets.GOLDEN)


# Dates.

MANUAL = {"title": "Manual", "sha256": "0" * 64, "text_sha256": "0" * 64}


def _document(name: str, start: str, end: str) -> dict[str, Any]:
    return MANUAL | {"id": name, "file": f"{name}.pdf", "text": f"{name}.txt", "from": start, "to": end}


def _cite(name: str) -> list[dict[str, str]]:
    return [{"document": name, "quote": "A widget is what its readings say.", "place": "1"}]


def _dated_case(written: str) -> SyntheticCase:
    contract_ = exploratory_contract()
    contract_["documents"] = [_document("now", "2020-01-01", "2020-12-31")]
    contract_["tables"][0]["fields"].append({"id": "day", "kind": "text", "meaning": "day", "missing": [""]})
    contract_["tables"][0]["date_field"] = "day"
    contract_["tables"][1]["undated_because"] = "readings carry no date"
    contract_["claims"][0]["cites"] = _cite("now")
    rows = unit_rows(observations("2", ["1", "3"]))
    rows["published"][0]["values"]["day"] = written
    return SyntheticCase(contract_, "mean", "widget-1", rows)


class Says:
    def check(self, claim_id: str, unit_ref: str, rows: Any, contract: Any) -> Any:
        return claim_result("2", ["1", "3"], unit_ref=unit_ref, claim_id=claim_id)


@pytest.mark.parametrize(
    ("written", "verdict"), [("2020-06-01", "SAT"), ("sometime", "UNKNOWN"), ("", "UNKNOWN")]
)
def test_a_synthetic_lab_case_follows_the_dates(written: str, verdict: str) -> None:
    assert run_synthetic(Says(), cases={"one": _dated_case(written)})["one"] == verdict


def test_a_synthetic_case_no_reading_applies_to_is_refused() -> None:
    refused("rule_not_effective", run_synthetic, Says(), cases={"one": _dated_case("2019-06-01")})


def _dated(root: Path, written: str, claim: dict[str, Any], **options: Any) -> Study:
    second = second_reader(root, pairs=pairs(U, claims=(claim["id"],)), **options)
    return Study(
        root, [day(note=written), hour()], tables=[DAYS, HOURS], claims=[claim], second_reader=second
    )


def _dated_study(root: Path, written: str) -> Study:
    study = _dated(root, written, LINEAR)
    made = study.contract
    made["documents"].append(dict(made["documents"][0], id="old", file="old.pdf", text="old.txt"))
    for name in ("old.pdf", "old.txt"):
        shutil.copy(root / "manual.txt", root / name)
    made["documents"][0].update({"from": "2020-01-01", "to": "2020-12-31"})
    made["documents"][1].update({"from": "2010-01-01", "to": "2010-12-31"})
    (claim,) = made["claims"]
    claim.pop("undated_because")
    (first,) = claim["readings"]
    claim["readings"].append(deepcopy(first) | {"id": "before"})
    claim["readings"][1]["uses"]["days.mean"] = {"radius": {"constant": "1"}}
    claim["readings"][1]["cites"][0]["document"] = "old"
    made["tables"][0]["date_field"] = "note"
    made["tables"][1]["undated_because"] = "hours carry no date"
    study.contract_path.write_text(json.dumps(made), encoding="utf-8")
    pipeline.freeze_contract(study.contract_path, ledger=Ledger(study.ledger), actor=OPERATOR)
    return study


@pytest.mark.parametrize(
    ("written", "left", "verdict"),
    [
        ("2020-03-01", ["before"], "SAT"),
        ("20100301", ["all"], "SAT"),
        ("MARKnote", ["all", "before"], "UNKNOWN"),
    ],
)
def test_a_record_names_the_readings_left_out_and_a_kit_works_that_out_again(
    tmp_path: Path, written: str, left: list[str], verdict: str
) -> None:
    study = _dated_study(tmp_path, written).go("build_audit_report")
    (record,) = study.records().values()
    assert (record["left_out"], record["verdict"]) == (left, verdict)
    reason = json.loads(record["derivation"]["payload"])["reason"]
    assert reason == ("no_date" if verdict == "UNKNOWN" else "")
    contract_ = json.loads(study.contract_path.read_text(encoding="utf-8"))
    rules = compile_contract(contract_)
    check_held(record, rules)
    for other in ([], None):
        forged = {key: value for key, value in record.items() if key not in ("left_out", "digest")}
        forged = seal_record(forged if other is None else forged | {"left_out": other})
        refused("evidence_inconsistent", check_held, forged, rules)
    assert replay_evidence(record, contract=contract_).detail == ("no_date" if verdict == "UNKNOWN" else "")
    with pipeline.Run.open(
        study.contract_path,
        data_root=study.root / "data",
        ledger_path=study.ledger,
        actor=Actor("operator", "agent-operator", "session-kit"),
        adapters=study.run.adapters,
        git_revision="synthetic",
        workers=1,
    ) as run:
        pipeline.export_kit(run, tmp_path / "kit", workers=1)
    assert verify_replay_kit(tmp_path / "kit", workers=1).inconclusive == (verdict == "UNKNOWN")


def test_a_pack_with_a_unit_no_reading_applies_to_decides_nothing(tmp_path: Path) -> None:
    study = _dated_study(tmp_path, "1999-01-01")
    error = refused("rule_not_effective", study.go)
    assert "at positions 0" in str(error) and "1999" not in str(error)


def test_a_dated_lab_claim_is_checked_by_the_pipeline_too(tmp_path: Path) -> None:
    study = _dated(tmp_path, "x", CLAIMS[0], verdicts={CLAIMS[0]["id"]: {U: "UNKNOWN"}})
    made = study.contract
    made["claims"][0].pop("undated_because")
    made["tables"][0]["date_field"] = "note"
    made["tables"][1]["undated_because"] = "hours carry no date"
    study.contract_path.write_text(json.dumps(made), encoding="utf-8")
    pipeline.freeze_contract(study.contract_path, ledger=Ledger(study.ledger), actor=OPERATOR)
    (record,) = study.go().records().values()
    assert (record["verdict"], record["left_out"]) == ("UNKNOWN", ["lab"])
    assert "data:no_date" in [item["id"] for item in record["subclaims"]]


# The command.


def test_the_command_tells_the_author_writes_a_frame_and_records(
    project: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def run(*argv: str) -> tuple[int, dict[str, Any]]:
        code = main([*argv, "--json"])
        return code, json.loads(capsys.readouterr().out)

    command = ["example", "--contract", str(project.path)]
    code, told = run(*command, "--print")
    assert code == 0 and "WHAT YOU STATE" in told["data"]["for_author"]
    hidden = ("ex-mean-off", "5/2", "11/4", "cases.csv", "1/4")
    assert not any(item in told["data"]["for_author"] for item in hidden)
    frame_path = str(tmp_path / "frame.json")
    assert run(*command, "--frame", frame_path)[0] == 0
    assert not any(item in Path(frame_path).read_text() for item in hidden)
    code, again = run(*command, "--frame", frame_path)
    assert [error["code"] for error in again["errors"]] == ["file_exists"]
    assert [error["code"] for error in run(*command)[1]["errors"]] == ["usage_invalid"]
    assert [error["code"] for error in run(*command, "--example", str(project.example))[1]["errors"]] == [
        "usage_invalid"
    ]
    who = ["--agent-id", AUTHOR.agent_id, "--session-id", AUTHOR.session_id]
    code, done = run(*command, "--example", str(project.example), "--ledger", str(project.ledger.path), *who)
    assert code == 0 and done["data"]["example"] == hashlib.sha256(project.example.read_bytes()).hexdigest()


def test_check_warns_about_digits_and_gives_the_words(
    project: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project.draft["tables"][0]["description"] = "The statistics of at least 4 readings."
    project.write()
    (project.folder / "data-sources.json").write_text(json.dumps(widgets.registry()), encoding="utf-8")
    shutil.rmtree(project.folder / "example")
    (tmp_path / "data").mkdir()
    main(["check", "--repo", str(tmp_path), "--data-dir", str(tmp_path / "data"), "--words", "--json"])
    data = json.loads(capsys.readouterr().out)["data"]
    warned = [item for item in data["checks"] if item["status"] == "warn"]
    assert [item["name"] for item in warned] == ["contracts/contract.json: descriptions"]
    assert "tables.published" in warned[0]["detail"]
    assert data["words"]["contracts/contract.json"].endswith("Not for the example's author.\n")


def test_private_manual_name_stays_out_of_example_errors(project: Project) -> None:
    marker = "private-missing-manual"
    project.draft.update(invented_fixtures=True)
    project.draft["documents"][0].update(restricted=True, licence="Private", file=f"{marker}.md")
    project.write()
    error = refused("document_changed", project.record)
    assert marker not in str(error.to_dict())
    assert marker not in project.ledger.path.read_text()
