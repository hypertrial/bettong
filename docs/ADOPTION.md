# Adopting Bettong in a lab

This guide is for the agent that runs one investigation in a lab repository. It gives the steps in order. The phase
details, role rules and budget formulas are in `BETTONG_AGENT.md`, which `bettong init` writes into the repo. Read
it before step 3, and follow it.

Names in this guide: `<slug>` is the investigation, for example `widgets-check`. `<module>` is the slug with `_` in
place of `-`, here `widgets_check`. `<VAR>` is the data-root variable, here `WIDGETS_CHECK_DATA_DIR`.

## Choose a comparison

For an ordered search across every candidate at a timestamp, use
[`population_run.run_search`](API.md#commit-an-ordered-population-search).
It accepts up to 65,536 occurrences per minute in each table. Preserve empty
candidate fields in the original TSV. A row with any empty measurement
remains in the frame and cannot match. A blank target measurement is invalid.
Keep duplicates and all ties. Splitting a group into smaller comparisons and
taking the first match can give a false uniqueness result.

Use the bounded report interface for a small panel with a separate proof of
the signed differences. Its token rules and 1,024 limit apply to that interface.
A population search alone does not establish a proof of raw source extraction.

## Steps

1. Pin Bettong. Use one exact version, not a range, from the first of these that is available:
   - a package index entry, once that version is published: `"bettong[solver]==<version>"` in `[project]`
     dependencies;
   - a git tag: `bettong = { git = "<repository URL>", tag = "<tag>" }` under `[tool.uv.sources]`, with
     `"bettong[solver]"` in the dependencies.

   If neither is available, stop and report it. Do not copy Bettong's source into the lab.

2. Scaffold. Run `bettong init <slug> --into <repo>`, adding `--data-env <VAR>` to change the default variable.
   It writes the tree, `BETTONG_AGENT.md`, the stubs, `bettong.mk` and the synthetic test. It never overwrites a
   file. A second investigation reuses the shared files; any other collision is exit 5, `scaffold_collision`, with
   the list. Run it once per slug. Then follow the Setup section of
   `BETTONG_AGENT.md`.

3. Gather the documents that state the rule: the manual, its corrections, the layout of the files. Put them beside
   the contract, each with a UTF-8 text copy, and list them under `documents` with both SHA-256, the first day `from`
   and the last day `to`; `open_because` says why one of the two is `null`. They take the place of the scaffold's
   invented manual. Compare each copy with its original: no program does.

4. Write the reader in `src/<module>/reader.py`; until then the stub blocks with `domain_adapter_missing`. State each
   claim's rule in the contract, as [RULES.md](RULES.md) describes. Only a `lab` claim needs a checker, in
   `src/<module>/checker.py` (`BETTONG_AGENT.md` says how to add one).
   - `expected_units` returns a `(claim_id, unit_ref)` tuple for every unit that each claim covers, each pair once,
     whether or not the unit has data. A claim may cover only some units.
   - `decode` yields one row for each row of the source, as `{"unit_ref", "table", "ref", "values"}`. Rows name no
     claim: a unit's rows serve every claim that expects it. `values` holds every field that the contract declares for
     the table, as the text in the source, and `""` for a cell the source leaves out. Never read a number, map a
     missing code or drop a flag: declare the codes in the contract, and Bettong reads the text.
   - Give each row a `ref` that is unique within its unit and table, such as its line number. A repeat is refused
     (`duplicate_record`).
   - For a `lab` claim, `check(claim_id, unit_ref, rows, contract)` returns a ClaimResult for that claim and unit: verdict, recomputed,
     subclaims, assumptions, a derivation, and the population counts `expected` and `observed`. `rows` is
     `{table: [{"ref", "values"}]}`; take numbers from each value's `value`, which is null unless its `status` is
     `ok`. Use `bettong.exact` for every number, never floats.
   - Multiply out variable denominators before you write SMT-LIB. The solver refuses division by a non-constant,
     even a guarded one.
   - A unit without records reports 0 and 0, with verdict UNAVAILABLE. A decisive verdict on an empty population is
     refused (`claim_invalid`).
   - Bettong writes the published values into the evidence itself, for the fields a `lab` claim lists in `fields`. List
     every field the claim depends on: a blank or unreadable reported one makes the unit UNAVAILABLE, as does a
     record table without rows. A listed number or number key that breaks the field's `whole`, `min` or `max` in any row
     makes it UNKNOWN. Bettong does not notice when a lab checker skips unreadable record rows and still reports equal
     counts.
   - Give no `recomputed` value under the name of a record field that is null in every row (`claim_invalid`).
   - The subclaim ids `population`, `data:<reason>` and `method:<name>` are reserved.

   Quote the documents in every reading and `lab` claim: `cites`, with at least five words as they stand in the text
   copy, and the `place` (`citation_not_found` otherwise). Date the data: each claim says `undated_because`, or each of
   its tables names a `date_field` or says `undated_because`. A reading then applies to a unit when its documents cover
   the date of each of its rows; a unit without a readable date is `UNKNOWN`, `no_date`, and a unit to which no reading
   applies stops the phase (`rule_not_effective`). Names, descriptions and meanings never state the rule: the worked
   example's author reads them.

5. Write the second reader, `contracts/<slug>/second_reader.py`, and add the adapters that the contract needs, in
   `ADAPTERS` in `cli.py`.
   - The second reader is a program, not an adapter. Write it from the description of the raw format, with no code of
     the lab and without looking at the reader. Its docstring says what to print: every row as text, the units each
     claim covers, and, only when `job.json` has `verdicts: true`, its own verdict for each pair of a `lab` claim.
     The first comparison sets it to false and rejects verdict lines; the audit requests them in a second run.
     Write at most 1,000 units or verdicts on a line. It
     must decide every pair that the checker decides, and no other (`second_reader_undecided`). It checks the reading of
     the data, not the rule: the verdicts of `linear` claims are not compared. Put its SHA-256 in the contract's
     `second_reader.files` after every change. It may be in any language: name it in `second_reader.command`, which is a listed file, or an interpreter and
     then a listed file, with no option between them; after that file no absolute path and no `..`. Only an
     exploratory contract may give `{"none_because": "..."}` instead, and it cannot be promoted.
     Make a listed first word executable. Keep the output within 8 GiB and each line within 64 MiB. Keep the
     interpreter and its packages fixed. Virtual environments sharing a Python binary have the same interpreter
     digest even if they load different packages. If an earlier comparison lacks a program digest, repeat the
     comparison and all later phases.
   - `lean`: a `LeanBridge`, needed for `lean-input` derivations under any engine, and when the engine is `lean`. Its
     command and timeout must equal `solver.independent.command` and `timeout_seconds` in the contract, and
     `command_sha256` must be the SHA-256 of the program the command starts. `linear` claims need no adapter: the
     command itself checks their certificates.
   - `replay`: decides `exact` and `lean-input` records. Without it, qualify blocks.
   - `formatter`: only when the publication has text or a figure. Its methods must be deterministic. Set
     `figure_name` to `figure.<extension>` if it writes a figure.
   - `controls`: `NegativeControl` items, each with its `claim_id`, `unit_ref` and text rows shaped like the
     reader's, without `unit_ref`. They are judged after the data rules, as real data is, so a control with a blank
     published value is UNAVAILABLE whatever the checker says. At least one control must expect UNSAT
     (`no_negative_controls`). A golden unit alone cannot serve as that control. Every claim needs a control or golden unit that expects UNSAT and one that expects SAT.
     Otherwise qualify fails.

6. Write the golden file in the reader's format, at the path in `regression.golden_ref`. Its units go through the
   reader, the rules or the checker, and the second methods, so they spend solver calls. Set `regression.golden_sha256` to its
   SHA-256, and `regression.expected` to `{claim_id: {unit_ref: verdict}}`, with at least one unit for each claim.
   Bettong checks exactly those pairs, and refuses a golden unit that no claim lists (`unexpected_unit`). The zero placeholder blocks. `freeze` refuses a contract
   whose `expected` leaves out a claim (`contract_invalid`).

7. Fill the contract, `contracts/<slug>-contract-v1.json`. Replace every TODO, and replace the `4/5` placeholder in
   `promotion`. Declare in `tables` what a source holds, with each field's missing codes and unit, and give each lab claim
   `check: "lab"` and the `fields` it uses. For declared equations use `check: "linear"`. Keep `policy.allowed_hosts` empty for local files. Put the units under `extensions` as `x_...` keys,
   because the reader gets only the contract. Validate it with `bettong validate contract <file>`.
   Register each source in `contracts/data-sources.json`, and add one request per file to `REQUESTS` in
   `src/<module>/cli.py`. `fetch` refuses an empty request list (`request_invalid`). For requests that depend on the
   chosen contract or data root, pass `lab_main` a callable instead of the fixed list. It receives a copy of the
   selected contract and the data root only when `fetch` runs.

8. Set the budgets in the contract. Size them from the expected unit count and the golden unit count, with the
   formulas in `BETTONG_AGENT.md` and inspect the budget explanation from `bettong check`. It reports known inputs
   and identifies unknowns. Size estimates with invented data and leave room for retries and independent checks.
   A budget of 0 allows nothing, so `fetch` stops with `budget_exceeded`. The acquisition budgets count source files.
   Store capacity is a separate safeguard and includes stored material such as packs and scratch space.

9. Request the worked example once the tables, claims and documents are ready. The budgets, regression
   and example entry can still be drafts. Give the author a fresh session dedicated to this one task.
   It must have no access to the contract's contents, lab code or results. Give it
   [EXAMPLE.md](EXAMPLE.md), the path of the contract, one raw file as a sample of the format, how a
   unit is named, and a folder below the contract's, such as `contracts/<slug>/example/`. Nothing else. It states the
   rule again in the [conventions](EXAMPLE.md#conventions) that both statements follow, works its cases, and records:
   `bettong example --contract <file> --example <example.json> --agent-id <id> --session-id <id>`. The role is
   `scaffolder`, and the event goes into the investigation's ledger.

   The raw files of its cases are in the source's format: `compare_readers` gives them to your reader and your second
   reader, whose rows must be the rows of the cases, so tell the author the format in full. Qualification decides the
   cases.

10. List the recorded file in the contract: `"example": {"file": <path below the contract's folder>, "sha256": <the
    example value that the command printed>}`. An exploratory contract may say `{"none_because": "..."}` instead, and
    then takes no `bettong example` command. Reviewers read the contract in words with `bettong check --words`, never
    the author. Once the draft validates, run
    `bettong check --repo . --data-dir <absolute-path> --reader <module>.reader:Reader`
    with your trusted reader to catch file-format differences before freezing.

11. Freeze, before any real data is read: `python -m <module>.cli freeze --agent-id <id> --session-id <id>`. This
    stamps the contract and pins its hash in the ledger. A frozen version never changes. A change is a new version
    (step 18). Freeze in a session that is not the example's author. It holds the documents, the quotes and the example
    against the contract, and stops on any difference (`worked_example_mismatch`, `example_missing`, `example_changed`,
    `document_changed`, `same_session`, `example_objection`, `example_incomplete`), naming places only. On a mismatch,
    read the documents at those places and change the side that is wrong, never one to match the other. A changed
    example needs a session that had never tried to record an example before the mismatch, including
    mismatches during exploration, reader comparison and qualification. If the contract was wrong, have the
    original session record the unchanged example again after the correction.

12. Check the repo. Unless the claim is a mean, first replace `SYNTHETIC` in `src/<module>/cli.py` with cases of your
    own claim. Then run `make verify-fast`, which runs the synthetic test. It needs no data and must pass. Create an
    empty data root outside the repo, set `<VAR>` to its absolute path, and run
    `bettong doctor --data-dir <absolute path> --contract <file>` to check the data root and the store lock.

13. Run the operator phases. Each verb needs `--agent-id`, `--session-id` and `--git-revision`:
    `fetch` (registers the sources and acquires `REQUESTS`), then `audit --window <W>` (phases 4 to 8) and `qualify`.
    An independent falsifier reviews the selected contradictions as described in [REVIEW.md](REVIEW.md). Then run `candidate`. A blocked result (exit 3) names its next action. Fix the cause, then run the verb again.
    The wiring below runs the same phases in Python.

14. Run the verify tiers from the repo root. `make verify-fast` runs the synthetic test. `make verify` also runs
    `doctor`, which fails when the solver or the re-decider is missing, and `bettong check` on the repo and the data
    root, and needs `<VAR>` set or `DATA_DIR=<absolute path>`.
    `make verify-release LAB_ARGS="..."` also replays every evidence record with the lab's adapters,
    the re-decider included.

15. Attest in a separate verifier session: `python -m <module>.cli attest --agent-id <id> --session-id <new id>
    --git-revision <rev>`. The role defaults to verifier. Use a new session id that does nothing else. The verifier
    reruns every check and signs the candidate. A session that took part in another role or ran another phase is
    refused (`same_session`).

16. Promote in a new operator session: `python -m <module>.cli promote --agent-id <id> --session-id <new id>
    --git-revision <rev>`. For unrestricted editions it writes `publication/<slug>-<claim16>.json` and permitted
    files. Restricted editions require the private options in [REVIEW.md](REVIEW.md). Running it
    again finishes a promotion that was cut short. If it stops with `attestation_outdated`, a later event doubts the
    attestation. Fix the cause, run steps 13 and 14 again, then attest again in step 15.

17. Build and check a replay kit from the current run. For an adapter-free export use the generic command.

    ```sh
    bettong kit --contract <file> --ledger <ledger> --data-dir <absolute-path> --out <kit-dir> --agent-id <id> --session-id <id> --solver z3
    ```

    Use the lab CLI `kit --out <kit-dir>` with its usual run flags when records need the lab replay adapter. A kit
    can be written even if replay is inconclusive. Check the envelope's verification status and counts, and compare
    the claim digest and status with the edition. The kit does not verify ledger history. See [REVIEW.md](REVIEW.md)
    for private destinations and [LIMITS.md](LIMITS.md) for what replay cannot establish.

18. Correct a doubt. Never edit a promoted edition. Copy the contract to version N+1 with mode `exploratory` and no
    `content_sha256`, make the change, set the golden hash again if the golden file changed, and freeze it. Then run
    `correct --reason <text> --contract <new file>` before `fetch`. Run every phase from `fetch` again, then attest
    and promote, each in a new session. Follow [REVIEW.md](REVIEW.md) for `replaces` declarations and state original
    and corrected counts equally prominently. The reason goes into the ledger, so it holds no data.

## Wiring the pipeline in Python

The lab's verbs are a thin layer over the functions in `bettong.pipeline`. This file calls them directly. Save it as
`src/<module>/wiring.py`, and change the adapter import, the slug, the source id, the environment variables and the
golden file's path to the lab's own. Run one step per session, with a
new session id each time: `python -m <module>.wiring <step> <session-id> <git-revision>`, with `<step>` one of
`freeze`, `operator`, `attest` or `promote`.

```python
"""Wiring for the widgets-check investigation: the phases in order, each run in the session its role needs.

Run each step in a new session, with a new session id: freeze, operator, attest, promote.
    python -m widgets_check.wiring <step> <session-id> <git-revision>
"""

import os
import sys
from pathlib import Path

from bettong.ledger import Actor, Ledger
from bettong.pipeline import (
    Adapters,
    Run,
    acquire_sources,
    attest_publication,
    build_audit_report,
    build_publication_candidate,
    check_population,
    compare_readers,
    decode_population,
    freeze_contract,
    promote_publication,
    qualify_investigation,
    register_sources,
    validate_population,
)

from widgets_check.adapters import CONTROLS, Checker, Formatter, Reader

REPO = Path(__file__).resolve().parents[2]
CONTRACT = REPO / "contracts" / "widgets-check-contract-v1.json"
REGISTRY = REPO / "contracts" / "data-sources.json"
LEDGER = REPO / "investigations" / "widgets-check" / "ledger.jsonl"
GOLDEN = REPO / "investigations" / "widgets-check" / "golden.csv"
PUBLICATION = REPO / "publication"
DATA_ROOT = Path(os.environ["WIDGETS_CHECK_DATA_DIR"])  # absolute, and not shared with another investigation
SOURCE = Path(os.environ["WIDGETS_CHECK_SOURCE"])  # the raw file, absolute, kept outside the repo
ADAPTERS = Adapters(reader=Reader(), checker=Checker(), formatter=Formatter(), controls=CONTROLS)


def open_run(actor: Actor, revision: str) -> Run:
    """Open the run for one session. Its state and budgets are those of the frozen contract."""
    return Run.open(
        CONTRACT,
        data_root=DATA_ROOT,
        ledger_path=LEDGER,
        actor=actor,
        adapters=ADAPTERS,
        git_revision=revision,
    )


def main(step: str, session: str, revision: str) -> None:
    """Run one step. Raises the BettongError of a blocked or failed phase, which names its next action."""
    if step == "freeze":
        freeze_contract(CONTRACT, ledger=Ledger(LEDGER), actor=Actor("operator", "widgets-operator", session))
    elif step == "operator":
        with open_run(Actor("operator", "widgets-operator", session), revision) as run:
            register_sources(run, REGISTRY)
            acquire_sources(run, [{"source_id": "widgets", "path": str(SOURCE)}])
            decode_population(run)
            validate_population(run)
            compare_readers(run)
            check_population(run)
            build_audit_report(run, window="invented window")
            qualify_investigation(run, golden_path=GOLDEN)
    elif step == "candidate":
        # Independent falsifiers must complete review before this step.
        with open_run(Actor("operator", "widgets-operator", session), revision) as run:
            build_publication_candidate(run)
    elif step == "attest":
        with open_run(Actor("verifier", "widgets-verifier", session), revision) as run:
            attest_publication(run, golden_path=GOLDEN)
    elif step == "promote":
        with open_run(Actor("operator", "widgets-operator", session), revision) as run:
            promote_publication(run, publication_dir=PUBLICATION)
    else:
        raise SystemExit(f"unknown step: {step}")


if __name__ == "__main__":
    main(*sys.argv[1:4])
```

## Refusals and rules

- For each `lab` claim list the checker and its loaded package helpers in `checker_files`, with paths relative to
  the directory holding the top-level package or module and SHA-256 hashes. Run `bettong check --checker
  MODULE:ATTRIBUTE` with the trusted checker; freeze and checker-running phases check the pins too. The pins do
  not cover arguments, environment, interpreter, external packages or in-memory changes.
- A new question on units whose results have been seen needs a new investigation. Keep the same ledger and store
  across versions and sessions: late readings are excluded from headline verdicts, and a dropped reading can make
  a contradiction UNKNOWN. Another ledger or folder, renamed units, or calling `rules.decide` in a script can hide
  exposure. A replay kit cannot independently establish ledger history.
- Freeze before outcomes. Never run real data before the freeze. Size budgets from the unit count and invented data.
- One ledger and one data root per investigation. Never share a data root (`data_root_shared`). Give an absolute
  path for the data root.
- Keep data out of `next_action`, error text and correction reasons. They go into the ledger.
- A hard kill loses that phase's spend. Never delete the state file, `state/<hash>.json`: deleting it resets the
  budgets it holds.
- Nothing checks that a `lab` checker's recomputed values and population counts match its rows. Test that
  yourself.
- A golden file is refused when it changes (`golden_drift`). Its units go through the rules or the checker, and the
  second methods, once for each claim that lists them.
- Each claim meets `promotion.min_coverage` on its own, and has at least one decided unit
  (`claim_coverage_below_minimum`).
- `publication.csv_columns` needs `unit_ref`, and `claim_id` when there are several claims
  (`contract_invalid`).
- Use a fresh session for every attestation. A verifier session attests and does nothing else. Never reuse an
  operator's session for attestation.
- Evidence with `lean-input` or `exact` derivations needs `Adapters.replay`.
- A hidden `.tmp` file left by a crash is not a result. Do not use it.
- Solver: `run_solver` resets Z3's process-wide parameters on every call, so keep other Z3 use out of the process.
  It refuses one-item sums such as `(+ 1.0)`, annotations and quantifier patterns (`!`), logics outside the allowed
  list (for example `QF_ALIA`, `QF_RDL`, `QF_IDL`), and names that Z3 predefines, including `fp`.
- Adapter stdout is discarded while a command runs. Write debug output to stderr.
- Formatter methods must be deterministic: the output is derived again and compared.
- A decisive verdict without a second method is refused (`second_method_missing`).
- Do not edit the ledger, the state, the evidence, or anything under `publication/` by hand.

Known limits are in [ARCHITECTURE.md](ARCHITECTURE.md#known-limits).
