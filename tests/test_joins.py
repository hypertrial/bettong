"""The "tested_by" gate: a total's joined table holds exactly the rows that its member units tested.

Three invented crates each publish a claimed count of late parcels; a depot total sums the same rows again.
"""

import copy
from pathlib import Path
from typing import Any

import pytest
from instances import example_facts
from test_replaykit import MADE_BY, bare, evidenced, refusal, write_kit

from bettong.audit import Joins, audit_failures, build_audit, gate_failures, recount
from bettong.canonical import canonical_json_bytes, sha256_hex
from bettong.contracts import reading_bases, validate_contract
from bettong.documents import compile_contract
from bettong.errors import BettongError
from bettong.evidence import Packs, checked_packs, decide_record, replayer
from bettong.plan import compile_plan
from bettong.replaykit import build_replay_kit, verify_replay_kit
from bettong.testing import exploratory_contract
from bettong.wording import in_words

SHA, OTHER = "a" * 64, "b" * 64
EXACT = {"radius": {"constant": "0"}}
CRATES = {"crate-1": "1", "crate-2": "2", "crate-3": "3"}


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


def records(
    doc: dict[str, Any], joined: list[dict[str, Any]] | None = None, total: str = "6", **parcels: str
) -> list[dict[str, Any]]:
    """Decide every unit. parcels replace what a crate's parcels sum to, by crate number: c2="9"."""
    under = replayer(doc)
    sources = {sha: {"id": "depot", "url": "local:depot", "sha256": sha} for sha in (SHA, OTHER)}
    made = []
    for crate, late in CRATES.items():
        found = parcels.get(f"c{crate[-1]}", late)
        rows = {"claimed": [claimed(crate)], "parcels": [row("p", n="1", late=found)]}
        made.append(decide_record(under, "crate", crate, rows, sources, timeout_seconds=10)[0])
    rows = {
        "total": [row("t", late=total)],
        "joined": [claimed(crate) for crate in CRATES] if joined is None else joined,
    }
    name = doc["claims"][1]["id"]
    made.append(decide_record(under, name, "depot-1", rows, sources, timeout_seconds=10)[0])
    return made


def packs(made: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    claims = sorted({r["subject"]["grain"]["claim_id"] for r in made})
    return [[r for r in made if r["subject"]["grain"]["claim_id"] == claim] for claim in claims]


def audited(doc: dict[str, Any], made: list[dict[str, Any]]) -> dict[str, Any]:
    refs = [(r["subject"]["grain"]["claim_id"], r["subject"]["ref"]) for r in made]
    return evidenced(
        build_audit(
            contract=doc,
            example=example_facts(doc),
            frame={"kind": "discovery", "window": "synthetic window"},
            evidence=packs(made),
            expected_refs=refs,
            inputs={},
            made_by=MADE_BY,
            second_reader=doc["second_reader"],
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


def test_two_members_with_one_row_are_a_mismatch() -> None:
    doc = contract()
    made = records(doc)
    joins = Joins(doc)
    for record in [*made, made[0]]:
        joins.add(record["subject"]["grain"]["claim_id"], record)
    assert [f["code"] for f in joins.failures()] == ["join_mismatch"]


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
    member = doc["claims"][0]
    if change == "tested_by_not_record":
        claimed_table["tested_by"] = "crate"
    elif change == "tested_by_claim":
        joined["tested_by"] = "nobody"
    elif change == "lab":
        lab = {key: member[key] for key in ("id", "description", "population_id")}
        fields = {"check": "lab", "fields": ["claimed.late", "parcels.late"]}
        doc["claims"][0] = lab | fields | {"checker_files": [{"path": "c.py", "sha256": SHA}]}
    elif change == "tested_by_self":
        parcels["tested_by"] = "crate"
    elif change == "tested_by_reported":
        member["readings"][0]["uses"]["total.late"] = EXACT
        member["readings"][0]["equations"][0]["left"].append({"field": "total.late"})
    elif change == "tested_by_fields":
        joined["fields"][1]["min"] = "0"
    else:  # a second reading that does not test the number
        other = copy.deepcopy(member["readings"][0]) | {"id": "other"}
        claimed_table["fields"].append(_number("early"))
        joined["fields"].append(_number("early"))
        other["uses"] = {"claimed.early": EXACT, "parcels.late": EXACT}
        other["equations"][0]["left"] = [{"field": "claimed.early"}]
        member["readings"].append(other)
    return doc


@pytest.mark.parametrize(
    "change",
    [
        "tested_by_not_record",
        "tested_by_claim",
        "lab",
        "tested_by_self",
        "tested_by_reported",
        "tested_by_fields",
        "tested_by_untested",
    ],
)
def test_load_refusals(change: str) -> None:
    with pytest.raises(BettongError) as caught:
        validate_contract(_spoiled(change))
    assert caught.value.code == ("tested_by_claim" if change == "lab" else change)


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
        claim["readings"][0]["cites"] = [{"document": "manual", "place": "1", "quote": "late parcels"}]
    assert "claim crate tested" in in_words(doc, compile_contract(doc))
