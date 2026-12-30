"""Small installed recipes for private reconciliation."""


def investigation(plan: str = "P", freeze: str = "F", *, summary: bool = True) -> str:
    """One command for the saved freeze and both forms of guidance."""
    return f"bettong investigate --plan {plan} --frozen {freeze} --verify --handoff" + (
        " --summary" if summary else ""
    )


def guide(task: str) -> dict[str, str]:
    """Return a task-specific declaration and pinned replay workflow."""
    if task == "scope":
        return {
            "schema": "bettong.guide/1",
            "task": task,
            "workflow": "Trusted host only. Supply --scope FILE from independently authorized decisions before outcomes. Keep grants and the private vault outside operator access.",
            "scope": 'Use {"schema":"bettong.scope/1","declaration":"D","jobs":[JOB]}. D is digest_of the expanded declaration. Supply one JOB per binding in order.',
            "job": 'Use unique id, authority, selection, units, interpretation, edition, required_edition, extracted (UTC ISO timestamp), members, sources, checks. Each member needs id, decision (included or excluded), authority, basis. Resolve uncertainty first. Inventory optional: {"origin":"independent roster","edition":"one","ids":["01"]}. Without inventory, snapshot only.',
            "sources": "Copy only the source, sources, control, exports, original and restored fields present in the corresponding host binding. Check against authorized originals.",
            "checks": "Require every relation once. Tables group/G. Balance parent/I/inequality/G and parent/I/balance/G. Census population, total_sum_proof, partition_count_proof and B/count_proof, B/sum_proof for below, at_or_above, empty. Revision edition/I/R for source, proposed, repaired. I starts at zero.",
            "revision": "Also supply executor with authority, before digest, conditions=matched, outputs equal to binding.sources and restored equal to the original digest.",
            "template": 'Use {"schema":"bettong.declaration-template/1","declaration":SPEC,"overrides":["records"]}. bettong prepare --template FILE PIN OVERRIDES [--write]. PIN is digest_of the template. OVERRIDES names a JSON object replacing allowed top-level fields.',
        }
    if task == "index":
        return {
            "schema": "bettong.guide/1",
            "task": task,
            "recipe": "bettong capabilities --task TOPIC. Choose suite (mixed files or multiple jobs), balance (nested counts), census (snapshot vs external count), revision (keyed edits), tables (grouped records vs separate totals table).",
            "workflow": "Check eligibility before outcomes. Use bettong prepare to validate. Inspect authorized source basenames for metadata. Full recipes: --task start or reconciliation.",
        }
    recipes = {
        "tables": (
            '{"records":"items.csv","reports":"totals.csv","groups":["A"],'
            '"ids":["01","02"],"basis":"Exact counts, each ID once."}. '
            "Sum group,id,amount vs group,total. All fields shown."
        ),
        "balance": (
            'Example: {"profile":"nested-balance","source":"flow.json",'
            '"basis":"Each declared group occurs in each batch; counts are exact whole items.",'
            '"parents":{"each_authorized":["batches"],"groups":["A"],"id_field":"id","ids":["01"]},'
            '"mapping":{"parent_path":["flow"],"groups":"groups","group_id":"id",'
            '"periods":"periods","milestones":"milestones","milestone_kind":"kind",'
            '"start":"opened","end":"closed","milestone_items":"items","terms":"reasons",'
            '"term_id":"id","term_items":"items","item_group":"group","value":"count"}}. '
            "For a fully authorized array use one parents object. Exact IDs. Omit both ID fields without a declared roster. Digit strings. Match groups by ID per period. Check end<=start and, with terms, end+terms=start. "
            "Exact case: unit_field/unit_value for optional parent labels, item_unit_field/item_unit_value for required item labels."
        ),
        "census": (
            'Example: {"profile":"threshold-census","basis":"Every supplied item must satisfy the rules; '
            'the slip provides a comparison count of unknown origin. Measurements are exact.","source":"items.csv",'
            '"control":"slip.txt","id":"code","category":"width","threshold":"8.5",'
            '"metric":"weight","minimum":"0","timestamp":"packed",'
            '"from":"2024-06-01T00:00:00Z","through":"2024-06-30T23:59:59Z",'
            '"label":"class","required":"boxed"}. '
            "Use distinct headers. A separate count file does not establish independent derivation. "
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
            "Pin bettong plan --before-revision before authorized disposable execution. Keep both outputs, restore originals, "
            "add before pin and any authorized repair. Proofs cover population counts only."
        ),
        "suite": (
            '{"profile":"suite","shared":{"base":{"groups":["A"],"ids":["01"],'
            '"basis":"Exact integers."}},'
            '"jobs":[{"dir":"one","use":"base","spec":{"records":"rows.csv","reports":"totals.csv"}},'
            '{"dir":"two","spec":{"profile":"nested-balance","basis":"Exact counts.",'
            '"source":["first.json","next.json"],"document_groups":["X","Y"],'
            '"mapping":{"parent_path":["flow"],"groups":"groups","group_id":"id","periods":"periods",'
            '"milestones":"steps","milestone_kind":"kind","start":"opened","end":"closed",'
            '"milestone_items":"entries","terms":"reasons","term_id":"name","term_items":"items",'
            '"item_group":"group","value":"count","unit_field":"unit","unit_value":"items"}}}]}. Units are case-sensitive. '
            'One file, all eligible: replace source/document_groups by "source":"one.json","parents":{"each_authorized":["batches"],"groups":["X"]}. Auto delimiter, paths.records, sheets.reports. Set exports.records.file for Parquet.'
        ),
    }
    return {
        "schema": "bettong.guide/1",
        "task": task,
        "recipe": recipes[task],
        "workflow": (
            "prepare --intent FILE --write then run --vault DIR --ref audit --exploratory (use --scope FILE for scoped work or revisions). "
            "Includes --verify --handoff --summary. Cite once. Details via lookup."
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
            f"{investigation()} includes fresh replay, "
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
                        "basis": "Exact integers.",
                    },
                }
            ],
        },
        "formats": (
            'Up to 8 jobs in distinct dirs. A pair uses spec alone. Sum group,id,amount vs group,total. delimiter for tabs, paths.records=["key"] for JSON, .gz gzip, .jsonl lines. '
            'XLSX sheets.reports={"name":"Items","header":1,"range":"A1:B4","namespace":"http://schemas.example/"}; namespace is the base before spreadsheetml/2006/main. '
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
