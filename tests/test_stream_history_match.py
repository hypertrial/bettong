"""History marks remain stable when matching is used by streaming callers."""

from dataclasses import dataclass

import pytest

from bettong.history import Match, match_readings


@dataclass
class Basis:
    bases: dict[str, dict[str, str]]
    timeout: int = 10


def test_unexposed_unit_has_no_history_even_after_other_attempts():
    previous = [Basis({"rule": {"value": "old"}})]
    assert match_readings(
        "rule",
        ((),),
        ("rule",),
        before=previous,
        now=Basis({"rule": {"value": "new"}}),
        corrections={},
    ) == Match([], [])


def test_first_exposure_and_multiset_marks_are_preserved():
    previous = [
        Basis({"rule": {"unused": "z"}}),
        Basis({"rule": {"a": "x", "b": "x", "c": "y", "d": "y"}}),
        Basis({"rule": {"a": "changed"}}),
    ]
    result = match_readings(
        "rule",
        ((), ("rule",), ("rule",)),
        ("rule",),
        before=previous,
        now=Basis({"rule": {"a": "x", "b": "z", "c": "z"}}),
        corrections={},
    )
    assert result == Match(["b", "c"], ["x", "y"], 1, "rule", False)


@pytest.mark.parametrize("timeout, expected", [(9, ["a", "b"]), (10, []), (11, [])])
def test_maximum_timeout_only_counts_exposures(timeout, expected):
    previous = [
        Basis({"rule": {"a": "x", "b": "y"}}, 4),
        Basis({"rule": {"a": "x", "b": "y"}}, 10),
        Basis({"rule": {"a": "x", "b": "y"}}, 99),
    ]
    assert match_readings(
        "rule",
        (("rule",), ("rule",), ()),
        ("rule",),
        before=previous,
        now=Basis({"rule": {"a": "x", "b": "y"}}, timeout),
        corrections={},
    ) == Match(expected, [], 0, "rule", False)


def test_rename_preserves_owner_but_duplicate_is_added():
    previous = [Basis({"old": {"value": "x"}})]
    now = Basis({"new": {"value": "x"}, "copy": {"value": "x"}})
    # Equal overlap is resolved by lexical claim id when the old name is gone.
    assert match_readings(
        "copy",
        (("old",),),
        ("new", "copy"),
        before=previous,
        now=now,
        corrections={},
    ) == Match([], [], 0, "old", False)
    assert match_readings(
        "new",
        (("old",),),
        ("new", "copy"),
        before=previous,
        now=now,
        corrections={},
    ) == Match(["value"], [], 0, "old", True)


def test_same_name_wins_tie_and_unrelated_new_claim_is_added():
    previous = [Basis({"rule": {"value": "x"}, "other": {"value": "x"}})]
    now = Basis({"rule": {"value": "x"}, "new": {"value": "unrelated"}})
    assert match_readings(
        "rule",
        (("other", "rule"),),
        ("new", "rule"),
        before=previous,
        now=now,
        corrections={},
    ) == Match([], [], 0, "rule", False)
    assert match_readings(
        "new",
        (("other", "rule"),),
        ("new", "rule"),
        before=previous,
        now=now,
        corrections={},
    ) == Match(["value"], ["x"], 0, "other", True)


def test_correction_maps_old_basis_only_if_replacement_was_unseen():
    now = Basis({"rule": {"value": "replacement"}})
    correction = {"rule": {"value": "original"}}
    original = [Basis({"rule": {"value": "original"}})]
    corrected = [Basis({"rule": {"value": "replacement"}})]
    assert match_readings(
        "rule",
        (("rule",),),
        ("rule",),
        before=original,
        now=now,
        corrections=correction,
    ) == Match([], [], 0, "rule", False)
    assert match_readings(
        "rule",
        (("rule",),),
        ("rule",),
        before=corrected,
        now=now,
        corrections=correction,
    ) == Match([], [], 0, "rule", False)


def test_repeated_bases_are_consumed_once_per_reading():
    previous = [Basis({"rule": {"a": "x", "b": "x"}})]
    now = Basis({"rule": {"a": "x", "b": "x", "c": "x"}})
    assert match_readings(
        "rule",
        (("rule",),),
        ("rule",),
        before=previous,
        now=now,
        corrections={},
    ) == Match(["c"], [], 0, "rule", False)
