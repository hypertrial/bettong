"""A correction after results must be supported by an independent, new citation."""

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from lab import MANUAL, asset, refused, write_json
from test_declared import ONE, by_unit, every, flows, opened
from test_lateness import study

from bettong import pipeline
from bettong.canonical import sha256_hex
from bettong.contracts import load_contract, reading_bases

QUOTE = "The widget records use three quarters of an hour for each entry."
CITE = {"document": "manual", "place": "1", "quote": QUOTE}


def add_document(lab: Any, *, original_cites_quote: bool = False) -> None:
    """Place the new text beside the first contract without changing its original rule."""
    text = MANUAL + QUOTE + "\n"
    for name in ("manual.pdf", "manual.txt"):
        (lab.root / name).write_text(text, encoding="utf-8")
    contract = load_contract(lab.contract_path)
    digest = sha256_hex(text.encode())
    contract["documents"][0].update(sha256=digest, text_sha256=digest)
    if original_cites_quote:
        contract["claims"][0]["readings"][0]["cites"].append(dict(CITE))
    write_json(lab.contract_path, contract)


def replacement() -> dict[str, Any]:
    reading = flows("corrected", "3/4")
    reading["cites"] = [dict(CITE)]
    return reading


def finish_audit(lab: Any, session: str) -> tuple[dict[str, Any], dict[str, Any]]:
    with opened(lab, session=session) as run:
        lab.advance(run, "build_audit_report")
        records = by_unit(every(run), "total")
        return records, deepcopy(asset(run, "audit"))


def finding(lab: Any, old_basis: str) -> dict[str, str]:
    """Record a rule finding after results using an independent falsifier session."""
    path = lab.root / "finding.json"
    write_json(
        path,
        {
            "rule": old_basis,
            "finding": "our-reading",
            "because": "The source describes a different length of time.",
            "cites": [dict(CITE)],
        },
    )
    with opened(lab, session="independent-reviewer", role="falsifier") as run:
        result = pipeline.record_finding(run, path)
        stored = run.store.get_asset(result.outputs["findings"])
    event = [e for e in lab.ledger.events() if e["phase"] == "record_finding" and e["status"] == "ok"][-1]
    return {"event": event["hash"], "entry": stored[0]["target"]["entry"]}


def corrected_edition(lab: Any, basis: str, reference: dict[str, str], **changes: Any) -> None:
    contract = load_contract(lab.contract_path)
    contract["version"] += 1
    contract["claims"][0]["readings"] = [replacement()]
    contract["publication"]["allow_preliminary"] = True
    contract["replaces"] = [
        {"claim": "total", "reading": "corrected", "instead_of": basis, "finding": reference}
    ]
    contract.update(changes)
    write_json(lab.contract_path, contract)


def contains_projection(value: Any, expected: dict[str, int]) -> bool:
    """The older headline's verdict totals occur together, not as unrelated numbers."""
    if isinstance(value, dict):
        if all(value.get(key) == count for key, count in expected.items()):
            return True
        return any(contains_projection(item, expected) for item in value.values())
    if isinstance(value, list):
        return any(contains_projection(item, expected) for item in value)
    return False


def setup_correction(
    tmp_path: Path, *, original_cites_quote: bool = False
) -> tuple[Any, str, dict[str, str], dict]:
    lab = study(tmp_path / "lab", ONE)
    add_document(lab, original_cites_quote=original_cites_quote)
    basis = reading_bases(load_contract(lab.contract_path))["total"]["half-hours"]
    records, audit = finish_audit(lab, "first-operator")
    assert (records["u1"]["verdict"], records["u2"]["verdict"]) == ("SAT", "UNSAT")
    return lab, basis, finding(lab, basis), audit


def test_cited_correction_counts_the_new_rule_and_preserves_the_earlier_counts(tmp_path: Path) -> None:
    lab, basis, reference, original = setup_correction(tmp_path)
    corrected_edition(lab, basis, reference)
    records, corrected = finish_audit(lab, "second-operator")
    assert records["u2"]["verdict"] == "SAT"
    assert records["u2"]["late"] == []
    assert records["u2"]["dropped"] == []
    old_counts = {
        key: original["headline"]["claims"]["total"][key] for key in ("units", "fits", "contradicts")
    }
    new_counts = {key: corrected["headline"]["claims"]["total"][key] for key in old_counts}
    assert old_counts == {"units": 2, "fits": 1, "contradicts": 1}
    assert new_counts == {"units": 2, "fits": 1, "contradicts": 1}
    assert contains_projection(corrected["headline"]["history"]["corrections"], old_counts)
    lab.reach("build_publication_candidate")
    with opened(lab, session="inspect-publication") as run:
        manifest = asset(run, "manifest")
    assert manifest["headline"] == corrected["headline"]
    result = manifest["result"].lower()
    assert "rule corrected after results" in result
    assert result.count("1 contradiction") >= 2
    assert records["u1"]["verdict"] == "UNSAT"


@pytest.mark.parametrize("invalid", ["missing quote", "original quote", "wrong event", "wrong entry"])
def test_a_replacement_without_its_own_new_finding_and_quote_is_refused(tmp_path: Path, invalid: str) -> None:
    lab, basis, reference, _ = setup_correction(tmp_path, original_cites_quote=invalid == "original quote")
    if invalid == "wrong event":
        reference["event"] = "0" * 64
    if invalid == "wrong entry":
        reference["entry"] = "0" * 64
    corrected_edition(lab, basis, reference)
    if invalid == "missing quote":
        contract = load_contract(lab.contract_path)
        # A valid original citation isolates correction eligibility from ordinary citation validation.
        contract["claims"][0]["readings"][0]["cites"] = [
            {"document": "manual", "place": "1", "quote": "Every published number of a unit is worked out"}
        ]
        write_json(lab.contract_path, contract)

    def check() -> None:
        with opened(lab, session="second-operator") as run:
            lab.advance(run, "check_population")

    refused("correction_not_supported", check)


def test_a_reading_tried_before_the_finding_cannot_be_relabelled_a_correction(tmp_path: Path) -> None:
    lab = study(tmp_path / "lab", ONE)
    add_document(lab)
    basis = reading_bases(load_contract(lab.contract_path))["total"]["half-hours"]
    finish_audit(lab, "first-operator")
    contract = load_contract(lab.contract_path)
    contract["version"] += 1
    contract["claims"][0]["readings"].append(replacement())
    write_json(lab.contract_path, contract)
    finish_audit(lab, "trial-operator")
    reference = finding(lab, basis)
    corrected_edition(lab, basis, reference)

    def check() -> None:
        with opened(lab, session="second-operator") as run:
            lab.advance(run, "check_population")

    refused("correction_not_supported", check)


def test_later_version_repeats_the_original_finding_and_keeps_the_original_counts(tmp_path: Path) -> None:
    lab, basis, reference, original = setup_correction(tmp_path)
    corrected_edition(lab, basis, reference)
    records, _ = finish_audit(lab, "second-operator")
    assert records["u2"]["verdict"] == "SAT"
    contract = load_contract(lab.contract_path)
    contract["version"] += 1
    contract["claims"][0]["description"] = "A renamed account of the same corrected rule."
    write_json(lab.contract_path, contract)
    records, latest = finish_audit(lab, "third-operator")
    assert records["u2"]["verdict"] == "SAT"
    old_counts = {
        key: original["headline"]["claims"]["total"][key] for key in ("units", "fits", "contradicts")
    }
    assert contains_projection(latest["headline"]["history"]["corrections"], old_counts)


def test_correction_must_follow_the_original_version(tmp_path: Path) -> None:
    lab, basis, reference, _ = setup_correction(tmp_path)
    corrected_edition(lab, basis, reference)
    contract = load_contract(lab.contract_path)
    contract["version"] -= 1
    write_json(lab.contract_path, contract)

    def check() -> None:
        with opened(lab, session="second-operator") as run:
            lab.advance(run, "check_population")

    refused("correction_not_supported", check)


@pytest.mark.parametrize("rule_only", [False, True])
@pytest.mark.parametrize("finding_uses_table", [False, True])
def test_shared_table_correction_requires_the_finding_reading_to_use_the_table(
    tmp_path: Path, finding_uses_table: bool, rule_only: bool
) -> None:
    from bettong.contracts import contract_content_sha256
    from bettong.corrections import validate_replacements

    lab = study(tmp_path / "lab", ONE)
    add_document(lab)
    old = load_contract(lab.contract_path)
    unrelated = flows("unrelated", "1")
    unrelated["uses"] = {"tank.total": {"radius": {"printed": 1}}}
    unrelated["equations"] = [
        {"left": [{"field": "tank.total"}], "is": "=", "right": [{"constant": "0", "unit": "litres"}]}
    ]
    old["claims"][0]["readings"].extend([unrelated, flows("shared", "1")])
    bases = reading_bases(old)["total"]
    new = deepcopy(old)
    new["version"] += 1
    new["tables"][1]["fields"][1]["missing"].append("missing")
    new["claims"][0]["readings"][0]["cites"] = [dict(CITE)]
    target_basis = bases["half-hours"]
    finding_basis = bases["shared"] if finding_uses_table else bases["unrelated"]
    reference = {"event": "event", "entry": "entry"}
    new["replaces"] = [
        {"claim": "total", "reading": "half-hours", "instead_of": target_basis, "finding": reference}
    ]
    finding_record = {
        "target": {"entry": "entry", "claim": "total"},
        "finding": "our-reading",
        "reading": finding_basis,
        "cites": [dict(CITE)],
    }
    if rule_only:
        finding_record["target"]["claim"] = None
        finding_record["rule"] = finding_record.pop("reading")
    events = [
        {
            "phase": "results_started",
            "hash": "start-event",
            "status": "ok",
            "outputs": {"started": "started"},
            "inputs": {"contract": contract_content_sha256(old)},
            "actor": {"session_id": "operator", "role": "operator"},
        },
        {
            "phase": "record_finding" if rule_only else "review_contradictions",
            "status": "ok",
            "hash": "event",
            "outputs": {"findings": "findings"},
            "inputs": {"contract": contract_content_sha256(old)},
            "actor": {"session_id": "reviewer", "role": "falsifier"},
        },
    ]

    class Assets:
        def get_asset(self, key: str) -> Any:
            return {"started": {"contract": old}, "findings": [finding_record]}[key]

    if finding_uses_table:
        assert validate_replacements(Assets(), events, new) == {"total": {"half-hours": target_basis}}
    else:
        refused("correction_not_supported", lambda: validate_replacements(Assets(), events, new))


def test_quote_used_for_exactness_is_not_new_when_moved_to_the_reading(tmp_path: Path) -> None:
    lab = study(tmp_path / "lab", ONE)
    add_document(lab)
    contract = load_contract(lab.contract_path)
    contract["claims"][0]["readings"][0]["uses"]["logs.rate"]["cites"] = [
        {"document": "manual", "quote": QUOTE}
    ]
    write_json(lab.contract_path, contract)
    basis = reading_bases(contract)["total"]["half-hours"]
    finish_audit(lab, "first-operator")
    corrected_edition(lab, basis, finding(lab, basis))
    refused("correction_not_supported", finish_audit, lab, "second-operator")


def test_first_exposure_under_a_correction_remains_timely_on_retry(tmp_path: Path) -> None:
    from test_declared import UNITS, Reader

    lab, basis, reference, _ = setup_correction(tmp_path)
    corrected_edition(lab, basis, reference)
    units = {"u1": UNITS["u1"], "u2": UNITS["u2"], "u3": UNITS["u2"]}
    write_json(lab.archive_path, units)
    lab.adapters["reader"] = Reader(units)
    before, _ = finish_audit(lab, "second-operator")
    with opened(lab, session="retry") as run:
        lab.phase(run, "register_sources")
    after, _ = finish_audit(lab, "retry")
    for records in (before, after):
        assert records["u3"]["verdict"] == "SAT"
        assert records["u3"]["late"] == records["u3"]["dropped"] == []
