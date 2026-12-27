# Bettong

> This branch develops 3.0.0.dev0. Production activation and release qualification are pending.
> The install instructions below refer to the published 2.0.0 release. Use isolated storage for each version.
> See [development checks](AGENTS.md#4-make-targets) and [logical trees](docs/TREES.md).


Bettong helps agents run data investigations with frozen rules, exact arithmetic and evidence that can be replayed
offline. It is a Python library, a command and a scaffold. A lab supplies its own data and adapters. This repository
contains only invented examples.

## Start here

Bettong needs Python 3.12. Pin an exact published version in the consumer repository and add the optional `solver`
extra when the investigation needs Z3.

```sh
uv add "bettong[solver]==2.0.0"
uv run --no-sync bettong capabilities
uv run --no-sync bettong init <slug> --into <repo>
```

The scaffold reuses shared files without overwriting them. Existing guides may still link to an older release.
Follow `BETTONG_AGENT.md` and the guides below. When the checkout has a remote, keep data roots outside Git or
in an ignored directory with no tracked descendants.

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

The guides and [widgets example](https://github.com/hypertrial/bettong/tree/v2.0.0/examples/synthetic-widgets)
are in the release repository. From a checkout of `v2.0.0`, run `make setup` and use a new or empty output directory.

```sh
uv run --no-sync python examples/synthetic-widgets/run_demo.py --out /tmp/bettong-demo --json
```

The example includes declared and lab claims, alternative readings and a contradiction for review. Its files and
results are invented.

## Guides

- [Adopt Bettong](https://github.com/hypertrial/bettong/blob/v2.0.0/docs/ADOPTION.md) for the full lab workflow.
- [Write a rule](https://github.com/hypertrial/bettong/blob/v2.0.0/docs/RULES.md) for tables, readings and verdicts.
- [Work the example](https://github.com/hypertrial/bettong/blob/v2.0.0/docs/EXAMPLE.md) for the independent author.
- [Review contradictions](https://github.com/hypertrial/bettong/blob/v2.0.0/docs/REVIEW.md) for findings and restricted material.
- [What escapes the checks](https://github.com/hypertrial/bettong/blob/v2.0.0/docs/LIMITS.md) for trust boundaries and practical limits.
- [Move from 1.x](https://github.com/hypertrial/bettong/blob/v2.0.0/docs/MIGRATION.md) for compatibility and migration decisions.
- [Architecture](https://github.com/hypertrial/bettong/blob/v2.0.0/docs/ARCHITECTURE.md),
  [API](https://github.com/hypertrial/bettong/blob/v2.0.0/docs/API.md) and
  [agent instructions](https://github.com/hypertrial/bettong/blob/v2.0.0/AGENTS.md) for details.
