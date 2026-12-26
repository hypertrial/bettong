"""Lab conveniences exercise the same gates used by a library caller."""

import json
from pathlib import Path
from typing import Any

import pytest
from test_lab_cli import FREEZE, OPERATOR, SLUG, codes, make_lab, publish, verb
from test_restricted import LICENCE, MARK, private_lab, private_promote

from bettong.cli import lab_main, main


def test_kit_verifies_the_new_directory_and_reports_missing_methods(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lab = make_lab(tmp_path)
    assert verb(lab, "freeze", *FREEZE).code == 0
    publish(lab)
    args = [
        "kit",
        "--ledger",
        str(lab.repo / "investigations" / SLUG / "ledger.jsonl"),
        "--data-dir",
        str(lab.data),
        "--contract",
        str(lab.repo / "contracts/widgets-contract-v1.json"),
        *FREEZE,
    ]
    public = tmp_path / "generic"
    assert main([*args, "--out", str(public)]) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["errors"][0]["code"] == "replay_inconclusive"
    assert "--solver z3" in result["errors"][0]["next_action"]
    assert not result["data"]["fully_replayed"]
    assert result["data"]["inconclusive"] == 3
    assert (public / "SHA256SUMS").exists()
    assert main([*args, "--out", str(public)]) == 5
    assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "kit_not_empty"
    output = tmp_path / "verified"
    replay = verb(lab, "kit", *OPERATOR, "--out", str(output))
    assert replay.code == 0, replay.envelope
    data = replay.envelope["data"]
    assert data["fully_replayed"] and data["verified"] == 2 and data["inconclusive"] == 1
    assert data["claim_digest"] == result["data"]["claim_digest"]
    assert (output / "SHA256SUMS").read_bytes() == (public / "SHA256SUMS").read_bytes()


def test_kit_without_an_audit_never_writes_output(tmp_path: Path) -> None:
    lab = make_lab(tmp_path)
    out = tmp_path / "kit"
    assert codes(verb(lab, "kit", *OPERATOR, "--out", str(out))) == ["phase_out_of_order"]
    assert not out.exists()


def test_kit_requires_explicit_private_permission_and_omits_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lab = private_lab(tmp_path)
    private_promote(lab)
    out = tmp_path / "kit"
    args = [
        "kit",
        "--ledger",
        str(lab.ledger.path),
        "--contract",
        str(lab.contract_path),
        "--data-dir",
        str(lab.data_root),
        *FREEZE,
        "--out",
        str(out),
        "--debug",
    ]
    assert main(args) == 4
    assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "restricted_source"
    assert not out.exists()
    assert main([*args, "--allow-private"]) == 3
    printed = capsys.readouterr()
    assert all(word not in printed.out + printed.err for word in (MARK, LICENCE, "widget-", str(out)))
    result = json.loads(printed.out)
    assert result["errors"][0]["code"] == "replay_inconclusive"
    assert result["data"]["private"] and not result["data"]["fully_replayed"]
    assert set(result["data"]) == {"kind", "private", "fully_replayed", "offline_limits"}
    assert (out / "PRIVATE").exists()


def test_dynamic_requests_only_run_on_fetch_and_demo_reports_absence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lab = make_lab(tmp_path)
    calls = []

    def requests(contract: dict[str, Any], directory: Path) -> Any:
        calls.append((contract["investigation"], directory))
        contract.clear()
        return lab.requests

    options = dict(
        repo=lab.repo,
        slug=SLUG,
        data_env="WIDGETS_DATA",
        adapters=lab.adapters,
        requests=requests,
        synthetic={},
    )
    assert lab_main(["demo"], **options) == 5
    assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "no_synthetic_cases"
    assert lab_main(["freeze", *FREEZE], **options) == 0
    assert calls == []
    capsys.readouterr()
    assert (
        lab_main(
            [
                "fetch",
                *OPERATOR,
                "--contract",
                str(lab.repo / "contracts/widgets-contract-v1.json"),
                "--data-dir",
                str(lab.data),
            ],
            **options,
        )
        == 0
    )
    assert calls == [(SLUG, lab.data)]
    assert len(json.loads(capsys.readouterr().out)["data"]["phases"]) == 2


def test_request_error_happens_before_registration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lab = make_lab(tmp_path)

    def fail(*args: Any) -> Any:
        raise ValueError(MARK)

    assert (
        lab_main(
            ["fetch", *OPERATOR, "--data-dir", str(lab.data)],
            repo=lab.repo,
            slug=SLUG,
            data_env="WIDGETS_DATA",
            adapters=lab.adapters,
            requests=fail,
        )
        == 1
    )
    printed = capsys.readouterr()
    assert MARK not in printed.out + printed.err
    assert json.loads(printed.out)["errors"][0]["code"] == "adapter_failed"
    assert not (lab.repo / "investigations" / SLUG / "ledger.jsonl").exists()


def test_check_sizes_known_claims_without_inventing_a_population(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from bettong.scaffold import init_investigation

    repo = tmp_path / "lab"
    data = tmp_path / "data"
    repo.mkdir()
    data.mkdir()
    init_investigation(SLUG, repo)
    args = ["check", "--repo", str(repo), "--data-dir", str(data)]

    def budget(*extra: str) -> dict[str, Any]:
        assert main([*args, *extra]) == 0
        return json.loads(capsys.readouterr().out)["data"]["estimates"]["contracts/widgets-contract-v1.json"]

    assert budget()["suggested_solver_calls"] is None
    plan = budget("--pairs", "main=15", "--controls", "main=2")
    assert plan["suggested_solver_calls"] == 38
    assert plan["claims"]["main"]["record_bytes_ceiling"] == 15 * 2**24
    assert plan["configured"]["max_solver_calls"] == 0
    for bad in (
        ["--pairs", "main=-1"],
        ["--controls", "missing=1"],
        ["--pairs", "main=1", "--pairs", "main=1"],
    ):
        assert main([*args, *bad]) == 2
        assert json.loads(capsys.readouterr().out)["errors"][0]["code"] == "usage_invalid"
    assert not list(data.iterdir())


def test_check_sizes_existing_audit_and_keeps_spent_calls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lab = make_lab(tmp_path)
    assert verb(lab, "freeze", *FREEZE).code == 0
    publish(lab)
    assert main(["check", "--repo", str(lab.repo), "--data-dir", str(lab.data)]) == 0
    data = json.loads(capsys.readouterr().out)["data"]["estimates"]["contracts/widgets-contract-v1.json"]
    mean = data["claims"]["mean"]
    assert mean["pairs"] == 3 and mean["golden"] == 2 and mean["controls"] == len(lab.adapters.controls)
    # This lab uses a stand-in instead of a real example. Never charge it as zero.
    assert mean["examples"] is None and mean["solver_calls"] is None
    assert data["suggested_solver_calls"] is None
    assert data["spent"]["solver_calls"] == 10


def test_sizing_distinguishes_smt_and_lean_and_counts_examples(tmp_path: Path) -> None:
    from bettong.cli import _estimates
    from bettong.ledger import RunState
    from bettong.testing import exploratory_contract

    contract = exploratory_contract()
    contract["regression"]["expected"] = {"mean": {"one": "SAT", "two": "UNSAT"}}
    state = RunState("widgets", "a" * 64, counters={"solver_calls": 4})
    args = (contract, tmp_path, None, state, {"mean": 3}, {})
    assert _estimates(*args)["suggested_solver_calls"] == 4 + 13
    contract["solver"]["independent"]["engine"] = "lean"
    assert _estimates(*args)["suggested_solver_calls"] == 4 + 26


@pytest.mark.parametrize("missing", [True, False])
def test_incomplete_history_cannot_publish_an_estimate_from_a_private_store(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], missing: bool
) -> None:
    from bettong.cli import _estimates
    from bettong.ledger import RunState
    from bettong.store import Store

    lab = make_lab(tmp_path)
    path = lab.repo / "contracts/data-sources.json"
    original = path.read_bytes()
    registry = json.loads(original)
    registry["sources"][0].update(restricted=True, licence=LICENCE)
    path.write_text(json.dumps(registry))
    draft = lab.repo / "contracts/widgets-contract-v1.json"
    contract = json.loads(draft.read_text())
    contract["invented_fixtures"] = True
    draft.write_text(json.dumps(contract))
    assert verb(lab, "freeze", *FREEZE).code == 0
    publish(lab, stop_after="audit")
    state = RunState.load(next((lab.data / "state").glob("*.json")))
    with Store(lab.data, readonly=True) as store:
        assert store.get_asset(state.digests["audit"])["restricted"] is True
        assert _estimates(json.loads(draft.read_text()), draft.parent, store, state, {}, {}) is None
    path.write_bytes(original)
    ledger = lab.repo / "investigations" / SLUG / "ledger.jsonl"
    if missing:
        ledger.unlink()
    else:
        ledger.write_bytes(b"")
    assert main(["check", "--repo", str(lab.repo), "--data-dir", str(lab.data), "--debug"]) != 0
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert "estimates" not in result["data"]
    assert not any(
        word in output.out + output.err
        for word in ("suggested_solver_calls", LICENCE, "record_bytes_ceiling")
    )
    assert ("ledger_missing" if missing else "ledger_tampered") in [err["code"] for err in result["errors"]]
