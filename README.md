# Bettong

Bettong helps agents run data investigations with frozen rules, exact arithmetic and evidence that can be replayed
offline. It is a Python library, a command and a scaffold. A lab supplies its own data and adapters. This repository
contains only invented examples.

## Start here

Bettong needs Python 3.12. Pin an exact published version in the consumer repository and add the optional `solver`
extra when the investigation needs Z3.

```sh
uv add "bettong[solver]==<version>"
uv run --no-sync bettong capabilities
uv run --no-sync bettong init <slug> --into <repo>
```

The scaffold does not overwrite files. Follow its `BETTONG_AGENT.md`, then use the guides below. Keep data roots
outside Git or in an ignored directory with no tracked descendants when a checkout has a remote.

## The pipeline

1. Gather the documents and register the sources.
2. Write a contract and the lab reader.
3. Write an independent second reader.
4. Have a separate author work the example from the documents.
5. Freeze the contract before inspecting outcomes.
6. Fetch the sources and check the population.
7. Compare readers, decide claims and build the audit.
8. Qualify the investigation and independently review contradictions.
9. Build a candidate, independently attest it and promote it.
10. Export and verify a replay kit, then compare its digest with the edition.

## Try the synthetic example

After `make setup`, run the invented widgets investigation into a new or empty directory.

```sh
uv run --no-sync python examples/synthetic-widgets/run_demo.py --out /tmp/bettong-demo --json
```

The example includes declared and lab claims, alternative readings and a contradiction for review. Its files and
results are invented.

## Guides

- [Adopt Bettong](docs/ADOPTION.md) for the full lab workflow.
- [Write a rule](docs/RULES.md) for tables, readings and verdicts.
- [Work the example](docs/EXAMPLE.md) for the independent author.
- [Review contradictions](docs/REVIEW.md) for findings and restricted material.
- [What escapes the checks](docs/LIMITS.md) for trust boundaries and practical limits.
- [Move from 1.x](docs/MIGRATION.md) for compatibility and migration decisions.
- [Architecture](docs/ARCHITECTURE.md), [API](docs/API.md) and [agent instructions](AGENTS.md) for details.
