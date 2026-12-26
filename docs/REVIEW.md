# Reviewing contradictions and restricted editions

The falsifier investigates selected contradictions and records the reason for each finding. This role must remain
independent of the author, operator and attesting verifier. A finding does not rewrite a frozen rule. If the rule was
wrong, use the correction process and retain the original result alongside the correction.

Qualification stores a `review` list. Read it with `run.store.get_asset(run.state.digests["review"])`. Each entry has `entry`, `reason`, `claim`,
`bases`, `unit`, `rows`, `group` and `members`. Bases are sorted. `rows` hashes canonical table and row texts without
source or row references. It is null for a group or an exact assumption, as is `unit`. Equivalent entries under several claim
names share one sheet. Renaming a claim cannot clear a finding. `group` is the group size or
zero, and `members` hashes the full sorted membership of a group. The list does not contain raw rows.

For each claim Bettong selects up to 20 ordinary contradictions as `sample`. It selects contradictions marked
`fits_wider`, `wider_undecided`, `late_fits` or `with_gaps`. If a reason has more than 100 entries for a claim,
it selects 20 and also creates a group covering all members. It creates one `assumed_exact` entry per applicable
basis. Selection is deterministic and uses checked records. An independent falsifier can write the associated evidence
with `review_sheets(run, directory)`. Each private sheet includes the rule in words, citations, limits, available rows,
sides and discrepancies, plus prior findings. Group and exact sheets have no individual rows.

Use the lab CLI `review --list DIR`, `review --findings FILE` or `review --finding FILE`, choosing exactly one.
The standalone `bettong review` also needs `--data-dir`, `--contract`, `--ledger`, `--agent-id` and `--session-id`.
Review runs as a falsifier. Sheets must go to an empty or new mode-0700 directory outside Git. The CLI does not echo
the evidence or findings. See the API for Python calls.

A findings file is a strict JSON list. Each object has `entry`, `finding` and `because`. `because` has at least five
words. Only tokens with a letter or digit count toward the minimum for reasons and quotations. The allowed findings are `rule-holds`, `our-reading`, `source-changed` and `undecided`. `rule-holds` and
`our-reading` require a nonempty `cites` list of `{document, place, quote}`. Each quote must appear in the named
document and have at least eight words. `our-reading` also requires `reading`, a basis in the entry. Optional
`documents` is a list of document declarations whose files are beside the findings file. No other fields are allowed
except `answers` for a response described below. A partial list covers only the entries submitted.

For a rule without a selected entry, after results use `--finding FILE` or `record_finding`. This file is one object
with `rule` containing the basis instead of `entry`. It supports `our-reading` and `rule-holds`, and the latter must
answer a prior finding. The stored object includes a synthetic target entry. Validated assets contain each input
object plus `target`, the selected metadata. Find the asset digest in the event output `findings`.

A finding of `our-reading`, `source-changed` or `undecided` blocks while relevant. To overturn a mistaken finding,
two other independent falsifier sessions each submit `rule-holds` for the same entry, with citations and `answers`
set to `digest_of([event["hash"], stored_finding])`. A session cannot answer its own finding. Address identical
findings from different sessions separately. The gate derives coverage and clearances from all ledger events. Every
selected entry needs a `rule-holds` finding. A reviewer must remain independent of operator, scaffolder and attesting
sessions at later gates. Missing coverage gives `contradictions_unreviewed`, an unresolved finding gives
`contradiction_in_doubt`, and missing history gives `findings_missing`.

A rule corrected after results needs a new contract version. Declare `replaces` entries with `claim`, `reading`,
`instead_of` (the old basis) and `finding` containing the supporting `event` hash and target `entry`. The referenced
independent `our-reading` must cite a new quote used in the new rule. The new basis must not have been used before
the finding. Repeat valid declarations on later versions. One table correction can support multiple affected bases
when their only other semantic change is the cited reading. Unsupported history gives `correction_not_supported`.
State the original and corrected counts equally prominently. Correction history records the versions and their
headlines, including unfinished ones, so neither set is hidden.

Mark each restricted registry source or document `restricted: true` and give a nonempty `licence`. Optionally provide
`disclosure: {"min_cell": k}` for an integer of at least 5. The strictest minimum applies, and a missing disclosure
policy forbids a public summary. A contract using restricted material must declare `invented_fixtures: true` for its
example, golden data and controls. Restrictions follow acquired bytes even if a later registry omits the flag. Earlier results can affect
later headlines, so inputs used in those results also restrict later editions. A frozen restriction on shared
document bytes takes effect before registration. Until its licence is available the output is blocked.
Audits and manifests carry `restricted` and `restrictions`. Stale restrictions block promotion and export with
`restricted_source`.

Restricted promotion requires `allow_private=True` and an existing mode-0700 publication directory outside Git.
The lab CLI uses `promote --allow-private --publication-dir DIR`. When a public edition is corrected privately,
its stored original and retirement notice go to the private destination. The ledger identifies the successor.
The old public directory stays untouched and cannot tell readers about that correction. Restricted editions do not export evidence CSV or
use ordinary formatters. A private kit needs `--allow-private` on `bettong kit`, or `export_kit(..., allow_private=True)`, and a private parent directory.
Verify its checksummed `PRIVATE` marker and `KitResult.private`. A public `export_summary(run, path)`, or lab CLI
`export-summary PATH`, is possible only after complete promotion. It writes only six verdict totals and total units,
with no identifiers, individual verdicts, rows, quotes or lab text. It requires one claim, at least two nonzero cells,
each no smaller than the strictest minimum, no earlier version with results and no differing prior summary. When
overlap cannot be ruled out the entire output is withheld (`disclosure_denied`). Findings and restrictions are
rechecked on export and on a promotion retry, including completion of a cut-short publication.
