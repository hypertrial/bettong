"""The "tested_by" gate: a total's joined table holds exactly the rows that its member units tested.

Three invented crates each publish a claimed count of late parcels; a depot total sums the same rows again.
"""

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from instances import example_facts
from lab import STAND_IN
from test_replaykit import MADE_BY, attested, bare, evidenced, refusal, second_reader, write_kit
from test_tables import Study

from bettong import wording
from bettong.audit import FRAME_KIND, Joins, audit_failures, build_audit, gate_failures, recount
from bettong.canonical import canonical_json_bytes, sha256_hex
from bettong.compare import compare_rules
from bettong.contracts import contract_content_sha256, reading_bases, validate_contract
from bettong.documents import compile_contract
from bettong.errors import BettongError
from bettong.evidence import Packs, build_evidence, checked_packs, decide_record, replayer
from bettong.plan import compile_plan
from bettong.policy import Policy, can_promote
from bettong.publication import build_manifest, derive_publication, evidence_rows
from bettong.replaykit import build_replay_kit, verify_replay_kit
from bettong.solver import run_solver
from bettong.testing import claim_result, exploratory_contract
from bettong.wording import in_words

SHA, OTHER = "a" * 64, "b" * 64
EXACT = {"radius": {"constant": "0"}}
CRATES = {"depot/crate-1": "1", "depot/crate-2": "2", "depot/crate-3": "3"}


def _text(name: str) -> dict[str, Any]:
    return {"id": name, "kind": "text", "meaning": name, "missing": [""]}


def _number(name: str) -> dict[str, Any]:
    return {"id": name, "kind": "number", "meaning": name, "unit": "parcels", "whole": True, "missing": [""]}


def _table(name: str, *fields: dict[str, Any], key: str = "", **extra: str) -> dict[str, Any]:
    head = {"id": name, "role": "record" if key else "reported", "description": name}
    rows = {"row_unit": "parcels"} if key else {}
    return head | rows | {"key": [key] if key else [], "fields": list(fields)} | extra


def _claim(name: str, published: str, records: str) -> dict[str, Any]:
    reading = {
        "id": "sum",
        "description": "sum",
        "uses": {f"{published}.late": EXACT, f"{records}.late": EXACT},
        "unknowns": {},
        "equations": [
            {"left": [{"field": f"{published}.late"}], "is": "=", "right": [{"sum": f"{records}.late"}]}
        ],
    }
    head = {"id": name, "description": name, "population_id": "widgets", "check": "linear"}
    return head | {"expect": {records: {"unstated": "synthetic"}}, "readings": [reading]}


def contract(total: str = "depot") -> dict[str, Any]:
    tables = [
        _table("claimed", _text("crate"), _number("late")),
        _table("parcels", _text("n"), _number("late"), key="n"),
        _table("total", _number("late")),
        _table("joined", _text("crate"), _number("late"), key="crate", tested_by="crate"),
    ]
    claims = [_claim("crate", "claimed", "parcels"), _claim(total, "total", "joined")]
    return exploratory_contract(
        tables=tables,
        claims=claims,
        regression={"golden_ref": "golden.json", "golden_sha256": "0" * 64, "expected": {}},
        publication={"csv_columns": ["claim_id", "unit_ref", "verdict"], "allow_preliminary": True},
    )


def row(ref: str, **values: str) -> dict[str, Any]:
    return {"ref": ref, "source_sha256": SHA, "values": values}


def claimed(crate: str) -> dict[str, Any]:
    return row(f"row {crate}", crate=crate, late=CRATES[crate])


def under_of(doc: dict[str, Any]) -> Any:
    return replayer(doc)


SOURCES = {sha: {"id": "depot", "url": "local:depot", "sha256": sha} for sha in (SHA, OTHER)}


def decided(
    doc: dict[str, Any], claim: str, unit: str, rows: dict[str, Any], **options: Any
) -> dict[str, Any]:
    return decide_record(under_of(doc), claim, unit, rows, SOURCES, timeout_seconds=10, **options)[0]


def member(
    doc: dict[str, Any], unit: str, value: str, parcels: str | None = None, ref: str = "", **options: Any
) -> dict[str, Any]:
    """One member unit: its claimed row says late, and its parcels sum to parcels."""
    claimed_row = row(ref or f"row {unit}", crate=unit, late=value)
    rows = {"claimed": [claimed_row], "parcels": [row("p", n="1", late=parcels or value)]}
    return decided(doc, "crate", unit, rows, **options)


def total(doc: dict[str, Any], unit: str, members: list[dict[str, Any]]) -> dict[str, Any]:
    """One total unit whose joined rows are those of members, and whose figure is their sum."""
    joined = [copy.deepcopy(r["rows"]["claimed"][0]) for r in members]
    figure = str(sum(int(r["values"]["late"]) for r in joined))
    rows = {"total": [row("t", late=figure)], "joined": joined}
    return decided(doc, doc["claims"][1]["id"], unit, rows)


def records(
    doc: dict[str, Any], joined: list[dict[str, Any]] | None = None, total: str = "6", **parcels: str
) -> list[dict[str, Any]]:
    """Decide every unit. parcels replace what a crate's parcels sum to, by crate number: c2="9"."""
    made = [member(doc, crate, late, parcels.get(f"c{crate[-1]}")) for crate, late in CRATES.items()]
    rows = {
        "total": [row("t", late=total)],
        "joined": [claimed(crate) for crate in CRATES] if joined is None else joined,
    }
    made.append(decided(doc, doc["claims"][1]["id"], "depot", rows))
    return made


def packs(made: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    claims = sorted({r["subject"]["grain"]["claim_id"] for r in made})
    ordered = sorted(made, key=lambda r: r["subject"]["ref"])
    return [[r for r in ordered if r["subject"]["grain"]["claim_id"] == claim] for claim in claims]


def audited(doc: dict[str, Any], made: list[dict[str, Any]]) -> dict[str, Any]:
    refs = [(r["subject"]["grain"]["claim_id"], r["subject"]["ref"]) for r in made]
    return evidenced(
        build_audit(
            contract=doc,
            example=example_facts(doc),
            frame={"kind": FRAME_KIND[doc["mode"]], "window": "synthetic window"},
            evidence=packs(made),
            expected_refs=refs,
            inputs={},
            made_by=MADE_BY,
            second_reader=doc["second_reader"]
            if "none_because" in doc["second_reader"]
            else second_reader(doc, refs, made),
        )
    )


def joins_failed(doc: dict[str, Any], made: list[dict[str, Any]]) -> list[str]:
    found = audit_failures(audited(doc, made), doc, packs(made))
    return [f["code"] for f in found if f["code"].startswith("join_")]


@pytest.mark.parametrize("total", ["all", "depot"])  # sorts before and after "crate"
def test_a_true_join_passes_decide_audit_and_kit(tmp_path: Path, total: str) -> None:
    doc = contract(total)
    validate_contract(doc)
    made = records(doc)
    assert [r["verdict"] for r in made] == ["SAT"] * 4
    report = audited(doc, made)
    assert audit_failures(report, doc, packs(made)) == []
    build_replay_kit(tmp_path / "kit", contract=doc, audit=report, evidence=packs(made), workers=1)
    result = verify_replay_kit(tmp_path / "kit", workers=1)
    assert result.verified == 4 and result.blocking is None


def test_packs_read_from_disk_keep_their_rows(tmp_path: Path) -> None:
    doc = contract()
    made = records(doc, c2="9")
    report = audited(doc, made)
    for pack, entry in zip(packs(made), report["packs"], strict=True):
        data = b"".join(canonical_json_bytes(record) + b"\n" for record in pack)
        assert sha256_hex(data) == entry["sha256"]
        (tmp_path / f"{entry['sha256']}.jsonl").write_bytes(data)
    on_disk = Packs(
        report["packs"],
        lambda sha: (tmp_path / f"{sha}.jsonl").read_bytes(),
        lambda sha: tmp_path / f"{sha}.jsonl",
    )
    assert "join_contradicted" in [f["code"] for f in audit_failures(report, doc, on_disk)]


def _changed(change: str) -> list[dict[str, Any]]:
    rows = [copy.deepcopy(claimed(crate)) for crate in CRATES]
    if change == "value":
        rows[0]["values"]["late"] = "01"  # the same number, another text
    elif change == "ref":
        rows[0]["ref"] = "row other"
    elif change == "source":
        rows[0]["source_sha256"] = OTHER
    elif change == "dropped":
        rows.pop()
    elif change == "extra":
        rows.append(row("row x", crate="crate-9", late="0"))
    else:
        rows.append(copy.deepcopy(rows[0]))
    return rows


@pytest.mark.parametrize("change", ["value", "ref", "source", "dropped", "extra", "duplicated"])
def test_a_changed_joined_table_is_a_mismatch(change: str) -> None:
    doc = contract()
    if change == "duplicated":  # a repeated key is UNKNOWN for the total, and still a mismatch
        made = records(doc, _changed(change))
    else:
        made = records(doc, _changed(change), c2="9")  # a mismatch hides what members say
    assert joins_failed(doc, made) == ["join_mismatch"]


def test_a_missing_member_record_is_a_mismatch() -> None:
    doc = contract()
    assert joins_failed(doc, records(doc)[1:]) == ["join_mismatch"]


def test_two_member_units_with_one_row_are_a_mismatch() -> None:
    doc = contract()
    made = records(doc)
    rows = {"claimed": [claimed("depot/crate-1")], "parcels": [row("p", n="1", late="1")]}
    made.append(decided(doc, "crate", "depot/crate-9", rows))
    assert joins_failed(doc, made) == ["join_mismatch"]


def test_regrouping_members_between_totals_is_a_mismatch() -> None:
    doc = contract("month")
    jan = [member(doc, "jan/crate-1", "2"), member(doc, "jan/crate-2", "3")]
    feb = [member(doc, "feb/crate-3", "3"), member(doc, "feb/crate-4", "4")]
    true = [*jan, *feb, total(doc, "jan", jan), total(doc, "feb", feb)]
    assert joins_failed(doc, true) == []
    swapped = [*jan, *feb, total(doc, "jan", [jan[0], feb[1]]), total(doc, "feb", [jan[1], feb[0]])]
    assert [r["verdict"] for r in swapped] == ["SAT"] * 6
    assert joins_failed(doc, swapped) == ["join_mismatch"]


@pytest.mark.parametrize("unit", ["crate-9", "depot-crate-9", "depot", "other/crate-9"])
def test_a_member_outside_every_total_is_a_mismatch(unit: str) -> None:
    doc = contract("all")
    made = records(doc) + [member(doc, unit, "0")]
    assert joins_failed(doc, made) == ["join_mismatch"]


def test_a_member_under_two_totals_is_a_mismatch() -> None:
    doc = contract("all")
    one = member(doc, "a/b/crate-1", "1")
    made = [one, total(doc, "a", [one]), total(doc, "a/b", [one])]
    assert joins_failed(doc, made) == ["join_mismatch"]


def nested() -> dict[str, Any]:
    """Days summed into months, and months into a study: two links."""
    doc = contract("month")
    doc["claims"][0]["id"] = "day"
    doc["tables"][3]["tested_by"] = "day"
    doc["tables"] += [
        _table("monthly", _number("late")),
        _table("months", _number("late"), key="late", tested_by="month"),
    ]
    month = doc["claims"][1]
    month["readings"][0]["uses"] = {"monthly.late": EXACT, "joined.late": EXACT}
    month["readings"][0]["equations"][0]["left"] = [{"field": "monthly.late"}]
    doc["tables"] = [table for table in doc["tables"] if table["id"] != "total"]
    doc["claims"].append(_claim("study", "study_total", "months"))
    doc["tables"].append(_table("study_total", _number("late")))
    return doc


def nested_records(doc: dict[str, Any], stray: str = "s/m1/d1") -> list[dict[str, Any]]:
    day = decided(
        doc,
        "day",
        stray,
        {"claimed": [row("d", crate="x", late="2")], "parcels": [row("p", n="1", late="2")]},
    )
    held = day["rows"]["claimed"][0]
    month = decided(doc, "month", "s/m1", {"monthly": [row("m", late="2")], "joined": [held]})
    study = decided(
        doc,
        "study",
        "s",
        {"study_total": [row("s", late="2")], "months": [month["rows"]["monthly"][0]]},
    )
    return [day, month, study]


def test_two_levels_are_two_links() -> None:
    doc = nested()
    validate_contract(doc)
    made = nested_records(doc)
    assert [r["verdict"] for r in made] == ["SAT"] * 3
    assert joins_failed(doc, made) == []
    assert joins_failed(doc, nested_records(doc, "s/m2/d1")) == ["join_mismatch"]


def test_two_totals_may_name_one_member_claim() -> None:
    doc = contract("all")
    doc["claims"].append(copy.deepcopy(doc["claims"][1]) | {"id": "again"})
    made = records(doc)
    assert len(Joins(doc).links) == 2
    rows = made[-1]["rows"]
    assert joins_failed(doc, [*made, decided(doc, "again", "depot", rows)]) == []
    short = rows | {"joined": rows["joined"][:2]}
    assert joins_failed(doc, [*made, decided(doc, "again", "depot", short)]) == ["join_mismatch"]


def test_a_late_member_is_undecided() -> None:
    doc = contract()
    made = records(doc)
    made[0] = member(doc, "depot/crate-1", "1", late=["sum"])
    assert made[0]["verdict"] == "UNKNOWN"
    assert joins_failed(doc, made) == ["join_undecided"]


@pytest.mark.parametrize(
    ("parcels", "joined", "code"),
    [(None, "ref", "join_mismatch"), ("1.5", "", "join_undecided"), ("9", "", "join_contradicted")],
)
def test_can_promote_is_blocked_by_each_join_code(parcels: str | None, joined: str, code: str) -> None:
    doc = contract()
    made = records(doc, _changed(joined) if joined else None, **({"c2": parcels} if parcels else {}))
    result = can_promote(
        doc,
        audited(doc, made),
        {"golden": [], "controls": []},
        None,
        Policy.from_contract(doc),
        evidence=packs(made),
    )
    assert not result.passed and code in [f["code"] for f in result.failures]


def promotable(doc: dict[str, Any] | None = None) -> dict[str, Any]:
    """The contract as one that can be promoted: frozen, with a manual, an example and a second reader."""
    doc = contract() if doc is None else doc
    doc["documents"] = [
        {"id": "manual", "title": "manual", "file": "m.md", "sha256": SHA, "from": None, "to": None}
        | {"text": "m.txt", "text_sha256": SHA, "open_because": "No later edition."}
    ]
    for claim in doc["claims"]:
        claim["undated_because"] = "Synthetic crates have no dates."
        cited = [{"document": "manual", "place": "1", "quote": "the late parcels are counted"}]
        for holder in claim.get("readings", [claim])[:1]:
            holder["cites"] = cited
    doc["mode"] = "frozen"
    doc["example"] = dict(STAND_IN)
    doc["regression"]["expected"] = {c["id"]: {"golden": "SAT"} for c in doc["claims"]}
    program = [{"path": "second.py", "sha256": SHA}]
    doc["second_reader"] = {"command": ["second.py"], "files": program, "timeout_seconds": 60}
    return doc | {"content_sha256": contract_content_sha256(doc)}


@pytest.mark.parametrize(("parcels", "code"), [("1.5", "join_undecided"), ("9", "join_contradicted")])
def test_a_kit_names_a_join_gate_and_an_attested_one_fails(tmp_path: Path, parcels: str, code: str) -> None:
    doc = promotable()
    # Loose enough that only the join gate can refuse.
    doc["promotion"] |= {"max_inconclusive": 1, "min_coverage": "1/2"}
    doc["content_sha256"] = contract_content_sha256(doc)
    made = records(doc, c2=parcels)
    report = audited(doc, made)
    build_replay_kit(tmp_path / "kit", contract=doc, audit=report, evidence=packs(made), workers=1)
    result = verify_replay_kit(tmp_path / "kit", workers=1)
    assert result.join_failures == (code,) and result.fully_replayed

    _, files = derive_publication(evidence_rows(packs(made)), doc["publication"]["csv_columns"])
    manifest = build_manifest(
        contract=doc,
        status="candidate",
        fields={"result": "synthetic"},
        sources=[SOURCES[SHA]],
        files={"evidence.csv": sha256_hex(files["evidence.csv"]), "figure.svg": SHA},
        audit=report,
    )
    parts = {"contract": doc, "audit": report, "evidence": packs(made), "manifest": manifest}
    kit = write_kit(tmp_path / "attested", attested(parts))
    refusal(lambda: verify_replay_kit(kit, workers=1), "kit_not_qualified")


def test_an_attested_kit_with_a_true_join_passes(tmp_path: Path) -> None:
    """The control of the test above."""
    doc = promotable()
    doc["promotion"] |= {"max_inconclusive": 1, "min_coverage": "1/2"}
    doc["content_sha256"] = contract_content_sha256(doc)
    made = records(doc)
    _, files = derive_publication(evidence_rows(packs(made)), doc["publication"]["csv_columns"])
    manifest = build_manifest(
        contract=doc,
        status="candidate",
        fields={"result": "synthetic"},
        sources=[SOURCES[SHA]],
        files={"evidence.csv": sha256_hex(files["evidence.csv"]), "figure.svg": SHA},
        audit=audited(doc, made),
    )
    parts = {"contract": doc, "audit": audited(doc, made), "evidence": packs(made), "manifest": manifest}
    kit = write_kit(tmp_path / "attested", attested(parts))
    assert verify_replay_kit(kit, workers=1).join_failures == ()


def test_a_row_that_a_present_filter_drops_leaves_its_member_undecided() -> None:
    doc = contract()
    doc["claims"][1]["readings"][0]["equations"][0]["right"][0]["where"] = [
        {"field": "joined.late", "present": True}
    ]
    validate_contract(doc)
    made = records(doc)[:3]
    made[1] = member(doc, "depot/crate-2", "", parcels="2")
    joined = [record["rows"]["claimed"][0] for record in made]
    made.append(decided(doc, "depot", "depot", {"total": [row("t", late="4")], "joined": joined}))
    assert [r["verdict"] for r in made] == ["SAT", "UNAVAILABLE", "SAT", "SAT"]
    assert joins_failed(doc, made) == ["join_undecided"]


@pytest.mark.parametrize(
    ("parcels", "verdict", "code"),
    [("9", "UNSAT", "join_contradicted"), ("1.5", "UNKNOWN", "join_undecided")],
)
def test_a_member_under_a_compatible_total(parcels: str, verdict: str, code: str) -> None:
    doc = contract()
    made = records(doc, c2=parcels)
    assert made[1]["verdict"] == verdict and made[-1]["verdict"] == "SAT"
    assert joins_failed(doc, made) == [code]
    assert joins_failed(doc, records(doc, total="7", c2=parcels)) == []  # a contradicted total says nothing


def test_the_order_of_records_does_not_matter() -> None:
    doc = contract()
    made = records(doc, _changed("value"), c2="9") + records(doc)[:1]
    found = []
    for order in (made, made[::-1]):
        joins = Joins(doc)
        for record in order:
            joins.add(record["subject"]["grain"]["claim_id"], record)
        found.append(joins.failures())
    assert found[0] == found[1] and found[0]


def test_without_packs_a_link_fails_closed() -> None:
    doc = contract()
    made = records(doc)
    claims = recount(doc, checked_packs(packs(made), contract=doc), {"crate": 3, "depot": 1})
    assert [f["code"] for f in gate_failures(audited(doc, made), doc, claims)] == ["join_unchecked"]


def test_a_bare_kit_with_a_mismatch_fails(tmp_path: Path) -> None:
    doc = contract()
    made = records(doc, _changed("ref"))
    parts = bare({"contract": doc, "audit": audited(doc, made), "evidence": packs(made)})
    kit = write_kit(tmp_path / "kit", parts)
    refusal(lambda: verify_replay_kit(kit, workers=1), "join_mismatch")


def _spoiled(change: str) -> dict[str, Any]:
    doc = contract()
    claimed_table, parcels, _, joined = doc["tables"]
    member_claim = doc["claims"][0]
    if change == "tested_by_not_record":
        claimed_table["tested_by"] = "crate"
    elif change == "tested_by_claim":
        joined["tested_by"] = "nobody"
    elif change == "lab_total":
        total_claim = doc["claims"][1]
        lab = {key: total_claim[key] for key in ("id", "description", "population_id")}
        fields = {"check": "lab", "fields": ["total.late", "joined.late"]}
        doc["claims"][1] = lab | fields | {"checker_files": [{"path": "c.py", "sha256": SHA}]}
    elif change == "lab_unpinned":
        claimed_table["fields"].append(_number("other"))
        joined["fields"].append(_number("other"))
        doc["claims"][0] = _lab_claim("claimed.other", "parcels.late")
    elif change == "tested_by_self":
        parcels["tested_by"] = "crate"
    elif change == "tested_by_reported":
        member_claim["readings"][0]["uses"]["total.late"] = EXACT
        member_claim["readings"][0]["equations"][0]["left"].append({"field": "total.late"})
    elif change == "tested_by_fields":
        joined["fields"][1]["min"] = "0"
    else:  # a second reading that does not pin the number
        other = copy.deepcopy(member_claim["readings"][0]) | {"id": "other"}
        claimed_table["fields"].append(_number("early"))
        joined["fields"].append(_number("early"))
        other["uses"] = {"claimed.early": EXACT, "parcels.late": EXACT}
        other["equations"][0]["left"] = [{"field": "claimed.early"}]
        member_claim["readings"].append(other)
    return doc


@pytest.mark.parametrize(
    "change",
    [
        "tested_by_not_record",
        "tested_by_claim",
        "lab_unpinned",
        "tested_by_self",
        "tested_by_reported",
        "tested_by_fields",
        "tested_by_unpinned",
        "lab_total",
    ],
)
def test_load_refusals(change: str) -> None:
    with pytest.raises(BettongError) as caught:
        validate_contract(_spoiled(change))
    expected = {"lab_unpinned": "tested_by_unpinned", "lab_total": "tested_by_unsupported"}
    assert caught.value.code == expected.get(change, change)


@pytest.mark.parametrize("change", ["radius", "reading without the table"])
def test_a_total_that_its_rows_do_not_constrain_is_refused(change: str) -> None:
    doc = contract()
    total_claim = doc["claims"][1]
    reading = total_claim["readings"][0]
    if change == "radius":
        reading["uses"]["joined.late"] = {"radius": {"constant": "5"}}
    else:
        other = copy.deepcopy(reading) | {"id": "other", "uses": {"total.late": EXACT}}
        other["unknowns"] = {"u": {"unit": "parcels", "meaning": "u", "whole": True}}
        other["equations"][0]["right"] = [{"unknown": "u"}]
        total_claim["readings"].append(other)
    with pytest.raises(BettongError) as caught:
        validate_contract(doc)
    assert caught.value.code == "tested_by_unpinned", caught.value


def _published(name: str) -> dict[str, Any]:
    return {"field": f"claimed.{name}"}


COUNT = {"sum": "parcels.late"}
UNPINNED: dict[str, dict[str, Any]] = {
    "two published values on a side": {"left": [_published("late"), _published("other")]},
    "a published value on each side": {"right": [_published("other")]},
    "an inequality": {"is": "<="},
    "an unknown": {"right": [{"unknown": "u"}]},
    "an unknown beside the data": {"right": [COUNT, {"unknown": "u"}]},
    "times zero": {"left": [_published("late") | {"times": [{"constant": "0", "unit": "1"}]}]},
    "times the data": {
        "left": [_published("late") | {"times": [{"count": "parcels"}]}],
        "right": [COUNT | {"times": [{"constant": "1", "unit": "parcels"}]}],
    },
    "a constant radius": {"radius": {"constant": "5"}},
    "a printed radius": {"radius": {"printed": "text"}},
    "a radius from the row": {"radius": {"field": "claimed.other"}},
}


def pinned_by(change: dict[str, Any]) -> dict[str, Any]:
    """The contract with a second published number, "other", and the member's one equation changed."""
    doc = contract()
    doc["tables"][0]["fields"].append(_number("other"))
    doc["tables"][3]["fields"].append(_number("other"))
    reading = doc["claims"][0]["readings"][0]
    equation = reading["equations"][0]
    equation.update({key: value for key, value in change.items() if key != "radius"})
    if "radius" in change:
        reading["uses"]["claimed.late"] = {"radius": change["radius"]}
    written = json.dumps([equation, change.get("radius")])
    if "claimed.other" in written:
        reading["uses"]["claimed.other"] = EXACT
    if '"unknown": "u"' in written:
        reading["unknowns"] = {"u": {"unit": "parcels", "meaning": "u", "whole": True}}
    if not any("parcels." in json.dumps(term) or "count" in term for term in equation["right"]):
        del reading["uses"]["parcels.late"]
        doc["claims"][0]["expect"] = {}
        doc["claims"][0]["readings"][0]["equations"][0] = equation
        doc["tables"] = [table for table in doc["tables"] if table["id"] != "parcels"]
    return doc


@pytest.mark.parametrize("name", UNPINNED)
def test_a_number_that_is_not_pinned_is_refused(name: str) -> None:
    with pytest.raises(BettongError) as caught:
        validate_contract(pinned_by(UNPINNED[name]))
    assert caught.value.code == "tested_by_unpinned", caught.value


@pytest.mark.parametrize(
    "where",
    [{"field": "joined.crate", "keep": ["x"]}, {"field": "joined.late", "at_least": "0"}],
    ids=["code", "range"],
)
def test_a_filtered_joined_table_is_refused(where: dict[str, Any]) -> None:
    doc = contract()
    doc["claims"][1]["readings"][0]["equations"][0]["right"][0]["where"] = [where]
    with pytest.raises(BettongError) as caught:
        validate_contract(doc)
    assert caught.value.code == "tested_by_filtered", caught.value


@pytest.mark.parametrize("link", [None, "again"], ids=["missing", "wrong"])
def test_the_authors_rule_must_state_the_link(link: str | None) -> None:
    doc = contract()
    doc["claims"].append(copy.deepcopy(doc["claims"][0]) | {"id": "again"})
    assert "tested_by" in wording.frame(doc)["rule"]["tables"][3]
    rule = {"tables": copy.deepcopy(doc["tables"]), "claims": copy.deepcopy(doc["claims"])}
    example = {"schema": "bettong.example/1", "author": {"agent_id": "a", "session_id": "s"}}
    example |= {"documents": {}, "copies_confirmed": [], "rule": rule, "rests_on": {}}
    example |= {"objections": [], "cases": []}

    def differing() -> list[str]:
        return [found.equation or str(found) for found in compare_rules(doc, example)]

    assert not any("tested_by" in found for found in differing())
    if link is None:
        del rule["tables"][3]["tested_by"]
    else:
        rule["tables"][3]["tested_by"] = link
    assert any("tables.joined.tested_by" in found for found in differing())


def _reader_rows(parcels: str) -> list[dict[str, Any]]:
    """What a reader yields: each claimed row under its crate, and again under the depot."""

    def observed(unit: str, table: str, ref: str, **values: str) -> dict[str, Any]:
        return {"unit_ref": unit, "table": table, "ref": ref, "values": values}

    rows = [observed("depot", "total", "t", late="6")]
    for number, (crate, late) in enumerate(CRATES.items()):
        found = parcels if number else late
        rows.append(observed(crate, "claimed", f"row {crate}", crate=crate, late=late))
        rows.append(observed("depot", "joined", f"row {crate}", crate=crate, late=late))
        rows.append(observed(crate, "parcels", "p", n="1", late=late if number != 1 else found))
    return rows


@pytest.mark.parametrize(("parcels", "codes"), [("2", []), ("9", ["join_contradicted"])])
def test_the_pipeline_reads_decides_and_audits_a_link(tmp_path: Path, parcels: str, codes: list[str]) -> None:
    doc = contract()
    rows = _reader_rows(parcels)
    study = Study(
        tmp_path,
        rows,
        expected=[("crate", crate) for crate in CRATES] + [("depot", "depot")],
        tables=doc["tables"],
        claims=doc["claims"],
    ).go("build_audit_report")
    listed = study.asset("evidence")["packs"]
    evidence = [study.run.store.get_pack(entry["sha256"]) for entry in listed]
    found = audit_failures(study.asset("audit"), study.contract, evidence)
    assert [f["code"] for f in found if f["code"].startswith("join_")] == codes


def test_the_compiled_route_refuses_a_link() -> None:
    with pytest.raises(BettongError) as caught:
        compile_plan(contract())
    assert caught.value.code == "tested_by_unsupported"


def test_only_a_link_moves_a_basis() -> None:
    linked = contract()
    plain = copy.deepcopy(linked)
    del plain["tables"][3]["tested_by"]
    other = copy.deepcopy(linked)
    other["claims"].append(copy.deepcopy(other["claims"][0]) | {"id": "again"})
    moved = copy.deepcopy(other)
    moved["tables"][3]["tested_by"] = "again"
    before, after = reading_bases(plain), reading_bases(linked)
    assert before["crate"] == after["crate"] and before["depot"] != after["depot"]
    assert reading_bases(other)["depot"] != reading_bases(moved)["depot"]


def test_the_words_state_the_link() -> None:
    doc = contract()
    doc["documents"] = [{"id": "manual", "title": "manual", "from": None, "to": None}]
    for claim in doc["claims"]:
        claim["undated_because"] = "Synthetic crates have no dates."
        claim["readings"][0]["cites"] = [
            {"document": "manual", "place": "1", "quote": "the late parcels are counted"}
        ]
    assert "claim crate tested" in in_words(doc, compile_contract(doc))


def _lab_claim(*fields: str) -> dict[str, Any]:
    head = {"id": "crate", "description": "crate", "population_id": "widgets", "check": "lab"}
    head |= {"fields": list(fields)}
    return head | {"checker_files": [{"path": "c.py", "sha256": SHA}]}


def lab_contract() -> dict[str, Any]:
    doc = contract()
    doc["claims"][0] = _lab_claim("claimed.late", "parcels.late")
    validate_contract(doc)
    return doc


def lab_records(
    doc: dict[str, Any],
    total: str = "6",
    recomputed: dict[str, str | None] | None = None,
    parcels: str = "2",
) -> list[dict[str, Any]]:
    """As records, with crates that a checker decides. parcels and recomputed are those of crate 2.

    parcels.late shares its name with claimed.late, so only the qualified key counts.
    """
    made = []
    for crate, late in CRATES.items():
        found = parcels if crate.endswith("2") else late
        claim = claim_result(late, [found], unit_ref=crate, claim_id="crate")
        claim["recomputed"] = {"claimed.late": found}
        if recomputed is not None and crate.endswith("2"):
            claim["recomputed"] = recomputed
        made.append(
            build_evidence(
                contract=doc,
                claim=claim,
                reported={"claimed.late": late},
                source=SOURCES[SHA] | {"ref": f"row {crate}"},
                subject={"ref": crate, "grain": {"claim_id": "crate"}},
                rows={"claimed": [claimed(crate)], "parcels": [row("p", n="1", late=found)]},
            )
        )
    rows = {"total": [row("t", late=total)], "joined": [claimed(crate) for crate in CRATES]}
    return [*made, decided(doc, "depot", "depot", rows)]


@pytest.mark.parametrize("recomputed", [None, {"claimed.late": "4/2"}, {"claimed.late": "2", "late": "3"}])
def test_a_total_of_lab_claims_passes_audit_and_kit(
    tmp_path: Path, recomputed: dict[str, str | None] | None
) -> None:
    doc = lab_contract()
    made = lab_records(doc, recomputed=recomputed)
    assert [r["verdict"] for r in made] == ["SAT"] * 4
    report = audited(doc, made)
    assert audit_failures(report, doc, packs(made)) == []
    build_replay_kit(tmp_path / "kit", contract=doc, audit=report, evidence=packs(made), workers=1)
    result = verify_replay_kit(tmp_path / "kit", solver=run_solver, workers=1)
    assert result.verified == 4 and result.join_failures == () and result.blocking is None


def test_a_lab_total_wrong_by_one_is_unsat() -> None:
    assert lab_records(lab_contract(), total="7")[-1]["verdict"] == "UNSAT"


@pytest.mark.parametrize(
    "recomputed",
    [
        {"claimed.late": "3"},
        {"other": "2"},
        {"claimed.late": None, "other": "2"},
        {"claimed.late": "two"},
        {"claimed.late": "1/0"},
        {"late": "2"},
    ],
    ids=["differs", "absent", "null", "no number", "no rational", "a bare name of two tables"],
)
def test_a_lab_member_that_does_not_recompute_its_number_is_undecided(
    tmp_path: Path, recomputed: dict[str, str | None]
) -> None:
    """The kit case is a lab record that was rewritten, with an audit made to match."""
    doc = lab_contract()
    made = lab_records(doc, recomputed=recomputed)
    assert made[1]["verdict"] == "SAT"
    assert joins_failed(doc, made) == ["join_undecided"]
    parts = bare({"contract": doc, "audit": audited(doc, made), "evidence": packs(made)})
    kit = write_kit(tmp_path / "kit", parts)
    assert verify_replay_kit(kit, workers=1).join_failures == ("join_undecided",)


def test_a_contradicted_lab_member_is_named() -> None:
    doc = lab_contract()
    made = lab_records(doc, parcels="9")
    assert made[1]["verdict"] == "UNSAT" and made[-1]["verdict"] == "SAT"
    assert joins_failed(doc, made) == ["join_contradicted"]


def test_the_words_say_that_a_lab_total_rests_on_lab_verdicts() -> None:
    doc = lab_contract()
    doc["documents"] = [{"id": "manual", "title": "manual", "from": None, "to": None}]
    for claim in doc["claims"]:
        claim["undated_because"] = "Synthetic crates have no dates."
        cited = [{"document": "manual", "place": "1", "quote": "the late parcels are counted"}]
        for holder in claim.get("readings", [claim]):
            holder["cites"] = cited
    assert "rests on their lab verdicts" in in_words(doc, compile_contract(doc))


def _lab_alone(*fields: str) -> dict[str, Any]:
    """The crates' claim as "lab" with fields of its published table only, so that a bare name is clear."""
    doc = contract()
    doc["claims"][0] = _lab_claim(*fields)
    del doc["tables"][1]  # parcels, which no claim then uses
    return doc


def _lab_member(
    doc: dict[str, Any],
    recomputed: dict[str, str],
    values: dict[str, str],
    reported: dict[str, str] | None = None,
    verdict: str = "SAT",
) -> dict[str, Any]:
    claim = claim_result("1", ["1"], unit_ref="depot/crate-1", claim_id="crate")
    claim |= {"recomputed": dict(recomputed), "verdict": verdict}
    claim["subclaims"][0]["verdict"] = verdict
    return build_evidence(
        contract=doc,
        claim=claim,
        reported=reported or {f"claimed.{name}": value for name, value in values.items()},
        source=SOURCES[SHA] | {"ref": "row depot/crate-1"},
        subject={"ref": "depot/crate-1", "grain": {"claim_id": "crate"}},
        rows={"claimed": [row("row depot/crate-1", crate="depot/crate-1", **values)]},
    )


def _found(doc: dict[str, Any], one: dict[str, Any]) -> list[str]:
    """The join codes of one member under a total that sums its row."""
    joins = Joins(doc)
    joins.add("crate", one)
    rows = {"total": [row("t", **_figures(one))], "joined": one["rows"]["claimed"]}
    joins.add("depot", decided(doc, "depot", "depot", rows))
    return [failure["code"] for failure in joins.failures()]


def _figures(one: dict[str, Any]) -> dict[str, str]:
    return {name: value for name, value in one["rows"]["claimed"][0]["values"].items() if name != "crate"}


def test_a_bare_name_of_one_table_counts() -> None:
    doc = _lab_alone("claimed.late")
    assert _found(doc, _lab_member(doc, {"late": "1"}, {"late": "1"})) == []


def test_each_used_number_of_a_lab_member_must_be_recomputed() -> None:
    doc = _lab_alone("claimed.late", "claimed.other")
    for table in doc["tables"]:
        table["fields"].append(_number("other"))
    reading = doc["claims"][1]["readings"][0]
    reading["uses"] |= {"total.other": EXACT, "joined.other": EXACT}
    reading["equations"].append(
        {"left": [{"field": "total.other"}], "is": "=", "right": [{"sum": "joined.other"}]}
    )
    values = {"late": "1", "other": "2"}
    assert _found(doc, _lab_member(doc, {"late": "1", "other": "2"}, values)) == []
    assert _found(doc, _lab_member(doc, {"late": "1"}, values)) == ["join_undecided"]


def test_a_lab_member_is_held_to_its_row_not_to_what_it_reports() -> None:
    doc = _lab_alone("claimed.late")
    one = _lab_member(doc, {"late": "3"}, {"late": "1"}, reported={"claimed.late": "3"})
    assert _found(doc, one) == ["join_undecided"]


def test_a_lab_member_without_a_decision_is_undecided() -> None:
    doc = _lab_alone("claimed.late")
    one = _lab_member(doc, {"late": "1"}, {"late": "1"}, verdict="UNKNOWN")
    assert _found(doc, one) == ["join_undecided"]


def test_a_lab_member_that_one_reader_decided_is_named() -> None:
    doc = promotable(lab_contract())
    made = lab_records(doc)
    report = audited(doc, made)
    report["second_reader"]["verdicts"]["crate"] |= {"agreed": 2, "first_decides": 1}
    codes = [failure["code"] for failure in audit_failures(report, doc, packs(made))]
    assert "second_reader_undecided" in codes


def test_can_promote_is_blocked_by_a_lab_member() -> None:
    doc = lab_contract()
    made = lab_records(doc, recomputed={"claimed.late": "3"})
    result = can_promote(
        doc,
        audited(doc, made),
        {"golden": [], "controls": []},
        None,
        Policy.from_contract(doc),
        evidence=packs(made),
    )
    assert not result.passed and "join_undecided" in [failure["code"] for failure in result.failures]


@pytest.mark.parametrize(
    ("change", "code"), [("radius", "tested_by_unpinned"), ("filter", "tested_by_filtered")]
)
def test_a_loose_or_filtered_total_of_lab_claims_is_refused(change: str, code: str) -> None:
    doc = lab_contract()
    reading = doc["claims"][1]["readings"][0]
    if change == "radius":
        reading["uses"]["joined.late"] = {"radius": {"constant": "5"}}
    else:
        reading["equations"][0]["right"][0]["where"] = [{"field": "joined.late", "at_least": "0"}]
    with pytest.raises(BettongError) as caught:
        validate_contract(doc)
    assert caught.value.code == code, caught.value


def test_a_published_total_may_have_a_tolerance_and_the_words_claim_no_exact_sum() -> None:
    doc = lab_contract()
    doc["claims"][1]["readings"][0]["uses"]["total.late"] = {"radius": {"constant": "5"}}
    validate_contract(doc)
    made = lab_records(doc, total="7")
    assert made[-1]["verdict"] == "SAT" and joins_failed(doc, made) == []
    doc["documents"] = [{"id": "manual", "title": "manual", "from": None, "to": None}]
    for claim in doc["claims"]:
        claim["undated_because"] = "Synthetic crates have no dates."
        cited = [{"document": "manual", "place": "1", "quote": "the late parcels are counted"}]
        for holder in claim.get("readings", [claim]):
            holder["cites"] = cited
    words = in_words(doc, compile_contract(doc))
    assert "rows summed hold exactly the numbers" in words and "exact sum" not in words
