# Changelog

## 4.2.1 - 2027-01-01

4.2.0 was tagged but never published because its release verification failed on Linux, so 4.2.1 is the first published release of these changes.

- The wheel hook checks build paths before it probes any file, and refuses an unreadable Cargo config by name.
- The wheel no longer carries the builder's home directory or build paths: the engine is compiled with `--remap-path-prefix`, and the build refuses a wheel that contains one.
- `tested_by` may name a `lab` claim. The rows summed then hold exactly the numbers that the study's checker tested, and the published total relates to their sum as the total claim's own relation and tolerance say: it rests on `lab` verdicts, and the Lean checker covers only the total claim's arithmetic. Each number it uses must be in the `lab` claim's `fields` (`tested_by_unpinned`) and be recomputed exactly as its row holds it, under `table.field`, or under `field` when that name is unambiguous (`join_undecided`).
- Lines for the checker carry a unit's rows, and it works out counts and unweighted sums of exact cells itself, except those used as `times` factors, which Python still works out. A checker that cannot read such lines is refused with `checker_rows_unsupported`.
- A record table may declare `tested_by`, the id of a `linear` claim. The audit gate and kit verification then require its rows to be exactly the reported rows that the claim's units tested, each member under its total by the unit name `total/...` (`join_mismatch`, `join_undecided`, `join_contradicted`). The compiled route refuses it with `tested_by_unsupported`.
- A `where` filter of a `linear` claim may test an exact number field, less another one if `minus` is given, against `at_least` and `at_most`. A worked example needs a row inside and one outside each such filter. The native route refuses them with `range_filter_unsupported`.

## 4.1.0

- Report checked worksheet bounds and parent unit labels. Distinguish an absent label from a match. Show the authorized array selector as one object and diagnose accidental list wrapping.
- Require independent review of extra authored reports and invalidate clearance when the reviewed content changes.

- Expand an explicitly authorized parent array, validate its optional exact ID roster and pin the source through replay. Keep the synthetic control copy separate.
- Include ordered mapped table digests, observed differences and census metric checks in private reports. Preserve unknown verdicts and the manual handoff’s private envelope.
- Account for read-only Python discovery and detect additional authored reports for independent review.

- Compile approved intent or pinned overrides into explicit jobs. Screen workspace metadata and report missing decisions before calculation.
- Include coverage, source rows, revision details and local verification status in the private handoff. Retrieve ordinal ranges without repeating verification.
- Require authenticated execution receipts on protected revision grants. Add opt-in structured and MCP adapters, a portable skill and concurrent trajectory accounting.

- Reject invalid workbook namespace bases before freeze and return a screened correction for standalone and suite declarations. Report fresh proof execution on full census and revision replays that check a nonempty batch.

- Review unresolved scope decisions before opening sources. Reject duplicate question IDs, incomplete grants and unbound checks. Link both the original requests and the generated findings to coverage.
- Inspect several authorized files together, use `--brief` for compact JSON metadata and resolve pinned template mappings by header position. Identify valid census rows outside the preview with `report_only_ranges`. Compare externally pinned freezes, including source, environment and restoration changes.
- Extend isolated synthetic controls to threshold censuses, disposable revision evidence and mixed suites. Clarify unit assumptions in nested reports.
- Exercise host grant ordering, paired pre-freeze views, session teardown and revoked access in a scripted macOS rehearsal. Preserve failed attempts when accounting for replay retries. Trial12 passed both rounds of local synthetic acceptance after earlier comparisons fell short. Release and migration require separate authorization.

## 4.1.0.dev4

- Validate all five reconciliation profiles with `prepare`. Inspect bounded metadata, expand a pinned template, compare declarations and check synthetic controls.
- Follow the pinned freeze command through fresh replay. Use `run` on a trusted host for private receipts and recovery. Supply the authorized scope or explicitly restrict exploration to a snapshot.
- Bind scoped reports to membership decisions and required checks. Retrieve numbered findings and pages of exceptions with `lookup` without launching the checker.
- Add development-only independent readers, a macOS boundary probe and comparison accounting. Independent qualification remains open.

## 4.1.0.dev3

- Reject whitespace-only term identities in nested balances and local reconstruction. Preserve exact nonblank IDs and independently supported ordering checks.

- Preserve missing-value changes when key multiplicity changes. Keep nested proof certificates in sealed evidence when sizing a verified handoff or a finding lookup.

- `investigate --frozen DIGEST --verify --handoff` validates the pre-run freeze before calculation and after replay. Missing or changed records block the handoff.

- `plan --freeze --summary` returns compact pins while retaining full private bindings. Verified summaries include source operands and references to numbered findings.

- `bettong capabilities --task start` gives one compact workflow with examples for all five reconciliation profiles.
- `bettong plan --before-revision --stage TARGET --sources DIR` copies declared inputs to private scratch and records the intended change before execution.

## 4.1.0.dev2

- Choose a recipe from `bettong capabilities --task index`. A separate item-unit mapping can now require each selected nested count to carry the declared unit. Missing or conflicting units block affected checks.
- Inspect bounded JSON shapes before declaring mappings. The result contains paths and types without field values or inferred populations.
- Cross-check local source operands before saving a private handoff. Request a bounded private summary with job pins, signed differences and gaps. Independent verification is still required.
- Shorten the installed manual to fit a 24,000-byte command response.

## 4.1.0.dev1

- Freeze declared mappings and pre-run revision inputs. Save a private report after full local replay and retrieve individual findings with both pins.

- Add compact profile discovery, shared declarations and ordered suites. Investigate and freshly replay a pinned plan with `--verify`, returning a private handoff.
- Batch ordered proof questions with integrity checks. Report missing-state changes and check declared deletion-only repairs and restored bytes.

## 4.0.0

- Kill and reap the second reader and proof checker even when Ctrl-C arrives during launch.

- Check a complete CSV snapshot against an independent count, with exact sums by threshold. Compare keyed CSV outputs across editions and require the restored program to match the pinned digest before reconciliation.

- Guide operators through every supported input, independent cross-checks, protected edit decisions, repair instructions checked against the tested patch and rollback.

- Check one file or a batch of nested JSON balances by parent, period occurrence and group ID. Replay separate proofs for count ordering and conditional totals. Preserve incomplete units and explain missing terms.

- Add a bounded private workflow for reconciling exact sums, counts, means and extrema across two sources and comparing pinned revisions. Support delimited text, JSON arrays and lines, bounded text archives, minimal inline-text workbooks and reproducible text-only Parquet. Discover the installed guide with `bettong capabilities --task reconciliation`. Keep local proof replay separate from qualification.

- Allow matching measurement headers across tables, reject ZIP links regardless of creator and nested archives even in unselected members, accept dense worksheets through the 10,000-cell limit and report changes to independent Parquet CSV exports.

- Correct the role guidance in `Run.status()` for private hourly investigations. Report unfinished delivery when the pointer was written but the promotion checkpoint was not saved.

## 3.0.0

### Investigation and replay

- Use `bettong compile` to route claims before reading the data and declare bounds for slow claims.
- Require readers to agree on stored text, including surrounding spaces. Improve draft diagnostics and bound traversal memory for deeply nested inputs.
- Freeze a report frame, compare original tokens and check exact differences with Lean. Calculate strict mean tolerances and signed substitution effects.
- Search ordered populations across signed minute shifts. Keep tied occurrences, incomplete candidates and empty results. Account for exclusions separately for targets and candidates.
- Commit reader agreement before results. Bind the search to extraction receipts and repeat the complete comparison from trusted digests.
- Bind a version 2 review to a specific verification event, its participants and the search history. Existing version 1 projection reviews retain their original scope.
- Transfer private source files with an authenticated object manifest and verify the delivered bytes.

### Hourly investigations

- Package the development evaluator with exact reference checks and streaming evidence trees. Run independent readers in bounded groups and fully replay the first exposure.
- Rebuild the audit during qualification and select contradiction reviews with bounded memory. Bind the original delivery to the attested CSV.
- Freeze independent truth digests and exact inconclusive counts before synthetic scale trials. Opted-in synthetic contracts can serve exact CSV bytes on demand and reconstruct corrections from pinned sparse edits.
- Archive and replay the original before opening a correction. Bind corrected audits, reviews, candidates and independent attestation to both editions.
- Check every corrected decision against frozen truth. Recover interrupted deliveries and replay both editions from a private disconnected kit.

### Verification and packaging

- Separate focused, routine, native and full verification. Full verification runs both memory tests.
- Supply one Python 3.12 Apple Silicon wheel with the Rust engine and Lean checker. Verify its SHA-256 against the annotated release tag.
- Target macOS 27.0 and test on macOS 27.3 only. macOS 27.0 itself was not tested. No Linux wheel or source distribution is included in 3.0.0.

Keep existing investigations in their original environments until separately verified.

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
