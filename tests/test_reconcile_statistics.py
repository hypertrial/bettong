import copy
import itertools
from fractions import Fraction

import pytest

from bettong.canonical import digest_of
from bettong.exact import format_rational
from bettong.reconcile_statistics import paired_blocks, population, summarize

GENERATOR = {"algorithm": "synthetic", "version": "1", "seed": "42"}


def row(name, left, right, *, eligible=True, partition="a"):
    return {"id": name, "left": left, "right": right, "eligible": eligible, "partition": partition}


def bind(roster, names=("a",)):
    parts = [{"name": name, "rows": [r for r in roster if r["partition"] == name]} for name in names]
    return population(roster, parts, roster_digest=digest_of(roster), partition_names=list(names))


def test_summary_preserves_occurrences_exclusions_and_signed_exact_arithmetic():
    roster = [
        row("z", "-1/2", "1"),
        row("b", "2/3", "-1"),
        row("c", "-1/2", "2/3"),
        row("missing", None, "3", eligible=False),
    ]
    pop = bind(roster)
    result = summarize(pop, operand="left", threshold="-1/2")
    assert result == {
        "roster_digest": digest_of(roster),
        "operand": "left",
        "count": 3,
        "sum": "-1/3",
        "threshold": "-1/2",
        "at_or_above": 3,
        "ranks": [{"id": "z", "value": "-1/2"}, {"id": "c", "value": "-1/2"}, {"id": "b", "value": "2/3"}],
        "excluded": ["missing"],
        "qualification": "pending",
    }
    right = summarize(pop, operand="right", threshold="2/3")
    assert right["sum"] == "2/3"
    assert right["at_or_above"] == 2
    assert [r["id"] for r in right["ranks"]] == ["b", "c", "z"]
    assert summarize(pop, operand="left", threshold="2/3")["at_or_above"] == 1


def test_complete_ordered_partitions_and_digest_are_required():
    roster = [row("one", "1", "2"), row("two", "3", "4", partition="b"), row("three", "5", "6")]
    parts = [{"name": "a", "rows": [roster[0], roster[2]]}, {"name": "b", "rows": [roster[1]]}]
    kwargs = {"roster_digest": digest_of(roster), "partition_names": ["a", "b"]}
    assert [
        r["id"]
        for r in summarize(population(roster, parts, **kwargs), operand="left", threshold="0")["ranks"]
    ] == ["one", "two", "three"]
    for bad in (
        parts[:1],
        parts[::-1],
        [parts[0], parts[0]],
        [{"name": "a", "rows": parts[0]["rows"][::-1]}, parts[1]],
        [{"name": "a", "rows": parts[0]["rows"][:1]}, parts[1]],
    ):
        with pytest.raises(ValueError):
            population(roster, bad, **kwargs)
    with pytest.raises(ValueError):
        population(roster, parts, roster_digest=digest_of(roster[::-1]), partition_names=["a", "b"])
    with pytest.raises(ValueError):
        population(roster, parts, roster_digest=digest_of(roster), partition_names=["a", "a"])


@pytest.mark.parametrize(
    "mutation",
    [
        lambda rows: rows.append(copy.deepcopy(rows[0])),
        lambda rows: rows[0].update(id=" "),
        lambda rows: rows[0].update(id="x" * 129),
        lambda rows: rows[0].update(eligible=1),
        lambda rows: rows[0].update(left=None),
        lambda rows: rows[0].update(left="0.5"),
        lambda rows: rows[0].update(partition="unknown"),
    ],
)
def test_invalid_rows_fail_closed(mutation):
    roster = [row("one", "1", "2")]
    mutation(roster)
    with pytest.raises(ValueError):
        bind(roster)


def test_empty_and_oversized_rosters_refused():
    for roster in ([], [row(str(i), "0", "0") for i in range(4097)]):
        with pytest.raises(ValueError):
            bind(roster)


def test_missing_excluded_is_not_zero_and_empty_selection_cannot_resample():
    pop = bind([row("missing", None, None, eligible=False)])
    assert summarize(pop, operand="left", threshold="0")["count"] == 0
    assert summarize(pop, operand="left", threshold="0")["excluded"] == ["missing"]
    with pytest.raises(ValueError):
        paired_blocks(
            pop,
            [[0]],
            block_length=1,
            draws=1,
            quantiles=["0"],
            places=0,
            independent_starts=[[0]],
            generator=GENERATOR,
        )
    with pytest.raises(ValueError):
        summarize(pop, operand="other", threshold="0")


def test_exhaustive_circular_blocks_and_exact_quantiles():
    roster = [row("a", "1", "0"), row("b", "-2", "1"), row("c", "3", "1"), row("d", "0", "1")]
    pop = bind(roster)
    starts = [list(pair) for pair in itertools.product(range(4), repeat=2)]
    result = paired_blocks(
        pop,
        starts,
        block_length=3,
        draws=len(starts),
        quantiles=["0", "1/2", "1"],
        places=2,
        independent_starts=copy.deepcopy(starts),
        generator=GENERATOR,
    )
    differences = [Fraction(1), Fraction(-3), Fraction(2), Fraction(-1)]
    expected = []
    for first, second in starts:
        indices = [(first + i) % 4 for i in range(3)] + [second]
        expected.append(sum((differences[i] for i in indices), Fraction()) / 4)
    ordered = sorted(expected)
    median = (ordered[7] + ordered[8]) / 2
    assert result["draws"] == [format_rational(x) for x in expected]
    assert [q["exact"] for q in result["quantiles"]] == [
        format_rational(ordered[0]),
        format_rational(median),
        format_rational(ordered[-1]),
    ]
    assert result["index_stream_digest"] == digest_of(starts)
    assert result["generator"] == GENERATOR
    assert result["generator"] is not GENERATOR
    assert result["generator_qualification"] == result["independent_calculation"] == "pending"
    swapped = bind([row(r["id"], r["right"], r["left"]) for r in roster])
    reverse = paired_blocks(
        swapped,
        starts,
        block_length=3,
        draws=len(starts),
        quantiles=["0", "1"],
        places=2,
        independent_starts=starts,
        generator=GENERATOR,
    )
    assert reverse["draws"] == [format_rational(-x) for x in expected]


@pytest.mark.parametrize(
    ("value", "display"), [("1/8", "0.12"), ("3/8", "0.38"), ("-1/8", "-0.12"), ("-1/200", "0.00")]
)
def test_half_even_rounding(value, display):
    pop = bind([row("x", value, "0")])
    result = paired_blocks(
        pop,
        [[0]],
        block_length=1,
        draws=1,
        quantiles=["1/2"],
        places=2,
        independent_starts=[[0]],
        generator=GENERATOR,
    )
    assert result["quantiles"] == [{"p": "1/2", "exact": value, "display": display}]


def test_independent_index_stream_and_bounds_are_checked():
    pop = bind([row("x", "1", "0"), row("y", "0", "1")])
    defaults = dict(
        block_length=1, draws=1, quantiles=["0"], places=2, independent_starts=[[0, 1]], generator=GENERATOR
    )
    for changes in (
        {"independent_starts": [[1, 0]]},
        {"block_length": 0},
        {"block_length": 3},
        {"draws": 0},
        {"places": 13},
        {"quantiles": ["-1/2"]},
        {"quantiles": ["0", "0"]},
        {"independent_starts": [[0]]},
    ):
        with pytest.raises(ValueError):
            paired_blocks(pop, [[0, 1]], **(defaults | changes))
    for starts in ([[0, 2]], [[0, True]], [[0]], []):
        with pytest.raises(ValueError):
            paired_blocks(pop, starts, **(defaults | {"independent_starts": copy.deepcopy(starts)}))


@pytest.mark.parametrize(
    "generator",
    [
        {},
        {"algorithm": "synthetic", "version": "1"},
        {"algorithm": "synthetic", "version": "1", "seed": "42", "extra": "x"},
        {"algorithm": "", "version": "1", "seed": "42"},
        {"algorithm": "synthetic", "version": " ", "seed": "42"},
        {"algorithm": "synthetic", "version": "1", "seed": 42},
    ],
)
def test_malformed_generator_binding_is_refused(generator):
    pop = bind([row("x", "1", "0")])
    with pytest.raises(ValueError):
        paired_blocks(
            pop,
            [[0]],
            block_length=1,
            draws=1,
            quantiles=["0"],
            places=2,
            independent_starts=[[0]],
            generator=generator,
        )


@pytest.mark.parametrize("eligible,impostor", [(True, 1), (False, 0)])
def test_partition_rows_require_exact_eligibility_type(eligible, impostor):
    roster = [row("x", "1", "0", eligible=eligible)]
    altered = copy.deepcopy(roster[0])
    altered["eligible"] = impostor
    with pytest.raises(ValueError):
        population(
            roster, [{"name": "a", "rows": [altered]}], roster_digest=digest_of(roster), partition_names=["a"]
        )


def test_malformed_roster_and_partition_rows_refused():
    for roster in ([None], [{"id": "x", "payload": "x" * 100000}], [row("x" * 100000, "0", "0")]):
        with pytest.raises(ValueError):
            population(roster, [{"name": "a", "rows": []}], roster_digest="0" * 64, partition_names=["a"])
    roster = [row("x", "1", "0")]
    for rows in ([None], [row("x" * 100000, "0", "0")], [roster[0]] * 4097):
        with pytest.raises(ValueError):
            population(
                roster, [{"name": "a", "rows": rows}], roster_digest=digest_of(roster), partition_names=["a"]
            )


def test_malformed_and_oversized_independent_stream_refused():
    pop = bind([row("x", "1", "0")])
    for independent in ([[True]], [[0, 0]], [None], [[0]] * 4097):
        with pytest.raises(ValueError):
            paired_blocks(
                pop,
                [[0]],
                block_length=1,
                draws=1,
                quantiles=["0"],
                places=2,
                independent_starts=independent,
                generator=GENERATOR,
            )


def test_draw_ceiling_preserves_full_distribution_and_index_cap():
    def run(count, size):
        starts = [[0] * size for _ in range(count)]
        return paired_blocks(
            bind([row(str(i), "1", "1/2") for i in range(size)]),
            starts,
            block_length=1,
            draws=count,
            quantiles=["1/40", "39/40"],
            places=2,
            independent_starts=copy.deepcopy(starts),
            generator=GENERATOR,
        )

    assert run(10000, 1)["draws"] == ["1/2"] * 10000
    with pytest.raises(ValueError, match="invalid calculation bounds"):
        run(10001, 1)
    with pytest.raises(ValueError, match="calculation limit"):
        run(10000, 101)
