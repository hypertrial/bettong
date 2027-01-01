# Writing the worked example

A contract holds a rule that says how a published number follows from records. Nothing that runs later can find a rule
that was misread. So you state it a second time from the source's documents, and work a few cases by hand, without
having seen the contract. Bettong compares the two before the contract may be frozen.

Use a fresh session dedicated to recording this example. Do no other work in this investigation. You are given its path `C`,
one raw file as a sample of the format, and how a unit is named (the last two hold no rule). Open only this guide,
[RULES.md](RULES.md) for the format, what `--print` and `--frame` give, the documents listed, and your own files and
folder. Never open the contract, files beside it, lab code, results or the ledger, never run `bettong check --words`,
and never import Bettong's Python (`compare_rules`, `sides`, `check_example`). An author who has seen the answers
checks nothing.

## Steps

1. Print what to state, and write the form to fill in (it never writes over a file). Documents' paths are relative to
   the folder of `C`.

   ```sh
   uv run --no-sync bettong example --contract C --print
   uv run --no-sync bettong example --contract C --frame example.json
   ```

2. Read the documents. Compare each text copy with its original and list it in `copies_confirmed`.
3. State the rule under `rule`. `null` means "not stated".
4. Under `rests_on`, list where the documents say each reading, each equation (a list each, in your order) and each
   unknown: `[{"document", "place"}]`. If they do not say it, write `"not_found"` and report it: such an example is not
   recorded (`reading_not_supported`).
5. Work the cases by hand, put your ids under `author`, and record:

   ```sh
   uv run --no-sync bettong example --contract C --example example.json --agent-id <id> --session-id <id>
   ```

## Conventions

Both statements must say a thing the same way. Order, spelling of a number, scaling of an equation and the side a term
stands on make no difference.

- `expect`, for each record table: `{"keys": [["A"]]}` if the documents name every row, else
  `{"count_field": "table.field"}`, else `{"count": 3}`, else `{"unstated": "why"}`.
- `uses`, for each number: `{"printed": n}` for "n decimals", `{"constant": "x"}` for "plus or minus x" (`"0"`: exact),
  `{"printed": "text"}` if the documents say nothing about rounding.
- Every code that the documents name goes into a filter's `keep` or `drop`, because any other makes a unit unknown.
- `min`, `max` and `whole: true` only if a document states it, not because it seems natural. `whole: null` is `false`.
- `missing` lists `""`, for text fields too, unless a document says that the field is never empty.
- `from` is the day in force, else the day of issue. `to` is the day before the successor starts, else `null`.
- Units are spelled as `--print` lists them. A constant's unit may not be there: build it, such as `kg/lines`.
- A table names its `date_field`, or says `undated_because`.
- Write a number that the documents state as a constant, and `count` only where the number of rows varies. An average is
  `mean`, not a sum divided by a count. Over exactly one row write `sum`.

What these tables and fields cannot say goes into `objections` as `{"document", "place", "text"}`, else leave `[]`. An
objection stops the freeze.

## Cases

For each reading: one case that fits, and one that contradicts it but would fit with every limit doubled. With no limits
any contradiction will do; if none can be that close, say why under `"no_near_miss": {claim: {reading: why}}`. Also:
each missing code of each field the rule uses, including date and filter fields; a row with each code in `keep` or `drop` and one with
a text in neither; for each `at_least`
and `at_most` filter, a row inside it and one outside it; for each `min` or `max` of a field with a limit, a number within that limit of it (of a whole field,
of the whole number just inside). A `lab` claim has no readings: give a `SAT` and an `UNSAT` case with the same records,
their published numbers one apart in the last decimal place, and the missing codes. One case may serve several needs.

A case has `id`, `claim`, `unit_ref`, `files`, `rows` (the claim's tables, every field, as printed text), `readings`
(every reading; no such key for a `lab` claim) and `verdict`. A file is `{"name", "sha256", "origin"}`: it lies beside
`example.json` and holds, in the source's format, the rows of the cases that name it and no other unit. `origin` is
`"invented"` or `"cut from a source"`. Two programs read your files later: their rows must be yours.

## Compact authoring format

The full `bettong.example/1` format shown below remains accepted. The optional `bettong.example-compact/1` format
keeps the same independently authored rule, citations, cases, readings and verdicts. Put the file objects once in a
root `files` list and refer to each by name in a case's `files` list. Every listed file must be used and names must be
unique without regard to case. Each case can still use full row objects, or it can use arrays of raw cell texts in
the exact order of the fields in the author's own table declaration. Each array must have one text per field.

A worked equation can use a pair `[left, right]`. Each side is either a point string or a three-string array in
`[value, low, high]` order. A point states equal value and bounds. This is only a shorter notation for explicit work.
The author must still provide every case, reading, outcome, verdict, tolerance and bound. Nothing is inferred from
the draft contract. Recording seals the original authored bytes, so changing their formatting changes their hash.
Malformed or ambiguous compact input is refused. The scaffolded synthetic example shows the format in full.

## Working out a case

- `value`: put in the numbers as printed. Rows keep the printed text: where 1 decimal is declared, `22` is not `22.0`.
- `low` and `high`: move every number within its own limit, each side for itself, to make that side as small, then as
  large, as it can be. `printed` n moves half a unit of the n-th decimal (`"text"`: of the last one printed). A
  subtracted number moves the other way. Stay inside `min` and `max`; a whole number stays whole.
- A sum of n rows within r moves n times r; a mean moves r. A factor or weight multiplies the movement too. For a
  largest value, `low` is the largest of the lows and `high` of the highs; smallest likewise. A count does not move.
- Leave a term with an unknown out of its side and list the name in the equation's `"unknowns"`.
- `=` fits when the two ranges meet, touching counts; `<=` when left `low` is at most right `high`; `>=` the reverse.
  All equations must hold with one value per number: check that when a number stands twice, is whole or is unknown.
- `outcome` is `fits`, `contradicts` or `unknown`. It is `unknown`, with `"equations": []`, when a needed number or code
  is missing, a filter meets a code in neither list, the rows are not those of `expect`, or a number breaks its declared
  decimals, `whole`, `min` or `max`.
- `verdict` is `UNAVAILABLE` when a needed published number is missing, or a needed record number is missing in every
  row. Else `SAT` if a reading fits, `UNSAT` if all contradict, else `UNKNOWN`.
- Check the complete date text against the missing codes of that field first. Dates begin with `YYYY-MM-DD`
  or `YYYYMMDD`. A time after a space or `T` is fine. An extra digit immediately after the day makes it unreadable. A reading applies only if the documents it rests on cover every row's date;
  else it is `not_effective`, with `"equations": []`. A row with no readable date makes every reading `unknown`. A case
  to whose dates no reading applies is refused.

## One example, all invented

The manual, document `crate`:

```text
Crate sheet, in force from 1 March 2024.
1. The day sheet prints the total mass packed, in kg, to 1 decimal.
2. The scale writes a line for each shift, A, B and C: shift, mass, status.
3. A mass is right to plus or minus 0.2 kg.
4. Status P is counted. Status T is a test and is left out.
```

The rows carry no date. The `rule`:

```json
{"tables": [
  {"id": "sheet", "role": "reported", "key": [], "undated_because": "rows carry no date", "fields": [
    {"id": "total", "kind": "number", "unit": "kg", "whole": false, "missing": [""]}]},
  {"id": "scale", "role": "record", "key": ["shift"], "row_unit": "lines", "undated_because": "rows carry no date",
   "fields": [{"id": "shift", "kind": "text", "missing": [""]},
     {"id": "mass", "kind": "number", "unit": "kg", "whole": false, "missing": [""]},
     {"id": "status", "kind": "text", "missing": [""]}]}],
 "claims": [
  {"id": "packed", "check": "linear", "undated_because": "rows carry no date",
   "expect": {"scale": {"keys": [["A"], ["B"], ["C"]]}},
   "readings": [{"id": "counted", "unknowns": {},
     "uses": {"sheet.total": {"radius": {"printed": 1}}, "scale.mass": {"radius": {"constant": "0.2"}}},
     "equations": [{"left": [{"field": "sheet.total"}], "is": "=", "right": [
       {"sum": "scale.mass", "where": [{"field": "scale.status", "keep": ["P"], "drop": ["T"]}]}]}]}]}]}
```

A case that fits. 22.4 is printed to 1 decimal, so it lies from 22.35 to 22.45. The filter keeps A and B, 12.3 + 10.0 =
22.3, and two numbers within 0.2 each give 21.9 to 22.7. The ranges meet. `fits.csv` holds the lines `22.4,A,12.3,P`,
`22.4,B,10.0,P` and `22.4,C,5.0,T`; `shasum -a 256 fits.csv` gives its `sha256`.

```json
{"id": "fits", "claim": "packed", "unit_ref": "day-fits",
 "files": [{"name": "fits.csv", "sha256": "9b113ec7c83f48195687216785bce961b9d8cedc33394edacaaec589ed26627f",
   "origin": "invented"}],
 "rows": {"sheet": [{"total": "22.4"}],
   "scale": [{"shift": "A", "mass": "12.3", "status": "P"}, {"shift": "B", "mass": "10.0", "status": "P"},
             {"shift": "C", "mass": "5.0", "status": "T"}]},
 "readings": {"counted": {"outcome": "fits", "equations": [{"left": {"value": "22.4", "low": "22.35", "high": "22.45"},
    "right": {"value": "22.3", "low": "21.9", "high": "22.7"}}]}},
 "verdict": "SAT"}
```

With 22.9 printed it contradicts, but doubled limits (22.8 to 23.0, and 21.5 to 23.1) meet: the close case. Four more
cases empty the total (`UNAVAILABLE`), B's mass or B's status, or give B the status `Q` (each `UNKNOWN`).

## After recording, or a refusal

Recording compares your cases only with your own rule, so success does not say that you agree with the contract. A
refusal lists places in your file: `worked_example_mismatch`, a number, outcome or verdict that your own rule does not
give (an outcome also with a reason word); `example_incomplete`, a case or statement that is missing, or a rule that
does not compile. Work it out again from the documents.

On success, report the output's `example` value, which the contract lists. Another session then freezes: that compares
your statement with the contract's and gives places only, and somebody who reads both and the documents says which is
wrong. A changed example then comes from a session that never recorded one for this investigation. If only the contract
changes, yours is recorded again.
