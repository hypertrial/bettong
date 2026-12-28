"""Differential and adversarial tests for agreed candidate groups."""

import random

import pytest

from bettong.correspondence import compare_positions, compare_prepared_positions, prepare_positions
from bettong.errors import ValidationError


def row(occurrence, subject, values):
    return (occurrence, subject, tuple("M" if v is None else str(v) for v in values), values)


def rejected(call):
    with pytest.raises(ValidationError) as error:
        call()
    assert error.value.code == "correspondence_invalid"


def test_prepared_matches_original_for_multiple_queries_and_widths():
    rng = random.Random(412)
    rows = tuple(
        row(f"candidate-{i}", f"station-{i % 5}", tuple(rng.choice((None, -1, 0, 1)) for _ in range(3)))
        for i in range(80)
    )
    group = prepare_positions(iter(rows), iter(rows))
    for i in range(30):
        target = row(f"query-{i}", f"station-{i % 7}", tuple(rng.randrange(-1, 2) for _ in range(3)))
        frame = tuple((r[0], r[1]) for r in (target, *rows))
        for fields in (1, 2, 3):
            assert compare_prepared_positions(group, target, fields=fields) == compare_positions(
                frame, iter((target, *rows)), iter((target, *rows)), fields=fields
            )


def test_ties_missing_same_subject_and_later_occurrences_keep_slots():
    rows = (
        row("a", "same", (1, 2, 3)),
        row("b", "other", (1, 2, 3)),
        row("c", "third", (1, None, 3)),
        row("d", "other", (1, 2, 3)),
    )
    group = prepare_positions(rows, rows)
    result = compare_prepared_positions(group, row("query", "same", (1, 2, 3)), fields=3)
    assert [(p.position, p.subject, p.missing, p.hit) for p in result] == [
        (1, "same", False, False),
        (2, "other", False, True),
        (3, "third", True, False),
        (4, "other", False, True),
    ]
    assert compare_prepared_positions(group, row("query", "same", (1, 2, 3)), fields=1)[2].hit


def test_preparation_snapshots_mutable_inputs():
    original = [row("a", "s1", (1, 2, 3)), row("b", "s2", (1, 2, 3))]
    left, right = original.copy(), original.copy()
    group = prepare_positions(iter(left), iter(right))
    left[0] = row("changed", "s1", (9, 9, 9))
    right.clear()
    result = compare_prepared_positions(group, row("query", "target", (1, 2, 3)), fields=3)
    assert [p.hit for p in result] == [True, True]
    assert group.rows == tuple(original)


@pytest.mark.parametrize(
    "bad",
    [
        (),
        (row("a", "s", (1,)), row("a", "t", (1,))),
        (row("a", "s", (1,)), row("b", "t", (1, 2))),
        (("a", "s", (" ",), (1,)),),
        (("a", "s", ("1",), (True,)),),
    ],
)
def test_rejects_bad_candidate_groups(bad):
    rejected(lambda: prepare_positions(bad, bad))


@pytest.mark.parametrize(
    "right",
    [
        (),
        (row("a", "s", (1,)), row("extra", "s", (1,))),
        (("a", "s", ("01",), (1,)),),
        (row("a", "s", (2,)),),
    ],
)
def test_rejects_reader_disagreement_including_eof(right):
    left = (row("a", "s", (1,)),)
    rejected(lambda: prepare_positions(iter(left), iter(right)))


def test_candidate_limit_and_query_collision():
    rows = tuple(row(f"p{i}", "same", (1,)) for i in range(1024))
    group = prepare_positions(rows, rows)
    assert len(compare_prepared_positions(group, row("query", "other", (1,)), fields=1)) == 1024
    extra = (*rows, row("extra", "s", (1,)))
    rejected(lambda: prepare_positions(extra, extra))
    rejected(lambda: compare_prepared_positions(group, row("p0", "other", (1,)), fields=1))


@pytest.mark.parametrize(
    "target,fields",
    [
        (row("query", "s", (None,)), 1),
        (row("query", "s", (1,)), 0),
        (row("query", "s", (1,)), True),
        (row("query", "s", (1, 2)), 1),
    ],
)
def test_invalid_target_or_width_refused(target, fields):
    rows = (row("a", "s", (1,)),)
    group = prepare_positions(rows, rows)
    rejected(lambda: compare_prepared_positions(group, target, fields=fields))


def test_selected_slots_keep_repeats_and_validate_even_an_empty_request():
    rows = (row("a", "s", (1,)), row("b", "t", (None,)))
    group = prepare_positions(rows, rows)
    query = row("query", "u", (1,))
    first, second = compare_prepared_positions(group, query, fields=1)
    assert compare_prepared_positions(group, query, fields=1, slots=(2, 1, 2)) == (second, first, second)
    rejected(lambda: compare_prepared_positions(group, rows[0], fields=1, slots=()))
    for bad in ((0,), (3,), (True,), (1,) * 1025):
        rejected(lambda bad=bad: compare_prepared_positions(group, query, fields=1, slots=bad))
