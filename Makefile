# Hypertrial Make v0.1.0: https://github.com/hypertrial/standards/blob/v0.1.0/standards/make.md

.DEFAULT_GOAL := help
.PHONY: help setup build test test-dev test-engine test-rust lint format format-check typecheck check smoke demo verify lean ci clean _check _verify

PY_SOURCES := src tests scripts hatch_build.py $(wildcard examples)
RUN := uv run --no-sync
VERIFY_WORKERS ?= 4
TEST_ARGS ?= tests

help: ## Lists targets with prerequisites and side effects; needs no setup
	@awk -F' ## ' '/^[a-zA-Z_-]+:.*## / { split($$1, h, ":"); p = h[2]; sub(/^ +/, "", p); if (p == "") p = "-"; printf "%-14s %-34s %s\n", h[1], p, $$2 }' $(MAKEFILE_LIST)

setup: ## uv sync --locked --all-extras; creates or updates .venv/
	uv sync --locked --all-extras

build: setup ## Wheel into dist/ via python -m build --no-isolation
	$(RUN) python -m build --wheel --no-isolation

test: setup ## Fresh routine suite with bounded workers
	$(RUN) python scripts/verification_runner.py --tier routine --workers $(VERIFY_WORKERS)

test-dev: setup ## Focused pytest; set TEST_ARGS to paths or node IDs
	$(RUN) pytest $(TEST_ARGS)

test-engine: ## Checks formatting, Clippy and the locked native engine tests
	cargo fmt --manifest-path engine/Cargo.toml --check
	cargo clippy --locked --manifest-path engine/Cargo.toml --all-targets -- -D warnings
	cargo test --locked --manifest-path engine/Cargo.toml

test-rust: test-engine ## Also runs all isolated feasibility prototype suites
	cargo test --manifest-path step0/Cargo.toml
	cargo test --manifest-path step0b/Cargo.toml
	cargo test --manifest-path step0c/Cargo.toml

lint: setup ## ruff check; no fixes
	$(RUN) ruff check $(PY_SOURCES)

format: setup ## ruff format; rewrites source files
	$(RUN) ruff format $(PY_SOURCES)

format-check: setup ## ruff format --check; no writes, fails on any difference
	$(RUN) ruff format --check $(PY_SOURCES)

typecheck: setup ## mypy src; writes .mypy_cache/
	$(RUN) mypy src

check: ## Fresh format-check, lint, typecheck and routine tests
	python3 scripts/verified.py check --direct

_check: format-check lint typecheck test

smoke: setup ## Scaffolds a repo in a new temp dir and checks it; leaves the dir there
	@set -e; dir=$$(mktemp -d); mkdir "$$dir/repo" "$$dir/data"; \
	$(RUN) bettong init sample-audit --into "$$dir/repo" --json; \
	$(RUN) bettong check --repo "$$dir/repo" --data-dir "$$dir/data" --json

demo: setup ## Runs the synthetic example in a new temp dir; leaves the dir there
	@$(RUN) python examples/synthetic-widgets/run_demo.py --out "$$(mktemp -d)" --json

verify: ## Fresh full suite, build, smoke and demo
	python3 scripts/verified.py verify --direct

_verify: format-check lint typecheck test-engine build smoke demo
	$(RUN) python scripts/verification_runner.py --tier full --workers $(VERIFY_WORKERS)

lean: setup ## Builds and proves the Lean checker, then compares it with linear.py; needs Lean
	cd lean && lake build
	BETTONG_LEAN_REQUIRED=1 $(RUN) pytest -q tests/test_lean_checker.py tests/test_report_proof.py tests/test_lean_conclusions.py

ci: verify ## Same as verify

clean: ## Removes build/, dist/, *.egg-info and cache dirs; keeps .venv and source
	rm -rf build dist *.egg-info .pytest_cache .mypy_cache .ruff_cache
	find src tests $(wildcard examples) -name __pycache__ -type d -prune -exec rm -rf {} +
