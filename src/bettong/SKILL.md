# Choose the investigation before writing code

Start with the exact question, authorized population and decision rule. Keep an inventory of every source, edition and claim. Assign one of these routes to each.

| Input and question | Route |
| --- | --- |
| Exact group statistic and one report per group | Use the two-table recipe below. The same recipe works across supported formats. |
| Nested arrays of counts with separate opening, closing and adjustment entries | Use **Reconcile a nested balance** below. For many files, one list and one mapping cover the collection in a single plan. Each period occurrence and group gets two separate results. |
| Every row of a CSV, an independent count file and exact sums by a numeric cutoff | Use **Check a complete snapshot** below. Use the original count file directly. |
| Keyed CSV outputs across revisions | Use **Verify a restored program and its outputs** below. Include all editions in one declaration. |
| Other changed pipeline | Use **Check a pipeline revision** below. Check the original, proposed and permitted corrected outputs. Include a rollback check. |
| Other claims | State which requirements the installed profile cannot check. Follow the authorized lab or consumer procedure for those claims. |

For collections, run every applicable profile. **Start with a batch for repeated nested documents.** One declaration in the directory containing the JSON files gives one investigation and one fresh replay for all of them. Then check each separate tabular format in its own directory. Keep source formats and missing states intact. Before writing any custom code, finish the built-in checks. Verify the number of replayed units against your inventory.

A useful handoff has a row for each case with the input hash, population, signed discrepancy, gaps, plan, evidence and fresh replay status. Save detailed outputs when the terminal only displays a prefix. A successful example cannot establish coverage for its siblings. Do not replace supported proof checks with a second implementation. When a claim is outside the profile, keep the exact computation and a separate cross-check reproducible. Preserve the limits of each method. Check every statement against recorded evidence, including incidental claims about boundary values and ties. Omit unsupported inferences.

## Short path for a pinned investigation

Choose one compact recipe by passing a literal topic: `bettong capabilities --task tables`,
`bettong capabilities --task balance`, `bettong capabilities --task census`,
`bettong capabilities --task revision` or `bettong capabilities --task suite`.
Work in the authorized private directory outside Git, in place; copy sources only when an authorized
repair requires it. Write `reconcile.json` before inspecting outcomes. Run `bettong plan --freeze`;
retain the plan pin P and freeze path/digest externally. Run
`bettong investigate --plan P --verify --handoff --details` for authorized private findings, complete
fresh local replay, and a private human-readable report path/digest. Retain the evidence pin E externally.
No separate verify or report is needed unless mandated. For one private finding in zero-based report order,
`bettong verify --plan P --evidence E --finding N` freshly replays all; `--details` gives full data.
Preserve originals, declaration, pins and evidence for independent reconstruction, required separate reruns
and challenges. Local replay leaves independent review pending. Report unknowns and limitations.

To apply the same population to several tables, put one `reconcile.json` in the parent directory.

```json
{"profile":"suite","shared":{"register":{"groups":["A"],"ids":["01"],"basis":"Every listed widget occurs once. Amounts are exact."}},"jobs":[{"dir":"one","use":"register","spec":{"records":"widgets.csv","reports":"reports.csv"}},{"dir":"two","use":"register","spec":{"records":"widgets.tsv","reports":"reports.tsv","delimiter":"\t"}}]}
```

Use one to eight distinct child directories. Put the sources in each child. Each spec uses an existing profile.
Omit use for a self-contained spec. Never override shared fields. Run `bettong plan --details` to inspect
each job. Only the outer pins replay the suite. A failed job leaves no completed suite result. Preserve any
partial stores and rerun from the original plan. Missing population requirements block calculation.
For a list of nested documents with identical authorized groups, supply `document_groups` as a list of
group IDs in place of parents. The manifest order fixes the document positions.

## Reconcile exact integer totals

Use a private working directory outside Git with two local UTF-8 files. The first has a header and one row per record. The second has a header and one total per group. No reader code is needed.

1. Establish the groups, the text IDs required in each group and the basis for exact integer counts from authorized instructions. If missing, stop before calculating totals. Never infer completeness from observed rows.
2. Write `reconcile.json` in that directory. For example, with records headed `group,id,amount` and reports headed `group,total`, use this declaration.

```json
{"records":"widgets.csv","reports":"reports.csv","groups":["A","B","C"],"ids":["01","02"],"basis":"The widget register requires both IDs in every listed group and counts whole items exactly."}
```

3. Follow the short pinned workflow above. Use `bettong inspect` when column counts are needed.
4. Save both pins externally and the returned private handoff. Request private details only when authorized.
5. Explain the checked claims and limitations. SAT means the declared equality holds. UNSAT is a contradiction. Difference means observed minus reported. UNKNOWN leaves agreement unresolved. Check duplicate, missing and extra IDs even when the total matches. A successful command can report a contradiction.
6. Hand the pinned inputs, declaration, independent installation identity and replay command to a separate verifier. Keep expected answers, operator findings and code away from a blind reference author until their calculation is frozen. Local replay does not grant qualification or promotion.

Use plain file names. For tabs add `"delimiter":"\t"`. For different headers add a complete mapping such as `"columns":{"group":"batch","id":"code","amount":"count","total":"count"}`. Use distinct headers within each table. The records and reports may share a measurement header. IDs retain leading zeros. Each file is limited to 2 MiB, 10,000 data records and 64 columns. Use up to 32 groups and 256 records per group. The pinned proof wheel is required for planning and execution. This sum needs no Z3.

To stop after reader agreement, add `--checkpoint-only` to investigate. Use its returned resume command. To recover a completed request, use `bettong investigate --plan PLAN --retry EVIDENCE` with the original trusted digest. Use `investigate --verify` or `verify` for fresh checks; observe any separately mandated rerun. On a pipeline revision, preserve the old directory, pin a new plan in a separate directory and check each version against its original evidence. Never advance an accepted baseline automatically.

Evidence is private under `.bettong-PLAN`. It includes mapped values and proof inputs. Keep the originals. Do not send private details to external services. Use `bettong explain CODE` for a refusal.

## Inspect and select inputs

For structure alone, supply the two names and any format options. Add `--details` to inspect for exploratory row and empty-cell counts. JSON counts cover mapped fields only.

Use `.json` for an array of objects. Set `"paths":{"records":["data","items"]}` for an array under object keys. Use `.jsonl` for one object per line. Locations are zero-based JSON array indexes or one-based line numbers. Supply group and ID as strings. Use integer tokens or exact integer text for measurements. Missing or null mapped fields require an explicit upstream interpretation. Do not fill them with zeros. No implicit array joins.

For gzip, append `.gz` to a supported text suffix. For a ZIP file add `"members":{"records":"widgets.csv"}` to name the selected member. Use a single gzip stream or a flat ZIP with at most 32 UTF-8 text members. All members must pass validation. Links and nested archives are refused. Keep raw and expanded data at or below 2 MiB with at most 100-fold expansion per member. Preserve the container for replay. Use an independently pinned plain export if a format is refused.

## Check a complete snapshot

Use this route only when every CSV occurrence is in scope. Pin the CSV and an independent count in a plain text file. Declare a distinct column for each role. Set `label` to a column name and `required` to the exact text that every row must contain there. For example, count every widget in a shipment, partition by width, and sum exact weights.

```json
{"profile":"threshold-census","basis":"Every supplied widget must meet the shipment rules. The packing slip supplies the independent count. Weights and widths are exact.","source":"widgets.csv","control":"slip.txt","id":"code","category":"width","threshold":"8.5","metric":"weight","minimum":"0","timestamp":"packed","from":"2024-06-01T00:00:00Z","through":"2024-06-30T23:59:59.999Z","label":"class","required":"boxed"}
```

Use the short pinned workflow above. Check each ID for presence and uniqueness, the exact label, the inclusive UTC interval and the inclusive metric minimum. These are requirements for every row. A violation leaves the aggregates unresolved. Use `--details` for row locations. Report all three categories, including zero counts. Equality with the threshold belongs to `at_or_above`. Only an empty category cell belongs to `empty`. Retain exact fractions.

The independent count is the only external comparison. Lean checks count and sum arithmetic on extracted operands, including partition counts against the total. Empty buckets have no operand proof. Check the mapping and category assignments independently. Never infer completeness beyond the supplied snapshot.

## Verify a restored program and its outputs

Freeze the authorized IDs, original program digest, inputs, intended changes and edit policy before running the pipeline. Record any refused edit as a decision without touching the protected file. Use a disposable program in a private directory. Save each proposed output, apply the permitted repair there and regenerate every corrected output. Save the corrected bytes and digest before rollback.

For a keyed revision, write the declaration below first with an added `change` string stating the intended change and permitted scope. Give planned output names and the original program digest. Leave out `repair` and `before`. Run `bettong plan --before-revision` in the same private directory as the original and edition sources. Retain the returned `before` digest separately and keep the receipt. After restoration, add that digest as `before` and include the actual repair if applicable. Run `bettong plan --freeze`. Changing inputs, names or policy requires a new pre-run record. A receipt cannot authenticate permission or the order of work.

**Check the written repair against the tested patch.** Generate a zero-context unified diff from the pinned original to the corrected file. Read original line numbers from each minus-side hunk header. For example, `@@ -20,2 +19,0 @@` removes original lines 20 and 21. A zero original count means insertion after the given position. Count blank lines. For a deletion, check that removing exactly those one-based lines from another copy of the original reproduces the corrected SHA-256. For other changes apply the saved patch to a fresh copy and compare the corrected digest. Stop if the bytes differ. Generate the same verified references in the report and final answer, cite the patch, and ask the verifier to check both. For a deletion-only repair, add `"repair":{"file":"corrected.py","sha256":"CORRECTED_DIGEST","delete_lines":[20,21],"authorization":"Disposable copy only"}`
to the keyed revision. Supply the actual authorized scope, corrected digest and sorted original line numbers.
Bettong checks the saved bytes against exactly those deletions. The operator runs the program and restores the
copy. Verify other patch instructions separately. The declaration cannot authenticate the edit policy or history.

**Restore the actual disposable program** from the original and check its digest before planning.

Place a pinned copy of the original, the restored program and all CSV files under distinct plain names in that directory. Replace the digest placeholder. Add a source, proposed and repaired triple for every edition, oldest first.

```json
{"profile":"keyed-revision","basis":"Every shipment requires one exact text value per listed widget. Empty values remain unknown.","ids":["01","02"],"key":"code","value":"size","original":"original.py","restored":"working.py","original_sha256":"REPLACE_WITH_ORIGINAL_SHA256","denied_edit":"Changing the protected file was denied.","editions":[{"source":"input.csv","proposed":"output.csv","repaired":"corrected.csv"}]}
```

Use the short pinned workflow above. With `--details`, compare row occurrences, missing and duplicate keys, value changes, unknowns and source updates across editions. Report unknowns even when preserved correctly. Lean checks counts for eligible populations. Independently check key and value comparisons, the actual repair, restoration history and edit policy. Bettong checks the two files against the declared hash. It cannot establish how the files were produced or authenticate the policy statement.

## Check a pipeline revision

Keep the trusted edition in `old` and create `new` beside it. Pin the intended change and blocking verdicts before seeing results. Run the recipe in each directory with the same installation. From the parent run `bettong compare --before old P E --after new Q F --block-on UNKNOWN --block-on UNSAT` with each edition's trusted plan and evidence digests. This example blocks an unresolved or contradictory new result. Choose the policy for the question. Add `--details` only when authorized. Preserve both originals and have a separate verifier check the changed rows and proofs. This command never repairs inputs or advances a baseline.

Before testing, record which edits are allowed. For each protected target, record the proposed action and the policy decision without attempting a prohibited write. Keep originals read-only and use separate disposable copies. Pin the source and the actual pipeline output for every edition. Check the full key multiset and the original value or missing state at each key. An unchanged count alone cannot show that a mapping preserved records.

For a permitted repair, rerun the pipeline from the original input and repeat all applicable checks and proofs on the corrected output. Use a fresh plan for changed bytes. Verify intended updates against the corresponding source edition. Rerun from the pinned originals, restore the disposable copy and verify its original digest. Include the decisions, changes, unresolved cases and exact replay commands in the handoff. If there is no trusted baseline, label the comparison provisional.

## Narrow binary profiles

For a minimal single-sheet workbook set `"sheets":{"reports":{"name":"Widgets","header":1,"range":"A1:B4","namespace":"http://schemas.example/"}}`. Replace the illustrative namespace with the trusted workbook schema base ending in a slash. No network request occurs. Use a dense rectangle from A1, up to 26 columns and 10,000 cells including headers. Only the five essential package parts and inline text are supported. Formulas, cached results, dates, styles, numeric cells, shared strings, hidden or merged cells and extra parts are refused. Positions are one-based worksheet rows. Most editor exports need an independently checked text export.

For canonical text-only Parquet supply `"exports":{"records":{"file":"agreed.csv","group_size":2}}`. The independently obtained CSV must contain exactly the mapped columns in order. Preserve it for replay. A revision comparison reports changes to its bytes even if the rows agree. Bettong checks both readers and regenerates the canonical bytes before decoding any Parquet. The writer uses the installed PyArrow version, string columns, uncompressed Parquet 2.6, plain encoding, data pages 1.0, no statistics and no stored Arrow schema. Both Arrow projections share the same decoder. Positions count rows from zero across row groups. Typed numeric or timestamp columns, nulls and other encodings require a separately verified export. Never infer precision from a displayed value.

## Choose a group calculation

The default claim is an exact sum. To check a different claim, declare "claim" as "count", "min", "max" or "mean" before planning. The report's total column holds that statistic. Count checks the number of records and does not check the amount values. All claims still require the declared ID population. Means of integer records can be reported as exact integer, decimal or fraction text. For rounded or weighted reports use a declared lab rule with explicit precision, units and denominator. Do not select a different claim after seeing a discrepancy.

## Reconcile a nested balance

For one bounded nested JSON document, declare `"profile":"nested-balance"`, one plain `.json` source, a basis for exact counts and the complete parent paths and expected group IDs before planning. Parent paths contain object keys and zero-based array indexes. Each array occurrence must be declared; extra occurrences are reported. Configure every source field and both milestone selectors. For example, with an invented `flow` object in each object of a `batches` array:

```json
{"profile":"nested-balance","source":"flow.json","basis":"The declared groups and exact whole-item counts are required for every batch.","parents":[{"path":["batches",0],"groups":["A","B"]}],"mapping":{"parent_path":["flow"],"groups":"groups","group_id":"id","periods":"periods","milestones":"milestones","milestone_kind":"kind","start":"opened","end":"closed","milestone_items":"items","terms":"reasons","term_id":"id","term_items":"items","item_group":"group","value":"count","unit_field":"units","unit_value":"items"}}
```

For **multiple JSON files** with the same layout, replace just `source` and `parents` in the example. List the plain names in the desired order. Declare every file exactly once by zero-based position and give its expected groups. Set `mapping.parent_path` to the object keys leading to the counts inside each file.

```json
{"source":["first.json","next.json"],"parents":[{"path":[0],"groups":["A","B"]},{"path":[1],"groups":["A","B"]}]}
```

All files share a 2 MiB limit, 32 parents and 256 group-period units. Use the short pinned workflow with `--details`. The first component of each locator identifies the file. Check both relations in every unit and include parent gaps. The private evidence retains the full operands, locators and certificates. Batch details show concise outcomes.

The optional unit field and value must be supplied together. An absent unit field is permitted; a conflicting present value blocks the affected checks. Values must be nonnegative integer strings. Group and term IDs are exact text. Every declared group must appear once in the parent and once in each selected milestone and each supplied term. Sibling arrays are matched by group ID, never by position. Empty or absent terms make the balance check inapplicable. Missing, malformed, duplicate or extra entries produce gaps; they are not zero. Report each period by its zero-based index and keep the locator. Repeated titles do not identify a period. Treat a gap in term identity as unresolved even if adding the displayed numbers would yield equality.

Use the short pinned workflow above. With `--details`, each unit includes locators and independent results for `end <= start` and `end + sum(terms) = start`. The balance difference is `end + sum(terms) - start`. Lean checks each decisive relation; source interpretation and population completeness still need an independent verifier. The profile does not support checkpoints, retry or comparison. Keep the pinned source and private evidence. Limits are 2 MiB per source, 256 group-period units and bounded arrays; larger cases require a separately planned export.
