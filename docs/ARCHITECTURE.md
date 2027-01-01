# Bettong architecture

Bettong is a Python library, a command line and a scaffold for data-consistency investigations. It runs the
checks under a frozen contract, records each step in a hash-chained ledger, and blocks publication until the
gates pass. Bettong holds no investigation. Each lab keeps its data, contracts, publications and domain code
in its own repository.

For the steps a lab follows, see [ADOPTION.md](ADOPTION.md).

## The boundary with a lab

Bettong supplies the machinery: contract freezing, the store, the policy-checked download, the ledger, the
phase order and gates, sealed evidence, audit coverage, publication, replay kits, the command line and the
scaffold.

A lab supplies the domain:

- A reader that turns one source file into rows of text. A claim is `linear`, a rule in the contract that Bettong
  decides itself ([RULES.md](RULES.md)), or `lab`: then also a checker that decides it for one unit from the values
  Bettong read.
- A second reader: its own program that reads the raw files again, in any language, named in the contract.
- Where needed: a Lean re-decider, a formatter for publication text and figure, and negative controls.
- The contract, the golden file, the source registry and the synthetic cases.
- A thin command line that calls `lab_main`, or the pipeline functions directly.

Rules at the boundary: a lab imports Bettong and never copies its source. Adapters exchange JSON-serialisable
dicts, which Bettong passes as copies. A `BettongError` from lab code keeps its code and
`next_action`, except the codes in `errors.NOT_JUDGED`. Any other exception becomes `adapter_failed`. The text of
the exception is dropped, and only its type name is kept.

## Modules

One line each, in `src/bettong/`:

- `__init__`: the public exports.
- `errors`: `BettongError` and its four subclasses, each with a stable code, a next action and an exit code.
- `canonical`: canonical JSON, SHA-256 digests, sealed records, strict JSON loading and atomic writes.
- `exact`: exact rational parsing, formatting and scaling, and SMT-LIB literals.
- `schemas`: the JSON Schema of each record kind, and validation against it.
- `rules`: the tables and claims of a contract, and the one place that reads a unit's text into numbers.
- `documents`: the manuals a contract cites, the quotes from them and the days on which they apply.
- `wording`: a contract in words, and what the author of its worked example is told.
- `compare`: the author's statement of the rule beside the contract's.
- `example`: the cases of a worked example, and the values of both sides of an equation.
- `contracts`: loading, validating and hashing contracts and source registries.
- `policy`: the policy and budgets of a contract, the usage counters and the gate result.
- `store`: the content-addressed store: originals, parser cache, assets (JSON, zip and packs of JSON lines), the latest
  and candidate pointers, and an external merge sort in a scratch folder.
- `fetch`: HTTPS downloads into the store, through the host allowlist.
- `ledger`: actors, the hash-chained ledger, the run state and attestations.
- `solver`: verdicts, and the Z3 runner for SMT-LIB payloads.
- `leanbridge`: runs a lab's external re-decider, and combines verdicts from several methods.
- `headline`: streams the verdict-bearing counts used by the audit and replay kit.
- `history`: matches readings and units against earlier ledger events.
- `review`: selects contradiction entries and prepares private evidence sheets.
- `findings`: validates independent submissions and derives their effect from ledger history.
- `corrections`: checks declarations that replace previously exposed rules.
- `privacy`: derives sticky restrictions and checks private destinations and aggregate disclosure.
- `checker`: checks the pinned files of lab checkers.
- `second`: runs the second reader on copies of its files and the raw files, sorts its output on disk, and compares
  it with our rows, pairs and verdicts.
- `worker`: a pool of child processes that run Bettong's own tasks and give the results back in job order. It does
  the full check of packs of evidence read from disk.
- `evidence`: sealed evidence records built from a checker's result, the one function that reads them in packs, and
  their offline replay.
- `audit`: verdict tallies and coverage checks.
- `regression`: the golden-file comparison, negative controls and the qualify gate.
- `publication`: manifests, evidence rows and CSV, derived text and figure, and the claim digest. The claim digest
  covers the audit but `made_by` and `inputs`, so its frame, its counts, total and per claim, and the digests of
  the packs of evidence.
- `replaykit`: replay kits, folders that anyone can check offline.
- `pipeline`: the adapter protocols, `Run` and the twelve phase functions.
- `testing`: synthetic cases, a fake solver and a stub transport for offline tests.
- `scaffold`: the file tree that `bettong init` writes, built from the templates.
- `cli`: the `bettong` command, `lab_main`, and the one place that prints the envelope.
- `templates/investigation/`: the files `init` writes, including the agent guide.

## The phases

The pipeline runs twelve phases in this order. Each phase appends a ledger event; `check_population` also writes
a separate `results_started` marker before decisions.

1. `freeze_contract` (operator): checks the documents, the quotes and the worked example, seals the contract in
   place and pins its hash in the ledger.
2. `register_sources` (operator): reads the source registry.
3. `acquire_sources` (operator): downloads or copies the raw files into the store.
4. `decode_population` (operator): runs the reader over each raw file, sorts the rows on disk and stores them in
   packs of whole units, so that they are never all in memory. It refuses a row that is there twice.
5. `validate_population` (operator): checks the units of the packs against the expected pairs: no row outside the
   frame.
6. `compare_readers` (operator or falsifier): runs the second reader and compares its rows and pairs with ours, before any claim
   is decided.
7. `check_population` (operator): decides each pair of a `linear` claim from its rows, or runs the checker on a pair
   of a `lab` claim and a second method for each decisive verdict, and stores the records in packs, one for each pack
   of rows and claim.
8. `build_audit_report` (operator): counts the verdicts from the packs, compares those of `lab` claims with the
   second reader's, checks coverage and writes the audit.
9. `qualify_investigation` (operator or falsifier): runs the gates that need no attestation and selects review entries. Independent falsifier sessions review them before a candidate.
10. `build_publication_candidate` (operator): checks current findings and builds the candidate manifest and permitted files.
11. `attest_publication` (verifier): runs every check again in its own session, then signs the claim digest.
12. `promote_publication` (operator or verifier): records the edition in the ledger, then writes the files.

Before a contract is frozen, another session states its rule again from the documents, without having seen it, and
works a few cases by hand (`record_example`, role `scaffolder`). Freezing compares the two statements; both readers
read the cases' raw files at `compare_readers`, and qualification decides the cases.

A claim whose tables are dated is decided under the readings whose documents cover the days of the unit's rows. Each
record names the readings left out, and every check of the record, in a kit too, works that out again from its rows.

Side paths outside the order: `record_example`, `replay_evidence_record` and `replay_evidence_records` run in any role, and
`open_correction` runs as operator after a promotion. `replay_evidence_records` replays the whole evidence in one
pass over its packs and records one event.

A `declared` record, of a `linear` claim, holds the unit's rows and the decision. Its second method is the check
that every replay makes: the decision follows from the rows under the contract's rules, and the verdict and reported
values from both. No solver runs for that check. An `UNKNOWN` that the solver gave a reason for is decided again
inside the pipeline. When `solver.independent.engine` is `lean`, qualification and attestation also give
every certificate to the contract's checker, such as the proven one in `lean/`, one process for a pack of records.
A line carries the unit's rows for counts and unweighted sums of exact cells, which the checker works out itself; other
terms reach it as Bettong folded them (`docs/RULES.md` lists them).

A decisive verdict (SAT or UNSAT) of a `lab` claim needs a second method for its derivation: `smtlib` goes to the solver,
`lean-input` to the Lean bridge, and `exact` to the lab's replay adapter. `check_agreement` combines the results.
An ERROR, or a SAT and an UNSAT together, gives ERROR. When `solver.independent.engine` is `lean`, the
Lean bridge decides every decisive unit too. The contract pins the SHA-256 of the program it starts: a phase starts
the absolute path that it hashed, and hashes it again before it passes. A checker swapped and put back within one phase
is not noticed. A record that it decided is decided by it again at each replay inside
the pipeline.

### Gates

- Contract: the file validates and its hash matches. A frozen version cannot change.
- Evidence: each record is sealed, its payload matches its digest, and its verdict derives again. Every reader
  also checks that the records are in strict order of claim and unit, under one contract, and in the listed packs.
- Audit: coverage meets `promotion.min_coverage` with no unexplained gap. Inconclusive units stay within
  `promotion.max_inconclusive`. Missing and blocked units fail.
- Claims: each claim has at least one decided unit and meets `promotion.min_coverage` on its own
  (`claim_coverage_below_minimum`).
- Second reader: it reads the same rows and expects the same pairs, unit by unit, and no pair of a `lab` claim is SAT
  on one side and UNSAT on the other. Unless the contract is exploratory, no such pair is decided by one side only.
  Only an exploratory contract may give a reason instead of a program.
- Qualification: the golden file gives its expected verdicts, each control gives its expected verdict, and every
  decisive record replays.
- Attestation: the verifier's session holds no other role in the investigation, and the attestation makes every
  statement the contract requires.
- Budgets: the charge that would pass a cap is refused with `budget_exceeded`. Runtime, received bytes and earlier
  charges stay spent.
- Publication: `can_promote` collects every failed gate. A contradiction never fails a gate, with one
  exception: a `SAT` total is blocked (`join_contradicted`) when a unit it sums is contradictory.

### The second reader

Every other check starts from the rows that the lab's reader handed over, so a reader that misreads a file passes all
of them. The second reader is a program of its own, written from the raw format, that Bettong runs on copies of the raw
files. Rows are compared as text, unit by unit, so two errors that would cancel in a total are both found, and the
error names tables and claims. The run stops; neither side is taken as right. A `lab` claim has no rule in the
contract, so the program also decides it itself. Before the check it receives `verdicts: false` and must not emit
verdicts. The audit runs it again with `verdicts: true`, compares rows and pairs again, then compares its verdicts. The verdicts of `linear` claims are not compared: the second reader checks the reading of the data, not the
rule, and a wrong rule or limit in the contract passes it. The verifier runs the program again.

The contract's command is a listed file, or an interpreter and a listed file as the second word, with no option between
them; after that file no absolute path and no `..`. What the interpreter is, is not judged, and a changed one is not
noticed from one comparison to the next. Its SHA-256 is in the event of `compare_readers`, and attestation starts the
same bytes or none (`command_changed`). A listed file that runs or imports something else is not seen, and neither is
what an interpreter loads by itself. A falsifier may compare again at any time; also a comparison that agrees sends the
investigation back to `compare_readers`.

It does not find a misunderstanding that both programs share: of the format, of what a field means, or of a rule. It is
not a sandbox: the program runs as the same user, with the network and the disk, in a folder below the data root from
which it could look into the store, and is limited in time and output. That is a guard against accidents, not against
an author who wants to cheat. Its files are pinned by hash; what they call is not.

### Results and history

Before any decision, each `check_population` attempt fsyncs its own `results_started` event, including retries.
It pins the inputs, contract, version and reading bases. An attempt proved to have completed no decisions does not
count; without that proof it does. The earliest counting event containing a unit determines which readings were in
time. Matching uses reading bases rather than names, against one best-matching earlier claim. Golden pairs count too.
A new reading or a lower timeout is late; an omitted earlier reading can prevent a contradiction. Changed rows are
counted separately. The sealed evidence retains these marks, and qualification, attestation and promotion check them
against the ledger prefix. Missing earlier assets block the run.

The audit and manifest include a headline with timely verdicts, reading and wider-limit counts and historical
changes. The manifest places it before the lab text and includes it in the claim digest. A replay kit recounts what
it can from records, but its history is as stated, not checked: it does not contain the ledger. Another ledger or
folder, renamed units, or a direct call to `rules.decide` can hide prior exposure.

## Processes

A pack of evidence read from disk is checked in full (schema, seals, order, one claim, one contract) once for a
session, or once for a kit verification, and remembered by the SHA-256 of the bytes that were read. A later pass reads
and hashes the bytes again, and compares what was remembered: the entry, the contract, the sources, the listed packs
and the order across packs. Nothing of this is stored, and attestation and kit verification, each in its own session
or call, do their own full check. Records that a caller gives as objects are checked in full every time.

The full check, and the cutting down of records to what a pass needs, run in child processes that import Bettong only;
with one worker, or fewer than four packs, in the main process. A worker gets the path of a pack and the digest the
main process computed, refuses other bytes, and writes nothing. Workers also decide the units of `linear` claims and
check `declared` records, and start the checker of `lean/` when it is asked. The main process reads and hashes every pack first, decides what holds across packs, keeps
the totals, and alone writes the ledger. Everything of the lab runs there too: the reader, checker, replay, formatter
and re-decider. Results, errors, events and every stored byte are the same for any number of workers.

## Modes

- exploratory: the default. The contract may still change, and ledger events name the mode in their action. Only
  a preliminary candidate can be built, and only when `publication.allow_preliminary` is true. A preliminary
  manifest cannot be attested or promoted.
- frozen: `freeze_contract` stamps `content_sha256`, sets the mode and records a freeze event. A frozen version
  never changes. Once the ledger pins an exploratory version, that version cannot run as exploratory again
  (`contract_version_frozen`).
- prospective: a version fixed before its data is seen. It is frozen the same way, and version N must already be
  frozen (`previous_version_not_frozen`).

The audit's frame kind follows the mode: discovery, confirmation or prospective. A publication moves through
`draft`, `candidate`, `attested` and `promoted`, and a superseded edition becomes `retired`.

## The run state machine

A `Run` holds the contract, its policy, the store, the ledger, the run state and the usage counters. Opening it
verifies the ledger against every saved state head of the investigation, and refuses a data root that another
investigation uses (`data_root_shared`).

Each phase checks the ledger head, the role and the phase before it, then checks the remaining runtime. It does
its work, stores its assets, and appends one ledger event with status `ok`, `blocked` or `failed`. Then it saves
the run state. A success replaces the phase's digests and drops those of later phases. A failure keeps the last
good digests. Re-running a completed phase clears the digests of all later phases.

A `BlockedError` is a normal stop: the lab fixes the cause and runs the phase again. An unexpected exception is
recorded as `internal`, and an interrupt as `interrupted`. The state file is
`<data root>/state/<contract content sha256>.json`, so a changed contract starts with a clean state.

## Ledger-first promotion, corrections and resume

The ledger is append-only JSONL, one per investigation. Each event carries `seq`, `prev_hash` and `hash`, and
appends are made under a file lock and fsynced.

Promotion judges every gate, checks the target paths, then appends the promotion event. That event makes the
edition current, and it is refused when the ledger head has moved (`ledger_moved`). Then the files are written:
the evidence CSV, the figure, the edition manifest, the superseded manifest if it is missing, and the retirement
notice. The latest pointer moves last, then the state is saved. If a promotion is cut short, running
`promote_publication` again writes the missing files of the recorded edition, and no other edition. A file that
exists with different bytes is refused (`publication_conflict`).

A correction opens a new state that supersedes the promoted edition. Its reason becomes the event's action, so it
holds no data. The old edition is never edited. The correction runs under the same contract or a newer version,
because an older one cannot supersede a newer edition (`contract_version_older`).

Resume needs only the ledger and the run state. A later session opens the run, verifies the ledger against the
saved head, and continues. A phase out of order is refused (`phase_out_of_order`).

## Trust model

There are four roles: `operator`, `falsifier`, `verifier` and `scaffolder`. Each phase names the roles that may
run it (`role_not_allowed` otherwise). The scaffolder role can initialize a project or record an example. Use a separate
session for the example. The first successful freeze of a version pins an earlier record by event hash. Its
author may do no other work in that investigation (`same_session`). A refused role or session check leaves
the author eligible. A mismatch in any phase, including exploration, rules out changes from an author who
had already attempted a record. A corrected contract can use the same file recorded again by the original author.
The verifier checks both rules and derives the audit's example facts from the verified files and ledger.
Promotion rechecks the author's history even when recovering from a failed publication write.

There are no human gates. The verifier's attestation is the only sign-off. It is an agent's ledger event that
signs the claim digest and four statements: `evidence_replayed`, `second_reader_agrees`, `regression_passed` and
`coverage_met`.

Separation of duties is enforced by the ledger. Attestation is refused (`same_session`) for any session that took part
in another role at any time, ran another phase in the investigation, or is named in `audit.made_by`. Promotion checks
the attestation against the ledger again, and refuses after a later doubt (`attestation_outdated`).

Re-running the checks is what stops a false result from being attested. `attest_publication` does not reuse the
operator's qualification. It recomputes the audit from the evidence, replays the decisive records, runs the golden
file, the controls and the second reader on the raw files, and rebuilds the manifest.

Session ids are self-declared. Re-running the checks stops a false result from being attested, but it does not stop
one agent from playing two roles under two session ids. That depends on the agents following their guide, and on
the ledger record.

Other points. Credentials come from a callable that the lab injects, and Bettong never logs or stores them. A
download host must be allowed by both the contract's policy and the source's endpoint hosts, over HTTPS only.
Forged ledgers are out of scope: a hand-written promotion event cannot publish an edition that no attestation
covers, but a forged event can publish one that was doubted.

## What Bettong cannot catch

- The same wrong idea in the contract and in the example: two sessions that misread a manual alike agree.
- A wrong description or meaning in the contract that leads the author the same way. `check` warns about digits in them.
- A word of the rule language that both misunderstand in a way no case shows.
- A field or flag that neither declared, and a mistake that happens to agree in every case worked.
- That a text copy is the manual, that a quote supports its reading, and that the author did not look at the
  contract: sessions are self-declared. A replay kit checks none of the quotes, copies, sessions or the example.

## Known limits

Ledger and state:

- The hash chain alone cannot show that the last events were dropped, or rewritten and hashed again. The saved head
  in the run state can, and `bettong check` compares it.
- A hard kill loses the spend of that phase. Deleting a state file resets its contract's budgets.
- An investigation has one ledger and one data root. If the root that recorded an edition is lost, no other root
  can correct it.
- Session ids are compared as plain text.
- The `next_action` of a lab error goes into the ledger, so it must hold no data.

Verification:

- Attestation does not run the lab's reader on the raw files, nor recheck the checker's results. It runs the second
  reader on them, which shows that another program reads the same rows, not that both read them right.
- The golden file is judged at qualification and attestation, not again at promotion.
- Published values are read by Bettong from the reader's text, so they are only as true as the reader. Nothing
  checks that the checker's recomputed values and population counts match its rows. Only null fields are checked.
- A unit whose expected and observed counts differ is never SAT, UNSAT or TIMEOUT: it becomes UNKNOWN. UNAVAILABLE
  is never changed by counts. A unit without records reports 0 and 0, and is UNAVAILABLE.
- A record's source names one file. With reported tables from several files it names one of them.
- Promotion counts from its ledger event. A check that fails after promotion is answered by a correction.
- Any phase event after the attestation outdates it, even a successful one, except promotion and a refusal with a
  code in `errors.NOT_JUDGED`. A reproduction
  (fetch through candidate again) does this too, so a new attestation is needed.

Solver and concurrency:

- The Z3 runner accepts a fixed subset of SMT-LIB. Checkers must multiply out variable denominators.
- `run_solver` resets Z3's process-wide parameters on every call. That affects every Z3 user in the process.
- `Store` and `Usage` are not thread-safe. Use one per thread, or a lock.

Replay kits, publication and budgets:

- A kit shows how many units are missing, not which ones.
- A kit holds what the second reader agreed on and the hashes of its files, not the program, and replay runs neither.
- A record holds the rows its verdict rests on. Qualification and attestation compare them with the packs of rows that
  the run read; a kit holds no such packs, so offline nothing shows that a row was left out or changed before the
  record was sealed. Compare the kit's `claim_digest` with the published one.
- `bettong replay` has no re-decider, so it verifies `smtlib` records with the solver alone, also when the contract
  requires a re-decider. The lab's own `replay` verb runs both.
- A kit cannot check the manifest's text or figure without the lab's formatter, nor the ledger event that the
  attestation names.
- `SHA256SUMS` shows integrity, not authorship.
- The claim digest leaves out what names a session: the audit's `made_by` (package version, git revision, role,
  agent and session of the evidence) and `inputs`, and the manifest's `status` and `attestation`. A kit holds
  `made_by` to `inputs.evidence`, the digest of the evidence index, but cannot show that both were altered together.
  So its check that the attesting session did not make the evidence rests on an id that a forger who redoes that
  digest could edit.
- The ledger can show it. `build_replay_kit` writes canonical bytes, so the `SHA256SUMS` entries of `audit.json`,
  `attestation.json` and `manifest.json` equal their digests in the store. Compare them with the ledger's events:
  `audit.json` with the input `audit` of the `attest_publication` event, `attestation.json` with its output
  `attestation`, and the promoted `manifest.json` with the output `edition` of the `promote_publication` event. The
  audit holds `made_by` and the digest of each pack, so a matching `audit.json` pins those too.
- `bettong replay` exits 0 for any kit whose records replay. Compare the `claim_digest` and `status` it reports with
  the publication or the ledger to know that the kit is the published claim.
- A kit without a manifest, or with a draft, binds its evidence and audit to no claim.
- A hidden file such as `.DS_Store` makes a kit fail (`kit_unlisted_file`).
- A CSV cell that a spreadsheet could read as a formula gets one leading apostrophe. Remove it to recover the value.
- The runtime budget is not a hard stop: a stalled download can overrun it by one read timeout.
- The path of a source URL is published, so it must hold no secret. The query is never recorded.
- `terms_url` and `attribution` are free text, and Bettong does not check them as URLs.
- Two runs over the same inputs give the same claim digest, evidence CSV and figure. The edition file differs,
  because it cites a timed attestation.
- The claim digest covers the digests of the packs, so it depends on `PACK_UNITS`, `PACK_ROWS` and `PACK_BYTES` in
  `pipeline`. A change to one of them changes the digest of an identical result.
- `max_total_bytes` and `max_objects` count the acquired source files only, not assets or publication files.
- `check` ignores hidden `.tmp` files left by a crash. Do not treat them as results.

## Review and restricted material

The selection contains hashes and metadata, with evidence supplied in private sheets. Findings are stored as assets
and their ledger events bind their digests. Candidate, attestation, promotion, retry and export rederive the review
decision and restrictions from history. Two independent falsifier sessions can clear a mistaken blocking finding.
Changes in findings or restrictions require a fresh candidate and attestation. [REVIEW.md](REVIEW.md) specifies the
selection, submission and correction rules. Kits cannot independently reconstruct ledger history.

Restricted hashes remain restricted after later registry changes. A restricted candidate omits individual publication
files and formatter output. Promotion and kits require private destinations and explicit consent to private output.
Only a checked aggregate can be released publicly, under the disclosure and overlap rules in the review guide.


### Checks at lab boundaries

A compact worked example expands to the same checked object as the full form. The recorded digest covers the
original authored bytes. No case or verdict is filled in from the contract. See [the author guide](EXAMPLE.md).

The store's destination policy uses the local Git command with fixed read-only operations and no shell. It
inspects the path before the writer opens, including existing store subdirectories that are separate checkouts.
A checkout with a remote requires a wholly ignored, untracked directory. The demo and kit writer check their
output paths as well. Read-only inspection remains available. Restricted destinations still require the
separate privacy checks. These checks assume stable directories, Git configuration and a trusted local Git.

The CLI builds kits through the same ledger checks as the library. It verifies the newly written directory with
the same verification logic as replay. Generic kit creation loads no lab adapter. Errors, build status and
verification counts have distinct meanings. See [the CLI reference](API.md#bettongcli).

## V3 hourly acquisition boundary

The development profile accepts a frozen two-claim hourly plan only. The compiler compares the complete
compiled rules to the evaluator's supported fields, missing codes, hours, selection, precision and operations.
A fast classification alone gives no permission to use this evaluator.

The contract extension `x_stream_inventory` pins the canonical bytes of `stream.json`. This independently
prepared inventory describes ordered parts, inclusive unit ranges, expected frame roots, counts and each
table's registry ID and source SHA-256. It excludes the compiled plan digest to avoid hashing the contract
into itself. The `x_native` extension identifies the installed engine, proof, checker and configuration.
The reader configuration pins two distinct scripts, their commands, executable bytes, listed inputs and
declared dependencies. File identity checks cannot establish that a declaration is complete or that the two
programs use independent methods.

Registration records the inventory alongside the normal registry. Acquisition checks the requested registry
ID counts before transfer and binds every acquired digest to exactly one declared file. A registry ID can
serve multiple files. The store rechecks the raw objects before success. The acquisition ledger event binds
the source asset and an edition receipt to the contract, inventory, installed engine and plan. Re-registration
invalidates later phase state while previous assets and events remain available.

On macOS, decode stages one part at a time for a pinned reader with write access to four named files.
The launcher caps each file before loading lab code. The primary source columns must preserve the original
bytes. The store retains those objects and the extra frame. Rust inspects the three ordered columns through
EOF without making decisions. The second program gets a separate job. Its independent frame, source
bindings and every stored value must agree. Each comparison is reconciled with the prior inspection before
its temporary files are released. The complete ordered agreement pack and the retained primary objects
are bound to the ledger before any decision can start. Both pinned programs also read the worked
example in separate jobs with per-source comparison. The sandbox grants read access to the private job,
the interpreter and declared dependencies, system libraries and the Homebrew runtime tree. A whole-investigation supervisor must account for staging, reader programs,
metadata and other storage alongside these local limits.

For a first streaming attempt, the investigator authenticates the complete agreement pack and the latest
reader generation before syncing the results marker under the expected ledger head. A failed comparison
invalidates an older agreement. Bounded waves produce compressed decisions. The owner verifies and stores
each artifact, then authenticates the ordered manifest and inputs again before recording success. A failure
after a start leaves possible exposure in the ledger. A state-write failure after success can retry only that
state write under the committed head.

Repeated exposure, correction and public distribution remain blocked for this profile. Separate development
operations exercise reference and certificate checks and replay. Their receipts carry
no promotion authority. The optional version 2 batch envelope schedules up to eight concurrent native jobs
within the supplied byte reservation. It returns ordered replies after joining each wave. The external
supervisor must independently enforce the total memory, storage and elapsed time limits.

For diagnostic recomputation, `stream_decisions.recompute` takes an externally trusted successful
`check_population` ledger head, a read-only store and a separate private work directory. It checks the
start, comparison, contract and acquisition, then recomputes every pair in bounded waves. It uses the
original engine digest and retained inputs. Its count includes inconclusive decisions. This check alone
cannot establish reader independence, independent truth, attestation, correction history or promotion.

`check_sampled_results` also draws a fresh sample after authenticating the terminal. It checks both claims
on every selected unit with independent arithmetic and submits the bounded first-eligible certificate
allocation to Lean. While selecting those checks, the coordinator hashes the complete decompressed
decision stream for every part against its committed digest, including unselected records. It returns
a receipt only after complete replay and final reconciliation. A publication attestation needs its own
independent draw after the publication candidate has been committed.

## Private hourly delivery and replay

A frozen independent answer digest for each part covers every reason, verdict and flag.
The exact inconclusive count must agree with those answers. The first audit recomputes
the decisions and checks coverage. Qualification binds controls, golden examples and
the deterministic contradiction selection. After independent review, a candidate commits
the exact CSV projection. A separate verifier session repeats the second read, rebuilds
the results and checks the selection, findings, examples, controls, fresh reference
draw and bounded Lean certificates. The verification receipt includes the attestation.

The operator archives the verified ledger prefix and rebuilds the edition before staging
its files. The expected-head promotion event binds the edition, private destination and
charged checkpoint. Delivery installs the verified directory without replacement, then
updates the private pointer and saved state. Recovery requires the independently trusted
event and the exact predecessor, including failure charges. It never appends a second
promotion.

The inner replay inventory uses the verifier prefix as its ledger. The outer transport
inventory contains the full ledger through promotion, the prefix, edition, delivery
checkpoint and all required replay assets. `stream_promoted` authenticates the separate
claim, candidate, verification, edition and promotion digests. Local issuance checks the
actual delivery and final state. A portable replay rebuilds the decisions, audit, review
selection, findings, CSV and edition from the authenticated files. Reader execution,
session identity, source fidelity, independent checks and prior history remain outside
that offline proof. This first-edition development flow has no correction authority.
