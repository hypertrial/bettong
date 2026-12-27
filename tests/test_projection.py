"""Tests for trusted, self-contained correspondence projection records."""

import hashlib
import json

import pytest

from bettong.correspondence import compare
from bettong.errors import ValidationError
from bettong.projection import record, replay

FRAME = ("owl", "mink", "hare")
ROWS = (
    ("owl", ("1.0", "2.0"), (10, 20)),
    ("mink", ("1.0", "2.5"), (10, 25)),
    ("hare", ("2.0", "2.0"), (20, 20)),
)
NAMES = ("length", "mass")
UNITS = ("mm", "g")
SOURCES = (("observations", "a" * 64), ("registry", "b" * 64))


def make(frame=FRAME, primary=ROWS, secondary=ROWS, **overrides):
    options = dict(names=NAMES, units=UNITS, sources=SOURCES, fields=1, allow_empty=False)
    options.update(overrides)
    return record(frame, iter(primary), iter(secondary), **options)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def test_round_trip_and_all_record_fields():
    data = make()
    assert type(data) is bytes
    doc = json.loads(data)
    assert set(doc) == {
        "schema",
        "frame",
        "primary",
        "secondary",
        "names",
        "units",
        "sources",
        "fields",
        "allow_empty",
        "matches",
        "differences",
    }
    assert doc["frame"] == list(FRAME)
    assert doc["names"] == list(NAMES)
    assert doc["units"] == list(UNITS)
    assert doc["sources"] == [list(s) for s in SOURCES]
    expected = compare(FRAME, iter(ROWS), iter(ROWS), fields=1)
    assert replay(data, digest(data)) == expected
    assert replay(data, digest(data)).matches == ("mink",)
    assert replay(data, digest(data)).differences == ((0, -5), (-10, 0))


def test_empty_bucket_round_trip_requires_explicit_permission():
    target = ROWS[:1]
    data = make(FRAME[:1], target, target, allow_empty=True)
    result = replay(data, digest(data))
    assert result.matches == ()
    assert result.differences == ()
    with pytest.raises(ValidationError) as error:
        make(FRAME[:1], target, target)
    assert error.value.code == "correspondence_invalid"


def test_digest_is_independent_and_exact():
    data = make()
    for expected in ("0" * 64, digest(data).upper(), "", None, 1, "g" * 64):
        with pytest.raises(ValidationError) as error:
            replay(data, expected)
        assert error.value.code == "projection_invalid"
    with pytest.raises(ValidationError) as error:
        replay(data + b" ", digest(data))
    assert error.value.code == "projection_invalid"
    with pytest.raises(ValidationError) as error:
        replay(data + b" ", digest(data + b" "))
    assert error.value.code == "projection_invalid"


@pytest.mark.parametrize(
    "field,value",
    [
        ("matches", []),
        ("differences", [[0, 0], [-10, 0]]),
        ("frame", ["owl", "hare", "mink"]),
        ("fields", True),
        ("allow_empty", 1),
        ("schema", "unknown"),
        ("names", ["length"]),
        ("units", ["mm"]),
        ("sources", [["source", "X" * 64]]),
        ("primary", []),
        ("secondary", []),
    ],
)
def test_replay_recomputes_and_validates_even_with_matching_external_digest(field, value):
    doc = json.loads(make())
    doc[field] = value
    data = encoded(doc)
    with pytest.raises(ValidationError) as error:
        replay(data, digest(data))
    assert error.value.code == (
        "correspondence_invalid"
        if field in {"frame", "fields", "allow_empty", "primary", "secondary"}
        else "projection_invalid"
    )


def test_replay_rejects_unknown_and_missing_fields():
    doc = json.loads(make())
    doc["unexpected"] = "data"
    data = encoded(doc)
    with pytest.raises(ValidationError) as error:
        replay(data, digest(data))
    assert error.value.code == "projection_invalid"
    del doc["unexpected"]
    del doc["secondary"]
    data = encoded(doc)
    with pytest.raises(ValidationError) as error:
        replay(data, digest(data))
    assert error.value.code == "projection_invalid"


@pytest.mark.parametrize(
    "key,value",
    [
        ("names", ("length",)),
        ("units", ("mm",)),
        ("names", ("", "mass")),
        ("units", (" ", "g")),
        ("names", ("x" * 129, "mass")),
        ("units", ("mm", True)),
        ("names", ["length", "mass"]),
        ("sources", (("source", "A" * 64),)),
        ("sources", (("", "a" * 64),)),
        ("sources", (("x" * 129, "a" * 64),)),
        ("sources", (("source", "a" * 63),)),
        ("sources", (("source", "z" * 64),)),
        ("sources", (("source", True),)),
        ("fields", True),
        ("allow_empty", 1),
    ],
)
def test_record_rejects_invalid_metadata(key, value):
    with pytest.raises(ValidationError) as error:
        make(**{key: value})
    assert error.value.code == (
        "correspondence_invalid" if key in {"fields", "allow_empty"} else "projection_invalid"
    )


def test_record_rejects_disagreeing_or_incomplete_readers():
    bad = list(ROWS)
    bad[-1] = ("hare", ("2.00", "2.0"), (20, 20))
    for primary, secondary in ((ROWS, bad), (bad, ROWS), (ROWS[:-1], ROWS), (ROWS, ROWS + ROWS[:1])):
        with pytest.raises(ValidationError) as error:
            make(primary=primary, secondary=secondary)
        assert error.value.code == "correspondence_invalid"


@pytest.mark.parametrize("data", [b"", b"{}", b"\xff", b"[1,2]", b" " * (8 * 1024 * 1024 + 1)])
def test_replay_rejects_malformed_or_oversized_data(data):
    with pytest.raises(ValidationError) as error:
        replay(data, digest(data))
    assert error.value.code == "projection_invalid"


def test_cli_recomputes_without_printing_private_rows(tmp_path, capsys):
    from bettong.cli import main

    path = tmp_path / "diagnostic.json"
    data = make()
    path.write_bytes(data)
    args = ["projection", str(path), "--json", "--digest", digest(data)]
    assert main(args) == 0
    output = capsys.readouterr()
    assert "mink" not in output.out + output.err
    assert json.loads(output.out)["data"] == {
        "scope": "projected_rows_only",
        "sha256": digest(data),
        "candidate_count": 2,
        "match_count": 1,
    }
    path.write_bytes(data + b" ")
    assert main(args) == 2
    assert main(["projection", str(path)]) == 2


def test_duplicate_keys_are_rejected_even_if_input_is_rehashed():
    data = make()
    tampered = b'{"fields":1,' + data[1:]
    with pytest.raises(ValidationError) as error:
        replay(tampered, digest(tampered))
    assert error.value.code == "projection_invalid"


def test_projection_read_failure_keeps_private_path_out_of_debug_logs(tmp_path, monkeypatch, capsys):
    from pathlib import Path

    from bettong.cli import main

    path = tmp_path / "private-identifier.json"
    path.write_bytes(make())
    original = Path.open

    def deny(self, *args, **kwargs):
        if self == path:
            raise PermissionError(13, "denied", str(path))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny)
    assert main(["projection", str(path), "--digest", digest(make()), "--debug", "--json"]) == 5
    captured = capsys.readouterr()
    assert path.name not in captured.out + captured.err


def test_missing_projection_is_invalid_input_without_disclosing_path(tmp_path, capsys):
    from bettong.cli import main

    path = tmp_path / "private-missing-receipt.json"
    assert main(["projection", str(path), "--digest", digest(make()), "--debug", "--json"]) == 2
    captured = capsys.readouterr()
    assert path.name not in captured.out + captured.err
    assert json.loads(captured.out)["errors"][0]["code"] == "projection_invalid"
