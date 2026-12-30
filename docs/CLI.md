# Command line

`bettong explain CODE` returns a JSON envelope with a static `code`, `description` and `next_action`. It reads no investigation data. An unrecognized code returns `explanation_unknown` with exit 2 and does not repeat the supplied value. Use `bettong capabilities` to inspect command inputs and outputs.

A recursive static scan of Python `code=` keyword arguments and the literal call sites of `_refused`, `_refuse`, `_require_out`, `_denied`, `_private_denied`, findings `_error`, `_stop_on`, and native `require` found no uncatalogued literal codes. The catalog also covers the reader and checker adapter codes, standard exception defaults, rule claim and reading codes, and the engine's literal `Error("...")` variants. Engine internal errors are not necessarily exposed unchanged by every public interface.

Dynamic codes propagated by a lab adapter or other caller cannot be enumerated as a closed set. Indirect call patterns outside the scan and future code additions also require review. Unknown codes must not be interpreted as successful checks.

## Trusted reconciliation workflow

After authorization, use `bettong inspect --workspace DIR ... --brief` to see filenames,
headers and JSON structure in up to eight approved directories. Use `.` for a flat case
before creating outputs. Omit `--brief` for full metadata. Screen labels before exposing
them to an operator. A separate count file alone cannot prove independent derivation.
Use `bettong prepare --intent intent.json --write` to compile and save a new declaration,
or supply `--from-template template.json PIN` with allowed overrides in the intent file.
Without `--write`, inspect the expansion first. Resolve any field or job decisions before
execution. Use the existing declaration path below when one has already been prepared.

For a single JSON file, when the **entire** array was authorized before inspection,
use `"parents":{"each_authorized":["studies"],"groups":["A","B"]}` in the intent.
Add `"id_field":"id","ids":["01","02"]` inside that object for an exact keyed roster.
The compiler expands all members and pins the source bytes. See the
[selector rules](API.md#prepare-a-declaration). Use explicit paths for selected subsets.

A successful `run` includes local replay and a source check. Cite the report once.
For a range of existing findings use `bettong lookup --vault VAULT --ref audit --start 0 --limit 5`.
Neither lookup nor status repeats proof verification.

Use `bettong capabilities --task scope` for the installed scope and template formats. See the
[workflow API](API.md#trusted-reconciliation-workflow) for the trust boundary and private receipts.
Run these commands only in an authorized private case directory. VAULT is a separate, existing
owner-only directory outside Git.

```text
bettong inspect --metadata items.csv totals.csv --brief
bettong prepare
bettong prepare --scope scope.json
bettong run --vault VAULT --ref audit --scope scope.json
bettong run --vault VAULT --ref audit --status
bettong lookup --vault VAULT --ref audit --offset 0 --limit 10
bettong lookup --vault VAULT --ref audit --job 0 --finding 1
```

A reference such as `audit` names a receipt in the vault. The declaration is always
`reconcile.json`. Use either `--scope FILE` for authorized work or `--exploratory` for
a permitted snapshot. Revisions require scope. To compare two saved freeze documents use
`bettong prepare --diff first.json second.json --pins P Q` with their retained freeze digests.

For recovery, repeat the scoped run with `--resume`. Status reads stored state. Lookup retrieves
existing evidence. Resume rechecks the inputs and runs fresh proof replay.

## Reconcile groups

In 4.1, begin with `bettong capabilities --task start`.
On v4.0.0 or for more detail, use `bettong capabilities --task reconciliation` to read the installed [recipe](../src/bettong/SKILL.md).
Work outside Git in a private directory. Use a proof-bearing installation. The commands operate
on the two local files named in `reconcile.json`. The records contain a group, text ID and exact
integer amount. The reports contain a group and an exact result. Set `claim` to sum (default), count, mean, min or max. A mean may be an exact fraction or decimal. Count checks row multiplicity independently of the amounts. Specify all expected groups and the
IDs required exactly once in each group. Cite the authority for exactness and completeness.

Map each field to a distinct header within its own table. For example, with records headed
`group,id,value` and reports headed `group,value`, use
`"columns":{"group":"group","id":"id","amount":"value","total":"value"}`.
For compressed text, supply a single gzip stream or a flat ZIP of UTF-8 text files.
Bettong checks every member, including unselected ones, and rejects links and nested archives.
The worksheet limit of 10,000 cells includes the header row.

| Operation | Action and limits |
| --- | --- |
| `bettong inspect [--details]` | Read both tables with only their names and dialect declared. Show column counts, plus exploratory row and empty-cell counts on request. |
| `bettong plan` | Pin the inputs, rules, method, installation and proof obligation. No totals are evaluated. Preserve the plan digest separately. |
| `bettong investigate --plan P` | Recheck dependencies and compare both readers. Save private mapped records, decisions and proof questions under `.bettong-P` in the current directory. |
| `bettong verify --plan P --evidence E` | Read the originals and both stored objects. Rerun the calculation and proofs and require the same evidence digest. |
| `bettong compare --before old P E --after new Q F` | Replay both sibling directories under the current installation. Add `--details` for private changes. Repeat `--block-on VERDICT` to set a blocking policy on the new edition. |

Add `--checkpoint-only` to stop after reader agreement. Use `--resume C` to validate that checkpoint
against fresh readings before calculating. With `--retry E` use only a previously trusted digest.
Retry returns the stored result after checking dependencies and integrity. It performs no new proof.
Keep the three digests outside the store. A changed input or rule needs its own plan.
On investigation or verification, `--details` exposes private operands and source locations. Delimited
record positions count logical rows starting at 2 after the header. Each result references the group
inside the evidence asset. Negative differences mean the recomputed total is lower.

Use up to 2 MiB per source, 8 MiB per asset, 32 groups and 256 rows per group per source.
Calculation checks a 120-second deadline between groups, with a 60-second checker limit per call.
The two readers share UTF-8 decoding and decompression. Their agreement cannot prove completeness.
An unexpected group or a missing or repeated key prevents a decisive equality for that group.
An empty amount also prevents a decision for every claim except count. A successful command can report a refutation. Independent qualification is always pending here.

Use `bettong explain CODE` for next steps. Missing assumptions yield `population_required` before
calculation. Malformed input, changed dependencies and damaged stored objects can yield
`reconciliation_invalid`, `reconciliation_mismatch` or `object_corrupt`. Missing checker, timeout,
process failure and rejection halt the operation without accepting a result. Restore pinned
prerequisites and validate the checkpoint before resuming.

### Nested balances

Use the [nested balance recipe](../src/bettong/SKILL.md#reconcile-a-nested-balance)
to map one JSON document by parent path, period occurrence and exact group ID.
Declare the expected groups for each parent and the basis for using exact counts.
Inspect reports the input size. Plan freezes the mapping and source. Investigate saves
one evidence record. Verify reads the original document and checks the proofs again.
Checkpoints, retries and comparison are unavailable for this profile.

Each unit has two separate checks. The ending count must be at most the starting count.
When terms are supplied, their sum plus the ending count must equal the starting count.
The signed difference is that sum plus the ending count minus the starting count.
Absent or empty terms make the second check inapplicable. Incomplete terms leave it
unresolved. Details include source positions and gaps. Independent review must still
establish whether the declared population, mapping and units are appropriate.

Use up to 32 parents, 32 groups per parent, 256 group-period units and a 2 MiB source.
For a batch, list 1 to 32 distinct JSON filenames in `source`. Use a single shared mapping
and one parent per file with `path` equal to the one-element array of its zero-based index.
The same limits apply across the entire batch, including 2 MiB of combined source bytes.
File order and every individual digest are pinned. A missing parent declaration blocks
planning. Batch details retain parent and unit gaps, signed differences and proof status.
Full operands, locators and certificates remain in the sealed evidence.

An excessive expansion or a failed certificate blocks the diagnostic. The same
private storage, installation and trusted digest requirements apply.

### Complete snapshots and keyed revisions

Both profiles use the private working directory, installed proof checker and trusted plan and
evidence digests described above. Use `inspect`, `plan`, `investigate` and fresh `verify`.
Use a separate directory for each new attempt. Neither profile supports checkpoint, resume,
retry or `compare`. The 120-second proof budget is checked around each proof call. An in-flight
call may finish later and the result is then refused. These checks do not grant qualification.

The [complete snapshot recipe](../src/bettong/SKILL.md#check-a-complete-snapshot) maps
five distinct fields from one UTF-8 CSV with 1 to 256 data rows. Use a separate text file
for the independent nonnegative integer count. Use UTC timestamps ending in Z with up to
six fractional digits and fixed decimals with up to nine integer and six fractional digits.
Numeric exponents and extra leading zeros are refused. Metric arithmetic uses integer
millionths. A missing category is a separate bucket. Invalid rows block aggregate agreement.
Only the supplied snapshot is in scope.

The [keyed revision recipe](../src/bettong/SKILL.md#verify-a-restored-program-and-its-outputs)
requires 1 to 8 ordered editions, 1 to 256 declared text IDs, up to 512 rows per CSV and
distinct local filenames. Supply a separate original and restored program and the original
lowercase SHA-256. A digest mismatch blocks the check before reading CSV outcomes.
Values are exact text. Empty values remain unresolved. Record numbers start at 2 after
the header. The profile neither executes nor edits programs. It checks population counts
formally and reports key and value diagnostics for independent review. The edit decision
is an operator statement. Use at most 2 MiB per file, 16 MiB combined and 128 characters
per mapped cell.
