# Writing a rule

A rule says how a published value follows from records. It has two parts of a contract: `tables`, which say what a
source's rows hold, and `claims`, which say what must be true of them. A claim with `check: "linear"` states its
rule, and Bettong decides it for each unit with exact arithmetic. No lab code runs.

The example is invented. A widget oven publishes the mean temperature of each hour, and logs a temperature every 15
minutes. One unit is one hour.

Before writing JSON, identify the unit, the published quantities and the records that support them. Read the
source documents for the permitted interpretations, units, missing codes and tolerances. State only what they support.
When two statistics depend on the same underlying values, put their equations in one reading so one shared assignment
must satisfy both. Checking the statistics as separate claims does not establish that joint condition.

## Choose a comparison

For an ordered search across every candidate at a timestamp, use
[`population_run.run_search`](API.md#commit-an-ordered-population-search).
It accepts up to 65,536 occurrences per minute in each table. Preserve empty
candidate fields in the original TSV. A row with any empty measurement
remains in the frame and cannot match. A blank target measurement is invalid.
Keep duplicates and all ties. Splitting a group into smaller comparisons and
taking the first match can give a false uniqueness result.

Use the bounded report interface for a small panel with a separate proof of
the signed differences. Its token rules and 1,024 limit apply to that interface.
A population search alone does not establish a proof of raw source extraction.

## Tables

A `reported` table holds what is published: one row for each unit, and an empty `key`. A `record` table holds the
rows behind it, told apart by `key`. Every number states its unit, and `missing` lists the exact texts that mean "no
value". A missing value is never zero.

```json
{"tables": [
  {"id": "published", "role": "reported", "description": "What the oven publishes for one hour.", "key": [],
   "fields": [
     {"id": "mean", "kind": "number", "meaning": "mean temperature of the hour", "unit": "degrees",
      "whole": false, "missing": ["", "-999"]}]},
  {"id": "readings", "role": "record", "description": "The logged temperatures.", "row_unit": "readings",
   "key": ["minute"],
   "fields": [
     {"id": "minute", "kind": "text", "meaning": "minute of the hour", "missing": [""]},
     {"id": "temperature", "kind": "number", "meaning": "one logged temperature", "unit": "degrees",
      "whole": false, "missing": ["", "-999"]},
     {"id": "flag", "kind": "text", "meaning": "ok or suspect", "missing": [""]}]}
]}
```

## One reading

A claim has:

- `expect`, for each record table: which records a unit must have. `keys` lists them, `count` or `count_field` says
  how many, and `unstated` says why that is not known. A unit with other records is `UNKNOWN`.
- `readings`: the ways to read the source. Each has `uses`, `unknowns` and `equations`.
- `uses`: how far each number may be from what is printed. `{"printed": 1}` is a number rounded to 1 decimal, so
  within 0.05. A text with any other number of decimals, such as `50` or `20.25`, is then `UNKNOWN`
  (`decimals_unclear`). `{"printed": "text"}` takes the decimals from the text. `{"constant": "1/2"}` is a fixed distance,
  and `{"field": "table.field"}` takes it from the row. `{"constant": "0"}` is exact: say why in `exact_because`,
  or an `UNSAT` asks for a review (`assumed_exact`).
- `equations`: `left`, `is` (`=`, `<=` or `>=`) and `right`, each side a sum of terms. A term is a published `field`,
  a `sum`, `mean`, `min` or `max` of a record field, a `count` of a record table, an `unknown` or a `constant`. It
  may have `where` (which rows), `weight` (a factor for each row) and `times` (exact factors).

```json
{"claims": [
  {"id": "hourly-mean", "description": "The published mean is the mean of the hour's readings.",
   "population_id": "hours", "check": "linear",
   "expect": {"readings": {"keys": [["00"], ["15"], ["30"], ["45"]]}},
   "readings": [
     {"id": "all", "description": "The mean is over all four readings.",
      "uses": {"published.mean": {"radius": {"printed": 1}}, "readings.temperature": {"radius": {"printed": 1}}},
      "unknowns": {},
      "equations": [{"left": [{"field": "published.mean"}], "is": "=",
                     "right": [{"mean": "readings.temperature"}]}]}]}
]}
```

The rows of one unit, and what Bettong decides:

```json
{"rows": {
   "published": [{"mean": "20.2"}],
   "readings": [
     {"minute": "00", "temperature": "20.0", "flag": "ok"},
     {"minute": "15", "temperature": "20.4", "flag": "ok"},
     {"minute": "30", "temperature": "20.2", "flag": "ok"},
     {"minute": "45", "temperature": "20.2", "flag": "ok"}]},
 "verdict": "SAT", "reason": ""}
```

## A second reading and a missing code

A source often leaves something open. Here it does not say whether a `suspect` reading counts. Declare both, each as
a reading. The claim is `SAT` when one reading fits, `UNSAT` when all fail, and `UNKNOWN` otherwise. Declare the
readings before you look at results. A `keep` and `drop` filter lists every code: another one is `unlisted_code`.

```json
{"claims": [
  {"id": "hourly-mean", "description": "The published mean is the mean of the hour's readings.",
   "population_id": "hours", "check": "linear",
   "expect": {"readings": {"keys": [["00"], ["15"], ["30"], ["45"]]}},
   "readings": [
     {"id": "all", "description": "The mean is over all four readings.",
      "uses": {"published.mean": {"radius": {"printed": 1}}, "readings.temperature": {"radius": {"printed": 1}}},
      "unknowns": {},
      "equations": [{"left": [{"field": "published.mean"}], "is": "=",
                     "right": [{"mean": "readings.temperature"}]}]},
     {"id": "ok-only", "description": "Suspect readings are left out.",
      "uses": {"published.mean": {"radius": {"printed": 1}}, "readings.temperature": {"radius": {"printed": 1}}},
      "unknowns": {},
      "equations": [{"left": [{"field": "published.mean"}], "is": "=",
                     "right": [{"mean": "readings.temperature",
                                "where": [{"field": "readings.flag", "keep": ["ok"], "drop": ["suspect"]}]}]}]}]}
]}
```

Only the second reading fits these rows, so the claim is `SAT`:

```json
{"rows": {
   "published": [{"mean": "20.2"}],
   "readings": [
     {"minute": "00", "temperature": "20.0", "flag": "ok"},
     {"minute": "15", "temperature": "20.4", "flag": "ok"},
     {"minute": "30", "temperature": "20.2", "flag": "ok"},
     {"minute": "45", "temperature": "31.0", "flag": "suspect"}]},
 "verdict": "SAT", "reason": ""}
```

No reading fits these, so it is `UNSAT`:

```json
{"rows": {
   "published": [{"mean": "21.0"}],
   "readings": [
     {"minute": "00", "temperature": "20.0", "flag": "ok"},
     {"minute": "15", "temperature": "20.4", "flag": "ok"},
     {"minute": "30", "temperature": "20.2", "flag": "ok"},
     {"minute": "45", "temperature": "20.2", "flag": "ok"}]},
 "verdict": "UNSAT", "reason": ""}
```

A declared missing code makes these `UNKNOWN`. It is not read as a number:

```json
{"rows": {
   "published": [{"mean": "20.2"}],
   "readings": [
     {"minute": "00", "temperature": "20.0", "flag": "ok"},
     {"minute": "15", "temperature": "-999", "flag": "ok"},
     {"minute": "30", "temperature": "20.2", "flag": "ok"},
     {"minute": "45", "temperature": "20.2", "flag": "ok"}]},
 "verdict": "UNKNOWN", "reason": "missing_value"}
```

To leave such rows out on purpose, say so in a reading, with `where`: `{"field": "readings.temperature",
"present": true}`.

A unit is `UNAVAILABLE`, not `UNKNOWN`, when a number that the claim needs is not there at all.

After `UNSAT`, every reading runs once more with every radius doubled. The decision then says whether something fits
with wider rounding (`fits_wider`) or the wider run could not tell (`wider_undecided`). Neither changes the verdict.

## Rows by a number

A `where` filter may test a number instead of a code: `{"field": "readings.temperature", "minus":
"readings.setpoint", "at_least": "0", "at_most": "5"}`. A row passes when `field`, less `minus` if given, lies within
the bounds, ends included. Give `at_least`, `at_most` or both, as exact numbers; equal bounds ask for equality.

`field` and `minus` are number fields of the term's table, of the same unit, listed in `uses` as exact (or key
fields). A row that the other filters leave out is not read, so `present` or `drop` can remove a row first, whatever
the order of the list. In the other rows a missing code is `missing_value` and a text that is no number is
`not_a_number`. Each such filter counts as one more pass over the rows. The native route refuses these filters
(`range_filter_unsupported`).
A claim is not `UNAVAILABLE` because a field that only such a filter reads has no value in any row.

A worked example needs a row inside and a row outside each such filter. An author's rule is compared with the
contract's filter as written: `a` less `b` at least 0 and `b` less `a` at most 0 are not normalised, and differ.

## A total over rows that were tested one by one

A claim may decide a figure for each small unit, from that unit's own claimed row in a reported table, and a second
claim may sum all the claimed rows again, from a record table that holds them. Say so on the record table with
`"tested_by": "<the first claim's id>"`, and Bettong checks that they are the same rows.

The named claim is `linear` or `lab`, does not use the table, and uses exactly one reported table. The record table has that
table's fields, with the same `id`, `kind`, `unit`, `whole`, `min`, `max` and `missing`. Each of its numbers that any
claim uses is listed in the `fields` of a `lab` named claim, as a field of its reported table, or is pinned by every reading of a `linear` one: it stands in an `=` equation that holds no other published
value and no unknown, it is multiplied by nothing but constants other than zero, and its radius is a constant 0. No
claim filters the table's rows by a code (`keep`, `drop`) or by a number (`at_least`, `at_most`), because no member
tests what decides such a filter. Every claim that uses the table is `linear`, and each of its readings uses the
table and gives its numbers a constant radius of 0. Otherwise the contract is refused: `tested_by_not_record`, `tested_by_claim`,
`tested_by_self`, `tested_by_reported`, `tested_by_fields`, `tested_by_filtered`, `tested_by_unpinned`, and
`tested_by_unsupported` for a `lab` claim that uses the table. The compiled route refuses the property
(`tested_by_unsupported`).

Name the units so that each member says which total it belongs to: the `unit_ref` of the total claim, then `/`, then
the member's own part. The total `audit/2025-11` holds the members `audit/2025-11/...`. A member unit is under
exactly one unit of each total claim that uses the table. For two levels, such as months in a study, link both and
name the units `study`, `study/month` and `study/month/day`.

No verdict changes. The audit gate and kit verification compare each row's `source_sha256`, `ref` and `values`, as
text:

- `join_mismatch`: a row that no member of its total unit holds, a repeated row, two member units with one row, a
  member whose row is absent from its total unit, a member under no unit of the total claim or under several, or one
  without exactly one reported row. A kit with it never verifies.
- `join_undecided`: the rows match, the total that holds a member's row is `SAT`, and the member is undecided.
- `join_contradicted`: the same, and the member is `UNSAT`. This gate does fail on a contradictory unit: the total
  rests on a claimed value that is wrong.

A kit without an attested manifest still verifies with the last two, and names them in `join_failures`. A unit left
out of both the frame and the joined table is not seen. The member claim's own records and tolerances are trusted as
for any claim.

Under a `lab` named claim, the rows that a total sums hold exactly the numbers that the study's checker tested. How
the published total relates to their sum is what the total claim's own relation and tolerance say: with `<=` or a
radius on the published field, a total can pass without equalling the sum. The total rests on `lab` verdicts, and the
Lean checker covers only the total claim's arithmetic. For each matched row the member's record must give each number that
the total uses in `recomputed`, as `table.field` of the reported table or, when no other table in the named claim's
`fields` has a field of that name, as `field`, exactly equal to the value in its reported row; if not, a `SAT` member counts as undecided (`join_undecided`). That the checker really tested the number is
trusted, as for any `lab` verdict. Report such a total as resting on `lab` verdicts, never as independently verified.

## What is refused when the contract is loaded

A rule that is unclear is refused (`schema_invalid` or `rules_invalid`), so that no unit is decided by a guess:

- an unknown table or field, a text field used as a number, or a published field used as a record field;
- sides of an equation in different units, or a radius field of another unit or table;
- an equation without a published value, or with the same term on both sides;
- a number that is used but not listed in `uses`, or listed and not used; an unknown declared and not used;
- a `times` or `weight` number that is not exact, or `exact_because` on a number that is not exact;
- a record table without an `expect`, two readings with the same content, or a table that no claim uses.

## Caps

At load: 16 readings in a claim, 100 terms in a reading, 8 factors in a term, 8 key columns in a table, 200
characters in a number written in a rule, 1,024 bits for the common denominator of those in one reading, and 1 MiB
of canonical JSON for all tables and claims.

For each unit: 100,000 rows in the tables of a claim; about 500,000 passes over rows (fewer rows when a reading has
many sums and filters); 150 million for those passes times the bits of the longest number one of them handles (the
common denominator of the numbers read, their longest numerator, and the factors of a sum), which leaves room for
thousands of fractions with denominators up to 1,000; 3,300 bits, about 1,000 characters, for one such number; 1,000
cases for maxima and minima; and 1 MiB for a decision. Past a cap the unit is `UNKNOWN`, never decided.

A text with more than 640 digits, written out or as a value (`1e700`), is not a number.

Two limits to plan for, when the records are rounded:

- A maximum and a minimum of the same records in one reading are `UNKNOWN` from 32 records on. Declare two claims.
- A maximum over more than 1,000 records stays `UNKNOWN`.

## What each reason of UNKNOWN means

Reasons from the rows. Look at the source and at the rule:

| Reason | Meaning | What to do |
| --- | --- | --- |
| `no_row`, `repeated_row` | a reported table has no row, or more than one | make the reader give one row for each unit |
| `no_records` | a record table has no row | check that the source and the reader give them |
| `missing_key` | a row has a missing code in its key | give each row its key, or a key that the source has |
| `repeated_key` | two rows have the same key | find what tells them apart, and add it to `key` |
| `unexpected_records` | the records are not those of `expect` | check the reader; if the source leaves records out, say so |
| `missing_value` | a number or a filter code that is needed is missing | declare a reading that leaves it out, if the source allows |
| `not_a_number` | a text is no number and no missing code | add the code to `missing`, or correct the reader |
| `unlisted_code` | a filter met a code in neither `keep` nor `drop` | read what the code means, then list it in a new version |
| `decimals_unclear` | the text has not the declared decimals, or does not show its rounding | if the source drops zeros, or its decimals vary, find its rounding rule and state it as a constant radius |
| `negative_radius` | a radius taken from a field is below 0 | check the field |
| `not_whole`, `outside_range` | a number breaks its field's `whole`, `min` or `max` | check the data, then the limits |
| `nothing_selected` | a filter left no row for a sum, mean or extreme | check the codes of the filter |
| `value_not_tested` | it would fit, but a published value has no effect in it | correct the rule for this case |

Reasons from the size of the problem, or from the solver:

| Reason | Meaning | What to do |
| --- | --- | --- |
| `problem_too_large` | the unit is past a cap on rows, passes or digits | name smaller units, or split the claim |
| `too_many_cases` | maxima and minima give more than 1,000 cases | split the claim; see the limits above |
| `certificate_too_large` | the proof is too large to check | name smaller units, or split the claim |
| `too_many_splits`, `number_too_long`, `solver_gave_up` | the solver could not finish | simplify the rule, mostly its whole unknowns |
| `timeout` | the solver ran out of time | raise `solver.timeout_seconds` in a new contract version |

A change to a frozen contract is a new version.

## Documents, dates and the worked example

A contract that can be frozen lists its manuals under `documents`, quotes them in every reading and `lab` claim
(`cites`), and has a worked `example` (see `docs/API.md`). Say for each claim `undated_because`, or name the
`date_field` of its tables: a reading then applies to a unit when the documents it cites cover every day of the unit's
rows. A unit with no date, or with one that cannot be read, is `UNKNOWN`, `no_date`; a unit on whose days no reading
applies stops the phase (`rule_not_effective`), before anything of its pack is decided.

## When a rule must stay `lab`

Equations here are linear. Use `check: "lab"`, with your own checker, for what they cannot say:

- a percentile or a median;
- a standard deviation;
- a ratio or mean over a total that is itself unknown, which would multiply or divide two unknown values.

## Whose word a verdict is

The audit says for each claim whether it is `linear` or `lab`.

- `linear`: anyone can check it. Each record holds the unit's rows and the decision with its proof. `bettong replay`
  checks them with no solver and no lab code. When the contract asks for it, the proven checker in `lean/` checks
  them too: it works out counts and unweighted sums of exact cells again from the unit's rows. Bettong folds into the
  constants only the `times` factors, field and constant terms, `mean`, `min`, `max`, weighted sums and sums with a
  cell of inexact radius. A count or sum used as a `times` factor is worked out by Python, also where what it
  multiplies is sent as rows, and a term multiplied by one carries Python's value: the Lean checker recomputes
  neither. What this cannot show is that the rows are those of the source, or that the rule is the right one.
- `lab`: the verdict rests on the lab's code. A second method re-decides what the checker wrote, not whether the
  checker wrote the right thing. A replay kit cannot find a `lab` verdict that was changed to `UNAVAILABLE` or
  `UNKNOWN`, or one that carries another unit's formula.

## Compare a bounded set of reports

Use `bettong.correspondence.compare` to diagnose exact matches in an externally
defined frame. Freeze the target ID followed by the complete ordered list of 1 to
1,024 candidate report IDs. Give repeated reports distinct IDs. Each reader
supplies a tuple of ID, original field strings, and integers converted to the same
scale per field. Declare units and conversions in the calling study. The helper
checks reader agreement. It cannot validate the conversions, source identity,
reader independence or completeness of the caller's frame.

```python
from bettong.correspondence import compare

frame = ("target", "a", "b")
left = (
    ("target", ("1.0", "2.0", "3.0"), (10, 20, 30)),
    ("a", ("1.0", "2.0", "4.0"), (10, 20, 40)),
    ("b", ("1.0", "2.0", "3.0"), (10, 20, 30)),
)
# A second fixture illustrates the interface. Use a separate reader in a study.
right = tuple(reversed(tuple(reversed(left))))
result = compare(frame, left, right, fields=2)
assert result.matches == ("a", "b")
assert result.differences == ((0, 0, -10), (0, 0, 0))
```

The first two fields must agree on the same report. The third is a control.
Differences use target minus candidate. Zero matches, one match and a tie are
distinct. Missing candidates, reordered rows, altered spelling and extra reports
raise `correspondence_invalid`. Withhold uniqueness when any candidate remains
unresolved. This diagnostic produces no attestation or formal proof.

For a declared frame containing only a target, set `allow_empty=True` if the
search has independently established that its candidate set is empty. Both
readers must still provide the target and reach EOF. Never set this option to
work around a missing input.

### Preserve positions in an ordered group

Use `bettong.correspondence.compare_positions(frame, primary, secondary, fields=3)`
when same-subject reports must stay in the sequence but cannot be hits. Freeze a
target followed by 1 to 1,024 candidates as pairs of unique occurrence ID and
subject ID. Each reader yields (occurrence ID, subject ID, raw tuple, converted
tuple). Represent missing measurements with the actual nonblank ASCII source
token and a converted value of `None`. An incomplete target prefix is invalid.

Each candidate yields a one-based position, subject, missing flag and hit flag.
A hit requires a different subject and agreement on every compared field in
the same slot. Missing prefix values prevent a hit. Tail fields are controls.
Preserve the returned order when testing specific positions, including every
miss and tie. Never renumber after dropping a missing measurement. The caller
defines group boundaries, order, subject identity, denominators and prediction
rules. These diagnostics carry the same limitations as the comparison above.

### Measure the effect of paired substitutions

Use `bettong.sensitivity.substitution` on a frozen population of 1 to 1,024
distinct ordered keys. Each reader supplies (key, original integer tuple,
alternative integer tuple, selected boolean). Use the same scale for each
field across inputs and scale each field so the common tolerance applies.
For example, two assays change by a combined five scaled units if the first
is replaced and the second stays unchanged.

```python
from bettong.sensitivity import substitution

sample_frame = ("first", "second")
a = (("first", (10,), (15,), True), ("second", (12,), (16,), False))
b = (("first", (10,), (15,), True), ("second", (12,), (16,), False))
result = substitution(sample_frame, a, b, published=(10,), tolerance=1)
assert result.shift == (5,) and result.count == 2
assert not result.agrees  # The original mean is exactly one unit away.
```

The example uses two fixtures. A real study must independently establish
source bytes, coverage, eligibility and the selection rule. Both projections
must agree through the last key and EOF. The original mean in **every** field
must differ from its published value by strictly less than the tolerance.
The test uses exact cross multiplication. Divide shift by count, including
unchanged rows, for the mean change. Lower and upper are signed sums over
negative and positive selected changes per field. Different subsets can
give each extreme. This calculation alone provides no attestation.

### Replay a private comparison without running study code

`bettong.projection.record` takes the same frame, reader rows, comparison width
and empty-frame policy as `compare`. Supply distinct field names, their units
and labeled SHA-256 source digests. It returns canonical JSON bytes up to 8 MiB.
Keep these bytes private. They contain the raw fields and identifiers.

```python
from bettong.projection import record

receipt = record(
    frame, left, right, fields=2,
    names=("length", "width", "control"),
    units=("mm", "mm", "mm"),
    sources=(("synthetic fixture", "a" * 64),),
)
```

Use an actual source digest in a study. Save the bytes without a newline.
Obtain the receipt SHA-256 separately from the trusted investigation record.
Run `bettong projection receipt.json --digest "$TRUSTED_SHA256" --json`
or call `bettong.projection.replay(receipt, trusted_digest)`. The command
reports counts. The API returns matches and signed differences. Both reject
untrusted or inconsistent records. No study code runs. Source digests are
declarations. This check covers the projected rows alone. Verify the source
bytes, conversion rules, reader independence and search boundaries separately.
Use the full investigation process for attestation and publication.

### Try the comparison before migrating a study

With the package installed, run these commands from the repository root in
a private working copy. Choose an unused destination. The synthetic fixture
has two matches even though only one candidate matches the control.

```sh
python -I -B examples/synthetic-comparison/compare_reports.py panel.json
bettong projection panel.json --digest fc3e14e527f4e377235e5b31a7fc4619cdffc14405f9573b9d37d8eee0f9d7c4 --json
```

Before adapting the example, inventory the entire candidate universe and
pin the expected report order independently of the matches. Replace both
fixture parsers with separate readers and verify the identity and bytes of
each source. Preserve original strings alongside each conversion. Test a
missing partition, a repeated occurrence and a one-space difference. Reject
incomplete searches before interpreting the match count.

If the readers disagree, retain both outputs and compare occurrence IDs,
spelling, missing-value codes and units against the frozen input. On a digest
failure, recover the original receipt or start a new documented edition.
Never replace the trusted digest with one computed from a disputed file.
Keep the previous procedure available until independent investigation,
attestation and offline replay have passed.
