# Bettong

Agent-operated harness for frozen, exact, replayable data investigations.

## What Bettong is

Bettong is a Python library, a `bettong` command and a scaffold. Together they give an AI agent one method for
checking whether published statistics agree with the records they summarise. It provides:

- canonical JSON, SHA-256 digests and sealed evidence records that can be replayed offline;
- exact rational arithmetic, so no verdict is derived from floats;
- contracts that are hash-pinned before any outcome is inspected;
- a content-addressed store, bounded HTTPS fetches with a host allowlist, and policy read from committed config;
- a phase pipeline with gates, a hash-chained ledger, verifier attestation and replay kits;
- one JSON envelope and a fixed set of exit codes from every command.

Bettong holds no investigation. A lab supplies the domain adapters: a reader, a checker for the claims that are
not declared as rules, a second reader of the raw files, and optionally a re-decider. The lab keeps its data, contracts and publications in its own repository,
and pins `bettong==<version>`.

## What Bettong is not

- It is not a dataset, a list of sources, or a result.
- It is not a user interface, a hosted service, a server or a cloud orchestrator.
- It is not a domain parser, a statistics framework or a set of domain theorems.
- It is not a human workflow. No command prompts, reads stdin, or waits for an approval.

## The rule: no real investigations here

This repository holds no real dataset, source URL, domain, lab or agency name, empirical claim, publication or
website. The only example is synthetic. Tests use synthetic data and localhost only. Do not add any of these, in
code, tests, docs or examples. `AGENTS.md` lists the rules in full.

## Install

Bettong needs Python 3.12. Pin an exact version from PyPI in the consumer repository:

```sh
uv add "bettong==<version>"
```

Versions before 1.1.1 are not on PyPI. For those, pin the git tag:
`uv add "bettong @ git+https://github.com/hypertrial/bettong@v1.1.0"`.
To build a wheel from a checkout, run `make setup` and then `make build`. The optional `solver` extra adds
z3-solver, which the `run_solver` function needs.

## Start here

Check the install. This prints one envelope with the commands, their flags and exit codes, the modules, the
schemas, the verdicts and the modes:

```sh
uv run --no-sync bettong capabilities
```

Scaffold a new investigation into a consumer repository:

```sh
uv run --no-sync bettong init <slug> --into <repo>
```

The command writes the investigation's files and never overwrites one. Files that every investigation shares are
reused when they are already there and valid. On any other collision it exits with code 5 and lists the files. It
reports the next action: pin the Bettong version, include `bettong.mk`, implement the reader stub, state the claim's
rules from your documents, and have another session work an example before the freeze.
The data root is read from the environment variable `<MODULE>_DATA_DIR`, where `<MODULE>` is the slug in upper case
with hyphens replaced by underscores. `--data-env` names another one.

Other commands are `doctor`, `check`, `validate` and `replay`. Each prints one envelope on stdout and writes one
log line on stderr. `docs/API.md` describes the envelope and the exit codes.

## Synthetic example

`examples/synthetic-widgets` runs the whole pipeline offline on invented widgets. It needs `make setup` first, and
`--out` must name a new or empty folder:

```sh
uv run --no-sync python examples/synthetic-widgets/run_demo.py --out demo-out/run-1 --json
```

The example checks two claims over the same three units. The envelope reports six verdicts, one for each pair of
claim and unit: one unit is SAT for one claim and UNSAT for the other. It also reports the audit counts, in total
and per claim, the promoted edition and the replay kit. The example makes no claim about the world. Its README explains each file.

## Read next

- [docs/ADOPTION.md](https://github.com/hypertrial/bettong/blob/main/docs/ADOPTION.md): for a lab's agent. Pin, init, wire the adapters, freeze, verify, promote.
- [docs/EXAMPLE.md](https://github.com/hypertrial/bettong/blob/main/docs/EXAMPLE.md): for the session that states a
  contract's rule again and works its example, without having seen the contract.
- [docs/ARCHITECTURE.md](https://github.com/hypertrial/bettong/blob/main/docs/ARCHITECTURE.md): the line between Bettong and a lab, the pipeline and the trust model.
- [docs/RULES.md](https://github.com/hypertrial/bettong/blob/main/docs/RULES.md): how to write a rule, and what an UNKNOWN means.
- [docs/API.md](https://github.com/hypertrial/bettong/blob/main/docs/API.md): every public name, with its signature, errors and side effects.
- [AGENTS.md](https://github.com/hypertrial/bettong/blob/main/AGENTS.md): the manual for agents who change this repository.
