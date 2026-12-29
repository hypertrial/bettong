"""Small installed recipes for private reconciliation."""

_TABLES = (
    "Tables: records and reports are filenames. Declare groups, ids (text lists) and basis. "
    "Headers group,id,amount and group,total. Optional columns maps all four names. "
    "Default sum, optional claim=count|mean|min|max. Use delimiter for tabs, paths.records=[key] "
    "for a nested JSON array, sheets.reports={name,range,header:1,namespace} for inline-text XLSX, "
    "exports.records={file,group_size} for text Parquet with independent CSV. Use original suffixes."
)
_BALANCE = (
    "profile=nested-balance. source is one JSON filename with parents=[{path:[keys or indexes],groups:[ids]}], "
    "or a list of filenames with document_groups=[ids] applying to every document. "
    "mapping keys: parent_path (optional key list from each parent), groups,group_id,periods,milestones,"
    "milestone_kind,start,end,milestone_items,terms,term_id,term_items,item_group,value. "
    "Optional unit_field and unit_value together. start and end are milestone labels. "
    "Digit strings only. Per occurrence and group: [verdict,signed difference] for end-start <= 0 and "
    "end+terms-start = 0 when terms exist."
)


def guide(task: str) -> dict[str, str]:
    """Return one task recipe with explicit pinning and replay instructions."""
    recipes = {
        "tables": _TABLES,
        "balance": _BALANCE,
        "suite": (
            'Use one reconcile.json {"profile":"suite","shared":{"base":{"basis":"...","groups":["A"],"ids":["01"]}},'
            '"jobs":[{"dir":"one","use":"base","spec":{"records":"a.csv","reports":"b.csv"}}]}. '
            "Up to 8 distinct direct child directories. Optional named shared fields merge into spec without overrides. "
            "Omit use for standalone specs. One plan pins all jobs. "
        )
        + _TABLES
        + " "
        + _BALANCE,
        "census": (
            "profile=threshold-census. source (CSV filename), control (count text filename), id, category, metric, timestamp, label "
            "(five distinct headers), threshold, minimum, from, through, required (all strings). "
            "All rows, unique IDs, inclusive UTC Z bounds, metric >= minimum, label equals required. "
            "Exact decimals up to six places. Category below threshold, at_or_above or empty. "
            "Checks in order: population, total sum, partition count, then count and sum per bucket. "
            "Empty buckets have no operand proof. Any invalid row blocks aggregates."
        ),
        "revision": (
            "profile=keyed-revision. Declare ids (text list), key and value headers, original and restored program "
            "filenames, original_sha256, denied_edit (policy statement), editions=[{source,proposed,repaired}] "
            "in order with distinct CSV filenames. Preserve originals. Apply only authorized repairs in a disposable copy. "
            "Run both versions on every input, save corrected bytes, restore the working copy and check its hash first. "
            "Optional repair={file,sha256,delete_lines,authorization} checks saved corrected bytes against exact deletions "
            "(sorted original line numbers starting at 1). Check other patches independently. "
            "Report key, value and missing-state changes. Only population counts are formally proved. "
            "Review authority, execution history, rollback and line references separately."
        ),
    }
    return {
        "schema": "bettong.guide/1",
        "task": task,
        "recipe": recipes[task],
        "workflow": "Freeze scope before outcomes. In a private directory outside Git write reconcile.json. "
        "Each case requires an explicit basis for population and exactness. Stop if requirements are missing. "
        "Use plain local filenames. Run bettong plan, retain the returned plan digest P, then bettong investigate --plan P --verify "
        "(add --details for authorized private findings). Save both pins. This includes fresh local replay. "
        "Use returned replay command with --details for full results. Review unknowns and discrepancies. "
        "Keep originals, declarations and .bettong-P stores private for separate independent reconstruction and replay. "
        "Full guide: bettong capabilities --task reconciliation.",
    }
