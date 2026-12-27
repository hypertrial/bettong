"""Contract tests for complete, independently agreed correspondence rows."""

import pytest

from bettong.correspondence import compare
from bettong.errors import ValidationError

FRAME = ("target", "tied", "split-a", "split-b", "other")
ROWS = (
    ("target", ("10.0", "20.0", "30.0"), (100, 200, 300)),
    ("tied", ("10.0", "20.0", "99.0"), (100, 200, 990)),
    ("split-a", ("10.0", "21.0", "30.0"), (100, 210, 300)),
    ("split-b", ("11.0", "20.0", "30.0"), (110, 200, 300)),
    ("other", ("9.0", "19.0", "31.0"), (90, 190, 310)),
)


def test_joint_prefix_matches_and_full_difference_vectors():
    result = compare(FRAME, iter(ROWS), iter(ROWS), fields=2)
    assert result.matches == ("tied",)
    assert result.differences == ((0, 0, -690), (0, -10, 0), (-10, 0, 0), (10, 10, -10))


def test_prefix_boundary_and_no_candidate_match():
    one = compare(FRAME, iter(ROWS), iter(ROWS), fields=1)
    assert one.matches == ("tied", "split-a")
    all_fields = compare(FRAME, iter(ROWS), iter(ROWS), fields=3)
    assert all_fields.matches == ()
    assert all_fields.differences == one.differences


def test_minimum_frame_and_multiple_ties_preserve_frame_order():
    rows = (("z", ("1",), (1,)), ("a", ("1",), (1,)))
    result = compare(("z", "a"), iter(rows), iter(rows), fields=1)
    assert result.matches == ("a",)
    assert result.differences == ((0,),)
    rows = (("z", ("1",), (1,)), ("b", ("1",), (1,)), ("a", ("1",), (1,)))
    assert compare(("z", "b", "a"), iter(rows), iter(rows), fields=1).matches == ("b", "a")


def test_maximum_frame_is_accepted():
    frame = tuple(f"id-{i}" for i in range(1025))
    rows = tuple((key, (str(i),), (i,)) for i, key in enumerate(frame))
    result = compare(frame, iter(rows), iter(rows), fields=1)
    assert result.matches == ()
    assert len(result.differences) == 1024
    assert result.differences[0] == (-1,)
    assert result.differences[-1] == (-1024,)


def invalid(frame=FRAME, primary=ROWS, secondary=ROWS, fields=2):
    with pytest.raises(ValidationError) as error:
        compare(frame, iter(primary), iter(secondary), fields=fields)
    assert error.value.code == "correspondence_invalid"


@pytest.mark.parametrize(
    "frame",
    [
        (),
        ("only",),
        ("a", "a"),
        ("a", ""),
        ("a", 1),
        ("a", True),
        tuple(str(i) for i in range(1026)),
        ["a", "b"],
    ],
)
def test_rejects_invalid_frame(frame):
    invalid(frame=frame)


@pytest.mark.parametrize("fields", [0, -1, 4, True, False, 1.0, "1", None])
def test_rejects_invalid_field_count(fields):
    invalid(fields=fields)


@pytest.mark.parametrize("reader", ["primary", "secondary"])
@pytest.mark.parametrize(
    "kind",
    [
        "missing",
        "extra",
        "reordered",
        "wrong-id",
        "raw-spelling",
        "converted-value",
        "bool-value",
        "raw-type",
        "width",
        "row-shape",
    ],
)
def test_rejects_disagreement_and_malformed_rows_even_at_end(reader, kind):
    rows = list(ROWS)
    if kind == "missing":
        rows.pop()
    elif kind == "extra":
        rows.append(ROWS[-1])
    elif kind == "reordered":
        rows[-2:] = reversed(rows[-2:])
    elif kind == "wrong-id":
        rows[-1] = ("unexpected", rows[-1][1], rows[-1][2])
    elif kind == "raw-spelling":
        rows[-1] = ("other", ("9.00", "19.0", "31.0"), (90, 190, 310))
    elif kind == "converted-value":
        rows[-1] = ("other", rows[-1][1], (91, 190, 310))
    elif kind == "bool-value":
        rows[-1] = ("other", rows[-1][1], (True, 190, 310))
    elif kind == "raw-type":
        rows[-1] = ("other", (9, "19.0", "31.0"), rows[-1][2])
    elif kind == "width":
        rows[-1] = ("other", ("9.0",), (90,))
    else:
        rows[-1] = ("other", ("9.0",))
    invalid(**{reader: rows})


def test_late_corruption_is_not_hidden_by_early_tie():
    def secondary():
        yield from ROWS[:-1]
        yield ("other", ("9.0", "19.0", "31.00"), (90, 190, 310))

    with pytest.raises(ValidationError) as error:
        compare(FRAME, iter(ROWS), secondary(), fields=1)
    assert error.value.code == "correspondence_invalid"


def test_explicit_empty_bucket_still_requires_exact_target_and_eof():
    target = ROWS[:1]
    frame = ("target",)
    result = compare(frame, target, target, fields=3, allow_empty=True)
    assert result.matches == result.differences == ()
    for rows in ((), ROWS, (("target", ("2",), (2,)),)):
        with pytest.raises(ValidationError) as error:
            compare(frame, target, rows, fields=3, allow_empty=True)
        assert error.value.code == "correspondence_invalid"
