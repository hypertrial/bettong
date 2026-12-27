# The second checker

A problem asks whether true values exist, each inside its limits and whole where required, such that every equation
holds with each maximum and minimum replaced by the actual one. This program checks an answer to such a problem. It is
written in Lean 4, shares no code with the Python checker, and needs nothing but Lean itself.

## What is proven

`Bettong/Problem.lean` says what a problem is and what `Fits` means. Read that file to judge what the proofs are worth:
it uses nothing from the checker. `Bettong/Sound.lean` proves two theorems about the functions in `Bettong/Check.lean`:

- `refuted_sound`: if `checkRefuted` accepts a refutation, the problem does not fit. This holds over every linearly
  ordered field, so for rational and for real numbers.
- `point_sound`: if `checkPoint` accepts a point, the problem fits, with rational numbers.

The proofs use no axioms beyond Lean's usual three: `propext`, `Classical.choice` and `Quot.sound`.
`Bettong/Axioms.lean` makes the build fail if that ever changes, or if a proof is left unfinished.

`Bettong/Fast.lean` proves `normalized_range_iff_fits`: the closed-range decision is equivalent to `Fits` over any
linearly ordered field under its explicit `Conditions`. The conditions require exactly one equation, bounded consistent
intervals, whole values that are exact integers, valid indices, nonempty disjoint extrema, and no direct use of an
extreme member. Repeated terms are first combined by identity; their normalization preserves the problem's meaning and
produces unique indices. `concrete_range_attained` proves that every point in the calculated range can be attained. The
formal conditions are conservative: overlapping extreme groups are excluded even when a shared value is exact.

## What is not proven

- That the compiler enforces the formal conditions, or that any executable engine implements the formula. The proof
  does not cover parsing, fixed-width arithmetic, filters, reasons, or serialization.
- That the program reads a line correctly. `Bettong/Read.lean` and `Main.lean` turn text into a problem and are not
  covered; nor are Lean's JSON reader, its compiler and its arithmetic on large numbers.
- That a right answer is always accepted. `false` means "not shown", never "the opposite is true".
- That the problem is the right one for the data. That is the work of whatever wrote the problem.

## How to run it

In this folder, `lake build` builds the program and checks every proof. Then:

```
.lake/build/bin/bettong-check < questions.jsonl
```

Each line of input gives one line of output, `true` or `false`, in the same order. One line of input, shown here on
several:

```
{"problem": {"values": [["1/4", "3/4", true]], "extremes": [], "equations": []},
 "verdict": "UNSAT",
 "certificate": {"cases": [{"split": [0, "0"],
                            "low": {"combine": [[0, "1"], [2, "1"]]},
                            "high": {"combine": [[1, "1"], [2, "1"]]}}]},
 "max_cases": 1000, "max_splits": 1000}
```

- A value is `[low, high, whole]`, with `null` for no limit. An extreme is `["max", [value numbers]]` or `"min"`.
- An equation is `[relation, [[value, factor], ...], [[extreme, factor], ...], constant]`: the sum compared with 0 by
  `=`, `<=` or `>=`. Everything is numbered from 0.
- A certificate is `{"point": [...]}` for `SAT` and `{"cases": [...]}` for `UNSAT`.
- An answer that needs more than `max_cases` cases, or more than `max_splits` splits in all, gives `false`.
- All five keys are required and no others are allowed. Numbers are text in lowest terms, at most 1,000 characters.
- Anything malformed gives `false`. So does JSON nested more than 10,000 deep, whatever
  `max_splits` allows. If a key is repeated, the last one counts, as in Python.

## Projected comparisons

`Bettong/Correspondence.lean` proves that a zero signed difference in every
compared component gives joint prefix equality and conversely. It proves that
the ordered slot model preserves occurrences and that a hit against a complete
target cannot be missing a compared value. It also bounds the signed effect
of every subset of selected substitutions separately for each component.
`Bettong/Axioms.lean` checks these proofs. The model assumes agreed complete
rows and common units. The Python implementation, receipt parser, source
selection and unit conversions remain outside these proofs.


## Reports protocol

`bettong-check --reports-v1` accepts one ASCII, single-space-separated line per
comparison: `n width expected_hit target[0:n] candidate[0:n] differences[0:n]`.
Each field is a canonical decimal integer (no plus sign, leading zeros or `-0`);
`1 ≤ width ≤ n ≤ 64` and `expected_hit` is 0 or 1. Differences are signed
`target - candidate`. The checker returns `true` only when every difference is
exact and the expected hit agrees with equality of the specified prefixes. It
rejects malformed lines and missing or extra fields. One result is emitted per
input line; without the option the original JSON protocol is unchanged.

`BettongCorrespondence.reportCheck_sound` proves the vector-level acceptance
implies both exact differences and the hit/prefix equivalence. The text parser,
input provenance, and the translation from source records into vectors are not
covered by that theorem. `Bettong/Axioms.lean` guards its proof assumptions.
