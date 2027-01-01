# AGENTS.md

This is the manual for agents who change this repository. It is normative: "must" is binding. To use Bettong in
an investigation, read `docs/ADOPTION.md`. For the design, read `docs/ARCHITECTURE.md`. For signatures and error
codes, read `docs/API.md`. `docs/EXAMPLE.md` is what the author of a contract's worked example reads; a test runs its
example.

## Notice: this stack was renamed from 4.2 to 5.0 on 1 January 2027

Fetch before any push. Remove this notice once every local checkout has been re-pointed.

- Branches: every `codex/v4.2-*` branch is now `codex/v5.0-*`, and `v4.2` is now `v5.0`. The old names no longer
  exist on GitHub. Never push to a `v4.2` branch name: that recreates a branch with no pull request.
- Pull requests: 37 to 44 and 46 to 50 are closed. Their replacements are 55 to 67, in the same order and stacking.
- Files: `docs/V4.2-*.md` are now `docs/V5.0-*.md`, `tests/test_v42_contracts.py` is now
  `tests/test_v50_contracts.py`, and `tests/v42/` is now `tests/v50/`.
- Each branch has new commits on top (renames and merge commits). Nothing was force-pushed.
- `main` carries the claimed-values extension released as 4.2.0, so this work is planned as 5.0.

Before further work: run `git fetch origin --prune`, rename each local branch to its `v5.0` name, set its upstream
to `origin/<v5.0 name>`, and fast-forward it before committing.

## 1. What this repository is

Bettong is the shared machinery for agent-run data investigations: a library, a `bettong` command and a scaffold.
It holds no investigation. A consumer lab pins `bettong==<version>` and supplies only domain adapters. Shared
machinery must exist only here, and must not be copied into a lab.

## 2. Principles

1. Agent-only operation. No human runs Bettong. Library code must not call `input()` or read stdin. The CLI must
   not prompt. There must be no manual approval, and no step that only a human can take.
2. No real investigations. No real datasets, source URLs, domains, empirical claims, publications or websites.
   The only example is synthetic.
3. Labs consume, never duplicate.
4. Freeze before outcomes. A confirmatory contract is hash-pinned before its outcomes are inspected. A semantic
   change is a new contract version, never an edit to a frozen one.
5. Exact arithmetic. Verdict-bearing values are exact rationals written as strings. No verdict may depend on a
   float. Missing is never zero.
6. Verdicts are never conflated. `SAT`, `UNSAT`, `UNKNOWN`, `TIMEOUT`, `ERROR` and `UNAVAILABLE` are distinct. A
   population mismatch gives `UNKNOWN`. A contradiction is a successful audit, not a failure.
7. Evidence replays. Every evidence record is digest-sealed and can be re-checked offline.
8. Independence and separation of duties. A decisive claim needs agreement of independent methods. The operator,
   verifier and falsifier roles must be enforced in code, not by trust.
9. Fail closed. Disagreement, a missing re-decider in a verify tier, or a failed check blocks. Nothing skips
   silently.
10. Machine-readable everything. Records are JSON with a schema version and content hashes at each boundary.
11. Determinism. Canonical JSON (sorted keys, compact separators, `allow_nan=False`), lowercase hex SHA-256,
    UTC timestamps ending in `Z`, and rationals as strings. Volatile fields are excluded from claim digests.

Out of scope for v1: a UI, a hosted service or server, domain parsers or statistics, human-approval
workflows, and migration of any lab's code.

## 3. Module order

A module may import only from modules in an earlier layer. Layers, from the code's own imports:

| Layer | Modules | What they own |
| --- | --- | --- |
| 0 | `errors` | `BettongError` and its four subclasses; `call_adapter`, which turns adapter failures into codes |
| 1 | `canonical`, `exact`, `solver`, `headline` | canonical JSON, digests, seals; rationals; verdicts and `run_solver`; streaming headline counts |
| 2 | `schemas`, `store`, `leanbridge`, `linear` | the JSON Schemas and their loader; the store; the re-decider subprocess; linear systems and their certificates |
| 3 | `rules`, `second` | declared tables and claims, the one place that reads a unit's text into numbers; the second reader and the comparison with it |
| 4 | `worker`, `documents` | Bettong's own tasks in child processes, such as the full check of a pack; the cited documents, the quotes from them and their dates |
| 5 | `contracts`, `ledger`, `wording`, `compare` | contract and registry validation, loading and hashing; actors, the hash-chained ledger, `RunState`, attestations; a contract in words and what the author of a worked example is told; the author's statement of the rule beside the contract's |
| 6 | `evidence`, `scaffold`, `example`, `corrections` | correction validation; sealed evidence, `check_evidence`, `replay_evidence`; `bettong init` and its templates; the cases of a worked example |
| 7 | `audit`, `publication`, `checker`, `history`, `review`, `privacy` | verdict tallies and coverage; manifests, evidence CSV, claim digest; checker pins and ledger history; review selection and privacy rules |
| 8 | `policy`, `findings` | `Policy`, `Usage`, `GateResult`, `can_promote`; independent findings |
| 9 | `fetch`, `regression`, `replaykit` | bounded HTTPS fetch; golden checks, negative controls, `qualify`; replay kits |
| 10 | `pipeline` | adapter protocols, `Run`, the phase functions |
| 11 | `testing` | synthetic cases, stub transport, `run_synthetic` |
| 12 | `cli` | the `bettong` command and `lab_main` |

`__init__.py` re-exports the public names and sets `__version__`. It is imported last. `policy` imports
`regression` only inside a function, to break a cycle. Keep it that way.

## 4. Make targets

Run `make help` for the list. Python development targets start with `setup`, which runs `uv sync --locked
--all-extras` and writes `.venv/`.

| Target | What it does | Side effects |
| --- | --- | --- |
| `setup` | Syncs the locked environment with all extras | creates or updates `.venv/` |
| `build` | Builds a wheel with `python -m build --wheel --no-isolation` | writes `dist/` |
| `test-dev` | Runs focused pytest with `TEST_ARGS` set to paths or node IDs | writes `.pytest_cache/` |
| `test` | Runs the audited routine suite using `VERIFY_WORKERS` from 1 through 8 | writes `.pytest_cache/` |
| `test-engine` | Checks Rust formatting, Clippy and the locked engine suite | writes `engine/target/` |
| `test-rust` | Runs `test-engine` and all isolated feasibility Rust suites | writes Cargo build products |
| `lint` | Runs `ruff check` on `src`, `tests` and `examples` | none; no fixes |
| `format` | Runs `ruff format` on the same paths | rewrites source files |
| `format-check` | Runs `ruff format --check` | none; fails on any difference |
| `typecheck` | Runs `mypy src` | writes `.mypy_cache/` |
| `check` | `format-check`, `lint`, `typecheck`, `test` | as those |
| `smoke` | Scaffolds `sample-audit` into a new temporary folder, then runs `bettong check` | leaves the folder |
| `demo` | Runs the synthetic example into a new temporary folder | leaves the folder behind |
| `verify` | Formatting, lint, types, `test-engine`, wheel, smoke, demo and a single full suite including both memory tests | as those |
| `lean` | Builds `lean/`, which checks every proof, then compares that checker with `linear.py`. Needs Lean; not part of `verify` | writes `lean/.lake/` |
| `ci` | The same as `verify` | as `verify` |
| `clean` | Removes `build/`, `dist/`, `*.egg-info` and the cache folders; keeps `.venv/` and source | deletes files |

Run `make test-dev TEST_ARGS=tests/test_plan.py` for focused checks. Use Python 3.12 and a Rust
toolchain supporting edition 2024, rustfmt and Clippy. The first engine build needs the locked crates.
Routine tests skip the two resource tests unless `BETTONG_SLOW=1`. Full verification always requires them.
The additional local command `python scripts/verified.py check` or `verify` may reuse a matching clean
checkout pass where toolchain identity is available. Use `--status` to check and `--fresh` to force execution.
Direct `make check` and `make verify` share a lock with this wrapper and invalidate both local passes before
running. They always run fresh. Proof builds also always run fresh. Cached results cannot satisfy merge or
release checks. Run the scale qualification separately.

Use `VERIFY_WORKERS=1` through `8` to bound the number of parallel pytest workers. At three workers or
more the two memory cases each get a dedicated worker, cache and temporary tree while ordinary cases run.
Each measurement still runs in its own fresh child process. At one or two workers these cases run serially.
Timing-sensitive second-reader tests run alone. Every worker checks the same collection before filtering.
The runner checks complete, disjoint coverage and rejects missing outcomes and unexpected skips.

Run `make check` before handing a change over. All checks run on your machine: GitHub runs none on a pull
request. So run `make verify` once, at the end, on the exact commit to merge, and `make lean` as well when `lean/`,
`linear.py` or `rules.py` changed. `git status` must show no change afterwards. `make verify` runs the whole test
suite and writes temporary folders, so do not run it in parallel with another full test run.

## 5. Targeted tests

Run one file or one test while developing: `uv run --no-sync pytest -q tests/test_store.py`, or
`uv run --no-sync pytest -q tests/test_cli.py -k envelope`.

| Area | Test files |
| --- | --- |
| canonical JSON, digests, seals | `tests/test_canonical.py` |
| exact rationals | `tests/test_exact.py` |
| schemas | `tests/test_schemas.py`, with builders in `tests/instances.py` |
| contracts and registries | `tests/test_contracts.py` |
| store | `tests/test_store.py`, `tests/test_packs.py`, `tests/test_git_guard.py` |
| policy and fetch | `tests/test_policy.py`, `tests/test_fetch.py` |
| solver and re-decider | `tests/test_solver.py`, `tests/test_leanbridge.py` |
| linear systems and certificates | `tests/test_linear.py`, `tests/test_problems.py` |
| declared rules | `tests/test_rules.py` |
| text tables, from the reader to the evidence | `tests/test_tables.py` |
| second reader | `tests/test_second.py`, with `tests/second_program.py` |
| worked example, documents and dates | `tests/test_example.py`, `tests/test_freeze_example.py`, `tests/test_example_guide.py` |
| claims that share units | `tests/test_pairs.py` |
| evidence | `tests/test_evidence.py`, `tests/test_evidence_packs.py` |
| audit | `tests/test_audit.py` |
| regression | `tests/test_regression.py` |
| publication | `tests/test_publication.py` |
| replay kits | `tests/test_replaykit.py` |
| `tested_by` join gate | `tests/test_joins.py` |
| promotion gate | `tests/test_can_promote.py` |
| contradiction review and selection | `tests/test_review.py`, `tests/test_review_selection.py` |
| corrections and restricted material | `tests/test_corrections.py`, `tests/test_restricted.py` |
| worker processes | `tests/test_worker.py`, `tests/test_processes.py` |
| ledger and attestation | `tests/test_ledger.py`, `tests/test_attestation.py` |
| pipeline | `tests/test_pairs.py`, `tests/test_pipeline_population.py`, `tests/test_streaming.py`, `tests/test_pipeline_publication.py`, `tests/test_errors.py` |
| scaffold | `tests/test_scaffold.py` |
| CLI and lab CLI | `tests/test_cli.py`, `tests/test_lab_cli.py`, `tests/test_demo.py`, `tests/test_lab_tools.py`, `tests/test_lab_diagnostics.py` |
| Lab safeguards | `tests/test_compact_example.py`, `tests/test_joint_replay.py`, `tests/test_hostile_lab.py` |
| testing helpers | `tests/test_testing.py`, with `tests/lab.py` and `tests/transport.py` |
| repository hygiene | `tests/test_repo_hygiene.py` |

## 6. Test rules

- Synthetic data only: invented widgets, and hosts that end in `.example`, `.test` or `.invalid`.
- No network access except localhost fixtures. Fetch tests use an injected transport or a localhost server.
- Assert error codes, not message text.
- A Z3 test must fail, not skip, when the solver extra is installed but broken.
- Every refusal a change adds needs a test that asserts its code.

## 7. Forbidden content

Do not add any of the following, in code, tests, templates, examples or docs. `tests/test_repo_hygiene.py` checks
most of them, and it reports a banned word only by its hash.

- Real datasets, data files, or sample data taken from a real source.
- Real source URLs or domains. The only URL hosts allowed are `localhost`, `127.0.0.1`, `json-schema.org`,
  `www.w3.org`, placeholder hosts ending in `.example`, `.test` or `.invalid`, and paths under the project's own
  GitHub organisation.
- The names of real labs, agencies or projects. Use invented widgets.
- Empirical claims, findings, or figures that look like results.
- Secrets, tokens, keys, or credential values. A credential reference is a name only.
- `shell=True`, `os.system`, `input()` or `sys.stdin` in `src`. A subprocess runs without a shell, and its binary
  comes only from the policy or the contract.
- A parent-directory step (two dots and a slash) in any file that `bettong check` scans: `src`, `tests`,
  `contracts`, `config`, `investigations`, the Makefile, `pyproject.toml` and `*.mk`. Data roots must be absolute.
- Human-approval steps, prompts, or instructions that wait for a person.
- Generated outputs that are not gitignored.
- Internal working files in docs and docstrings: describe behaviour, and do not cite planning notes.

## 8. Changing a schema

1. Edit `src/bettong/schemas/<kind>.schema.json`. Keep `additionalProperties: false`, except in
   `contract.extensions` and the free maps. The `"schema"` constant is `bettong.<kind>/<number>`: raise the number when
   the change makes records of the kind that were valid before invalid.
2. Update the minimal builder for that kind in `tests/instances.py`, so that it still validates.
3. Add cases to `tests/test_schemas.py` for each new rule: one that passes and one that fails.
4. Update every producer of the kind. Search `src` for the kind's name. The modules that build or read records are
   `evidence`, `audit`, `publication`, `replaykit`, `ledger`, `contracts` and `scaffold`, and their templates.
5. Update the producer tests that cover it, such as `tests/test_evidence.py` or `tests/test_replaykit.py`.
6. Update `docs/API.md` if a signature or a field it names changed, and the CHANGELOG.
7. Run the targeted tests, then `make check`.

There is one schema file per kind, and no older version is kept alongside it. A change therefore changes what
every reader accepts. A frozen contract is pinned by its content hash, so a schema change that makes it invalid
requires a new contract version, not an edit.

## 9. Changing the public API or the CLI

The public API is `bettong.__all__`, plus the names of `bettong.pipeline`, `bettong.testing` and
`bettong.cli.lab_main`. Each of them is documented in `docs/API.md`.

1. Change the code and its docstring together. A docstring states parameters, returns, raised `BettongError`
   codes and side effects.
2. For a new export, add the import and the `__all__` entry in `src/bettong/__init__.py`. Keep `__all__` sorted in
   ASCII order. `tests/test_cli.py` pins the names the package must export, so update its list as well.
3. Update every direct caller in `src`, `tests`, `examples` and the scaffold templates in the same change. Search
   for the name first.
4. For a CLI change, edit the `COMMANDS` table or the lab verbs in `src/bettong/cli.py`. The parser and
   `capability_manifest()` are built from that table, so flags, exit codes and side effects are declared there.
   Keep `exit_codes` accurate, and check that the capability manifest still validates.
5. Update `docs/API.md`. Each signature there must equal `inspect.signature` of the object. Check it with
   `uv run --no-sync python -c "import inspect, bettong; print(inspect.signature(bettong.NAME))"`, or with a scratch
   script outside the repository.
6. Add a line to `CHANGELOG.md` under a version heading for the change.
7. When the version changes, set it in `src/bettong/__init__.py`, `pyproject.toml` and the `bettong` entry of
   `uv.lock` (run `uv lock`), so all three agree.
8. Run the targeted tests for the module, `tests/test_cli.py` for any CLI change, then `make check`.

## 10. Before you hand a change over

- Targeted tests for every module you touched, passing.
- `make check` passing. It covers format, lint, types and the whole suite.
- Scratch files live outside the repository.
- No tracked file changed by a run. `git status` must show only your intended changes.

## 11. Releasing

1. In one pull request, set the version in `pyproject.toml`, `src/bettong/__init__.py` and `docs/API.md`, run
   `uv lock`, and add the version to `CHANGELOG.md`.
2. Follow [the native release procedure](docs/RELEASE.md). On the exact release commit, run fresh
   `make check`, `BETTONG_SLOW=1 make verify`, `make lean` and `make test-rust` serially. Complete consumer,
   investigation and independent acceptance checks on the installed distribution. Version 4.2.0 is limited to
   the Python 3.12 Apple Silicon wheel tested on macOS 27.3. See the release procedure for its exact filename.
   Merge only after all required checks pass and main is unchanged. Recheck the exact merged commit.
3. After acceptance, stage only the verified wheel in an unpublished draft at the exact main commit.
   Keep the tag uncreated until explicit approval for that commit, filename and SHA-256. Bind that digest
   and filename in the annotated tag as specified in the release procedure. Never use a free-text annotation.
4. Pushing the approved tag triggers verification and Trusted Publishing of those exact files. Check the files
   downloaded from PyPI, fresh installs and disconnected replay before switching consumers. Never replace
   published files or move a release tag.

The PyPI trusted publisher is the repository `hypertrial/bettong`, workflow `release.yml`, environment `pypi`. The
GitHub environment `pypi` must accept only `v*` tags; otherwise any branch could publish.
