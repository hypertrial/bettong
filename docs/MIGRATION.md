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
