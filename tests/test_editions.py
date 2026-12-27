"""Synthetic adversarial tests for frozen edition correspondence receipts."""

from copy import deepcopy
from hashlib import sha256
from typing import Any

import pytest

from bettong.canonical import canonical_json_bytes as encode
from bettong.editions import record, replay
from bettong.errors import ValidationError


def pin(data: bytes) -> str:
    return sha256(data).hexdigest()


def plan() -> dict[str, Any]:
    return {
        "schema": "bettong.editions.plan.v1",
        "editions": ["old", "new"],
        "sources": [[["a", "a" * 64]], [["b", "b" * 64]]],
        "fields": ["mass"],
        "components": ["value", "flag"],
        "frame": [[["key1"], ["o1"], ["n1"]], [["key2"], [], []]],
    }


def streams() -> list[Any]:
    return [[[["key1"], "o1", [["1", ""]]]], [[["key1"], "n1", [["1", "x"]]]]]


def make(p: Any, a: Any, b: Any | None = None) -> bytes:
    data = encode(p)
    return record(data, pin(data), encode(a), encode(a if b is None else b))


def invalid_record(p: Any, a: Any, b: Any | None = None) -> None:
    with pytest.raises(ValidationError) as error:
        make(p, a, b)
    assert error.value.code == "editions_invalid"


def invalid_replay(receipt: bytes, digest: str, plan_digest: str) -> None:
    with pytest.raises(ValidationError) as error:
        replay(receipt, digest, plan_digest)
    assert error.value.code == "editions_invalid"


def test_complete_pair_empty_and_exact_changed_coordinate() -> None:
    p = plan()
    receipt = make(p, streams())
    assert set(__import__("json").loads(receipt)) == {
        "schema",
        "plan",
        "primary",
        "secondary",
        "results",
    }
    assert replay(receipt, pin(receipt), pin(encode(p))) == (
        {"key": ["key1"], "counts": [1, 1], "status": "paired", "changes": [[0, 1]]},
        {"key": ["key2"], "counts": [0, 0], "status": "empty", "changes": []},
    )


def test_statuses_and_blank_none_are_distinct() -> None:
    p = plan()
    p["frame"] = [
        [["paired"], ["o"], ["n"]],
        [["earlier"], ["e"], []],
        [["later"], [], ["l"]],
        [["multiple"], ["a", "b"], ["c"]],
    ]
    rows = [
        [
            [["paired"], "o", [[None, ""]]],
            [["earlier"], "e", [["1", ""]]],
            [["multiple"], "a", [["1", ""]]],
            [["multiple"], "b", [["2", ""]]],
        ],
        [
            [["paired"], "n", [["", None]]],
            [["later"], "l", [["2", ""]]],
            [["multiple"], "c", [["1", ""]]],
        ],
    ]
    result = replay(make(p, rows), pin(make(p, rows)), pin(encode(p)))
    assert result == (
        {
            "key": ["paired"],
            "counts": [1, 1],
            "status": "paired",
            "changes": [[0, 0], [0, 1]],
        },
        {"key": ["earlier"], "counts": [1, 0], "status": "earlier_only", "changes": []},
        {"key": ["later"], "counts": [0, 1], "status": "later_only", "changes": []},
        {"key": ["multiple"], "counts": [2, 1], "status": "ambiguous", "changes": []},
    )


@pytest.mark.parametrize(
    "defect",
    [
        "missing",
        "extra",
        "wrong_key",
        "wrong_id",
        "mismatch",
        "row_type",
        "cell_type",
        "width",
    ],
)
def test_rejects_incomplete_disagreeing_or_malformed_streams(defect: str) -> None:
    a = streams()
    b = deepcopy(a)
    if defect == "missing":
        b[1].clear()
    elif defect == "extra":
        b[1].append(deepcopy(b[1][0]))
    elif defect == "wrong_key":
        b[1][0][0] = ["key2"]
    elif defect == "wrong_id":
        b[1][0][1] = "other"
    elif defect == "mismatch":
        b[1][0][2][0][1] = "other"
    elif defect == "row_type":
        b[1][0] = "invalid"
    elif defect == "cell_type":
        b[1][0][2][0][0] = 1
    else:
        b[1][0][2][0].pop()
    invalid_record(plan(), a, b)


def test_rejects_reordered_rows_and_duplicate_occurrence() -> None:
    p = plan()
    p["frame"][0][1] = ["o1", "o2"]
    a = streams()
    a[0].append([["key1"], "o2", [["2", ""]]])
    b = deepcopy(a)
    b[0].reverse()
    invalid_record(p, a, b)
    p["frame"][0][1] = ["o1", "o1"]
    a[0][1][1] = "o1"
    invalid_record(p, a)


@pytest.mark.parametrize(
    "defect",
    [
        "extra",
        "schema",
        "editions",
        "sources",
        "fields",
        "components",
        "frame",
        "empty",
        "too_many",
        "occurrences",
    ],
)
def test_rejects_malformed_plans(defect: str) -> None:
    p = plan()
    if defect == "extra":
        p["unknown"] = 1
    elif defect == "schema":
        p["schema"] = "other"
    elif defect == "editions":
        p["editions"] = "old"
    elif defect == "sources":
        p["sources"][0][0][1] = "bad-digest"
    elif defect == "fields":
        p["fields"] = "mass"
    elif defect == "components":
        p["components"] = None
    elif defect == "frame":
        p["frame"] = "key"
    elif defect == "empty":
        p["frame"] = []
    elif defect == "too_many":
        p["frame"] = [[[str(i)], [], []] for i in range(1025)]
    else:
        p["frame"][0][1] = [str(i) for i in range(1025)]
    invalid_record(p, streams())


def test_pin_replay_tampering_and_plan_substitution() -> None:
    p = plan()
    pb = encode(p)
    data = encode(streams())
    with pytest.raises(ValidationError) as error:
        record(pb, "0" * 64, data, data)
    assert error.value.code == "editions_invalid"
    receipt = make(p, streams())
    invalid_replay(receipt, "0" * 64, pin(pb))
    other = deepcopy(p)
    other["fields"] = ["length"]
    invalid_replay(receipt, pin(receipt), pin(encode(other)))
    invalid_replay(receipt + b" ", pin(receipt + b" "), pin(pb))
    invalid_replay(b"{}", pin(b"{}"), pin(pb))


def test_maximum_frame_and_occurrences() -> None:
    p = plan()
    p["frame"] = [[[str(i)], [], []] for i in range(1024)]
    r = make(p, [[], []])
    assert len(replay(r, pin(r), pin(encode(p)))) == 1024
    p["frame"] = [[["key"], [str(i) for i in range(1024)], []]]
    rows = [[[["key"], str(i), [["1", ""]]] for i in range(1024)], []]
    r = make(p, rows)
    assert replay(r, pin(r), pin(encode(p))) == (
        {"key": ["key"], "counts": [1024, 0], "status": "ambiguous", "changes": []},
    )
