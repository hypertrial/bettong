# Synthetic widgets: a worked example

This example runs one small investigation through every phase of the Bettong pipeline, from recording the example and `freeze_contract`
to `promote_publication`, then builds a replay kit and checks it with the solver. To start a new lab, run
`bettong init <slug> --into <repo>`. Read this example for how the adapters are written.

**The data is synthetic.** Every widget, reading and statistic is invented for this example. It claims nothing
about the world: no real source, population, measurement or result is involved.

## What it shows

- A manual, `manual.md` with its text copy, which the contract quotes, and a worked example, `example/`: the rule
  stated again from the manual and twelve cases worked by hand. The author's session records it before the operator
  freezes; freezing compares the two statements of the rule.
- A contract draft, which `freeze_contract` seals as frozen. It has two claims over the same units: `mean` (the
  published count and mean of a unit match its readings) and `extremes` (the published min and max do).
- `mean` is a `linear` claim: the contract states its rule, Bettong decides it with no lab code, and anyone can check
  the result. `extremes` is a `lab` claim, so that the example also shows a checker; its verdict rests on that code.
  [Writing a rule](../../docs/RULES.md) says which to use.
- The `as-published` reading checks exact equality. The `mean-tolerance` reading allows a difference of up
  to one quarter gram, with no rounding grid. The half-gram discrepancy in `widget-b` still contradicts
  both readings. It fits only if that limit is doubled and goes to review.
- A reader that hands over the text of each cell, and contract tables that say what the texts are. Bettong reads
  them, so a blank is never zero and the published values in the evidence are the source's own.
- A checker that compares the min and max exactly and writes an SMT-LIB payload that Z3 re-decides.
- A second reader, `second_reader.py`: another program that reads the raw file without the reader or the checker,
  with the standard library only. Bettong compares its rows, its (claim, unit) pairs and its verdicts of the `lab`
  claim with the lab's, and runs it again when the verifier attests.
- Negative controls and a golden file that pin the checker's behaviour. Each claim has, between them, a case that
  expects SAT and one that expects UNSAT.
- Three units: `widget-a` has several records and is SAT for both claims, `widget-b` has one record and is UNSAT for
  `mean` but SAT for `extremes`, and `widget-c` has no readings and is UNAVAILABLE. Each claim meets the coverage of
  2/3 on its own, by its two decided units.
- Author, operator, falsifier and verifier sessions: the falsifier reviews the contradiction, the verifier attests
  the candidate in its own session, then the operator promotes.
- A replay kit that anyone can check offline.

## Files

| File | What it is |
| --- | --- |
| `widgets.csv` | The invented population: a published row per unit, then a numbered row per reading. |
| `manual.md`, `manual.txt` | The invented manual the rule comes from, and its text copy. |
| `example/` | The worked example, `example.json`, and the raw file of its cases, `cases.csv`. |
| `golden.csv` | Invented golden units for the regression check. |
| `contract.json` | The two claims, tables, budget and pinned files in the draft. |
| `data-sources.json` | The registry for the local CSV. |
| `lab.py` | Reader, checker, formatter, negative controls and adapter wiring. |
| `second_reader.py` | The second reader: what a lab writes so that a second program reads the raw files. |
| `run_demo.py` | Runs all twelve phases into a folder you choose and prints one JSON envelope. |

## How to run

From the repository root, with the project's environment (`uv sync --locked --all-extras` once):

```sh
uv run --no-sync python examples/synthetic-widgets/run_demo.py --out demo-out/run-1 --json
```

Git ignores `demo-out/` at the repository root.

`--out` must name a folder that does not exist yet, or an empty one. Otherwise the run stops with
`out_not_empty` and exit code 5. A relative path is resolved against the working directory. The envelope is
indented when printed to a terminal, and on one line with `--json`. `--debug` adds the traceback of an internal
fault to the log line on stderr. The run needs no network, and everything it writes goes under `--out`.

The envelope is the one `bettong` commands print. It has `status`, `artifacts` (the publication files and the
kit's `manifest.json`, each with its SHA-256), `errors` and `data`:

- `data.verdicts`: the verdict of each unit, by claim.
- `data.audit`: the audit counts over all claims. `data.claims`: the same counts for each claim.
- `data.edition`: the promoted edition file and its status.
- `data.kit`: how many records the replay kit verified, how many were inconclusive, and whether every decided
  record was verified. A kit that is not fully replayed adds a `replay_inconclusive` error and exit code 3.

## What to look at in the folder

- `contract.json`: the sealed contract. `content_sha256` is its hash, and the ledger pins it at freeze.
- `second_reader.py`: the copy that the contract names, with its SHA-256.
- `ledger.jsonl`: one hash-chained event for the recorded example, then one per phase. The `attest_publication` event is the verifier's, and it is
  the only one written by the verifier's session.
- `data/`: the content store. `assets/` holds the packs of sealed evidence records, the audit and the manifests,
  addressed by digest. `state/` holds the run state that lets a later session resume.
- `publication/`: the promoted edition. Its file names are the slug, then the start of the claim digest. `*.json` is the manifest,
  `*-evidence.csv` holds one row per claim and unit, and `*-figure.svg` is the figure.
- `kit/`: the replay kit. `evidence/` holds the packs of records, one record per line, next to `audit.json`, `manifest.json`,
  `attestation.json` and `SHA256SUMS`. Anyone can check it offline with
  `uv run --no-sync bettong replay <kit folder>`. Check the verified and inconclusive counts: unavailable records
  remain inconclusive even when all decided records replay. Compare `claim_digest` and `status` in its data with
  the manifest in `publication/` to know that the kit is the published claim.

## Determinism

Two runs into two folders give the same claim digest, the same `*-evidence.csv` and the same `*-figure.svg`.
These depend only on the claim, so their bytes are fixed.

Everything that records the attestation differs between runs, by design:

- The attestation records the time the verifier signed it. The edition's `.json` cites its digest, and so do the
  attested and promoted manifests in `data/assets/`, `data/latest.json`, the state file, and
  `kit/attestation.json`, `kit/manifest.json` and `kit/SHA256SUMS`.
- The ledger records the time of every event, and each event's hash covers that time, so `ledger.jsonl` differs
  line by line. Events 12 and 13 also carry the digests of the timed attestation.

The kit's evidence records, audit and contract are the same in every run. The claim digest excludes the
attestation, which is why it stays the same. Two runs in the same second can match by chance, so compare runs
made a second or more apart.

## Code size and boundaries

The table counts nonblank Python lines excluding comments and docstrings. Imports, constants and closing
brackets count. For other files it counts every line. The draft pins the checker, second reader, golden file,
manual, text copy and worked example. A change to one of them requires a new draft with the corresponding hash.

| Item | Lines |
| --- | ---: |
| Lab adapters, controls and wiring | 140 |
| Independent reader | 41 |
| Contract | 198 |
| Registry | 15 |
| Worked example with both readings | 219 |
| Worked example raw rows, including header | 28 |
| Population and golden CSVs, including headers | 9 and 6 |
| Manual and text copy | 10 each |
| Demo orchestration and scripted roles | 183 |

## Four sessions in one process

The author, operator, falsifier and verifier run as four sessions of one Python process for this synthetic demo.
The falsifier reviews the selected contradiction and the verifier only attests the candidate. Each uses a separate
`Actor` and session id. An actual investigation must use independent agent sessions with the required separation
of duties; a function call in the operator's process does not establish that independence.
