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
            'Example: {"profile":"suite","shared":{"base":{"groups":["A"],"ids":["01"],'
            '"basis":"Each listed ID occurs once per group; amounts are exact integers."}},'
            '"jobs":[{"dir":"one","use":"base","spec":{"records":"items.csv","reports":"totals.csv"}},'
            '{"dir":"two","use":"base","spec":{"records":"items.csv","reports":"totals.csv"}}]}. '
            "Use one to eight distinct direct child directories with their own sources; each spec is an existing "
            "profile. Discover child recipes with bettong capabilities --task tables, balance, census or revision. Shared fields merge without overrides; omit use for a self-contained spec. The example "
            "uses table headers group,id,amount and group,total. One outer plan pins all jobs; a failed job "
            "does not complete the suite. Preserve partial stores and rerun from the pinned original plan."
        ),
    }
    return {
        "schema": "bettong.guide/1",
        "task": task,
        "recipe": recipes[task],
        "workflow": (
            "Before outcomes, declare authorized scope, population and exactness; stop before calculation "
            "if requirements are missing. Work in place in an authorized private directory outside Git; write "
            "reconcile.json and use plain local filenames. Do not copy sources unless an authorized repair "
            "requires it. Run bettong plan --freeze; retain its plan pin P and freeze path/digest externally. "
            "Run bettong investigate --plan P --verify --handoff --details for authorized private findings, "
            "complete fresh local replay and a private human-readable report path/digest. Retain evidence pin E "
            "externally. No separate verify or report is needed unless mandated. For one finding in zero-based "
            "report order, bettong verify --plan P --evidence E --finding N freshly replays all; use --details "
            "for full data. Preserve sources, declarations, pins and private evidence for independent "
            "reconstruction, required separate reruns and challenges. Report unknowns and limits; local replay "
            "does not confer qualification. Full guide on demand: bettong capabilities --task reconciliation."
        ),
    }
