# Bettong

> Version 4.0.0 targets one Python 3.12 wheel for Apple Silicon Macs.
> The deployment target is macOS 27.0. Testing used macOS 27.3 only. macOS 27.0 itself was not tested.
> This version has no Linux wheel or source distribution.
> Use only verified distributions. Keep older investigations in their original isolated environments.
> See [development checks](AGENTS.md#4-make-targets) [logical trees](docs/TREES.md) and [private report evidence](docs/API.md#private-report-evidence).


Bettong helps agents run data investigations with frozen rules, exact arithmetic and evidence that can be replayed
offline. It is a Python library, a command and a scaffold. A lab supplies its own data and adapters. This repository
contains only invented examples.

## Choose a comparison

Use [group reconciliation](docs/CLI.md#reconcile-groups)
to check exact sums, counts, means or extrema against a second file. In 4.1 development builds,
start with `bettong capabilities --task start`. On v4.0.0, run
`bettong capabilities --task reconciliation` for the installed guide.

For an ordered search across every candidate at a timestamp, use
[`population_run.run_search`](docs/API.md#commit-an-ordered-population-search).
It accepts up to 65,536 occurrences per minute in each table. Preserve empty
candidate fields in the original TSV. A row with any empty measurement
remains in the frame and cannot match. A blank target measurement is invalid.
Keep duplicates and all ties. Splitting a group into smaller comparisons and
taking the first match can give a false uniqueness result.

Use the bounded report interface for a small panel with a separate proof of
the signed differences. Its token rules and 1,024 limit apply to that interface.
A population search alone does not establish a proof of raw source extraction.

## Start here

Bettong needs Python 3.12. After publication, pin an exact published version in the consumer repository and add the optional `solver`
extra when the investigation needs Z3.

```sh
uv add "bettong[solver]==4.0.0"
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

The guides and [widgets example](https://github.com/hypertrial/bettong/tree/v4.0.0/examples/synthetic-widgets)
are in the release repository. From a checkout of `v4.0.0`, run `make setup` and use a new or empty output directory.

```sh
uv run --no-sync python examples/synthetic-widgets/run_demo.py --out /tmp/bettong-demo --json
```

The example includes declared and lab claims, alternative readings and a contradiction for review. Its files and
results are invented.

## Guides

- [Adopt Bettong](https://github.com/hypertrial/bettong/blob/v4.0.0/docs/ADOPTION.md) for the full lab workflow.
- [Write a rule](https://github.com/hypertrial/bettong/blob/v4.0.0/docs/RULES.md) for tables, readings and verdicts.
- [Work the example](https://github.com/hypertrial/bettong/blob/v4.0.0/docs/EXAMPLE.md) for the independent author.
- [Review contradictions](https://github.com/hypertrial/bettong/blob/v4.0.0/docs/REVIEW.md) for findings and restricted material.
- [What escapes the checks](https://github.com/hypertrial/bettong/blob/v4.0.0/docs/LIMITS.md) for trust boundaries and practical limits.
- [Move from 1.x](https://github.com/hypertrial/bettong/blob/v4.0.0/docs/MIGRATION.md) for compatibility and migration decisions.
- [Architecture](https://github.com/hypertrial/bettong/blob/v4.0.0/docs/ARCHITECTURE.md),
  [API](https://github.com/hypertrial/bettong/blob/v4.0.0/docs/API.md) and
  [agent instructions](https://github.com/hypertrial/bettong/blob/v4.0.0/AGENTS.md) for details.
