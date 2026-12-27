"""Adversarial contracts for occurrence-level bounded correspondence."""

import pytest

from bettong.correspondence import compare_positions
from bettong.errors import ValidationError

FRAME = (
    ("visit-0", "otter"),
    ("visit-1", "ibis"),
    ("visit-2", "otter"),
    ("visit-3", "lynx"),
    ("visit-4", "ibis"),
    ("visit-5", "mole"),
)
ROWS = (
    ("visit-0", "otter", ("10", "20", "30"), (10, 20, 30)),
    ("visit-1", "ibis", ("10", "20", "NA"), (10, 20, None)),
    ("visit-2", "otter", ("10", "20", "30"), (10, 20, 30)),
    ("visit-3", "lynx", ("10", "NA", "30"), (10, None, 30)),
    ("visit-4", "ibis", ("10", "21", "30"), (10, 21, 30)),
    ("visit-5", "mole", ("11", "20", "30"), (11, 20, 30)),
)


def positions(frame=FRAME, primary=ROWS, secondary=ROWS, *, fields=2):
    return compare_positions(frame, iter(primary), iter(secondary), fields=fields)


def as_tuples(result):
    assert type(result) is tuple
    return tuple((x.position, x.subject, x.missing, x.hit) for x in result)


def test_prefix_ties_missing_repeated_subjects_and_frame_order():
    assert as_tuples(positions()) == (
        (1, "ibis", False, True),
        (2, "otter", False, False),
        (3, "lynx", True, False),
        (4, "ibis", False, False),
        (5, "mole", False, False),
    )
    assert as_tuples(positions(fields=1)) == (
        (1, "ibis", False, True),
        (2, "otter", False, False),
        (3, "lynx", False, True),
        (4, "ibis", False, True),
        (5, "mole", False, False),
    )
    assert as_tuples(positions(fields=3))[0] == (1, "ibis", True, False)


def test_minimum_and_maximum_candidate_count():
    assert as_tuples(positions(FRAME[:2], ROWS[:2], ROWS[:2], fields=1)) == ((1, "ibis", False, True),)
    frame = tuple((f"obs-{i}", f"animal-{i}") for i in range(1025))
    rows = tuple((occ, sub, ("7",), (7,)) for occ, sub in frame)
    result = as_tuples(positions(frame, rows, rows, fields=1))
    assert len(result) == 1024
    assert result[0] == (1, "animal-1", False, True)
    assert result[-1] == (1024, "animal-1024", False, True)
    with pytest.raises(ValidationError) as error:
        positions(frame + (("extra", "animal"),), rows, rows, fields=1)
    assert error.value.code == "correspondence_invalid"


@pytest.mark.parametrize("fields", [0, -1, 4, True, False, 1.0, "1", None])
def test_invalid_comparison_width(fields):
    with pytest.raises(ValidationError) as error:
        positions(fields=fields)
    assert error.value.code == "correspondence_invalid"


@pytest.mark.parametrize(
    "frame",
    [
        (),
        (("a", "x"),),
        (("a", "x"), ("a", "y")),
        (("a", "x"), ("b", "")),
        (("a", "x"), ("b", True)),
        (("a", "x"), ("b",)),
        [("a", "x"), ("b", "y")],
    ],
)
def test_invalid_frames(frame):
    with pytest.raises(ValidationError) as error:
        positions(frame)
    assert error.value.code == "correspondence_invalid"


@pytest.mark.parametrize("reader", ["primary", "secondary"])
@pytest.mark.parametrize(
    "kind",
    [
        "missing",
        "extra",
        "reorder",
        "occurrence",
        "subject",
        "raw-spelling",
        "converted",
        "bool",
        "raw-type",
        "width",
        "row-shape",
        "duplicate",
        "tail-missing",
    ],
)
def test_both_complete_readers_are_checked(reader, kind):
    rows = list(ROWS)
    occ, subject, raw, values = rows[-1]
    if kind == "missing":
        rows.pop()
    elif kind == "extra":
        rows.append(rows[-1])
    elif kind == "reorder":
        rows[-2:] = reversed(rows[-2:])
    elif kind == "occurrence":
        rows[-1] = ("wrong", subject, raw, values)
    elif kind == "subject":
        rows[-1] = (occ, "wrong", raw, values)
    elif kind == "raw-spelling":
        rows[-1] = (occ, subject, ("11.0", *raw[1:]), values)
    elif kind == "converted":
        rows[-1] = (occ, subject, raw, (12, *values[1:]))
    elif kind == "bool":
        rows[-1] = (occ, subject, raw, (True, *values[1:]))
    elif kind == "raw-type":
        rows[-1] = (occ, subject, (11, *raw[1:]), values)
    elif kind == "width":
        rows[-1] = (occ, subject, raw[:2], values[:2])
    elif kind == "row-shape":
        rows[-1] = (occ, subject, raw)
    elif kind == "duplicate":
        rows[-1] = rows[-2]
    else:
        rows[-1] = (occ, subject, raw, (*values[:2], None))
    with pytest.raises(ValidationError) as error:
        positions(**{reader: rows})
    assert error.value.code == "correspondence_invalid"


@pytest.mark.parametrize("slot", [0, 1])
def test_target_requires_every_compared_value(slot):
    rows = list(ROWS)
    occ, subject, raw, values = rows[0]
    values = list(values)
    values[slot] = None
    rows[0] = (occ, subject, raw, tuple(values))
    with pytest.raises(ValidationError) as error:
        positions(primary=rows, secondary=rows)
    assert error.value.code == "correspondence_invalid"


def test_both_readers_malformed_in_identical_way_still_rejected():
    rows = list(ROWS)
    occ, subject, raw, values = rows[-1]
    rows[-1] = (occ, subject, raw, (True, *values[1:]))
    with pytest.raises(ValidationError) as error:
        positions(primary=rows, secondary=rows)
    assert error.value.code == "correspondence_invalid"
