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

`Bettong/Total.lean` works out constants of equations from rows of exact cells. It says what it means for a row to be
selected (`Selected`) or left out (`Dropped`), and for a number to be the count or sum (`Term.Totals`), and proves:

- `passes_iff`, `rejects_iff`: a term's filters keep or drop a row exactly when its cells are there and say so.
- `eval_sound`: a count or sum that `evalTerm` returns is the specified one. `Term.Totals.unique`: there is only one.
- `sum_append`, `sum_perm`: it adds over concatenated rows and does not depend on their order.
- `abs_split`: the sum of the values at least 0, less the sum of those at most 0, is the sum of their absolute values.
- `fill_shaped`: `Problem.fill` works out nothing unless every row of a table has as many numbers and codes as the
  others, and every table and column that `sums` names is there. A table without rows has no width, so any column
  of it passes.
- `total_refuted_sound`, `total_point_sound`: the two theorems above, for a problem whose constants `Problem.fill`
  worked out from the rows.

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
  covered, so only tests show that they do; nor are Lean's JSON reader, its compiler and its arithmetic on large
  numbers.
- That a right answer is always accepted. `false` means "not shown", never "the opposite is true".
- That the problem is the right one for the data. That is the work of whatever wrote the problem. With rows on the
  line, only the sums and counts on those rows are covered. Bettong sends every count and unweighted sum of exact
  cells that way, and folds into the constants only the `times` factors, field and constant terms, `mean`, `min`, `max`,
  weighted sums and sums with a cell of inexact radius; the reconciliation workflows fold everything. A count or sum
  used as a `times` factor is worked out by Python, also where what it multiplies is sent as rows, and a term
  multiplied by one carries Python's value: the checker recomputes neither. Turning text into
  numbers and codes, selecting a unit's rows from packs, which rows, terms, factors and filters are sent, and any link
  between different units stay outside the proof.
- That the reading's rules are all applied. The checker takes a sum over no selected rows as 0, while the rule says
  that such a reading is `UNKNOWN` (Bettong never sends that case). A field's `whole`, `min` and `max` limits are not
  checked on the numbers in the rows.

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

### Sums and counts from rows

A line may have two more keys, `tables` and `sums`, and then has all seven keys. The checker adds each equation's sums
to its constant and judges the certificate for the problem that results. On several lines here:

```
{"problem": {"values": [], "extremes": [], "equations": [["=", [], [], "-5"]]},
 "tables": [[[["2"], ["ok"]], [["3"], ["ok"]], [["9"], ["suspect"]]]],
 "sums": [[["1", 0, 0, [["code", 0, ["ok"], ["suspect"]]], []]]],
 "verdict": "SAT", "certificate": {"point": []}, "max_cases": 1000, "max_splits": 1000}
```

- A table is a list of rows. A row is `[[number, ...], [code, ...]]`: each number is text as above and each code any
  text, with `null` for missing. A number cell is `false` when the source has a text there that is neither a missing
  code nor a number. Cells are numbered from 0. All rows of a table have as many numbers as each other, and as many
  codes, and every table and column that `sums` names must be there, else the line gives `false`. A table without
  rows has no width, so any column of it passes.
- `sums` has one list for each equation, in order, possibly empty. Its entries are
  `[factor, table, number, code filters, ranges]`: `factor` times the sum of that number over the rows that pass every
  filter, or with `null` for `number`, times their count. The sum over no rows is 0.
- A code filter is `["code", code, [keep, ...], [drop, ...]]` or `["present", number]`. A range is
  `[number, minus, at_least, at_most]`: the number, less the number `minus` unless that is `null`, lies within the
  inclusive bounds, each of which may be `null`.
- The filters have no order. A row with a dropped code goes. Otherwise every code asked for must be in its `keep`,
  else the line gives `false`. Then a row without a `present` number goes. Ranges are read only in the rows that are
  left, and there every one is read: a missing number gives `false`.
- A `false` cell gives `false` when a `present` filter, a range or a sum reads it, and does no harm in a row that a
  code, or a missing `present` number, removes before it is read.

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
