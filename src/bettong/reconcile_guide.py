"""Small installed recipes for private reconciliation."""


def guide(task: str) -> dict[str, str]:
    """Return a task-specific declaration and pinned replay workflow."""
    if task == "index":
        return {
            "schema": "bettong.guide/1",
            "task": task,
            "recipe": "bettong capabilities --task TOPIC. Choose suite (mixed files or multiple jobs), balance (nested counts), census (snapshot vs external count), revision (keyed edits), tables (grouped records vs separate totals table).",
            "workflow": "Use --task start for all profiles. Check eligibility before outcomes. Full manual: reconciliation.",
        }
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
            "Counts must be digit strings. In mapping, unit_field/unit_value check present parent units. item_unit_field/item_unit_value require the declared unit on every selected item. "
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
            'Example: {"profile":"keyed-revision","basis":"One exact value per ID. Empty is unknown.",'
            '"ids":["01"],"key":"code","value":"size","original":"original.py","restored":"working.py",'
            '"original_sha256":"DIGEST","change":"Intended change and permitted scope",'
            '"denied_edit":"Protected edit denied.","editions":[{"source":"input.csv",'
            '"proposed":"output.csv","repaired":"corrected.csv"}]}. '
            "Use actual digests and policy. Order editions. Put declaration, original and input CSVs together "
            "in private scratch. Run bettong plan --before-revision first. For CSVs in a child DIR add --stage NEW --sources DIR and work in NEW. No --details or --freeze here. "
            "Retain its pin externally. Run only authorized disposable copies. Save both outputs per edition. "
            "Restore working copy and check original hash. Add before with that pin and any repair before final plan. "
            'Deletion repair: {"file":"corrected.py","sha256":"DIGEST","delete_lines":[20,21],"authorization":"Disposable only"}. '
            "Checks sorted one-based deletions and restored bytes. Verify history and permissions independently. "
            "Proofs cover population counts only."
        ),
        "suite": (
            'Mixed example: {"profile":"suite","shared":{"base":{"groups":["A"],"ids":["01"],'
            '"basis":"One exact integer per ID and group."}},'
            '"jobs":[{"dir":"one","use":"base","spec":{"records":"rows.csv","reports":"totals.csv"}},'
            '{"dir":"two","spec":{"profile":"nested-balance","basis":"Exact counts per group.",'
            '"source":["first.json","next.json"],"document_groups":["X","Y"],'
            '"mapping":{"parent_path":["flow"],"groups":"groups","group_id":"id","periods":"periods",'
            '"milestones":"steps","milestone_kind":"kind","start":"opened","end":"closed",'
            '"milestone_items":"entries","terms":"reasons","term_id":"name","term_items":"items",'
            '"item_group":"group","value":"count","unit_field":"unit","unit_value":"Items"}}}]}. '
            "1-8 distinct dirs. No overrides. One pin. "
            "Start/end are labels. Parent unit pair optional. item_unit_field/item_unit_value require item units. Digit strings. "
            "Per period/group check end<=start and, with terms, end+terms=start. "
            "Sum group,id,amount vs group,total. "
            'delimiter for tabs, paths.records=["key"] for JSON (.jsonl lines, .gz gzip), '
            'sheets.reports={"name":"Items","header":1,"range":"A1:B4","namespace":"http://schemas.example/"} '
            'inline XLSX, exports.records={"file":"export.csv","group_size":2} text Parquet + independent CSV.'
        ),
    }
    return {
        "schema": "bettong.guide/1",
        "task": task,
        "recipe": recipes[task],
        "workflow": (
            "Write reconcile.json beside inputs (plain names, private, outside Git). Require explicit population and exactness first. "
            "bettong plan --freeze then bettong investigate --plan P --verify --handoff --summary. "
            "Externally pin P and freeze digest before investigating. Keep evidence and report pins. "
            "Includes fresh replay, local source checks and private report with locators and rerun. Cite it. "
            "Separate verify or report only if mandated. Preserve originals and stores for independent reconstruction, challenge and replay."
            + (
                " For private JSON paths/types only: bettong inspect --structure FILE.json ..."
                if task in ("balance", "suite")
                else ""
            )
        ),
    }


def starter() -> dict[str, object]:
    """Self-contained starting declarations. No inspection or inference from a user's files."""
    return {
        "task": "start",
        "schema": "bettong.starter/1",
        "workflow": (
            "Check eligibility first. Declare population, "
            "fields and basis in reconcile.json (private, flat, outside Git). "
            "bettong plan --freeze --summary. Pin P and freeze F externally (all input hashes and mappings). "
            "bettong investigate --plan P --frozen F --verify --handoff --summary includes fresh replay, "
            "source checks and private report. Cite numbered findings directly. Pin evidence and report. "
            "Repeat if required. Keep inputs and stores for independent review and replay."
        ),
        "suite": {
            "profile": "suite",
            "jobs": [
                {
                    "dir": "one",
                    "spec": {
                        "records": "rows.csv",
                        "reports": "totals.csv",
                        "groups": ["A"],
                        "ids": ["01"],
                        "basis": "One integer per ID and group.",
                    },
                }
            ],
        },
        "formats": (
            'Up to 8 mixed jobs in distinct dirs. Single pair uses spec alone. Sum group,id,amount vs group,total. delimiter for tabs, paths.records=["key"] for JSON, .gz gzip, .jsonl lines. '
            'XLSX sheets.reports={"name":"Items","header":1,"range":"A1:B4","namespace":"http://schemas.example/"}. '
            'Parquet exports.records={"file":"export.csv","group_size":2} needs independent CSV.'
        ),
        "balance": {
            "profile": "nested-balance",
            "source": "flow.json",
            "basis": "Exact counts per group.",
            "parents": [{"path": ["batches", 0], "groups": ["A"]}],
            "mapping": {
                "parent_path": ["flow"],
                "groups": "groups",
                "group_id": "id",
                "periods": "periods",
                "milestones": "steps",
                "milestone_kind": "kind",
                "start": "opened",
                "end": "closed",
                "milestone_items": "items",
                "terms": "reasons",
                "term_id": "name",
                "term_items": "items",
                "item_group": "group",
                "value": "count",
            },
        },
        "nested": (
            "Digit strings. Check end<=start and end+terms=start if supplied. start/end select labels. In mapping optional unit_field/unit_value (parent), item_unit_field/item_unit_value (require on each item). "
            "Source list uses document_groups (IDs) instead of parents. In file dir run bettong inspect --structure FILE.json"
        ),
        "census": {
            "profile": "threshold-census",
            "source": "all.csv",
            "control": "count.txt",
            "basis": "Exact census.",
            "id": "code",
            "category": "width",
            "threshold": "8",
            "metric": "weight",
            "minimum": "0",
            "timestamp": "packed",
            "from": "2024-01-01T00:00:00Z",
            "through": "2024-12-31T23:59:59Z",
            "label": "class",
            "required": "boxed",
        },
        "revision": {
            "profile": "keyed-revision",
            "basis": "One value per ID. Empty unknown.",
            "ids": ["01"],
            "key": "code",
            "value": "size",
            "original": "old.py",
            "restored": "work.py",
            "original_sha256": "DIGEST",
            "change": "scope",
            "denied_edit": "policy",
            "editions": [{"source": "in.csv", "proposed": "out.csv", "repaired": "fix.csv"}],
        },
        "before": (
            "First bettong plan --before-revision (add --stage NEW --sources DIR if CSVs in DIR). Pin externally. Run authorized copies, "
            "restore work.py, add before pin then plan."
        ),
        "more": "--task tables|balance|census|revision|suite|reconciliation",
    }
