"""Run the synthetic widgets investigation through all twelve pipeline phases, offline, into one folder.

Usage: python run_demo.py --out DIR [--json] [--debug]

DIR must be absent or empty, and everything this writes goes under it. The example's author, the operator and the
verifier are three sessions of this one process, which only this demo does: each is a separate agent session.
The author records the worked example of example/ before the operator freezes the contract.
"""

import argparse
import sys
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any, NoReturn

from bettong.canonical import canonical_json_bytes
from bettong.cli import CommandResult, run_command
from bettong.errors import BlockedError, PreconditionError, ValidationError
from bettong.evidence import Packs
from bettong.ledger import Actor, Ledger
from bettong.pipeline import (
    PhaseResult,
    Run,
    acquire_sources,
    attest_publication,
    build_audit_report,
    build_publication_candidate,
    check_population,
    compare_readers,
    decode_population,
    export_kit,
    freeze_contract,
    promote_publication,
    qualify_investigation,
    record_example,
    register_sources,
    review_contradictions,
    validate_population,
)
from bettong.replaykit import verify_replay_kit
from bettong.solver import run_solver
from bettong.store import guard_git_destination

sys.dont_write_bytecode = True  # keeps __pycache__ out of this folder, which must not change
import lab  # noqa: E402

REVISION = "synthetic-demo"
AUTHOR = Actor("scaffolder", "widgets-author", "author-session")  # named in example/example.json
WINDOW = "synthetic window"
OPERATOR = Actor("operator", "widgets-operator", "operator-session")
VERIFIER = Actor("verifier", "widgets-verifier", "verifier-session")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ValidationError(message, code="usage_invalid", next_action="Run run_demo.py --help.")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the demo and print its envelope. Returns the exit code of run_command."""
    arguments = sys.argv[1:] if argv is None else list(argv)
    pretty = sys.stdout is not None and sys.stdout.isatty() and "--json" not in arguments
    parser = _Parser(description="Run the synthetic widgets demo into a new or empty folder.")
    parser.add_argument("--out", required=True, metavar="DIR", help="the folder to write into")
    parser.add_argument("--json", action="store_true", help="print the envelope on one line")
    parser.add_argument("--debug", action="store_true", help="put the traceback of a fault in the log line")
    try:
        args = parser.parse_args(arguments)
    except ValidationError as error:
        return run_command("usage", partial(_raise, error), debug=False, pretty=pretty)
    return run_command("run_demo", partial(demo, Path(args.out)), debug=args.debug, pretty=pretty)


def demo(out: Path) -> CommandResult:
    """Freeze, run every phase, promote, then build and verify a replay kit, all under out."""
    folder = out.resolve()
    guard_git_destination(folder)
    _require_empty(folder)
    contract_path, registry_path = folder / "contract.json", folder / "data-sources.json"
    ledger_path, data_root = folder / "ledger.jsonl", folder / "data"
    publication, kit = folder / "publication", folder / "kit"
    publication.mkdir()
    contract_path.write_bytes(canonical_json_bytes(lab.contract()) + b"\n")
    (folder / lab.SECOND_READER.name).write_bytes(lab.SECOND_READER.read_bytes())  # beside the contract
    registry_path.write_bytes(canonical_json_bytes(lab.registry()) + b"\n")
    for name in (lab.MANUAL, lab.MANUAL_TEXT):
        (folder / name.name).write_bytes(name.read_bytes())
    example = folder / lab.EXAMPLE.parent.name
    example.mkdir()
    for name in sorted(lab.EXAMPLE.parent.iterdir()):
        (example / name.name).write_bytes(name.read_bytes())
    record_example(contract_path, example / lab.EXAMPLE.name, ledger=Ledger(ledger_path), actor=AUTHOR)
    freeze_contract(contract_path, ledger=Ledger(ledger_path), actor=OPERATOR)

    def open_run(actor: Actor) -> Run:
        return Run.open(
            contract_path,
            data_root=data_root,
            ledger_path=ledger_path,
            actor=actor,
            adapters=lab.adapters(),
            git_revision=REVISION,
        )

    results: dict[str, PhaseResult] = {}
    with open_run(OPERATOR) as run:
        results |= _run_phases(
            [
                partial(register_sources, run, registry_path),
                partial(acquire_sources, run, [{"source_id": lab.SOURCE_ID, "path": str(lab.SOURCE)}]),
                partial(decode_population, run),
                partial(validate_population, run),
                partial(compare_readers, run),
                partial(check_population, run),
                partial(build_audit_report, run, window=WINDOW),
                partial(qualify_investigation, run, golden_path=lab.GOLDEN),
            ]
        )
    # Scripted roles illustrate the protocol on invented data. A study needs independent sessions.
    with open_run(Actor("falsifier", "widgets-reviewer", "review-session")) as run:
        entries = run.store.get_asset(run.state.digests["review"])
        answers = folder / "findings.json"
        answers.write_bytes(
            canonical_json_bytes(
                [
                    {
                        "entry": entry["entry"],
                        "finding": "rule-holds",
                        "because": "A single reading of two grams cannot yield two and a half grams even with half-gram rounding.",
                        "cites": [
                            {
                                "document": "manual",
                                "place": "6",
                                "quote": "The mean may instead be rounded to the nearest half gram, including ties.",
                            }
                        ],
                    }
                    for entry in entries
                ]
            )
        )
        results |= _run_phases([partial(review_contradictions, run, answers)])
    with open_run(OPERATOR) as run:
        results |= _run_phases([partial(build_publication_candidate, run)])
    with open_run(VERIFIER) as run:
        results |= _run_phases([partial(attest_publication, run, golden_path=lab.GOLDEN)])
    with open_run(OPERATOR) as run:
        results |= _run_phases([partial(promote_publication, run, publication_dir=publication)])
        edition, evidence = _build_kit(run, results, kit)

    replay = verify_replay_kit(kit, solver=run_solver)
    files = results["promote_publication"].data["files"]
    verdicts: dict[str, dict[str, str]] = {}
    for record in (record for pack in evidence for record in pack):
        claim_id = record["subject"]["grain"]["claim_id"]
        verdicts.setdefault(claim_id, {})[record["subject"]["ref"]] = record["verdict"]
    data = {
        "claim_digest": edition["claim_digest"],
        "verdicts": verdicts,
        "audit": results["build_audit_report"].data["counts"],
        "claims": results["build_audit_report"].data["claims"],
        "edition": {
            "file": f"{lab.INVESTIGATION}-{edition['claim_digest'][:16]}.json",
            "status": edition["status"],
        },
        "kit": {
            "verified": replay.verified,
            "inconclusive": replay.inconclusive,
            "fully_replayed": replay.fully_replayed,
        },
    }
    errors = []
    if not replay.fully_replayed:
        errors.append(
            BlockedError(
                "the replay kit was not fully replayed",
                code="replay_inconclusive",
                next_action="Read data.kit, replay it again, and do not cite records that were not verified.",
            )
        )
    artifacts = [publication / name for name in files] + [kit / "manifest.json"]
    return CommandResult(data, artifacts=artifacts, errors=errors)


def _build_kit(run: Run, results: dict[str, PhaseResult], kit: Path) -> tuple[dict[str, Any], Packs]:
    """Write the replay kit from the stored results. Returns the promoted edition and the packs of evidence."""
    edition = run.store.get_asset(results["promote_publication"].outputs["edition"])
    index = run.store.get_asset(results["check_population"].outputs["evidence"])
    evidence = Packs(index["packs"], run.store.get_pack)  # reads one pack at a time
    export_kit(run, kit)
    return edition, evidence


def _run_phases(calls: Sequence[Callable[[], PhaseResult]]) -> dict[str, PhaseResult]:
    """Run the phases in order. Returns their results by phase name; the first failure raises."""
    results: dict[str, PhaseResult] = {}
    for call in calls:
        result = call()
        results[result.phase] = result
    return results


def _require_empty(folder: Path) -> None:
    if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
        raise PreconditionError(
            f"the demo writes into a new or empty folder, and {folder} is neither",
            code="out_not_empty",
            next_action="Pass a path that does not exist yet, or an empty folder.",
        )
    folder.mkdir(parents=True, exist_ok=True)


def _raise(error: BaseException) -> CommandResult:
    raise error


if __name__ == "__main__":
    sys.exit(main())
