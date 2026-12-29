"""Small installed recipes for private reconciliation."""


def guide(task: str) -> dict[str, str]:
    """Return a task-specific declaration and pinned replay workflow."""
    recipes = {
        "tables": (
            'Example: {"records":"items.csv","reports":"totals.csv","groups":["A"],'
            '"ids":["01","02"],"basis":"Each listed ID occurs once per group; amounts are exact integers."}. '
            "Records headers: group,id,amount; reports: group,total. Groups and IDs are explicit complete "
            "text populations, not inferred from rows. Optional columns maps all four header names; delimiter "
            "selects tabs. Default exact sum; claim may be count, min, max or mean. "
            "Missing, extra and duplicate IDs matter even if totals agree. "
            'For nested JSON set paths.records=["key"]; use .jsonl for lines, .gz for gzip. '
            'Inline XLSX sheets.reports={"name":"Items","header":1,"range":"A1:B4","namespace":"http://schemas.example/"}. '
            'Text Parquet exports.records={"file":"export.csv","group_size":2} needs an independent CSV.'
        ),
        "balance": (
            'Example: {"profile":"nested-balance","source":"flow.json",'
            '"basis":"Each declared group occurs in each batch; counts are exact whole items.",'
            '"parents":[{"path":["batches",0],"groups":["A"]}],'
            '"mapping":{"parent_path":["flow"],"groups":"groups","group_id":"id",'
            '"periods":"periods","milestones":"milestones","milestone_kind":"kind",'
            '"start":"opened","end":"closed","milestone_items":"items","terms":"reasons",'
            '"term_id":"id","term_items":"items","item_group":"group","value":"count"}}. '
            "Paths select each parent occurrence; mapping values name source keys except start/end, which "
            "select milestone labels. For a list of files, use source as filenames and document_groups as "
            "the complete common group list instead of parents. Group IDs match across arrays, not positions. "
            "Each group-period checks end <= start and, when terms exist, end + terms = start. "
            "Counts must be digit strings. Optional mapping.unit_field and unit_value together constrain the parent unit. "
            "Absent, duplicate or malformed entries are gaps, not zeros."
        ),
        "census": (
            'Example: {"profile":"threshold-census","basis":"Every supplied item must satisfy the rules; '
            'the slip is an independent count; measurements are exact.","source":"items.csv",'
            '"control":"slip.txt","id":"code","category":"width","threshold":"8.5",'
            '"metric":"weight","minimum":"0","timestamp":"packed",'
            '"from":"2024-06-01T00:00:00Z","through":"2024-06-30T23:59:59Z",'
            '"label":"class","required":"boxed"}. '
            "The five column roles are distinct headers; control is a plain independent count. "
            "Every row must have a unique ID, required label, inclusive UTC time and metric minimum. "
            "Invalid rows block aggregates. Category equals threshold belongs to at_or_above; "
            "only an empty category belongs to empty. Completeness beyond the snapshot is not proved."
        ),
        "revision": (
            'Example: {"profile":"keyed-revision","basis":"Each listed ID has one exact value; '
            'empty remains unknown.","ids":["01"],"key":"code","value":"size",'
            '"original":"original.py","restored":"working.py","original_sha256":"REPLACE_WITH_SHA256",'
            '"denied_edit":"Protected file edit was denied.","editions":[{"source":"input.csv",'
            '"proposed":"output.csv","repaired":"corrected.csv"}]}. '
            "Replace the digest and policy statement with authorized facts. Before running, add change (intended change and permitted scope), "
            "run bettong plan --before-revision and retain the returned before pin externally. Add that same before field to the "
            "final declaration with any repair. Preserve that receipt. Editions are ordered, with distinct "
            "filenames; key and value name CSV headers. Use disposable copies for authorized repairs, "
            "save corrected output, restore the actual working program and verify its original hash before planning. "
            'Optional repair: {"file":"corrected.py","sha256":"REPLACE_WITH_SHA256",'
            '"delete_lines":[20,21],"authorization":"Disposable copy only"}; sorted lines refer to the '
            "original, one-based. This verifies exact deletions only. Check other patches, policy, execution "
            "history and rollback independently. Only eligible population counts are formally proved."
        ),
        "suite": (
            'Mixed example: {"profile":"suite","shared":{"base":{"groups":["A"],"ids":["01"],'
            '"basis":"One exact integer per listed ID and group."}},'
            '"jobs":[{"dir":"one","use":"base","spec":{"records":"rows.csv","reports":"totals.csv"}},'
            '{"dir":"two","spec":{"profile":"nested-balance","basis":"Exact counts per batch and group.",'
            '"source":["first.json","next.json"],"document_groups":["X","Y"],'
            '"mapping":{"parent_path":["flow"],"groups":"groups","group_id":"id","periods":"periods",'
            '"milestones":"steps","milestone_kind":"kind","start":"opened","end":"closed",'
            '"milestone_items":"entries","terms":"reasons","term_id":"name","term_items":"items",'
            '"item_group":"group","value":"count","unit_field":"unit","unit_value":"Items"}}}]}. '
            "1-8 distinct child dirs. Shared fields merge without overrides. One outer pin covers all jobs. "
            "Map keys explicitly. Start/end select labels. Unit fields optional together. Digit strings only. "
            "Check end<=start for every period/group. Also check end+terms=start when terms exist. "
            "Tables sum group,id,amount vs group,total. Options by format: "
            'delimiter for tabs, paths.records=["key"] for nested JSON (.jsonl for lines, .gz for gzip), '
            'sheets.reports={"name":"Items","header":1,"range":"A1:B4","namespace":"http://schemas.example/"} '
            'for inline XLSX, exports.records={"file":"export.csv","group_size":2} for text Parquet with independent CSV.'
        ),
    }
    return {
        "schema": "bettong.guide/1",
        "task": task,
        "recipe": recipes[task],
        "workflow": (
            "In an authorized private folder outside Git, write reconcile.json beside inputs (plain names). "
            "Declare population and exactness before outcomes. Stop if missing. "
            "bettong plan --freeze saves inputs and policy hashes. Retain plan P and freeze digest externally. "
            "bettong investigate --plan P --verify --handoff --summary performs investigation, fresh replay and "
            "a local source cross-check. Cite its private report for all findings, locators, limits and rerun. "
            "Retain evidence E and report hash externally. Separate verify or report only if required. "
            "bettong verify --plan P --evidence E --finding N replays all for index N. Use --details instead for full data. "
            "Preserve originals and stores. Independent reconstruction, challenge and replay pending."
            + (
                " Before mapping, bettong inspect --structure FILE.json ... shows private paths (null=array item), types and missing fields only."
                if task in ("balance", "suite")
                else ""
            )
        ),
    }
