# Bettong v4 roadmap

This document describes proposed behavior and acceptance criteria for the next major version. For the current release, see the [adoption guide](ADOPTION.md) and [command reference](CLI.md).

## Governing principle

**Make agents measurably more effective at data investigations.** A solo practitioner should get a reproducible answer with less custom code, fewer routine decisions and less time spent repeating work.

**Scientific integrity is mandatory.** If a shortcut weakens correctness, formal verification, independent review or reproducibility, reject it. A faster answer with less assurance fails the release test.

| Priority | What to do |
|---|---|
| First | Make existing Bettong capabilities easy for a fresh agent to use. Preserve scientific safeguards and measure the benefit in consumer projects. |
| Next | Eliminate repeated computation, custom code and unnecessary agent work. Close gaps exposed by the agreed acceptance cases. |
| Defer | New infrastructure, speculative abstractions, unrelated features and optimizations without a demonstrated benefit. |

Add a capability only when an investigation or test demonstrates a gap. Try a clearer recipe or better default before expanding the interface.

## What success looks like

> “Do the reported totals agree with the underlying records? Did our pipeline change affect the answer?”

A solo practitioner supplies the question, authorized data access and known constraints. The operating agent sets up the project, investigates the question, coordinates independent review and reports the result. **Bettong makes the calculations, formal checks and evidence reproducible.** The practitioner receives a plain-language answer, its limits, a reference to the evidence and a recommended next action.

**Release test.** A fresh agent must complete an unfamiliar supported task without reading Bettong source, writing custom consumer code, learning the twelve internal phases or asking the practitioner to coordinate routine work. Demonstrate less elapsed time or less bespoke work with equal or stronger scientific assurance.

## 1. Start with one reconciliation

Exercise a complete investigation on a small CSV before extending the workflow to other formats. Use existing rules, solvers, proofs, storage and replay wherever they meet the requirements. Keep domain interpretation, source acquisition and review coordination in the consumer project. The scientific question and the evidence it requires determine which checks to run.

### Invented widget example

Count widgets in three batches using exact integers. Freeze the expected groups A, B and C, record IDs `01` and `02` per group and one report of 10 per group.

| Group | Input records | Expected result |
|---|---|---|
| A | 01 = 4, 02 = 6 | Check a witness for the equality. |
| B | 01 = 4, 02 = 5 | Check a refutation. Observed minus reported is −1. |
| C | 01 = 5, 01 = 5 | Report duplicate 01 and missing 02. The total is 10, but the population mismatch makes reconciliation `UNKNOWN`. |

A and B can both pass proof checking. C tests whether the agent can explain why correct addition alone is insufficient.

## 2. Give agents one short path

Keep the CLI and Python API noninteractive and provider-independent. The six capabilities are **inspect, investigate, formally verify, challenge, compare and reproduce**. Cover them through five routine operations. Reuse an existing command wherever it already serves the task. The names below are proposals for v4. Formal checks run automatically where applicable. Independent challenges use explicit handoffs. Keep discovery and replay directly accessible.

| Proposed operation | Result the agent needs |
|---|---|
| `bettong inspect` | Structure-only inspection for blind work. With data but no question, a bounded exploratory audit and suggested follow-ups. |
| `bettong plan` | Resolved rules, assumptions, selected methods, Z3 availability and requirements, proof scope, unsupported checks, resource estimates and plan digest before computing outcomes. |
| `bettong investigate` | Execute the pinned plan or resume an identified attempt. Stop at required independent roles. |
| `bettong verify` | Actual coverage, proof status, missing prerequisites and exact replay command. Enforce role separation. |
| `bettong compare` | Explain changes by record, group and claim across inputs, runs or editions. |

Ship a short, portable `SKILL.md` discoverable from the installed wheel. Include tested recipes for a new investigation and a pipeline change. Generate task-specific help from the registry, for example `bettong capabilities --task reconciliation`. Keep full details available on demand. Document the actual command syntax, side effects, resource needs and refusal codes. Never change global agent settings.

- **One specification.** The agent declares sources, mappings, groups, claims and scientific assumptions. Compile it into one resolved contract. Explain the source of each scientific choice. Label practitioner-defined assumptions. Never invent them to make a run pass. Bind execution to the resolved plan and reject drift. Reuse unchanged rules across separately pinned editions.
- **One compact response.** Preserve stable exit codes and versioned JSON. Separate command success, scientific verdict, proof status and qualification. Return coverage, opaque evidence references and the next safe action. A handoff names the required role, task and permitted inputs while protecting blind review.
- **One repeatable project check.** Run it locally or in existing CI. Declare which results block a change. A successful audit can discover a contradiction.

### Pipeline changes and retries

Before editing, pin the accepted baseline and intended changes. Treat the first run as provisional if no trusted baseline exists. Compare code changes on identical inputs and data changes under identical code and rules. If factors cannot be isolated, say so.

Trace unexpected changes to affected rows and the earliest supported cause, even when totals agree. Where authorized, reproduce the defect in a test, apply the smallest fix and independently recheck affected claims and proofs. Otherwise propose a correction. Preserve original data. Advance a baseline only under project authority after predeclared checks and independent acceptance. Keep the prior baseline for rollback.

A retry of a completed request returns its validated result only when the request and its dependencies still match. Resume an interruption only from independently validated checkpoints with matching inputs, rules, software, environment and evidence. Reject partial or stale state. Preserve failed attempts and start a separate bounded attempt for changed dependencies. **Fresh replay and independent checks must actually rerun.**

## 3. Preserve meaning from source to verdict

Describe the limits and attainable verification for each input profile. Preserve original tokens where available, exact representations, source positions, relevant order and every occurrence. Keep identifiers like `001` distinct from `1` unless the declared rule says otherwise. Never silently trim, coerce, deduplicate, impute or discard data.

| Profile | Required behavior and boundary tests |
|---|---|
| CSV and TSV | UTF-8 with explicit dialect. Preserve quoting, escapes, embedded newlines and trailing blanks. Detect repeated headers and malformed rows. |
| JSON and JSON Lines | Support object arrays and bounded nested paths. Detect duplicate keys. Distinguish missing, null, empty and repeated elements. Preserve exact numeric tokens. |
| Flat Parquet | Respect logical types, decimals, large integers, timestamps, nulls and row groups. Bound decoded size. Never guess decimal intent from binary floats. |
| XLSX | Use an explicit sheet, header and range. Address dates, precision, hidden or merged cells and formula caches. Never run macros, refresh links or treat a cached result as verified arithmetic. |

Accept multiple named inputs and editions. Propose keys, units and relationships from structural evidence, then require a declared basis before using them. For hierarchies, preserve parent keys, array positions and source locators, including parents without children. Traverse sibling arrays separately and match by declared keys. Reconcile counts at every level. Reject ambiguous mappings, orphaned links and unintended row multiplication. Keep exceptional domain extraction in consumer adapters.

Support gzip and selected ZIP members where safe bounds can be enforced. Pin container and content identities. Limit members, paths, expansion ratio, decoded bytes, memory and time, including XLSX archive expansion. Reject unsafe paths, links, duplicate names, nested or encrypted archives and unsafe expansion. If the reader cannot enforce those bounds, refuse the route and document the need for a pinned export.

### Scientific checks

- **Define the population.** Specify grain, expected keys or periods, eligibility, exclusions, cardinality and denominators. Compare expected and observed keys both ways. Account for missing, extra, duplicate, excluded and ambiguous cases, including all ties. Explain overlaps. Observed rows alone cannot establish completeness.
- **Freeze before judging.** Pin the source bytes consumed, rules, supporting documents, code, environment, proof obligations and sampling policy. Document units, missing codes, effective dates, time zones, precision and tolerances. Record prior exposure. Retrospective hypotheses remain exploratory on exposed data.
- **Check exact claims.** Reconcile counts, sums, means, extrema, supported weights, percentages and conditional conservation rules within groups. Declare numerators, denominators and rounding. Missing is never zero. A zero or unknown denominator cannot establish percentage agreement. Use exact arithmetic and solve shared constraints jointly. Never adjust a tolerance after seeing discrepancies.
- **Handle uncertainty.** Profile types, missingness, key collisions, ranges and temporal gaps. Label sampled profiles and rule-based outlier flags as exploratory. Preserve flagged rows. Test a bounded set of defensible interpretations separately. Report sensitivity, population changes and unresolved alternatives. Batch only consequential ambiguities with recommendations, alternatives and impacts. Continue unaffected work.
- **Keep verdicts distinct.** Preserve `SAT`, `UNSAT`, `UNKNOWN`, `UNAVAILABLE`, `TIMEOUT` and `ERROR`. No inconclusive outcome establishes agreement or contradiction.

## 4. Formally verify each supported claim

**Every investigation reports proof scope**, even when no formal check applies. A single operator can produce a private diagnostic. Preserve all existing conditions for decisive verdicts, independent qualification, attestation and promotion.

### Choose the simplest applicable method

| Component | Responsibility |
|---|---|
| Python | Validate the specification, select methods and record evidence through the existing CLI and API. |
| Rust | Run supported native calculations and searches. |
| Exact arithmetic | Preserve integer and rational values and declared precision throughout verdict-bearing calculations. |
| **Z3** | Decide whether supported constraints can hold together. Test for counterexamples by checking the assumptions together with the negated claim. |
| **Lean** | Independently check supported witnesses, refutations and bounded integer relations with the pinned checker. |

Make Z3 available through the existing `bettong[solver]` extra. Expose availability in `bettong capabilities` and explain the selection in `bettong plan`. Automatically use the existing bounded SMT-LIB runner when a declared check calls for it. Direct exact checks and supported Lean checks should run without Z3 when their contracts permit. Avoid a solver service, extra commands or a mandatory solver pass on every row.

For example, add exact counts directly. When several rounded totals share unknown values, ask whether one assignment satisfies all documented bounds together. Check that the assumptions themselves are satisfiable before interpreting a failed counterexample search. Report a counterexample only after validating the actual assignment against the original constraints.

**Keep solver results separate from proof.** An `UNSAT` result alone is insufficient to establish a checked proof. Require independently accepted proof evidence for the specific encoded proposition before calling it formally verified. Record the solver version, exact query or digest-bound reference, limits, verdict and reason separately from the Lean receipt. Replay each required method under its recorded conditions.

If a required solver is missing or broken, block the affected check with `solver_missing` and the installation remedy. Continue independent checks. Preserve `UNKNOWN`, `TIMEOUT` and `ERROR` without silently switching methods or weakening assurance.

### Verify and report

1. State the proposition, assumptions and eligible units. Invoke Lean automatically where supported. Preserve required qualification and attestation checks. Reuse proven routines across formats. Standard cases require no custom proofs.
2. Independently check the mapping from raw evidence to operands and rule. For consequential findings and qualification, isolate the independent reference author from the implementation and expected answer. Freeze the reference before disclosure. Report shared decoding dependencies. Keep review and qualification status separate from formal coverage. Running the same algorithm twice does not establish independence.
3. Record eligible, selected, attempted and verified units, certificate counts, selection rules and gaps. Separate accepted, unsupported, pending, missing, rejected, timed-out and failed checks from scientific verdicts. A rejected certificate is a verification failure. Missing required proof or method disagreement blocks dependent assurance. Never extrapolate sampled coverage.
4. Reserve “formally verified” for a precise proposition accepted under a documented soundness guarantee. Tests, solver output and exact arithmetic alone are insufficient. Unless separately established, the proof leaves authenticity, extraction, completeness, measurement accuracy and interpretation open.

**Evidence.** Derive a readable summary and compact JSON from the same sealed records. For each consequential finding retrieve the claim, unit, rule, source digest and locators, operands, reported and recomputed values, signed difference, coverage, verdict and reason. Link the encoded question, checker and receipt identities, proof payload, independent findings, limitations and replay command. Keep timing, resource observations, environment and failed attempts. Reference shared objects by digest.

**Replay.** Distinguish checking sealed records, recomputing from pinned originals and independently verifying a self-contained export offline. Default to compact local replay. Refuse missing or changed inputs. Authenticate the checker independently of the evidence and rerun proofs. Copy originals only for an explicitly requested, authorized and budgeted export. Local replay alone establishes no portability.

**Privacy.** Process locally. Treat cells, paths, headers and documents as untrusted data. Return aggregates and opaque references by default. Keep private rows and sensitive identifiers out of external services and model inputs without explicit permission.

## 5. Acceptance on the installed wheel

Reuse the same fixtures, snapshots and receipts across these tests when identities and scope match. Keep scored answers hidden from the operating agent. Score scientific correctness before comparing effort.

| Test | Pass condition |
|---|---|
| Fresh agent | After clean installation, complete the documented example through verification within ten minutes. Then complete a held-out supported task using installed guidance alone. No author hints, custom Python, SQL, shell pipelines or routine practitioner intervention. |
| Input and scientific controls | Compare equivalent cases across all five formats against independent answers. Detect all seeded defects, preserve inconclusive cases and avoid false alarms on clean inputs. Include malformed inputs, empty groups, duplicate keys, missing data, ties, rounding boundaries and ambiguous joins. |
| Z3 selection and failure | Test the same wheel with and without the solver extra. Check satisfiable and inconsistent joint constraints, a counterexample and inconsistent assumptions. Verify that solver-free cases still run, a missing or broken required solver blocks, and timeouts, unknown results and unsupported queries stay distinct. Solver output alone must never earn formal verification. |
| Proof and handoff | Another agent reproduces the result offline without chat history. Replay a witness and refutation. Alter the value, certificate, binding and trust pin separately. Require refusal on each mismatch. Exercise unsupported, incomplete, missing, timeout and disagreement paths. |
| Recovery | Interrupt after reader agreement, resume eligible work and match a fresh result. Retry after completion. Change an input or rule, corrupt a checkpoint and test exhaustion of resources. Require the correct refusal or recomputation for each case. Assert stable error codes. |
| Pipeline | A synthetic join drops one key and duplicates another while preserving the total. Detect it, locate the cause, verify an authorized fix and test rollback. Also cover a legitimate revision, denied repair and inconclusive run. |
| Generalization | Use a nested widget dataset and an independently chosen held-out dataset. Keep consumer investigations and their results outside the package. |

### Hierarchical reconciliation

In the invented example, each production period contains several widget batches. For each batch, compare the number of widgets entering and leaving inspection. When the contract requires reasons for losses, check that the sum of those counts equals the difference between the two totals.

Match observations by batch identifier within each period. Test reordered groups, partial counts, duplicate keys and offsetting errors in different groups. Distinguish an inapplicable check from an unknown result. Have a separate agent reconstruct the operands from the pinned input and replay the proof. A successful arithmetic check establishes only the declared relation on those operands.

### Does Bettong help the practitioner?

Compare the same coding agent with and without Bettong on identical frozen inputs, clean and seeded cases, an unfamiliar dataset and a revision. Freeze tasks, references, scoring and budgets first. Use isolated sessions with the same model, effort, permissions and tools apart from Bettong and its guidance. Vary task order and prevent answer sharing.

- Independently score correctness, missed defects, false alarms, unsupported conclusions, inconclusive outcomes, proof coverage and replay. Compare time only for equivalent work. Report additional verification separately.
- Separate setup, first run and rerun. Record elapsed time, generated code, interventions, tool calls, discovery size, repeated work, cost of retrieving one finding and tokens when available. Mark unavailable measurements explicitly. Count generated scripts as custom work.
- **Pass** with less elapsed time or less custom work and equal or stronger assurance. Report per-task trade-offs, failures and limitations. Give no credit for skipped checks or extra false positives. A small comparison cannot support a universal speed claim.

## 6. Resource limits and compatibility

Keep project budgets configurable. Estimate memory, storage, output and runtime before execution. Select conservative worker counts, batch sizes and spill settings. Bound reads, fields, groups, expansion, scratch and time. Monitor the process tree and report estimated versus observed peaks, distinguishing sampling from enforcement.

**Compatibility.** Preserve historical evidence and original replay procedures. Prefer additive changes to contracts and public interfaces. Document any necessary incompatibilities, migration instructions and rollback tests before release.

**Out of scope.** No embedded AI, graphical frontend, hosted service, workflow scheduler, new proof engine, general expression language, live database connectors, unstructured extraction, general hypothesis testing, statistical modelling, universal spreadsheet support, platform expansion or large stress campaigns.
