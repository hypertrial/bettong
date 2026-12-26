"""The worked-example commands accept drafts and preserve their output contracts."""

import json
from pathlib import Path

import pytest
from test_example_guide import MANUAL, RULE, _cases, _contract, _raw

from bettong.cli import main
from bettong.errors import BlockedError
from bettong.wording import frame as example_frame


def _call(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    code = main(list(args))
    return code, capsys.readouterr().out


def _draft(tmp_path: Path) -> tuple[Path, dict]:
    folder = tmp_path / "contracts"
    (folder / "example").mkdir(parents=True)
    contract = _contract()
    for key in ("regression", "example", "budgets"):
        contract.pop(key, None)
    for name in ("crate.md", "crate.txt"):
        (folder / name).write_text(MANUAL, encoding="utf-8")
    path = folder / "crates-contract-v1.json"
    path.write_text(json.dumps(contract), encoding="utf-8")
    return path, contract


@pytest.mark.parametrize("example", [None, {"none_because": "A first look."}], ids=["absent", "none-because"])
def test_author_can_print_and_frame_a_partial_draft(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], example: dict | None
) -> None:
    path, contract = _draft(tmp_path)
    if example is not None:
        contract["example"] = example
        path.write_text(json.dumps(contract), encoding="utf-8")
    command = ("example", "--contract", str(path))
    code, output = _call(capsys, *command, "--print", "--json")
    assert code == 0, output
    assert "Equation 1 is about: sheet.total" in json.loads(output)["data"]["for_author"]
    frame = path.parent / "example" / "new-frame.json"
    code, output = _call(capsys, *command, "--frame", str(frame), "--json")
    assert code == 0, output
    assert json.loads(frame.read_text(encoding="utf-8"))["schema"] == "bettong.example/1"
    before = frame.read_bytes()
    code, output = _call(capsys, *command, "--frame", str(frame), "--json")
    assert code != 0 and json.loads(output)["errors"][0]["code"] == "file_exists"
    assert frame.read_bytes() == before


def test_fresh_init_can_print_plain_and_json_and_create_a_frame(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    code, output = _call(capsys, "init", "widgets", "--into", str(repo), "--json")
    assert code == 0, output
    contract = repo / "contracts" / "widgets-contract-v1.json"
    command = ("example", "--contract", str(contract))
    code, plain = _call(capsys, *command, "--print")
    assert code == 0, plain
    code, output = _call(capsys, *command, "--print", "--json")
    assert code == 0, output
    guide = json.loads(output)["data"]["for_author"]
    assert plain.strip().startswith(guide.strip())
    assert not plain.lstrip().startswith("{")
    frame = repo / "contracts" / "widgets" / "example" / "another-frame.json"
    code, output = _call(capsys, *command, "--frame", str(frame), "--json")
    assert code == 0, output
    assert json.loads(frame.read_text(encoding="utf-8"))["schema"] == "bettong.example/1"


def test_record_accepts_an_example_before_the_rest_of_the_contract_is_filled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path, _ = _draft(tmp_path)
    frame = path.parent / "example" / "frame.json"
    command = ("example", "--contract", str(path))
    example = example_frame(_contract())
    example.update(
        author={"agent_id": "author-7", "session_id": "session-7"},
        documents={"crate": {"from": "2024-03-01", "to": None}},
        copies_confirmed=["crate"],
        rule=RULE,
        objections=[],
        cases=_cases(),
    )
    point = [{"document": "crate", "place": "point 1"}]
    example["rests_on"] = {"packed": {"counted": {"reading": point, "equations": [point], "unknowns": {}}}}
    for case in example["cases"]:
        (frame.parent / case["files"][0]["name"]).write_bytes(_raw(case))
    example_path = frame.parent / "example.json"
    example_path.write_text(json.dumps(example), encoding="utf-8")
    ledger = tmp_path / "ledger.jsonl"
    code, output = _call(
        capsys,
        *command,
        "--example",
        str(example_path),
        "--ledger",
        str(ledger),
        "--agent-id",
        "author-7",
        "--session-id",
        "session-7",
        "--json",
    )
    assert code == 0, output
    assert json.loads(output)["data"]["example"]


def test_check_does_not_treat_adjacent_example_as_a_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    code, output = _call(capsys, "init", "widgets", "--into", str(repo), "--json")
    assert code == 0, output
    (repo / "contracts" / "example.json").write_text('{"schema":"bettong.example/1"}', encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    code, output = _call(capsys, "check", "--repo", str(repo), "--data-dir", str(data), "--json")
    envelope = json.loads(output)
    adjacent = [check for check in envelope["data"]["checks"] if check["name"] == "contracts/example.json"]
    assert not adjacent or any(error["code"] == "contract_invalid" for error in envelope["errors"])


def test_print_is_plain_by_default_and_json_on_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path, _ = _draft(tmp_path)
    path.write_text(json.dumps(_contract()), encoding="utf-8")
    command = ("example", "--contract", str(path), "--print")
    code, plain = _call(capsys, *command)
    assert code == 0, plain
    code, output = _call(capsys, *command, "--json")
    assert code == 0, output
    assert plain.strip().startswith(json.loads(output)["data"]["for_author"].strip())
    assert not plain.lstrip().startswith("{")


@pytest.mark.parametrize("field", ["tables", "claims", "documents"])
def test_author_commands_refuse_an_invalid_rule_component(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str
) -> None:
    path, contract = _draft(tmp_path)
    contract[field] = "not a list"
    path.write_text(json.dumps(contract), encoding="utf-8")
    target = path.parent / "example" / "new-frame.json"
    for flag in (("--print",), ("--frame", str(target))):
        code, output = _call(capsys, "example", "--contract", str(path), *flag, "--json")
        assert code != 0
        assert json.loads(output)["errors"][0]["code"] in {"schema_invalid", "contract_invalid"}
    assert not target.exists()


class _JsonReader:
    """A lab reader that accepts only the invented JSON source format."""

    def __init__(self) -> None:
        self.calls = 0

    def decode(self, raw_path: Path, contract: dict) -> list[dict]:
        self.calls += 1
        try:
            source = json.loads(raw_path.read_text(encoding="utf-8"))
        except (ValueError, UnicodeError):
            return []
        return [
            {"unit_ref": source["unit_ref"], "table": table, "ref": str(index), "values": values}
            for table, rows in source["rows"].items()
            for index, values in enumerate(rows)
        ]


READER = _JsonReader()


def _reader_fixture(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], wrong_format: bool = False
) -> tuple[Path, Path, Path]:
    from test_example_guide import FITS

    from bettong.canonical import sha256_hex

    repo = tmp_path / "repo"
    repo.mkdir()
    code, output = _call(capsys, "init", "crates", "--into", str(repo), "--json")
    assert code == 0, output
    folder = repo / "contracts"
    (folder / "example").mkdir()
    contract = _contract()
    for name in ("crate.md", "crate.txt"):
        (folder / name).write_text(MANUAL, encoding="utf-8")
    case = json.loads(json.dumps(FITS))
    raw = (
        b"wrong,format\n"
        if wrong_format
        else json.dumps({"unit_ref": case["unit_ref"], "rows": case["rows"]}).encode()
    )
    case["files"][0].update(name="source.dat", sha256=sha256_hex(raw))
    (folder / "example" / "source.dat").write_bytes(raw)
    example = example_frame(contract)
    example.update(
        author={"agent_id": "author-7", "session_id": "session-7"},
        documents={"crate": {"from": "2024-03-01", "to": None}},
        copies_confirmed=["crate"],
        rule=RULE,
        objections=[],
        cases=[case],
    )
    point = [{"document": "crate", "place": "point 1"}]
    example["rests_on"] = {"packed": {"counted": {"reading": point, "equations": [point], "unknowns": {}}}}
    encoded = json.dumps(example).encode()
    (folder / "example" / "example.json").write_bytes(encoded)
    contract["example"]["sha256"] = sha256_hex(encoded)
    (folder / "crates-contract-v1.json").write_text(json.dumps(contract), encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    return repo, data, folder / "example" / "source.dat"


@pytest.mark.parametrize("wrong_format", [False, True], ids=["matching-json", "wrong-format"])
def test_check_feeds_example_raw_files_to_the_explicit_reader(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], wrong_format: bool
) -> None:
    repo, data, _ = _reader_fixture(tmp_path, capsys, wrong_format)
    READER.calls = 0
    code, output = _call(
        capsys,
        "check",
        "--repo",
        str(repo),
        "--data-dir",
        str(data),
        "--reader",
        f"{__name__}:READER",
        "--json",
    )
    envelope = json.loads(output)
    codes = {error["code"] for error in envelope["errors"]}
    assert READER.calls == 1, output
    assert ("worked_example_mismatch" in codes) is wrong_format, output


def test_check_reader_does_not_publish_lab_advice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, data, _ = _reader_fixture(tmp_path, capsys)

    def failed(*args: object) -> None:
        raise BlockedError(
            "secret payload", code="feed_changed", next_action="private marker", retryable=True
        )

    monkeypatch.setattr(READER, "decode", failed)
    code = main(
        ["check", "--repo", str(repo), "--data-dir", str(data), "--reader", f"{__name__}:READER", "--json"]
    )
    captured = capsys.readouterr()
    assert code != 0
    errors = json.loads(captured.out)["errors"]
    (error,) = [entry for entry in errors if entry["code"] == "feed_changed"]
    assert error["retryable"] and "example reader" in error["message"]
    assert "private marker" not in captured.out + captured.err
    assert "secret payload" not in captured.out + captured.err


def test_check_with_reader_skips_an_exploratory_contract_without_an_example(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    code, output = _call(capsys, "init", "crates", "--into", str(repo), "--json")
    assert code == 0, output
    contract = _contract()
    contract["example"] = {"none_because": "A first look."}
    path = repo / "contracts" / "crates-contract-v1.json"
    path.write_text(json.dumps(contract), encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    READER.calls = 0
    code, output = _call(
        capsys,
        "check",
        "--repo",
        str(repo),
        "--data-dir",
        str(data),
        "--reader",
        f"{__name__}:READER",
        "--json",
    )
    errors = json.loads(output)["errors"]
    assert not {error["code"] for error in errors} & {
        "usage_invalid",
        "example_changed",
        "worked_example_mismatch",
    }
    assert READER.calls == 0


@pytest.mark.parametrize(
    ("spec", "error"),
    [
        ("no-module", "reader_invalid"),
        ("json:dumps", "reader_invalid"),
        ("nothing_here_for_bettong:Reader", "reader_unavailable"),
    ],
)
@pytest.mark.parametrize("kind", ["reader", "checker"])
def test_check_refuses_an_invalid_explicit_adapter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], spec: str, error: str, kind: str
) -> None:
    repo, data = tmp_path / "repo", tmp_path / "data"
    repo.mkdir()
    data.mkdir()
    assert _call(capsys, "init", "widgets", "--into", str(repo), "--json")[0] == 0
    code, output = _call(
        capsys, "check", "--repo", str(repo), "--data-dir", str(data), f"--{kind}", spec, "--json"
    )
    assert code != 0
    assert error.replace("reader", kind) in {item["code"] for item in json.loads(output)["errors"]}


class _PathReader(_JsonReader):
    def __init__(self) -> None:
        super().__init__()
        self.paths: list[Path] = []

    def decode(self, raw_path: Path, contract: dict) -> list[dict]:
        self.paths.append(raw_path)
        if raw_path.suffix:
            return []
        return super().decode(raw_path, contract)


class _WritingReader:
    def decode(self, raw_path: Path, contract: dict) -> list[dict]:
        raw_path.write_bytes(b"changed by the reader")
        raise ValueError("synthetic reader failure")


PATH_READER = _PathReader()
WRITING_READER = _WritingReader()


def test_check_reader_gets_one_digest_named_copy_per_unique_content(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from bettong.canonical import sha256_hex

    repo, data, source = _reader_fixture(tmp_path, capsys)
    raw = source.read_bytes()
    second = source.with_name("another.csv")
    second.write_bytes(raw)
    example_path = source.with_name("example.json")
    example = json.loads(example_path.read_text(encoding="utf-8"))
    example["cases"][0]["files"].append(example["cases"][0]["files"][0] | {"name": second.name})
    encoded = json.dumps(example).encode()
    example_path.write_bytes(encoded)
    contract_path = repo / "contracts" / "crates-contract-v1.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["example"]["sha256"] = sha256_hex(encoded)
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    PATH_READER.paths.clear()
    code, output = _call(
        capsys,
        "check",
        "--repo",
        str(repo),
        "--data-dir",
        str(data),
        "--reader",
        f"{__name__}:PATH_READER",
        "--json",
    )
    errors = json.loads(output)["errors"]
    assert "worked_example_mismatch" not in {error["code"] for error in errors}, output
    assert len(PATH_READER.paths) == 1
    assert PATH_READER.paths[0].name == sha256_hex(raw)
    assert source.read_bytes() == second.read_bytes() == raw


def test_check_reader_cannot_change_original_raw_file_even_on_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, data, source = _reader_fixture(tmp_path, capsys)
    original = source.read_bytes()
    code, output = _call(
        capsys,
        "check",
        "--repo",
        str(repo),
        "--data-dir",
        str(data),
        "--reader",
        f"{__name__}:WRITING_READER",
        "--json",
    )
    assert code != 0
    assert "adapter_failed" in {error["code"] for error in json.loads(output)["errors"]}
    assert source.read_bytes() == original


def test_checker_is_scoped_to_latest_contract_per_investigation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import bettong.cli as cli

    repo, data = tmp_path / "repo", tmp_path / "data"
    repo.mkdir()
    data.mkdir()
    assert _call(capsys, "init", "widgets", "--into", str(repo), "--json")[0] == 0
    old_path = repo / "contracts" / "widgets-contract-v1.json"
    old = json.loads(old_path.read_text(encoding="utf-8"))
    newer = old | {"version": 2}
    (old_path.parent / "widgets-contract-v2.json").write_text(json.dumps(newer), encoding="utf-8")
    seen = []
    monkeypatch.setattr(cli, "_adapter", lambda *args: object())
    monkeypatch.setattr(cli, "check_checker", lambda contract, checker: seen.append(contract["version"]))
    _, output = _call(
        capsys, "check", "--repo", str(repo), "--data-dir", str(data), "--checker", "x:y", "--json"
    )
    checks = json.loads(output)["data"]["checks"]
    assert seen == [2]
    assert any(item["name"] == "contracts/widgets-contract-v1.json: pin" for item in checks)
