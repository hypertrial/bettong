"""Publication: evidence rows, CSV, derivation, manifests and claim digests.

Assertions use error codes only. The formatter
is synthetic, and the system temporary directory is redirected under tmp_path.
"""

import contextlib
import copy
import csv
import io
import itertools
import tempfile
import traceback
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest
from instances import DIGEST_A, DIGEST_B, DIGEST_C, FEED_URL, example_facts, second_reader, with_value

from bettong import publication
from bettong.audit import FRAME_KIND, build_audit
from bettong.canonical import canonical_json_bytes, digest_of, seal_record, sha256_hex
from bettong.contracts import contract_content_sha256
from bettong.errors import BettongError, PreconditionError
from bettong.evidence import Packs, build_evidence
from bettong.publication import (
    FIELDS,
    build_evidence_csv,
    build_manifest,
    claim_digest_for,
    derive_publication,
    evidence_rows,
    require_public_urls,
    validate_manifest,
)
from bettong.testing import EMPTY, FEASIBLE, INFEASIBLE, claim_result, frozen_contract, observations

SECRET = "hunter2"
MADE_BY = {
    "package": "bettong",
    "version": "2.0.0",
    "git_revision": "synthetic-revision",
    "actor": {"role": "operator", "agent_id": "agent-operator", "session_id": "session-operator-1"},
}
COLUMNS = ["unit_ref", "verdict", "reported.published.mean", "recomputed.mean"]
CONTRACT = frozen_contract(publication={"csv_columns": COLUMNS, "allow_preliminary": False})
STATUSES = ["draft", "candidate", "preliminary", "attested", "promoted", "retired"]
CSV = b"""\
unit_ref,verdict,reported.published.mean,recomputed.mean
widget-1,SAT,2,2
widget-2,UNSAT,5/2,2
widget-3,UNAVAILABLE,unavailable,unavailable
"""


@pytest.fixture(autouse=True)
def temporary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "temporary"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def record(
    unit: str,
    case: tuple[str | None, tuple[str, ...]],
    *,
    reported: dict[str, Any] | None = None,
    **claim_changes: Any,
) -> dict[str, Any]:
    source = {"id": "feed", "url": FEED_URL, "sha256": digest_of(observations(*case)), "ref": "row 1"}
    return build_evidence(
        contract=CONTRACT,
        claim={**claim_result(*case, unit_ref=unit), **claim_changes},
        reported={"published.mean": case[0]} if reported is None else reported,
        source=source,
        subject={"ref": unit, "grain": {}},
    )


EVIDENCE = [record("widget-1", FEASIBLE), record("widget-2", INFEASIBLE), record("widget-3", EMPTY)]
PACKS = [EVIDENCE]
ROWS = list(evidence_rows(PACKS))


def audit_of(contract: dict[str, Any], evidence: list[dict[str, Any]]) -> dict[str, Any]:
    return build_audit(
        contract=contract,
        example=example_facts(contract),
        frame={"kind": FRAME_KIND[contract["mode"]], "window": "synthetic window"},
        evidence=[evidence] if evidence else [],
        expected_refs=[(item["subject"]["grain"]["claim_id"], item["subject"]["ref"]) for item in evidence],
        inputs={},
        made_by=MADE_BY,
        second_reader=second_reader(
            contract, [("mean", item["subject"]["ref"]) for item in evidence], evidence
        ),
    )


AUDIT = audit_of(CONTRACT, EVIDENCE)
SENTENCE = (
    "The worked example covers 1 case. The ledger records 0 refused freezes. "
    "A second reader read the raw files again and agreed on 4 rows, 3 pairs and 2 verdicts."
)


class Formatter:
    figure_name: Any = "figure.svg"

    def derive_fields(self, found: Iterator[dict[str, str]]) -> Any:
        rows = list(found)
        wrong = [row for row in rows if row["verdict"] == "UNSAT"]
        return {
            "subject": f"{len(rows)} widgets",
            "result": f"{len(wrong)} of {len(rows)} published means disagree",
            "example": f"{wrong[0]['unit_ref']} publishes {wrong[0]['reported.published.mean']}",
            "figure_alt": f"{len(rows)} bars",
            "limitation": f"{sum(row['verdict'] == 'UNAVAILABLE' for row in rows)} widget has no mean",
        }

    def regenerate_figure(self, out_path: Path, rows: Iterator[dict[str, str]]) -> None:
        out_path.write_text("".join(f"<g>{row['recomputed.mean']}</g>" for row in rows), encoding="utf-8")


class TextOnly(Formatter):
    figure_name = None


def formatter(base: type[Formatter] = Formatter, **members: Any) -> Any:
    return type("Changed", (base,), members)()


def refusal(call: Callable[[], Any], code: str) -> BettongError:
    with pytest.raises(BettongError) as info:
        call()
    assert info.value.code == code
    assert info.value.next_action
    return info.value


def assert_secret_free(error: BaseException) -> None:
    assert SECRET not in "".join(traceback.format_exception(error)) + repr(vars(error))


def derived(lab: Any = None) -> tuple[dict[str, str | None], dict[str, bytes]]:
    return derive_publication(ROWS, COLUMNS, lab or Formatter())


def manifest(lab: Any = None, **changes: Any) -> dict[str, Any]:
    """The manifest of a publication derived with lab. changes replace arguments of build_manifest."""
    fields, files = derived(lab)
    arguments: dict[str, Any] = {
        "contract": CONTRACT,
        "status": "candidate",
        "fields": fields,
        "sources": [{"id": "feed", "url": FEED_URL, "sha256": DIGEST_B}],
        "files": {name: sha256_hex(data) for name, data in files.items()},
        "audit": AUDIT,
    }
    return build_manifest(**{**arguments, **changes})


def resealed(document: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """document with changes and a claim digest that fits, as a careful forger would leave it."""
    document = {**document, **changes}
    claimed = {k: v for k, v in document.items() if k not in ("status", "attestation", "claim_digest")}
    return {**document, "claim_digest": digest_of(claimed)}


def check(document: dict[str, Any], lab: Any = None, **changes: Any) -> None:
    validate_manifest(
        document,
        **{
            "contract": CONTRACT,
            "evidence": PACKS,
            "audit": AUDIT,
            "formatter": lab or Formatter(),
            **changes,
        },
    )


# manifest: form, drafts, status, claim digest


def test_a_built_manifest_has_the_specified_form_and_validates() -> None:
    fields, files = derived()
    sources = [
        {"id": source, "url": FEED_URL, "sha256": digest}
        for source, digest in (("b", DIGEST_A), ("a", DIGEST_C), ("a", DIGEST_B))
    ]
    built = [
        manifest(sources=order, supersedes=DIGEST_C) for order in map(list, itertools.permutations(sources))
    ]
    assert all(document == built[0] for document in built)
    assert sorted(map(digest_of, built[0]["sources"])) == sorted(map(digest_of, sources))
    assert {**built[0], "sources": []} == {
        "schema": "bettong.manifest/6",
        "restricted": False,
        "restrictions": [],
        "reviews": {"counts": {}, "history": [], "digest": digest_of([])},
        "headline": AUDIT["headline"],
        "investigation": "synthetic-widgets",
        "status": "candidate",
        "contract_content_sha256": contract_content_sha256(CONTRACT),
        "audit_content_sha256": digest_of({k: v for k, v in AUDIT.items() if k not in ("made_by", "inputs")}),
        "subject": "3 widgets",
        "result": built[0]["result"],
        "example": "widget-2 publishes 5/2",
        "figure_alt": "3 bars",
        "limitation": "1 widget has no mean",
        "sources": [],
        "files": {"evidence.csv": sha256_hex(CSV), "figure.svg": sha256_hex(files["figure.svg"])},
        "claim_digest": resealed(built[0])["claim_digest"],
        "attestation": None,
        "supersedes": DIGEST_C,
    }
    assert "1 of 3 published means disagree" in built[0]["result"]
    check(built[0], read_file=files.__getitem__)


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"subject": "3 widgets"}, "schema_invalid"),
        ({"result": "1 disagrees"}, "schema_invalid"),
        ({"example": "widget-2"}, "schema_invalid"),
        ({"figure_alt": "3 bars"}, "draft_has_claims"),
        ({"files": {"evidence.csv": sha256_hex(CSV)}}, "draft_has_claims"),
    ],
    ids=lambda value: next(iter(value)) if isinstance(value, dict) else "",
)
def test_a_draft_with_claims_figure_text_or_files_is_refused(changes: dict[str, Any], code: str) -> None:
    empty: dict[str, Any] = {"status": "draft", "fields": {}, "files": {}, "audit": None}
    draft = manifest(**empty)
    check(draft)  # nothing is derived for a draft
    refusal(lambda: check(resealed(draft, **changes)), code)
    arguments = changes if "files" in changes else {"fields": changes}
    refusal(lambda: manifest(**{**empty, **arguments}), code)


@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("mode", ["exploratory", "frozen", "prospective"])
def test_the_contract_mode_limits_the_status(mode: str, status: str) -> None:
    contract = frozen_contract(mode=mode)
    arguments: dict[str, Any] = {"contract": contract, "status": status, "attestation": DIGEST_A}
    arguments |= {"audit": audit_of(contract, [])}
    if status == "draft":
        arguments |= {"fields": {}, "files": {}, "audit": None}
    allowed = {"draft", "preliminary"} if mode == "exploratory" else set(STATUSES) - {"preliminary"}
    if status in allowed:
        validate_manifest(manifest(**arguments), contract=contract)
    else:
        refusal(lambda: manifest(**arguments), "status_not_allowed")


def test_attested_and_promoted_need_an_attestation_digest() -> None:
    for status in ("attested", "promoted"):
        refusal(lambda status=status: manifest(status=status), "schema_invalid")


@pytest.mark.parametrize(
    ("status", "attestation"), [("candidate", None), ("promoted", DIGEST_A)], ids=["candidate", "promoted"]
)
def test_a_manifest_that_is_not_a_draft_names_the_audit(status: str, attestation: str | None) -> None:
    refusal(lambda: manifest(audit=None, status=status, attestation=attestation), "schema_invalid")


def test_a_draft_names_no_audit() -> None:
    refusal(lambda: manifest(status="draft", fields={}, files={}), "schema_invalid")


def test_the_claim_digest_ignores_who_made_the_evidence_and_what_it_stored() -> None:
    actor = {"role": "operator", "agent_id": "agent-other", "session_id": "session-other"}
    other = {**AUDIT, "made_by": {**MADE_BY, "git_revision": "other", "actor": actor}}
    other["inputs"] = {"observations": DIGEST_A}
    want = manifest()
    assert manifest(audit=other)["claim_digest"] == want["claim_digest"]
    check(want, audit=other)


@pytest.mark.parametrize(
    "changes",
    [
        {"sha256": DIGEST_A},
        {"records": 4},
        {"first": "widget-0"},
        {"last": "widget-9"},
        {"claim_id": "other"},
    ],
    ids=lambda changes: next(iter(changes)),
)
def test_the_claim_digest_covers_the_packs(changes: dict[str, Any]) -> None:
    audit = {**AUDIT, "packs": [{**AUDIT["packs"][0], **changes}]}
    assert manifest(audit=audit)["claim_digest"] != manifest()["claim_digest"]
    refusal(lambda: check(manifest(), audit=audit), "audit_mismatch")
    refusal(lambda: check(manifest(audit=audit), audit=audit), "evidence_mismatch")


def test_status_and_attestation_leave_the_claim_digest_unchanged() -> None:
    candidate, promoted = manifest(), manifest(status="promoted", attestation=DIGEST_A)
    assert candidate["claim_digest"] == promoted["claim_digest"] == claim_digest_for(promoted)
    check(promoted)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema", "bettong.manifest/2"),
        ("investigation", "other-widgets"),
        ("contract_content_sha256", DIGEST_A),
        ("audit_content_sha256", DIGEST_A),
        *((field, "altered 4") for field in FIELDS),
        ("sources", []),
        ("files", {}),
        ("supersedes", DIGEST_A),
    ],
    ids=str,
)
def test_every_other_field_changes_the_claim_digest(field: str, value: Any) -> None:
    altered = {**manifest(), field: value}
    assert claim_digest_for(altered) != altered["claim_digest"]
    refusal(
        lambda: validate_manifest(altered), "schema_invalid" if field == "schema" else "claim_digest_mismatch"
    )


@pytest.mark.parametrize("field", ["investigation", "contract_content_sha256"])
def test_a_manifest_of_another_contract_is_refused(field: str) -> None:
    altered = resealed(manifest(), **{field: "other-widgets" if field == "investigation" else DIGEST_A})
    validate_manifest(altered)
    refusal(lambda: validate_manifest(altered, contract=CONTRACT), "contract_mismatch")


def test_evidence_or_an_audit_of_another_contract_or_shape_is_refused() -> None:
    other = {"content_sha256": DIGEST_A, "version": 1}
    foreign = [[EVIDENCE[0], seal_record({**EVIDENCE[1], "contract": other})]]
    refusal(lambda: check(manifest(), evidence=foreign), "contract_mismatch")
    refusal(lambda: check(manifest(), evidence=[[{}]]), "schema_invalid")
    for audit, code in (
        ({**AUDIT, "contract_content_sha256": DIGEST_A}, "contract_mismatch"),
        ({}, "schema_invalid"),
    ):
        refusal(lambda audit=audit: manifest(audit=audit), code)
        refusal(lambda audit=audit: check(manifest(), audit=audit), code)


def test_a_contract_altered_after_the_freeze_is_refused() -> None:
    altered = {**CONTRACT, "question": "Altered after the freeze?"}
    refusal(lambda: validate_manifest(manifest(), contract=altered), "contract_drift")
    refusal(lambda: manifest(contract=altered), "contract_drift")


def test_unknown_fields_are_refused() -> None:
    refusal(lambda: manifest(fields={"headline": "3 widgets"}), "field_unknown")


@pytest.mark.parametrize(
    "name",
    [
        "report.csv",
        "Evidence.csv",
        "figure",
        "figure.",
        "figure.SVG",
        "figure.svg\n",
        "a/figure.svg",
        "../figure.svg",
    ],
)
def test_other_published_file_names_are_refused(name: str) -> None:
    files = {"evidence.csv": sha256_hex(CSV), name: DIGEST_A}
    refusal(lambda: manifest(files=files), "file_name_invalid")
    refusal(lambda: validate_manifest(resealed(manifest(), files=files)), "file_name_invalid")


# derivation


@pytest.mark.parametrize("field", FIELDS)
def test_text_changed_by_hand_is_caught_when_the_formatter_is_given(field: str) -> None:
    document = manifest()
    number = next(char for char in document[field] if char.isdigit())
    for text in (document[field].replace(number, "9", 1), " " + document[field], None):
        altered = resealed(document, **{field: text})
        if field == "result":  # the required headline or second-reader text is gone or changed
            refusal(lambda altered=altered: check(altered), "audit_mismatch")
            continue
        validate_manifest(
            altered, contract=CONTRACT, evidence=PACKS, audit=AUDIT
        )  # only the formatter can tell
        refusal(lambda altered=altered: check(altered), "derivation_mismatch")


def test_a_field_the_formatter_leaves_out_is_null_and_must_stay_null() -> None:
    lab = formatter(derive_fields=lambda self, rows: {"result": None, "subject": "3 widgets"})
    document = manifest(lab)
    expected = {**dict.fromkeys(FIELDS), "subject": "3 widgets", "result": document["result"]}
    assert {name: document[name] for name in FIELDS} == expected
    assert document["result"].endswith(SENTENCE)
    check(document, lab)
    for field, text in (
        ("result", document["result"].replace(SENTENCE, f"1 {SENTENCE}")),
        ("limitation", "1"),
    ):
        altered = resealed(document, **{field: text})
        refusal(lambda altered=altered: check(altered, lab), "derivation_mismatch")


def test_an_evidence_csv_changed_by_one_byte_or_left_out_is_caught() -> None:
    document = manifest()
    data = {**derived()[1], "evidence.csv": CSV.replace(b"5/2", b"5/3")}
    refusal(lambda: validate_manifest(document, read_file=data.__getitem__), "file_mismatch")
    figure = {"figure.svg": document["files"]["figure.svg"]}
    for files in ({**figure, "evidence.csv": sha256_hex(data["evidence.csv"])}, figure):
        forged = resealed(document, files=files)
        validate_manifest(forged, contract=CONTRACT, read_file=data.__getitem__)
        for tools in ({}, {"formatter": Formatter()}):
            refusal(
                lambda forged=forged, tools=tools: validate_manifest(
                    forged, contract=CONTRACT, evidence=PACKS, audit=AUDIT, **tools
                ),
                "csv_mismatch",
            )


def test_other_evidence_than_the_published_is_caught() -> None:
    for packs in ([EVIDENCE[:2]], [], [EVIDENCE, EVIDENCE[:1]], [EVIDENCE[:1], EVIDENCE[1:]]):
        refusal(lambda packs=packs: check(manifest(), evidence=packs), "evidence_mismatch")


@pytest.mark.parametrize("name", ["evidence.csv", "figure.svg"])
def test_published_bytes_that_differ_from_the_manifest_are_refused(name: str) -> None:
    published = derived()[1]
    published[name] += b" "
    refusal(lambda: check(manifest(), read_file=published.__getitem__), "file_mismatch")


def test_a_changed_missing_or_unexpected_figure_is_caught() -> None:
    document, text_only = manifest(), manifest(TextOnly())
    check(text_only, TextOnly())
    csv_only = text_only["files"]
    for files in (
        {**csv_only, "figure.svg": DIGEST_A},
        csv_only,
        {**csv_only, "figure.png": document["files"]["figure.svg"]},
        {**document["files"], "figure.png": DIGEST_A},
    ):
        refusal(lambda files=files: check(resealed(document, files=files)), "figure_mismatch")
    refusal(lambda: check(document, TextOnly()), "figure_mismatch")


@pytest.mark.parametrize(
    ("method", "code"),
    [("derive_fields", "derivation_mismatch"), ("regenerate_figure", "figure_mismatch")],
)
def test_a_non_deterministic_formatter_is_caught(method: str, code: str) -> None:
    ticks = itertools.count()
    unstable = {
        "derive_fields": lambda self, rows: {"result": f"{next(ticks)} disagree"},
        "regenerate_figure": lambda self, path, rows: path.write_bytes(b"%d" % next(ticks)),
    }
    lab = formatter(**{method: unstable[method]})
    document = manifest(lab)
    refusal(lambda: check(document, lab), code)


def test_rederivation_needs_its_inputs() -> None:
    document = manifest()
    for given in (
        {"formatter": Formatter()},
        {"formatter": Formatter(), "contract": CONTRACT},
        {"evidence": PACKS},
        {"evidence": PACKS, "contract": CONTRACT},
        {"evidence": PACKS, "audit": AUDIT},
    ):
        error = refusal(lambda given=given: validate_manifest(document, **given), "validation_input_missing")
        assert isinstance(error, PreconditionError)


# rows and CSV


def test_rows_and_csv_have_the_exact_specified_content() -> None:
    for packs in (PACKS, [EVIDENCE[:1], EVIDENCE[1:]], iter(PACKS)):
        rows = evidence_rows(packs)
        assert list(rows) == list(rows) == ROWS  # as often as asked
        assert build_evidence_csv(rows, COLUMNS) == CSV
    assert ROWS[1] == {
        "unit_ref": "widget-2",
        "claim_id": "mean",
        "verdict": "UNSAT",
        "reported.published.mean": "5/2",
        "recomputed.mean": "2",
    }
    assert derive_publication(ROWS, COLUMNS) == (dict.fromkeys(FIELDS), {"evidence.csv": CSV})
    assert derive_publication(evidence_rows(PACKS), COLUMNS) == (dict.fromkeys(FIELDS), {"evidence.csv": CSV})


def test_evidence_out_of_order_gives_no_rows() -> None:
    for order in list(itertools.permutations(EVIDENCE))[1:]:
        refusal(lambda order=order: evidence_rows([list(order)]), "evidence_mismatch")
    refusal(lambda: evidence_rows([EVIDENCE[1:], EVIDENCE[:1]]), "evidence_mismatch")
    twin = record("widget-1", ("3", ("3",)))  # the same unit and claim twice
    refusal(lambda: evidence_rows([[EVIDENCE[0], twin]]), "duplicate_unit")


def test_the_csv_is_written_in_pieces(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(publication, "_PIECE", 2)
    seen: list[list[bytes]] = []
    fields, files = derive_publication(
        evidence_rows(PACKS), COLUMNS, write=lambda pieces: seen.append(list(pieces))
    )
    assert [len(pieces) for pieces in seen] == [3]  # the header, two rows, one row
    assert b"".join(seen[0]) == CSV


@pytest.mark.parametrize("swallowed", [False, True], ids=["raised", "swallowed"])
@pytest.mark.parametrize("method", ["derive_fields", "regenerate_figure"])
def test_a_pack_that_changes_between_reads_stops_the_formatter(method: str, swallowed: bool) -> None:
    changed = [False]

    def load(digest: str) -> list[dict[str, Any]]:
        if not changed[0]:
            return EVIDENCE
        return [with_value(EVIDENCE[0], ["reported", "published.mean"], "9"), *EVIDENCE[1:]]

    rows = evidence_rows(Packs(AUDIT["packs"], load), listed=AUDIT["packs"])

    def read(self: Any, *given: Any) -> Any:
        changed[0] = True
        try:
            list(given[-1])
        except BettongError:
            if not swallowed:
                raise
        return {}

    if method == "regenerate_figure":  # derive_fields has to be done with the pack as it was
        refused_by = formatter(regenerate_figure=lambda self, path, found: read(self, path, found) and None)
    else:
        refused_by = formatter(derive_fields=read)
    changed[0] = False
    refusal(lambda: derive_publication(rows, ["unit_ref"], refused_by, write=list), "seal_mismatch")


def test_an_altered_evidence_record_gives_no_rows() -> None:
    altered = with_value(EVIDENCE[1], ["reported", "published.mean"], "2")
    refusal(lambda: evidence_rows([[EVIDENCE[0], altered]]), "seal_mismatch")


@pytest.mark.parametrize(
    ("value", "shown"),
    [(None, "unavailable"), ("", "unavailable"), (" ", "unavailable"), ("\t\n", "unavailable"), ("0", "0")],
)
def test_no_value_is_unavailable_and_a_real_zero_stays(value: str | None, shown: str) -> None:
    zero = record("widget-0", ("0", ("0",)), reported={"published.mean": value}, recomputed={"mean": value})
    other = record("widget-1", FEASIBLE, reported={"count": "7"})  # has no reported.published.mean at all
    rows = list(evidence_rows([[zero, other]]))
    assert [row["reported.published.mean"] for row in rows] == [shown, "unavailable"]
    assert [row["reported.count"] for row in rows] == ["unavailable", "7"]
    assert rows[0]["recomputed.mean"] == shown
    for row in rows:  # a formatter may walk the row, so its order may not vary between processes
        assert list(row) == [
            *("claim_id", "unit_ref", "verdict"),
            *("recomputed.mean", "reported.count", "reported.published.mean"),
        ]
    cells = build_evidence_csv([{"a": value, "b": "1"}, {"b": "2"}], ["a", "b"])
    assert cells == f"a,b\n{shown},1\nunavailable,2\n".encode()


def parsed(value: str) -> str:
    """The cell a standard reader finds for value, after checking that the layout around it survived."""
    text = build_evidence_csv([{"x": value, "y": "end"}], ["x", "y"]).decode("utf-8")
    header, (cell, end) = csv.reader(io.StringIO(text, newline=""), strict=True)
    assert (header, end) == (["x", "y"], "end")
    return cell


@pytest.mark.parametrize(
    "value",
    [
        "a,b",
        'a "b"',
        '"',
        '","',
        "a\nb",
        "a\r\nb",
        "a\rb",
        "a;b",
        "a\tb",
        "a\x1fb",
        "a\x85b",
        "\u00e9 \u2028",
    ],
)
def test_separators_quotes_and_line_breaks_parse_back(value: str) -> None:
    assert parsed(value) == value
    lines = build_evidence_csv([{"x": value}], ["x"])
    assert lines.startswith(b'x\n"') and lines.endswith(b'"\n')


@pytest.mark.parametrize(
    "value",
    [
        *("=1+1", "+1", "@SUM(A1)", "-1+2", "-3/4/5", "-", "--3", "-a", '=HYPERLINK("x","y")'),
        *("\t=1", " =1", "\r=1", "\n=1", "\ufeff=1", "\x01=1", "\tplain", "'quoted", "'=1"),
        *("\uff1d1", "\uff0b1", "\uff0d1", "\uff201"),
    ],
)
def test_formula_like_cells_get_one_apostrophe(value: str) -> None:
    assert parsed(value) == "'" + value


@pytest.mark.parametrize("value", ["-3", "-3/4", "-0.5", "3", "a-b", "a=b", "it's", " plain"])
def test_plain_numbers_and_text_are_left_alone(value: str) -> None:
    assert build_evidence_csv([{"x": value}], ["x"]) == f"x\n{value}\n".encode()


def test_only_the_given_columns_appear_and_unknown_ones_are_refused() -> None:
    assert build_evidence_csv(ROWS[:1], ["verdict", "unit_ref"]) == b"verdict,unit_ref\nSAT,widget-1\n"
    assert build_evidence_csv([], ["verdict", "unit_ref"]) == b"verdict,unit_ref\n"
    # every pair that would use the reported field is missing
    assert build_evidence_csv(ROWS[:1], ["unit_ref", "reported.days.mean"]).endswith(b"\nwidget-1,not used\n")
    for call in (build_evidence_csv, derive_publication):
        refusal(lambda call=call: call(ROWS, ["unit_ref", "reported.median"]), "csv_column_unknown")


# formatter


@pytest.mark.parametrize(
    "result",
    [None, "text", [], [("subject", "3")], {"subject": 3}, {"subject": 0.5}, {"subject": ["3"]}]
    + [{"headline": "3"}, {"subject": "3", 1: "x"}],
    ids=repr,
)
def test_a_formatter_that_returns_anything_but_text_for_known_fields_is_refused(result: Any) -> None:
    refusal(lambda: derived(formatter(derive_fields=lambda self, rows: result)), "formatter_invalid")


@pytest.mark.parametrize(
    "name",
    ["", "chart.svg", "figure", "figure.", "figure.SVG", "figure.svg\n", "../figure.svg", "a/figure.svg", 5],
)
def test_a_bad_figure_name_is_refused_before_drawing(name: Any) -> None:
    drawn: list[Any] = []
    lab = formatter(figure_name=name, regenerate_figure=lambda self, *given: drawn.append(given))
    refusal(lambda: derived(lab), "formatter_invalid")
    assert not drawn


@pytest.mark.parametrize(
    "draw",
    [
        lambda self, path, rows: None,
        lambda self, path, rows: path.mkdir(),
        lambda self, path, rows: path.symlink_to(__file__),
    ],
    ids=["nothing", "folder", "symlink"],
)
def test_a_figure_that_is_no_regular_file_is_refused(draw: Any, temporary: Path) -> None:
    refusal(lambda: derived(formatter(regenerate_figure=draw)), "formatter_invalid")
    assert not list(temporary.iterdir())


@pytest.mark.parametrize("method", ["derive_fields", "regenerate_figure"])
@pytest.mark.parametrize("failure", [RuntimeError, OSError, KeyError])
def test_a_crashing_formatter_is_reported_without_its_message(
    method: str, failure: type[Exception], temporary: Path
) -> None:
    def crash(self: Any, *_: Any) -> None:
        raise failure(SECRET)

    lab = formatter(**{method: crash})
    error = refusal(lambda: derived(lab), "adapter_failed")
    assert failure.__name__ in error.message
    assert_secret_free(error)
    assert_secret_free(refusal(lambda: check(manifest(), lab), "adapter_failed"))
    assert not list(temporary.iterdir())


@pytest.mark.parametrize("method", ["derive_fields", "regenerate_figure"])
def test_a_bettong_error_from_the_formatter_keeps_everything_but_its_message(method: str) -> None:
    def refuse(self: Any, *_: Any) -> None:
        raise PreconditionError(SECRET, code="font_missing", next_action="Install the font.", retryable=True)

    error = refusal(lambda: derived(formatter(**{method: refuse})), "font_missing")
    assert type(error) is PreconditionError
    assert (error.next_action, error.retryable) == ("Install the font.", True)
    assert error.message
    assert_secret_free(error)


def test_an_unreadable_figure_is_reported(temporary: Path) -> None:
    def draw(self: Any, path: Path, rows: Any) -> None:
        path.write_bytes(b"3")
        path.chmod(0)

    refusal(lambda: derived(formatter(regenerate_figure=draw)), "file_unreadable")
    assert not list(temporary.iterdir())


def test_a_formatter_that_alters_its_rows_changes_nothing(temporary: Path) -> None:
    def spoil(rows: list[dict[str, str]]) -> None:
        rows[0]["recomputed.mean"] = "9"
        rows[1].clear()

    class Greedy(Formatter):
        def derive_fields(self, found: Iterator[dict[str, str]]) -> Any:
            rows = list(found)
            fields = super().derive_fields(iter(rows))
            spoil(rows)
            return fields

        def regenerate_figure(self, out_path: Path, found: Iterator[dict[str, str]]) -> None:
            rows = list(found)
            super().regenerate_figure(out_path, iter(rows))
            (out_path.parent / "scratch.txt").write_text("left over", encoding="utf-8")
            spoil(rows)

    before = copy.deepcopy(ROWS)
    assert derived(Greedy()) == derived()
    assert ROWS == before
    check(manifest(), Greedy())
    assert not list(temporary.iterdir())


def test_an_unusable_temporary_directory_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "absent"))
    assert isinstance(refusal(derived, "write_failed"), PreconditionError)


# source urls


@pytest.mark.parametrize("suffix", ["?token=" + SECRET, "#" + SECRET, "?a=1#" + SECRET])
def test_a_query_or_fragment_never_reaches_a_manifest(suffix: str) -> None:
    source = {"id": "feed", "url": FEED_URL + suffix, "sha256": DIGEST_B}
    built = manifest(sources=[source])
    assert built == manifest()
    assert source["url"].endswith(suffix)
    altered = resealed(built, sources=[source])
    assert_secret_free(refusal(lambda: validate_manifest(altered), "source_invalid"))


@pytest.mark.parametrize(
    "url",
    [
        f"https://user:{SECRET}@feed.widgets.example/records",
        f"https://{SECRET}@feed.widgets.example/records",
        f"http://feed.widgets.example/{SECRET}",
        f"file:///{SECRET}",
        f"local:feed?{SECRET}",
    ],
)
def test_a_url_with_credentials_or_another_scheme_is_refused(url: str) -> None:
    sources = [{"id": "feed", "url": url, "sha256": DIGEST_B}]
    altered = resealed(manifest(), sources=sources)
    for call in (
        lambda: manifest(sources=sources),
        lambda: validate_manifest(altered),
        lambda: require_public_urls(sources),
    ):
        assert_secret_free(refusal(call, "source_invalid"))


def test_a_source_needs_a_url_and_may_be_a_local_label() -> None:
    refusal(lambda: manifest(sources=[{"id": "feed", "sha256": DIGEST_B}]), "source_invalid")
    local = [{"id": "feed", "url": "local:feed", "sha256": DIGEST_B}]
    assert manifest(sources=local)["sources"] == local


def test_no_argument_is_changed() -> None:
    document, contract = manifest(), copy.deepcopy(CONTRACT)
    before = canonical_json_bytes(document)
    check(document)
    assert canonical_json_bytes(document) == before
    assert CONTRACT == contract


def test_a_formatter_may_walk_its_rows_again() -> None:
    class Twice(Formatter):
        def derive_fields(self, found: Iterable[dict[str, str]]) -> Any:
            with pytest.raises(TypeError):
                len(found)  # type: ignore[arg-type]
            wrong = sum(row["verdict"] == "UNSAT" for row in found)
            return {"result": f"{wrong} of {sum(1 for _ in found)}"}

    fields, _ = derive_publication(evidence_rows(PACKS), COLUMNS, Twice())
    assert fields["result"] == "1 of 3"


@pytest.mark.parametrize("failure", [LookupError, KeyboardInterrupt])
@pytest.mark.parametrize("later", [False, True], ids=["in derive_fields", "kept for regenerate_figure"])
def test_a_formatter_cannot_hide_that_reading_its_rows_failed(
    failure: type[BaseException], later: bool
) -> None:
    loaded: list[str] = []

    def load(digest: str) -> list[dict[str, Any]]:
        loaded.append(digest)
        if len(loaded) > 2:  # once for the columns, once for the CSV, then the formatter
            raise failure(SECRET)
        return EVIDENCE

    class Swallows(Formatter):
        def derive_fields(self, found: Iterable[dict[str, str]]) -> Any:
            self.kept = found
            self.walk(not later)
            return {"result": "0 of 0"}

        def regenerate_figure(self, out_path: Path, rows: Iterable[dict[str, str]]) -> None:
            self.walk(later)
            out_path.write_text("<svg/>", encoding="utf-8")

        def walk(self, now: bool) -> None:
            if now:
                with contextlib.suppress(BaseException):
                    list(self.kept)

    rows = evidence_rows(Packs([{"sha256": DIGEST_A}], load))
    with pytest.raises(failure):
        derive_publication(rows, COLUMNS, Swallows())


@pytest.mark.parametrize(
    ("counts", "linear", "tail"),
    [
        ((3, 0, 0), False, "3 verdicts."),
        ((1, 1, 1), False, "1 verdicts. Verdicts decided by one reader only: 2."),
        ((3, 0, 0), True, "3 verdicts. Verdicts are compared for lab claims only."),
    ],
    ids=["all agreed", "one reader only", "linear beside lab"],
)
def test_the_sentence_says_what_was_not_agreed_or_compared(
    counts: tuple[int, int, int], linear: bool, tail: str
) -> None:
    said = dict(zip(("agreed", "second_decides", "first_decides"), counts, strict=True))
    pairs = {"mean": 3, **({"total": 3} if linear else {})}
    found = {"rows": {"published": 3}, "pairs": pairs, "verdicts": {"mean": said}}
    head = f"A second reader read the raw files again and agreed on 3 rows, {sum(pairs.values())} pairs and "
    assert publication._second_sentence({"second_reader": found}) == head + tail
