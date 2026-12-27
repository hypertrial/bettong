# Changelog

## 3.0.0.dev0

- Compare ordered reports, retain ties and missing slots, and replay private projected comparisons from a trusted digest. Calculate strict mean tolerances and signed substitution effects.

- Replay both hourly editions from a private kit and recover a corrected delivery after interruption.

- Bind private corrected hourly candidates and their independent attestation to both editions.

- Rebuild corrected hourly audits and contradiction reviews against both editions.

- Recompute both private hourly editions and check every corrected decision against frozen truth.

- Stage exact synthetic correction files from pinned sparse edits for independent reader comparison.

- Stream exact evidence CSVs on demand for newly opted-in frozen synthetic hourly contracts.

- Archive and fully replay the original private hourly edition before opening a data correction.

- Bind private first-hourly delivery to an attested CSV and support recovery and disconnected replay.

- Add `bettong compile` for data-independent routing and bounded slow-claim declarations.
- Require both readers to agree on stored text including surrounding spaces.
- Improve public draft diagnostics and bound traversal memory for deeply nested inputs.
- Add the wheel-bound development evaluator, exact reference checks and streaming tree primitives.
- Run independent hourly readers in bounded groups and audit the first exposure by full replay.
- Bind synthetic scale trials to independent answer digests and exact inconclusive counts before execution.
- Rebuild the first hourly audit during qualification and select contradiction reviews with bounded memory.
- Separate focused, routine, native and full verification. Both memory tests run in full verification.

This development build is unqualified. Keep released investigations in their original environments.

## 2.0.0

### Moving from 1.x

Start a new investigation with new storage and a new ledger. Keep existing publications, kits and their original
software together. There is no in-place conversion or cross-version correction. See [Moving from 1.x](docs/MIGRATION.md).

- The current formats include `bettong.contract/4`, `bettong.rules/2`, `bettong.evidence/6`, `bettong.audit-report/7`,
  `bettong.manifest/6` and `bettong.attestation/3`.
- Several claims can share a unit. Supply expected claim and unit pairs and index regression results by claim and
  then unit. Each claim must reach its own coverage threshold and have a decided unit.
- Replace the recount with an independent second reader of raw files. The first pass compares rows. The audit asks
  for verdicts separately. Pin checker files for lab claims. The independent engine is `none` or `lean`.
- The unused exception register, `Store.parser_key`, `Store.cache_get`, `Store.cache_put`, `bettong.exact.interval`
  and `bettong.exact.contains` are removed. Independent coverage checking and the store size limit remain available.

### Rules and review

- Declare tables, keys, dates, missing codes, units and rounding conventions. Bettong checks linear equations with
  exact rational arithmetic, including whole unknowns. Oversized problems or unclear precision can yield `UNKNOWN`.
  A separate Lean checker verifies supported certificates.
- Bind the rule to source documents and an independent worked example before freezing it. Full and compact example
  files seal the original input. Use `bettong example` to inspect a draft.
- The ledger records the start of checking. Later readings stay visible but do not enter the headline result.
  Independent reviewers examine selected contradictions, including up to 20 ordinary cases per claim. Flagged
  cases have separate selection rules. Overturning a blocking finding needs two additional independent reviewers.
  A rule correction preserves the original result alongside the corrected one.
- Restricted material requires private publications and kits. Only disclosure-checked aggregate summaries can be
  exported publicly. See [Review contradictions](docs/REVIEW.md).

### Storage and replay

- Rows and evidence use on-disk packs. Opening the store for writing clears its scratch directory. Keep other files
  elsewhere. `bettong check` estimates budget needs. Select 1 to 256 workers.
- External readers are checked before and after execution. Repeat comparisons that lack a required program digest.
  Helpers in the same process group are stopped together. A recorded evidence failure takes priority over timeout.
- Use `bettong kit` or the lab's kit command to build and check a replay kit. Decisive declared arithmetic can be
  checked offline from sealed rows. Some records need a lab adapter or solver. Check the published digest and status
  separately. A kit cannot authenticate source material or establish ledger history.

### Distribution

- Python 3.12 is required. Project links, scaffold instructions and worked-example outlines point to the matching
  release guides. Obtain the synthetic example and guides from the tagged repository.
- Run `make verify` and `make lean` locally. The tag-triggered release workflow repeats verification and publishes
  with Trusted Publishing. It does not run Lean.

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
