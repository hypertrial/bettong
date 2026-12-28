# Moving to 3.0 from 2.x

Retain the original environment, ledger, source files and replay kit together.
Replay a historical investigation in its matching environment. Use a fresh
data root and a new ledger when investigating the retained edition with 3.0.
Reconcile coverage, decisions, reasons and flags before changing consumers.
The two readers must agree on stored text bytes including surrounding spaces.

Use `import bettong`. Open a session with `bettong.Run.open`, passing
`bettong.Actor` and `bettong.Adapters` as appropriate. Consult `run.status()`
inside the context manager. Call guarded phases as functions, for example
`bettong.pipeline.register_sources(run, registry_path)`. Each role still
opens its own session. Run `bettong capabilities` to discover commands and
`bettong explain phase_out_of_order` for recovery guidance.

The following former top-level names have moved. Keep their arguments and
use the indicated prefix. For instance, use `bettong.ledger.Ledger`.

| Prefix | Former top-level names |
| --- | --- |
| `bettong.audit` | `build_audit`, `check_coverage` |
| `bettong.canonical` | `canonical_json_bytes`, `seal_record`, `sha256_hex`, `verify_seal` |
| `bettong.contracts` | `contract_content_sha256`, `load_contract`, `load_registry`, `rules_digest`, `validate_registry` |
| `bettong.evidence` | `build_evidence`, `replay_evidence` |
| `bettong.exact` | `parse_rational`, `scale_to_integers` |
| `bettong.fetch` | `fetch_url`, `ingest_bytes` |
| `bettong.leanbridge` | `LeanBridge`, `check_agreement` |
| `bettong.ledger` | `Ledger`, `RunState`, `build_attestation`, `verify_attestation` |
| `bettong.pipeline` | `acquire_sources`, `attest_publication`, `build_audit_report`, `build_publication_candidate`, `check_population`, `compare_readers`, `decode_population`, `freeze_contract`, `open_correction`, `promote_publication`, `qualify_investigation`, `record_example`, `register_sources`, `replay_evidence_record`, `replay_evidence_records`, `validate_population` |
| `bettong.policy` | `Policy`, `GateResult`, `can_promote` |
| `bettong.publication` | `build_manifest`, `claim_digest_for`, `validate_manifest` |
| `bettong.regression` | `RegressionCase`, `check_golden`, `qualify`, `run_negative_controls` |
| `bettong.replaykit` | `build_replay_kit`, `verify_replay_kit` |
| `bettong.solver` | `Verdict`, `FakeSolver`, `SolverResult`, `run_solver` |

# Moving from 1.x

Treat this as a new investigation when moving an existing 1.x edition to the current format. Record schemas changed
and there is no conversion of old evidence, audits, manifests or kits. An edition promoted on 1.x cannot be corrected
with the current format. Keep that investigation on its original version, or start again with a new ledger, data root
and publication folder. Do not edit a frozen contract in place.

| 1.x or earlier practice | Current approach |
| --- | --- |
| One unit associated with one claim | `expected_units` yields `(claim_id, unit_ref)` pairs. Reader rows do not name a claim, so claims can share a unit. |
| Verdicts keyed only by unit | Use `regression.expected` keyed by claim and then unit. Evidence and audit coverage count claim and unit pairs. |
| One overall coverage threshold | Each claim must have a decided unit and meet its own coverage threshold. |
| Older evidence, audit, manifest and replay-kit shapes | Produce new records under the current schemas. Older artifacts remain with the version that made them. |
| A separate recount | Supply an independent second reader of the raw files. Pin the program and verify the executable in the environment that runs it. |
| Assuming all whole numbers are rounded to units | When precision comes from text, a whole number ending in zero can be ambiguous. Check the source convention and the [precision limits](LIMITS.md#numbers-and-precision). |
| Worked example in full JSON | Full JSON remains accepted. The optional compact format makes files, rows and equation sides shorter without inferring answers. |
| `Store.parser_key`, `cache_put`, `cache_get` | These helpers are removed. A lab that needs a cache must own its key binding and integrity checks. Existing cache files remain in place and count toward the store cap. |
| `bettong.exact.interval` and `contains` | These helpers are removed. Use exact `Fraction` arithmetic and validate inputs and nonnegative radii explicitly. |
| `config/exceptions.json` | Retain historic registers with their original investigation. The new scaffold and `check` no longer use this file. Submit rule findings through independent review. |
| Creating a kit through Python | `bettong kit` can build and check the current audit without importing a lab adapter. Use the lab kit command for records that require its replay adapter. |

`Store(max_total_bytes=...)` remains available and protects total stored bytes separately from acquisition budgets.
`check_coverage` remains available, including its comparison with independently supplied expected pairs. Review,
independent readers, regression controls, privacy checks, replay and promotion gates remain in force.

Before migrating, inventory the actual imports and adapters in the consuming repository, including aliases. Review
consumers without modifying their repositories unless that work is separately authorized. Check the specific old and
new schemas rather than assuming that earlier shape or size limits still apply. Run the lab's synthetic and replay
checks against the new contract and compare results before using real data.
