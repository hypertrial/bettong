# Changelog

## Unreleased

- Check external reader executables before and after use and require the comparison's program digest at later
  gates. Repeat an old comparison that lacks a required digest. Keep completed publication recovery available.
- Report an observed evidence failure even when the checking budget runs out. A stored pack that disappears
  before a worker reads it gives `object_missing`.
- Stop helpers in the program's process group, close sort readers even on failure and limit workers to 1 through 256.

- Build and verify a replay kit with `bettong kit` or the lab's `kit` command. `check` estimates budget needs.
  Writers refuse data roots and kit directories exposed to a Git remote. Public lab errors identify affected inputs.
  The lab CLI accepts a request function, reports missing demo cases and distinguishes Lean errors from disagreement.
- Worked examples accept `bettong.example-compact/1` as well as the original JSON form. Both seal the authored file.
  The scaffold groups reference documents in a documents directory.
- Removed the unused exception register, `Store.parser_key`, `Store.cache_get`, `Store.cache_put`,
  `bettong.exact.interval` and `bettong.exact.contains`. The store cap and independent `check_coverage` remain.
  See [Moving from 1.x](docs/MIGRATION.md).

- Qualification selects contradiction reviews. Independent falsifiers submit findings and later gates recheck the full
  history, including two-session clearances and supported rule corrections. Restricted sources and documents require
  private publication and kits. A checked aggregate summary is available only under disclosure and overlap limits.
  See `docs/REVIEW.md` for the review grammar and workflow.

- Breaking, with no conversion: contracts use `bettong.contract/4`, evidence `bettong.evidence/6`, audits
  `bettong.audit-report/7`, manifests `bettong.manifest/6` and attestations `bettong.attestation/3`. Each `lab` claim pins `checker_files`;
  `bettong check --checker` and checker-running phases verify them. Each population-check attempt fsyncs a
  `results_started` event before decisions. Records seal late and dropped readings; headline verdicts exclude late
  readings and qualification, attestation and promotion recheck the marks against ledger history. Audits, manifests
  and replay kits report the headline; kits cannot independently check historical claims. The second reader emits
  no verdicts during the first comparison; the audit requests and compares them in a separate pass.

- Declare missing codes for each date field. A missing or malformed
  date makes an available pair `UNKNOWN` during both investigation and replay. Worked examples must cover
  these codes. The freeze pins an independent author's record. Attestation repeats the rule and case checks
  and verifies the example facts against the files and ledger.
- `bettong example` accepts unfinished drafts. `--print` gives plain text by default. Use `--json` for the
  envelope. `bettong check --reader MODULE:ATTRIBUTE` checks the example files with a trusted reader.

- Breaking, with no conversion: a rule is held against its documents and a worked example before it is frozen. A
  contract needs `documents` and `example`, `cites` on every reading and `lab` claim, and `undated_because` or
  `date_field`; only an exploratory one may have none. A session that has not seen the contract states the rule again
  and works cases by hand (`bettong example`, `record_example`, ledger event `record_example`), and
  `freeze_contract` compares (`example_missing`, `same_session`, `worked_example_mismatch`, `example_objection`,
  `example_incomplete`, `example_changed`, `document_changed`, `citation_not_found`). Both readers read the cases'
  files, and qualification decides the cases. Dated claims apply only the readings in force (`no_date`,
  `rule_not_effective`; `left_out` in `bettong.evidence/5`). The audit (`bettong.audit-report/5`) names the documents
  and the example, and the manifest's `result` a sentence about it. New: `rules_digest`, `record_example`,
  `bettong check --words`, the `digits_in_text` warning; `build_audit` takes `example`.
- `bettong init` also writes an invented manual, a contract that quotes it, with a dated record table and a reading
  `as-written` (was `mean`), and an unfilled `example/frame.json`; freeze refuses until another session has recorded
  the example. New `docs/EXAMPLE.md`, the guide for that session.
- Breaking, with no conversion: a second reader of the raw files replaces the independent recount. A contract needs
  `second_reader`: a program with the SHA-256 of its files, or, for an exploratory contract only, `none_because`. The
  new phase `compare_readers` (verb `compare-readers`), between `validate_population` and `check_population`, compares
  its rows as text and its pairs unit by unit (`readers_disagree`); `build_audit_report` compares its verdicts of
  `lab` claims (`verdicts_disagree`), and a contract that can be promoted needs both to decide the same pairs
  (`second_reader_undecided`); attestation runs it again. The command is a listed file, or an interpreter and then a
  listed file with no option between them; an interpreter's SHA-256 is recorded at the comparison, and attestation
  starts the same bytes or none (`command_changed`). A falsifier may compare too. The audit and the kit's result say what it agreed on,
  the manifest's `result` ends with a sentence about it, and every promotable contract needs the statement
  `second_reader_agrees` and `contradictions_reviewed`. `bettong check` warns with `second_reader_imports_lab`. Gone:
  `replicate_independent`, `Adapters.independent`, `IndependentAdapter`, `required_statements`,
  `promotion.require_independent_replication`, `independent_adapter_missing`, `replication_mismatch`. `build_audit`
  takes `second_reader`; `KitResult` has `second_reader`.
- Breaking: `solver.independent.engine` is `none` or `lean` (`both` is gone), and a command needs `command_sha256`,
  the SHA-256 of the program it starts (`command_changed`). The path that was hashed is what starts, and it is hashed
  again before the phase passes.
- Reading a pack of canonical lines no longer grows the resident size with every pack.
- Receiving results from workers no longer grows the main process with every pack of records (macOS).
- Opening a store for writing empties `scratch/`, folders included.
- Breaking, with no conversion: claims with `check: "linear"` run. `check_population` decides them without lab code, in
  the worker processes, and every replay (qualification, attestation, promotion, batch and single replay, replay kits)
  checks that the verdict follows from the rows in the record. `bettong.evidence/5` replaces `refs` with `rows`, the
  text rows of the claim's tables, also for `lab` claims, and adds the derivation kind `declared`;
  `bettong.audit-report/4` says per claim whether it is `linear` or `lab`. `Adapters.checker` is optional,
  `build_evidence` takes `rows`, `replay_evidence` takes `contract`, `bettong replay` takes `--contract`, and
  `KitResult` has `unproven`. New: `checker_missing`; `linear_not_wired` is gone. A unit whose rows make its record
  larger than 16 MiB is `record_too_large`. Qualification and attestation refuse (`evidence_mismatch`) a record whose
  rows are not those of the packs of rows, and their asset gets `unproven`. Every solver and re-decider charge is saved
  in the run state before the call.
- `solver.independent.engine` `lean` works with `linear` claims: qualification and attestation give every
  certificate, those of golden units included, to the program of `solver.independent.command`, which speaks as
  `lean/` (`bettong-check`) does, one process for a pack of records. New: `redecider_failed`. Such a contract was
  refused with `second_method_missing` before.
- The scaffold starts with a `linear` claim, a mean, and writes no `checker.py`; `BETTONG_AGENT.md` says how to add a
  `lab` claim. The synthetic example's `mean` claim is `linear`, beside its `lab` claim. `docs/RULES.md` says how to
  write a rule.
- A record is held to its own rows wherever it is checked, for `lab` claims too (`rows_invalid`,
  `evidence_inconsistent`, `verdict_mismatch`): rows of exactly the claim's tables with a published row, `reported` and
  `source` as the rows give them, no verdict beyond what missing or unclear data allow, and a grain that names the claim
  alone. A `declared` payload must be canonical JSON. `replay_evidence` with `contract` refuses a record of any kind made
  under another contract. A unit whose rows no record could hold (8 MiB a claim, or 300,000 number cells) is
  `unit_too_large` when the population is read. A time-out in less than the contract's time is `budget_exceeded`, and
  the second program gets no more than the runtime left. No second program outlives its worker. A failed
  `check_population` keeps the reservation of the job that failed and releases those behind it; after Ctrl-C all of it stays charged. `unproven` counts the same records in
  qualification, attestation and a kit, and `ReplayResult` has `unproven`. `run_negative_controls` takes `spent`.
- Packs of evidence are checked in several processes, and in full once for a session: a later pass reads and hashes
  the bytes again and compares. Records given as objects are checked in full every time, and attestation and kit
  verification do their own full check. New: `Run.open`, `verify_replay_kit` and `build_replay_kit` take `workers`,
  the lab verbs and `bettong replay` take `--workers` (default: the usable CPUs less two), and `worker_failed`
  (retryable) when a worker process ends. The lab's adapters run in the main process, and no stored byte changes.
- Breaking, with no conversion: evidence records are kept in packs, and no phase holds them all. The asset `evidence`
  is `{made_by, observations, packs}`, a record loses `validator`, the audit loses `rows` and `generated_by` and gains
  `packs` and `made_by`, and the manifest loses `evidence_content_sha256`: its claim digest covers the audit's packs.
  Every reader checks hash, strict order, one contract and seals, and every gate counts again from the packs. A replay
  kit holds `evidence/<sha256>.jsonl`, and refuses oversized input (`kit_too_large`); every kit needs
  `audit.inputs.evidence`, the digest of its evidence index. `replay_evidence_record` takes a record's digest only,
  and the new `replay_evidence_records` replays the whole evidence in one pass and one event, as a lab's `replay` now
  does: it goes on past a failed record and then fails with the first error, but stops at once at a
  `verdict_mismatch`. A formatter gets an iterable over the rows, which it may walk again but has no length or index.
  `build_evidence` no longer takes `actor` and `git_revision`; `build_audit` takes `made_by`; `check_coverage`,
  `audit_failures`, `can_promote` and `validate_manifest` take packs; `KitResult` has `claims`, `unverified` and
  `blocking` in place of `records`, and so has the data of `bettong replay KIT`. New: `golden_too_large` (a contract
  with over 10,000 golden pairs) and `record_too_large` (a record over 16 MiB); the session that `audit.made_by` names
  may not attest. `invalid_verdict`, `missing_digest` and `duplicate_evidence` are gone. New schema numbers:
  `bettong.evidence/4`, `bettong.audit-report/3` and `bettong.manifest/4`.
- Breaking, with no conversion: the rows of a population are kept on disk. The asset `observations` lists packs of
  rows, sorted by unit, and `units` lists packs of `[claim_id, unit_ref, present]`; every other record is as before.
  `decode_population`, not `validate_population`, now raises `duplicate_record`, and it refuses a unit with more than
  1,000,000 rows (`unit_too_large`). `check_population` refuses packs that do not give each pair of the frame once
  (`frame_mismatch`). A run validates its contract once, not for each record.
- Breaking, with no conversion: a reader hands over text and Bettong reads it. `bettong.contract/2` declares the
  `tables` of a source and gives each claim a `check` and, for `lab`, its `fields`; `tolerances` and `rules` are gone.
  `decode` yields rows `{unit_ref, table, ref, values}` of text, and `check(claim_id, unit_ref, rows, contract)` gets
  the values read from them. `ClaimResult` loses `reported` and `tolerances_applied`: Bettong writes the published
  values into the evidence, as `reported.<table>.<field>`, so `publication.csv_columns` change with them.
  `NegativeControl`, `SyntheticCase` and `testing.observations` take text rows, `testing.unit_rows` is new, and
  `build_evidence` takes `reported`. A published number that is not there makes a unit `UNAVAILABLE`, as does a
  missing row for a claim that lists a number of its table. A repeated row, a missing or repeated key, or a number or
  number key outside its field's `whole`, `min` or `max` makes it `UNKNOWN`. That holds whatever the checker says,
  except `ERROR`. Controls and synthetic cases are judged after the same rules, and a control's result must be a
  `ClaimResult` that the pipeline would take. Differing population counts now turn
  only `SAT`, `UNSAT` and `TIMEOUT` into `UNKNOWN`, never `UNAVAILABLE`. A CSV column that a row's claim does not use,
  or a `reported.` column that no record has, shows `not used`. A `reported.` column must name a reported field that a
  claim uses. A claim result with an extra key in `derivation` or a subclaim, or with an assumption or a value in them
  that is not text, is refused. A number longer than 1,000 characters in lowest terms is invalid. `source_mismatch` is
  gone, `observation_invalid` is raised by `decode_population`, `duplicate_unit` means only a pair listed twice, and
  `rules_invalid` also covers a repeated claim id. A `linear` claim is refused at `check_population`
  (`linear_not_wired`). New schema numbers: `bettong.contract/2`, `bettong.evidence/3` and `bettong.rules/2`.
- `bettong.linear` decides linear systems over exact rationals, some unknowns whole, and problems whose equations
  hold maxima and minima, and returns a solution or a refutation that `check_point`, `check_refutation` and
  `check_answer` verify without Z3. Nothing in the pipeline uses it yet, and it is not part of the public API.
- `bettong.rules` turns declared tables and claims, with one unit's raw text, into a decision that `check_decision`
  rebuilds and re-checks. It adds the schema kind `rules`. The pipeline reads text with it, and does not yet decide
  `linear` claims. It is not part of the public API.
- A decision made elsewhere can be replayed: `rules.claim_rows` gives the rows it depends on, and
  `rules.replay_decision` says `verified`, `inconclusive` or `mismatch`. Checking has limits, so that a stranger's
  record cannot make it slow: `MAX_DECISION_BYTES`, `MAX_CLAIM_ROWS`, and bounds on the numbers and on the work of
  the certificates. `decide` never gives what `check_decision` refuses for its size: it answers `UNKNOWN` with
  `problem_too_large` or `certificate_too_large`. Deciding and checking are several times faster, with the same
  results; one equation over separate maxima or minima now fits without Z3, with a point of its own. A decision
  holds each distinct tree of a certificate once, with its number for every case (`rules.expand_certificate` writes
  them out), so that a month of hourly records is decided. A decision too large keeps its verdict and gives up the
  certificates of the wider run first. `replay_decision` decides again wherever a result is somebody's word, and
  compares every result.
- Rules have caps, so that a rule set cannot make reading a unit slow: 16 readings in a claim, 100 terms in a reading,
  8 factors in a term, 8 key columns in a table, 200 characters in a number written in a rule, 1024 bits of common
  denominator for the constants of a reading, and 1 MiB for all tables and claims. For each unit, the numbers read and
  their sums take at most 3300 bits, and the passes over rows times those bits at most 150 million. Keys are read once
  for all readings.
- A number with more than 640 digits, written out or as a value, is not a number, so that a text is read the same
  whatever the interpreter's digit limit.
- `lean/` holds a second checker of `bettong.linear` answers, with a proof that it accepts no wrong one. `make lean` builds it and
  compares the two checkers. Run it when one of them changed, and before a release.
- `parse_rational` raises `invalid_rational`, not a bare `ValueError`, when the interpreter's digit limit has been lowered.
- All checks run locally. The CI and Lean workflows are gone; only `release.yml`, which publishes to PyPI, is left.
- 2.0.0.dev0: several claims can share a unit. Evidence, audit, coverage, the CSV and replay kits have one row per
  pair of claim and unit. Breaking, with no conversion: `expected_units` returns `(claim_id, unit_ref)` tuples,
  reader rows name no claim, `check`, `NegativeControl`, `SyntheticCase` and `RegressionCase` take it,
  `recompute` returns counts per claim, and `regression.expected` is `{claim_id: {unit_ref: verdict}}`. A contract
  with text outcomes in `regression.expected` is refused.
- Each claim meets `promotion.min_coverage` on its own (`claim_coverage_below_minimum`, which replaces
  `coverage_below_minimum` and `claim_not_examined`). New refusals: `frame_mismatch`, when the reader later expects other
  pairs than `validate_population` judged, and `unexpected_unit`, which replaces `unexpected_claim`.
- A claim is decisive only when every reported number field it lists has a value. `publication.csv_columns` needs
  `unit_ref`, and `claim_id` when there are several claims (`contract_invalid`).
- New schema numbers: `bettong.audit-report/2`, `bettong.evidence/3` and `bettong.manifest/3`. Records, audits,
  manifests and kits made by 1.x are refused with their usual schema errors. An investigation with an edition
  promoted by 1.x cannot be corrected: it stays on 1.x, or starts again with a new ledger, data root and
  publication folder.

## 1.1.1

- First release for PyPI. The README's install steps and links work there. No code changed.

## 1.1.0

- The claim digest covers the evidence and the audit. Manifests have the schema `bettong.manifest/2`, with
  `evidence_content_sha256` and `audit_content_sha256`. `build_manifest` takes `evidence` and `audit`.
  `validate_manifest` takes `evidence` in place of `rows`, and `audit`, and refuses others (`evidence_mismatch`,
  `audit_mismatch`). Manifests made by 1.0.0 are not accepted. An investigation with an
  edition promoted by 1.0.0 cannot be corrected by 1.1.0: it stays on 1.0.0, or starts
  again with a new ledger, data root and publication folder.
- `KitResult` and `bettong replay` report the `claim_digest` and `status` of a kit's manifest, null without one.
- An empty path argument is a usage error. It meant the current directory.
- A command whose envelope stdout does not take, closed at start included, fails with `write_failed`, and its exit
  code and log line agree. With stderr closed at start, the log line is dropped, where it followed the envelope.
- `run_solver` returns ERROR for a payload with deeply nested names, where it raised `RecursionError`. A TIMEOUT always has the detail
  `timeout`, so it cannot change the claim digest.
- Qualification and attestation report known failures as `not_qualified`, also when the budget ends the replay.
- `freeze_contract` refuses (`ledger_moved`) when another event was added since it read the ledger.
- `qualify` counts a SAT among several golden verdicts as a consistent case.
- A local file that grows while it is copied cannot pass the byte budget (`object_too_large`).

## 1.0.0

- Canonical JSON, SHA-256 helpers, and digest sealing with tamper detection.
- Exact rational parsing and scaling to integers; no float-derived verdicts.
- JSON Schemas for contracts, data sources, evidence, audit reports, manifests, ledger events, attestations, exceptions, capabilities, and run state, validated on load.
- Hash-pinned contracts with exploratory, frozen and prospective modes.
- Content-addressed store, bounded HTTPS-only fetch with host allowlist, and policy loaded from committed config.
- Solver verdicts (SAT, UNSAT, UNKNOWN, TIMEOUT, ERROR, UNAVAILABLE) with an optional Z3 runner and a fake solver for tests.
- Evidence sealing and replay, audit coverage checks, golden regression, and negative controls.
- A pipeline of twelve resumable phases over lab adapters (reader, checker, independent recount, replay, formatter), with corrections of promoted editions.
- A Lean bridge that runs a lab's re-decider without a shell, and `check_agreement` to combine verdicts from several methods.
- Publication candidates, separate verifier attestation, promotion gates, and offline replay kits.
- Hash-chained ledger with resumable run state.
- `bettong` CLI with JSON envelopes and documented exit codes.
- `lab_main`, the command line of a lab's own investigation.
- `bettong init` scaffold for a new investigation inside a consumer repository, with an agent guide.
- `bettong.testing` helpers for labs, and an offline synthetic example.
