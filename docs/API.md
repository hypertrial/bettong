# Bettong API reference

Use `import bettong`. The [migration guide](MIGRATION.md) maps former top-level
functions to the 3.0 namespaces. Start with `bettong.Run.open`, `bettong.Actor`
and `bettong.Adapters`. Use `bettong.pipeline` for the guarded phases,
`bettong.cli` for the lab command and `bettong.testing` for synthetic cases.
Each entry gives the signature, what the name does, what it returns, the errors it raises with their codes, and
its side effects. The docstring of each name has the full contract; this file summarises it. The signatures
match `inspect.signature`, with module prefixes removed from the annotations.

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

## Reading results

- Errors are `BettongError` subclasses with `code`, `message`, `next_action` and `retryable`. Codes are stable
  lower_snake_case strings. Read the code, not the message.
- Exit codes of the CLI: `0` ok; `1` internal (an unexpected exception, or a plain `BettongError`); `2`
  validation_failed, including usage errors; `3` blocked; `4` policy_denied; `5` precondition_failed.
- When one command reports several errors, the exit code is the first of `2`, `5`, `3`, `4` that one of them
  carries, otherwise `1`.
- Gates and replays report outcomes as values, not as errors: `GateResult` (from `can_promote` and `qualify`)
  lists each failure, and `ReplayResult` with status `inconclusive` asserts no claim.
- The CLI prints one JSON envelope on stdout: `status` (`ok` or `error`), `command`, `bettong_version`,
  `artifacts` (each with `name`, `path`, `sha256`), `errors` (each with `code`, `message`, `next_action`,
  `retryable`) and `data`. It is one line, unless stdout is a terminal and `--json` is absent, which indents it.
- Successful `example --print` writes plain text unless given `--json`. Errors still use the envelope.
  Each command also writes one JSON line on stderr:
  `{"at", "level", "event": "command_finished", "command", "exit_code", "codes"}`. With `--debug`, an
  unexpected error adds `traceback` to that line.
- A usage error has command `usage`, code `usage_invalid` and exit code `2`. `--help` prints argparse's help on
  stdout and exits `0`.
- An unexpected exception becomes code `internal` with its type name only. Its text is never printed.

## bettong

### `__version__`

The package version, `"4.1.0"`. It matches the version in `pyproject.toml`.

## bettong.errors

### `BettongError`

```python
BettongError(message: str, *, code: str | None = None, next_action: str = '', retryable: bool = False) -> None
```

Base class of every error Bettong raises. `exit_code` is the CLI exit status for the class. `to_dict()` returns
`code`, `message`, `next_action` and `retryable`. When `code` is None the class default applies.
For an adapter failure, the Python exception retains the lab's advice. Its `to_dict()` and the ledger use
generic text and advice. The public CLI may add an exception type, source line and input locations.

### `ValidationError`

```python
ValidationError(message: str, *, code: str | None = None, next_action: str = '', retryable: bool = False) -> None
```

Data is malformed, inconsistent or fails an integrity check. Default code `validation_failed`, exit code `2`.

### `BlockedError`

```python
BlockedError(message: str, *, code: str | None = None, next_action: str = '', retryable: bool = False) -> None
```

Work cannot proceed because of an external or concurrent condition. Default code `blocked`, exit code `3`. The
work is resumable, so the error is not a crash.

### `PolicyDeniedError`

```python
PolicyDeniedError(message: str, *, code: str | None = None, next_action: str = '', retryable: bool = False) -> None
```

The contract policy, the role or the separation of duties forbids the action. Default code `policy_denied`,
exit code `4`.

### `PreconditionError`

```python
PreconditionError(message: str, *, code: str | None = None, next_action: str = '', retryable: bool = False) -> None
```

Something the action needs is missing or has drifted: a binary, a file, a data root or a golden file. Default
code `precondition_failed`, exit code `5`.

## bettong.canonical

### `canonical_json_bytes`

```python
canonical_json_bytes(payload: Any) -> bytes
```

Returns the canonical UTF-8 JSON of payload: sorted keys, compact separators, no ASCII escaping. Raises
`ValidationError` `not_canonical` for NaN, Infinity, non-JSON types, non-string keys, lone surrogates, cycles
and nesting too deep to encode. No side effects.

### `sha256_hex`

```python
sha256_hex(data: bytes) -> str
```

Returns the lowercase hex SHA-256 of data. No errors, no side effects.

### `seal_record`

```python
seal_record(record: Mapping[str, Any]) -> dict[str, Any]
```

Returns a shallow copy of record whose `digest` is the SHA-256 of the canonical JSON of every other field. An
existing `digest` is replaced. Raises `ValidationError` `not_canonical`. The argument is not changed.

### `verify_seal`

```python
verify_seal(record: Mapping[str, Any]) -> bool
```

Returns True when `digest` matches the other fields, and False when it is missing or wrong. Raises
`ValidationError` `not_canonical` when the record has no canonical form. No side effects.

## bettong.exact

### `parse_rational`

```python
parse_rational(value: str | int) -> Fraction
```

Returns the exact value of an int, or of a string such as `"-3"`, `"3/4"` or `"0.25"`. Raises `ValidationError`
`invalid_rational` for floats, booleans, exponents, whitespace, a leading `+`, a zero denominator and text over
1000 characters. No side effects.

### `scale_to_integers`

```python
scale_to_integers(values: Sequence[Fraction]) -> tuple[int, list[int]]
```

Returns the least common denominator of values, and each value multiplied by it as an integer. An empty sequence
gives `(1, [])`. Raises `ValidationError` `invalid_rational` for an item that is not a Fraction or an int. No side
effects.

## bettong.contracts

### `load_contract`

```python
load_contract(path: Path) -> dict[str, Any]
```

Reads a `bettong.contract/4` file, validates it and returns it. Raises `PreconditionError` `file_missing` or
`file_unreadable`; `ValidationError` `invalid_json`; and the codes of `validate_contract`, such as
`contract_invalid`, `rules_invalid`, `citation_not_found`, `contract_drift` and `contract_unsealed`. `documents`
lists the manuals the rule comes from: `{"id", "title", "file", "sha256", "text", "text_sha256", "from", "to"}`, with
`open_because` when `from` or `to` is null; `file` and `text`, a plain text copy, lie beside the contract. Every
reading and every `lab` claim then `cites` at least one `{"document", "quote", "place"}`, a quote of at least 5 words
as they stand in the copy. A claim says `undated_because`, or its tables name `date_field`, a text field, or say
`undated_because` themselves. Compare each complete date cell with that field's `missing` codes first. Parse
`YYYY-MM-DD` or `YYYYMMDD` at the start of other cells. A time after a space or `T` is valid. An extra digit
immediately after the day makes it unreadable. If any required date is missing or unreadable, an available
pair gets `UNKNOWN` with `no_date`. An unavailable one remains `UNAVAILABLE`. All row dates must lie within
each applicable period, including its endpoints. When all dates are readable and no period covers them,
`rule_not_effective` identifies the pack and positions before any decision in it.

`example` is `{"file", "sha256"}` of the worked example, beside the contract. Only an
exploratory contract may have no documents (`[]`) and `example` `{"none_because": "why"}`; `freeze_contract` turns an
exploratory contract into a frozen one, which may not. Loading reads none of these files. `tables` and `claims` declare what a
source holds and what is checked, and have the shapes of the `rules` schema. A claim with `check` `lab` lists in
`fields` the `table.field` references it uses, each once, at least one of them a number field of a reported table.
The tables of a claim follow from its fields, or, for a `linear` claim, which gives no `fields`, from its readings.
A record table may give `tested_by`, a claim id (see `docs/RULES.md`); a link that does not hold up is
`tested_by_not_record`, `tested_by_claim`, `tested_by_self`, `tested_by_reported`, `tested_by_fields`,
`tested_by_filtered`, `tested_by_unpinned` or `tested_by_unsupported`. The named claim may be `lab`: the rows summed then
hold exactly the numbers that the study's checker tested, the published total relates to their sum as the total claim's
own relation and tolerance say, it rests on `lab` verdicts, and the Lean checker covers only the total claim's arithmetic.
An unknown field, a repeated claim id and a table that no claim uses are `rules_invalid`. So is a rule over a cap: 16
readings in a claim, 100 terms in a reading, 8 factors in a term, 8 key columns in a table, 200 characters in a number
written in a rule, 1024 bits (about 300 digits) for the common denominator of the numbers written in one reading, and
1 MiB of canonical JSON for the tables and claims together. A unit is `UNKNOWN`, `problem_too_large`, when a sum, or
the common denominator of its numbers with their longest numerator, takes more than 3300 bits, or when the passes over
rows times those bits come to more than 150 million. A text with more than 640 digits, written out or as a value, is
not a number, whatever the interpreter's digit limit. Unless its mode is exploratory, a contract whose
`regression.expected` misses one of its claims is `contract_invalid`. `regression.expected` is
`{claim_id: {unit_ref: verdict}}`, with at least one unit for each claim it names, and more than 10,000 pairs in all
are `golden_too_large`. `publication.csv_columns` without
`unit_ref`, or without `claim_id` when there are several claims, or with a `reported.` column that is not
`reported.<table>.<field>` of a reported field that some claim uses, is `contract_invalid`. In the published CSV, a
`reported.` or `recomputed.` column that the row's claim does not use holds `not used`, as does a `reported.` column that
no record has. `unavailable` means that there is no value: the source's text is missing or unreadable, or the published
row is missing or repeated. No side effects.

`lab` claims require `checker_files`: a nonempty list of `{path, sha256}` entries relative to the folder holding
the top-level package or module of the checker class. Include the checker, package initializers and loaded helpers.
Lab freeze and `bettong check --checker MODULE:ATTRIBUTE` check these files; phases that run the checker check
them before and after execution. Missing or changed files give `checker_changed`; a loaded module of its package
that is not listed gives `checker_file_unlisted`. Arguments, environment, interpreter, external packages and
in-memory changes are not pinned.

`second_reader` names another program that reads the raw files again (see `compare_readers`):
`{"command": [...], "files": [{"path", "sha256"}], "timeout_seconds": N}`. A path is relative, to the folder of the
contract's file; an argument of `command` that is a listed path stands for that file. Either the first word is a
listed file, or it is an interpreter or program (an absolute path or a name on `PATH`) and the second word is a listed
file, with nothing between them, so no option. No word after that file is an absolute path or holds `..`
(`contract_invalid`). A listed first word needs the executable bit. For an unlisted first word, Bettong checks
the executable's bytes before and after a successful run. Two virtual environments using the same Python binary
have the same executable digest. That digest does not cover their installed packages, what a listed program
loads or runs, or the interpreter named by its first line. An exploratory contract may say `{"none_because": "why"}` instead; in another mode that is
`contract_invalid`, and `freeze_contract` turns an exploratory contract into a frozen one.

`solver.independent` has `engine` `none` or `lean`, `command`, `timeout_seconds` and, with a command, the required
`command_sha256`: the SHA-256 of the file that the command's first word leads to. A phase resolves that word to an
absolute path and hashes the file before it first starts it, starts that path, and hashes it again before the phase
passes (`command_changed`). Name the checker itself: with an interpreter as the first
word, the hash is the interpreter's and says nothing of the script.

### `contract_content_sha256`

```python
contract_content_sha256(contract: Mapping[str, Any]) -> str
```

Returns the SHA-256 of the canonical JSON of contract without its top-level `content_sha256`. Raises
`ValidationError` `not_canonical`. No side effects.

### `rules_digest`

```python
rules_digest(contract: Mapping[str, Any]) -> str
```

Returns the SHA-256 of the canonical JSON of the contract's `tables`, `claims` and `documents`: the rule that a worked
example states again, and what its record in the ledger names. Raises `ValidationError` `not_canonical`. No side
effects.

### `load_registry`

```python
load_registry(path: Path) -> dict[str, Any]
```

Reads a data-sources registry, validates it and returns it. Raises `PreconditionError` `file_missing` or
`file_unreadable`; `ValidationError` `invalid_json`, `schema_invalid` or `registry_invalid`. No side effects.

### `validate_registry`

```python
validate_registry(registry: Mapping[str, Any]) -> None
```

Checks the registry against its schema and requires unique source ids. Raises `ValidationError` `schema_invalid`
or `registry_invalid`. No side effects.

## bettong.policy

### `Policy`

```python
Policy(
    allowed_hosts: tuple[str, ...],
    max_total_bytes: int,
    max_objects: int,
    max_runtime_seconds: int,
    max_solver_calls: int,
    publish_enabled: bool,
    requires_verifier_attestation: bool,
    allowed_external_binaries: tuple[str, ...],
) -> None
```

What an investigation may contact, spend, run and publish. A budget of `0` means none is allowed. The policy is
frozen and comes only from a contract.

```python
Policy.from_contract(contract: Mapping[str, Any]) -> Self
Policy.allows_host(self, host: str) -> bool
```

`from_contract` returns the policy the contract declares; its external binaries are the first words of the
independent command and of the second reader's command. It raises whatever `validate_contract` raises. `allows_host` is True for an exact host, or a
strict subdomain of a `*.suffix` entry. Case is ignored. IP literals, empty labels, trailing dots and non-ASCII
names never match. No side effects.

### `Usage`

```python
Usage(total_bytes: int = 0, objects: int = 0, runtime_seconds: int = 0, solver_calls: int = 0) -> None
Usage.charge(self, policy: Policy, **amounts: int) -> None
Usage.to_dict(self) -> dict[str, int]
Usage.from_dict(counters: Mapping[str, int]) -> Self
```

Running totals spent against a policy's budgets. `charge` raises `PolicyDeniedError` `budget_exceeded` before it
records anything, and `ValidationError` `invalid_usage` for unknown names or values that are not non-negative
integers. `from_dict` raises `ValidationError` `invalid_usage` unless every counter is present and no other key
is. `charge` changes the object. The class is not thread-safe.

### `GateResult`

```python
GateResult(passed: bool, failures: tuple[dict[str, str], ...]) -> None
```

The outcome of a gate. Each failure is a dict with `code` and `next_action`.

### `can_promote`

```python
can_promote(
    contract: Mapping[str, Any],
    audit: Mapping[str, Any],
    regression_results: Mapping[str, Any],
    attestation: Mapping[str, Any] | None,
    policy: Policy,
    *,
    evidence: Iterable[Sequence[Mapping[str, Any]]],
) -> GateResult
```

The last gate before publishing. `regression_results` is `{"golden": [...], "controls": [...]}`. `evidence` gives the
packs that `audit.packs` lists (see `bettong.audit`), and every count is taken from them. It collects every
failed gate and never raises for one. What stops the reading of the packs without judging them is raised, not
collected: `object_corrupt`, and any error from iterating `evidence` that is no `ValidationError`, such as a missing
pack or a spent budget. Codes include `publish_disabled`, `exploratory_not_promotable`,
`claim_coverage_below_minimum`, `missing_units`, `blocked_units`, `inconclusive_overrun`, `golden_regression`,
`negative_control_failed`, `attestation_missing`, `not_verifier`, `attestation_incomplete` and `contract_mismatch`.
Contradictory units never fail a gate, with one exception: a `SAT` total is blocked (`join_contradicted`) when a
unit it sums is contradictory. It does not check the ledger, the session separation or the budgets;
`promote_publication` does. No side effects.

Coverage is held by each claim on its own: the counts for a claim must have at least one decided unit and
meet `promotion.min_coverage`, so one claim never makes up for another. A golden entry holds `claim_id` and
`unit_ref`, and a control holds `claim_id`. The golden cases must be exactly the pairs of `regression.expected`.

## bettong.store

### `Store`

```python
Store(root: Path, *, max_total_bytes: int | None = None, readonly: bool = False) -> None
```

A content-addressed data root with `raw/`, `cache/`, `assets/`, `scratch/` and two pointer files. It is a context manager. A
writer holds an advisory lock on `root/.lock` until `close()`. A reader takes no lock and creates nothing. The
constructor requires an absolute path that is not a symlink. Raises `PreconditionError` `data_root_not_absolute`,
`data_root_unsafe`, `data_root_missing` (for a reader), `platform_unsupported` or `write_failed`, and
`BlockedError` `store_locked` (retryable). A writer creates the folders, takes the lock and deletes temporary
files that a crashed writer left, and everything in `scratch/`. The class is not thread-safe.

```python
Store.close(self) -> None
Store.require_writer(self) -> None
Store.ingest_file(self, path: Path, *, max_bytes: int | None = None) -> str
Store.ingest_stream(self, chunks: Iterable[bytes], *, max_bytes: int | None = None) -> tuple[str, int]
Store.raw_path(self, sha256: str) -> Path
Store.put_asset(self, payload: Any) -> str
Store.get_asset(self, digest: str) -> Any
Store.check_asset(self, digest: str) -> None
Store.put_asset_bytes(self, data: bytes | Iterable[bytes]) -> str
Store.get_asset_bytes(self, digest: str) -> bytes
Store.put_pack(self, lines: Iterable[bytes]) -> str
Store.get_pack_bytes(self, digest: str) -> bytes
Store.get_pack(self, digest: str) -> list[Any]
Store.sorted_lines(self, items: Iterable[tuple[bytes, bytes]]) -> Iterator[tuple[bytes, bytes]]
Store.set_pointer(
    self,
    name: Literal['latest', 'candidate', 'stream_latest'],
    digest: str,
    validate: Callable[[Any], bool | None],
) -> None
Store.get_pointer(self, name: Literal['latest', 'candidate', 'stream_latest']) -> str | None
```

- `close` releases the lock. It is safe to call twice. Reads still work afterwards.
- `require_writer` raises `PolicyDeniedError` `store_readonly` or `PreconditionError` `store_closed`.
- `ingest_file` copies a regular file into `raw/` and returns its SHA-256. Raises `PreconditionError`
  `file_missing` or `file_unreadable`, `PolicyDeniedError` `object_too_large` past `max_bytes`, and the write errors
  below.
- `ingest_stream` copies the chunks into `raw/` and returns `(sha256, size)`. Both caps are checked before each
  chunk. Raises `PolicyDeniedError` `object_too_large` or `store_cap_exceeded`. Errors raised by the chunks pass
  through.
- `raw_path` returns the path of a raw object after re-hashing it. Raises `PreconditionError` `object_missing` and
  `ValidationError` `object_corrupt`.
- `put_asset` stores a JSON payload as canonical JSON and returns its digest. Raises `ValidationError`
  `not_canonical`.
- `get_asset` returns the JSON asset with that digest. Raises `PreconditionError` `object_missing` and
  `ValidationError` `object_corrupt` or `invalid_json`.
- `check_asset` hashes that asset a piece at a time, without loading it. Raises `PreconditionError` `object_missing`
  or `file_unreadable`, and `ValidationError` `object_corrupt`.
- `put_asset_bytes` and `get_asset_bytes` do the same for zip assets, with bytes in and out. `put_asset_bytes`
  also takes the bytes in pieces.
- `put_pack` stores a pack, `assets/<digest>.jsonl`: the lines, each the canonical JSON of one value, each followed
  by a newline. The caller makes the lines canonical. Raises `ValidationError` `pack_invalid` for no lines, an empty
  line or a line with a line break, and `PolicyDeniedError` `object_too_large` past `MAX_PACK_BYTES` (1 GiB).
- `get_pack_bytes` returns the bytes of a pack, after hashing them. It parses nothing. Raises as `get_pack` does
  for a missing, damaged or too large file.
- `get_pack` hashes the whole pack, then parses it and returns one value per line. Raises `PreconditionError`
  `object_missing`, `PolicyDeniedError` `object_too_large` for a file over `MAX_PACK_BYTES`, which is not read, and
  `ValidationError` `object_corrupt`, `invalid_json` or `not_canonical`. An empty line, a missing last newline and a
  line that is not canonical JSON are `object_corrupt`.
- `sorted_lines` yields `(key, line)` items ordered by key, then line, as bytes, and keeps equal items. It holds at
  most `MAX_HELD` items (200,000) or `MAX_HELD_BYTES` (128 MiB of keys and lines) and writes the rest to sorted runs
  in `scratch/`, merging at most `MAX_MERGE` (64) at once. Runs count against `max_total_bytes` and are removed when
  the iterator ends, is closed or fails. It needs a writer. A run is hashed as it is merged, so the caller must
  exhaust the iterator before it trusts anything that came from it. It raises only when iterated: `object_corrupt`
  for a changed run and the write errors below. Errors raised by the items pass through.
- `set_pointer` points `latest`, `candidate` or the private `stream_latest` at an asset after `validate` accepts it. The swap is atomic. A
  failure leaves the old pointer in place. Raises `ValidationError` `invalid_pointer` or `pointer_refused`.
- `get_pointer` returns the digest a pointer names, or None. Raises `ValidationError` `invalid_pointer`,
  `pointer_corrupt` or `invalid_json`.

A writer checks the resolved data root before creating it. For each enclosing Git checkout with a remote, the
directory must be ignored and have no tracked descendants. The same check covers a kit destination and the demo
run directory. An exposed path gives `data_in_repository`. A failed Git inspection gives `git_check_failed`.
A read-only Store can inspect an existing root. A private destination still needs mode 0700 outside Git.
For an absent destination, a positive preliminary ignore check can require briefly creating empty directories
to check directory-only exclusions and negations. These are removed before proceeding. Keep the checkout
configuration stable during use.

Every write raises `PolicyDeniedError` `store_readonly` on a read-only store, `PreconditionError` `store_closed`
after `close()`, `PreconditionError` `write_failed` when the disk refuses, and `PolicyDeniedError`
`store_cap_exceeded` before the store would pass `max_total_bytes`.

### `sort_key`

```python
sort_key(*parts: str) -> bytes
```

A key for `sorted_lines`: the bytes sort as the tuple of `parts` does, text by code points. No part can imitate a
boundary between parts.

## bettong.fetch

### `fetch_url`

```python
fetch_url(
    url: str,
    policy: Policy,
    store: Store,
    accept: str | None = None,
    *,
    usage: Usage | None = None,
    credentials: Callable[[str], Mapping[str, str]] | None = None,
    timeout: float = 30,
    transport: Callable[[str, Mapping[str, str], float], Response] | None = None,
) -> FetchResult
```

Downloads url into the store over HTTPS and returns a `FetchResult`. Each request and each redirect is checked
against the policy before it is made. `usage` holds the running totals, and a fresh one is used when it is None.
`credentials(host)` headers go only to the original host. `transport` replaces the built-in client.

Raises `PolicyDeniedError` before a request: `url_invalid`, `url_not_https`, `url_userinfo`, `port_not_allowed`,
`host_not_allowed` or `budget_exceeded`. It also raises these during the body: `budget_exceeded`,
`object_too_large` or `store_cap_exceeded`. Raises `BlockedError` `redirect_limit` after five redirects, and
`fetch_failed`, which is retryable for transport errors, short bodies, 429 and 5xx responses. Store errors pass
through. The `final_url` keeps its query, which can hold a secret, so strip it before it is written anywhere.

Side effects: network requests. One stored object on success. `usage` is charged one object per call and every
body byte received, including by calls that then fail. The caller charges `runtime_seconds`.

### `ingest_bytes`

```python
ingest_bytes(data: bytes, store: Store) -> str
```

Stores data as one raw object and returns its SHA-256. The caps and errors of `Store.ingest_stream` apply. The
store must be open for writing. Side effect: may add one raw object.

### `FetchResult`

```python
FetchResult(sha256: str, size: int, final_url: str, etag: str | None) -> None
```

A stored download, as returned by `fetch_url`.

### `Response`

```python
Response.read(self, n: int, /) -> bytes
Response.close(self) -> None
```

The protocol that a transport returns. It has `status: int` and `headers: Mapping[str, str]`, plus the two methods
above. `read` returns up to `n` bytes, or `b""` at the end. A transport is a callable that takes
`(url, headers, timeout)` and returns a `Response`. It must return redirects unfollowed.

## bettong.solver

### `Verdict`

A `StrEnum` with the members `SAT`, `UNSAT`, `UNKNOWN`, `TIMEOUT`, `ERROR` and `UNAVAILABLE`. `SAT` means the
published values are compatible with the records, and `UNSAT` means they contradict them. The other four decide
nothing and are never merged with each other. `DECISIVE` is the set `{SAT, UNSAT}`.

### `SolverResult`

```python
SolverResult(verdict: Verdict, detail: str = '', engine: str = 'unnamed') -> None
```

A verdict, the reason for it when that needs saying, and the engine that gave it. The pipeline refuses a result
whose engine is not the contract's.

### `run_solver`

```python
run_solver(smtlib: str, timeout_seconds: float, engine: str = 'z3') -> SolverResult
```

Decides the assertions of an SMT-LIB payload with Z3, in a context of its own. The payload must be in the
accepted subset: set-logic, set-info, declarations and definitions, one optional final check-sat, Boolean,
exact-arithmetic, array and declared functions, and `let`. Annotations, indexed names, floating point and
`to_int` are not accepted. Returns `SAT`, `UNSAT`, `TIMEOUT` or `UNKNOWN`. Any payload outside the subset is
`ERROR`. Raises `ValidationError` `unknown_engine` or `invalid_timeout`, and `PreconditionError` `solver_missing`
when z3-solver is absent or cannot be loaded.

Side effect: resets Z3's process-wide parameters to their defaults on each call. The function is not safe to run
alongside other Z3 users in the same process.

### `FakeSolver`

```python
FakeSolver(script: Sequence[Verdict] | Mapping[str, Verdict]) -> None
FakeSolver.__call__(self, smtlib: str, timeout_seconds: float) -> SolverResult
```

A scripted solver for tests. The script is a sequence of verdicts in call order, or a mapping from the exact
payload to its verdict. Each call is recorded in `calls`. A call the script does not cover, or a call after the
script is used up, returns `ERROR`. Results carry the engine `fake`, which the pipeline refuses.

## bettong.evidence

### `build_evidence`

```python
build_evidence(
    *,
    contract: Mapping[str, Any],
    claim: ClaimResult,
    reported: Mapping[str, str | None],
    source: Mapping[str, Any],
    subject: Mapping[str, Any],
    rows: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]
```

Returns a new sealed, schema-valid evidence record (`bettong.evidence/6`) for one checked claim. A record says
nothing about who made it: the evidence asset and the audit say that once, in `made_by`. `claim` is a `ClaimResult` (a TypedDict
with `unit_ref`, `claim_id`, `verdict`, `recomputed`, `subclaims`, `assumptions`, `derivation` and `population`;
any other field is `claim_invalid`). `reported` holds the published values, `{"table.field": value or null}`; in the
pipeline Bettong reads them from the source. `source` holds `id`, `url`, `sha256` and `ref`. `subject`
holds `ref`, equal to the claim's `unit_ref`, and `grain`. The query and fragment of the URL are dropped. `rows` is the
text the result rests on, `{table: [{"ref", "source_sha256", "values"}]}`; in the pipeline it is every row of the
claim's tables for the unit, and every `source_sha256` must be a source of the run and of the replay kit. A
`ClaimResult` cannot be of a `linear` claim, nor have derivation kind `declared` (`claim_invalid`): Bettong writes
those records itself.

If the population counts differ, `SAT`, `UNSAT` and `TIMEOUT` become `UNKNOWN`, and a `population` subclaim records
both counts. Of a dated claim the record names in `left_out` the readings that its rows' dates leave out (the one
reading of a `lab` claim is `lab`); when no date is there, or one cannot be read, all are left out and the reason is
`no_date`; when every date is readable and no reading applies, it raises `rule_not_effective`. `derivation` holds `kind` and `payload`, and a subclaim `id`, `verdict` and `detail`; any other key is
`claim_invalid`. `source` names one file: with reported tables from several files it names one of them, a known limit.
Raises `ValidationError` `claim_invalid`, `source_invalid`, `schema_invalid`, `not_canonical`, and the codes of
`validate_contract`. No side effects. The arguments are not changed.

### `replay_evidence`

```python
replay_evidence(
    record: Mapping[str, Any],
    *,
    solver: Callable[[str, float], SolverResult] | None = None,
    adapter: Callable[[Mapping[str, Any]], Verdict] | None = None,
    timeout_seconds: float = 30,
    contract: Mapping[str, Any] | None = None,
) -> ReplayResult
```

Checks the record's integrity, then derives its verdict again from its payload. A `declared` record, the record of a
`linear` claim, is checked against the rows it holds and the rules of `contract`, without a solver: its decision must
follow from the rows, and its verdict and `reported` from the decision and the rows. Without `contract` it is
`inconclusive`. `solver` re-runs `smtlib` payloads
within `timeout_seconds`. `adapter` is the lab's re-decider for `lean-input` and `exact` payloads, and receives a
copy of the whole record.

Returns a `ReplayResult` with status `verified` only when a decisive verdict is derived again and equals the
recorded one; for a `declared` record also when `UNSAT` or `SAT` follows from its rows. Otherwise the status is
`inconclusive`: the record is not decisive, the solver or adapter is absent, or the re-derivation is not decisive.
The `detail` of a `declared` record is `unproven` when some result in it is only the solver's word, which only a new
decision could check (such a record can be `verified`); else empty when verified, and `missing_data` or why the rows
prove `UNKNOWN` when inconclusive. The result's `unproven` says that some result is only the solver's word, also when
`detail` is `missing_data`. With `contract`, a record of any kind made under another contract is
`contract_mismatch`, and a `lab` record must follow from its rows too: they are of exactly the claim's tables,
`reported` is what they say, the source is that of the published row, and missing or unclear data allow no verdict
beyond `UNAVAILABLE` or `UNKNOWN`, and no `SAT` or `UNSAT` without a recomputed value (`rows_invalid`,
`evidence_inconsistent`, `verdict_mismatch`). `declared` records
also raise `rows_invalid` and `verdict_mismatch` when anything stored does not follow from the rows. A record alone, or
a bare kit, cannot tell whether `source`, `subject.ref` and each row's `ref` and `source_sha256` are those of the
source: a run compares them with its sources and rows, and a kit with a manifest pins them and cites the sources. Raises `ValidationError` `invalid_timeout`, `schema_invalid`,
`not_canonical`, `seal_mismatch`, `payload_mismatch`, `evidence_inconsistent` or `verdict_mismatch`. A
`BettongError` from the solver or the adapter passes through; any other exception gives `inconclusive`. No side effects of its own.

### `ReplayResult`

```python
ReplayResult(
    status: Literal['verified', 'inconclusive'],
    verdict: Verdict,
    detail: str,
    unproven: bool = False,
) -> None
```

The outcome of `replay_evidence`. `unproven`: some result in a `declared` record is only a solver's word.

## bettong.audit

Evidence is given as **packs**: an iterable of lists of sealed records, in order. Each pack holds records of one
claim, and the records of all packs together are strictly increasing in `(claim_id, unit_ref)`. Every function that
reads packs checks this, each record's seal and that all records are under one contract, and reads one pack at a
time. It refuses them with the codes of `check_evidence`, `contract_mismatch`, `duplicate_unit` (a pair twice in a
row) or `evidence_mismatch` (no records, two claims in one pack, out of order, or not the packs the audit lists).
Packs that a `Run` or a replay kit reads also hold every `lab` record against its own rows: the grain names the claim
and nothing else, the rows are of exactly the claim's tables with a row of a reported one, `reported` is what they say,
`source` is that of the published row, the verdict is what the check's rules on data leave of it
(`rows_invalid`, `evidence_inconsistent`, `verdict_mismatch`, `unit_too_large`). A `declared` record is held to the
same by its replay. Packs given as objects are not: their rows are held only by `replay_evidence` with a contract.
Packs given as objects are checked in full on every pass. Packs that Bettong reads itself, from a store or a kit, are
checked in full once for a `Run` or a call and afterwards by the SHA-256 of their bytes (see the architecture).

### `build_audit`

```python
build_audit(
    *,
    contract: Mapping[str, Any],
    frame: Mapping[str, Any],
    evidence: Iterable[Sequence[Mapping[str, Any]]],
    expected_refs: Collection[tuple[str, str]],
    inputs: Mapping[str, str],
    made_by: Mapping[str, Any],
    second_reader: Mapping[str, Any] | Callable[[], Mapping[str, Any]],
    example: Mapping[str, Any] | None = None,
    history: Mapping[str, Any] | None = None,
    restrictions: Sequence[Mapping[str, Any]] = (),
    inspect_pack: Callable[[Sequence[Mapping[str, Any]]], None] | None = None,
) -> dict[str, Any]
```

Returns an audit report (`bettong.audit-report/7`) built from packs of evidence. `expected_refs` holds the expected
`(claim_id, unit_ref)` pairs. `frame` holds `kind` and `window`, and gets `expected`, the number of expected pairs of
each claim: `{claim_id: number}`. `made_by` holds `package`, `version`, `git_revision` and `actor`. The report has no
row per record: `counts` is the total over the pairs, `claims` maps every claim of the contract to its own eight
counts and its `check` (`linear` or `lab`), and `packs` lists each pack as `{claim_id, first, last, records, sha256}`, where `sha256` is that of its
records as canonical JSON lines. `second_reader` is `{"program_sha256", "rows": {table: number}, "pairs": {claim_id:
number}, "verdicts": {claim_id: {"agreed", "second_decides", "first_decides"}}}`, with `verdicts` for `lab` claims, or
`{"none_because"}`; it may be a function, which is called once the evidence has been counted. `can_promote` and the
other gates hold it against the contract (`contract_mismatch`). The report's `documents` are the contract's, without the
names of their files. Its `example` is `{"none_because"}` of a contract without a worked example, else `example`:
`{"sha256"}`, with `cases`, `reviewers`, `no_near_miss`, `other_session` and `refused` (`{code, detail}` of each freeze
refused for the example) once it is known. Without supplied facts the audit keeps just the contract's
`sha256`. Outside exploration the gate requires all five facts, a positive case count and
`other_session` true. An incomplete report fails with `contract_mismatch`. Raises `ValidationError` with the codes of the packs
above, `duplicate_unit` (a pair
listed twice in `expected_refs`), `out_of_frame` or `schema_invalid`. No side effects.

### `check_coverage`

```python
check_coverage(
    audit: Mapping[str, Any],
    contract: Mapping[str, Any],
    evidence: Iterable[Sequence[Mapping[str, Any]]],
    expected_refs: Collection[tuple[str, str]],
) -> None
```

Hard-fails an audit that does not cover its frame, or in which a claim has no decided unit or less coverage than
`promotion.min_coverage`. `evidence` holds the packs that `audit.packs` lists. `counts`, `claims` and
`frame.expected` are recounted from the packs and the pairs, and every stored count must match. It raises
`ValidationError` with the first failure: a code of the packs, `duplicate_unit` or `out_of_frame`, then
`count_mismatch`, `contract_mismatch` or `claim_coverage_below_minimum`. The last one names the claims. No side
effects.

A record table with `tested_by` adds gates to `can_promote` and the phases that use it: `join_mismatch`,
`join_undecided` and `join_contradicted` (see `docs/RULES.md`), and `join_unchecked` where a report is judged without
its packs. `check_coverage` does not compare the rows.

## bettong.publication

### `FormatterAdapter`

A lab's publication formatter. It must be deterministic, because its output is derived again and compared.

```python
FormatterAdapter.derive_fields(self, evidence_rows: Iterable[dict[str, str]], /) -> dict[str, str | None]
FormatterAdapter.regenerate_figure(self, out_path: Path, evidence_rows: Iterable[dict[str, str]], /) -> None
```

`derive_fields` returns the manifest text for any of `FIELDS` (`subject`, `result`, `example`, `figure_alt`,
`limitation`). A field left out is published as null. `regenerate_figure` writes the figure to `out_path`. It is
called only when the formatter sets `figure_name` to `figure.<extension>`. Both methods receive the evidence rows as
an iterable without length or index. Each walk of it is a new, complete pass over fresh copies of the rows. Keep only
what is needed: the rows of a large population do not fit in memory.

### `build_manifest`

```python
build_manifest(
    *,
    contract: Mapping[str, Any],
    status: str,
    fields: Mapping[str, str | None],
    sources: Sequence[Mapping[str, Any]],
    files: Mapping[str, str],
    audit: Mapping[str, Any] | None = None,
    attestation: str | None = None,
    supersedes: str | None = None,
    reviews: Mapping[str, Any] | None = None,
) -> dict[str, Any]
```

Returns a manifest that `validate_manifest(manifest, contract=contract)` accepts. `fields` gives text for any of
`FIELDS`; the rest are null. `sources` holds `id`, `url` and `sha256` for each file, stored sorted with the query
and fragment of each URL dropped. `files` maps published names to SHA-256 digests. `audit` is the audit report that
the manifest is about. Every status but `draft` needs one, and a draft has none (`schema_invalid`). It must be made
under `contract` (`contract_mismatch`). That it agrees with the evidence is not checked here; the pipeline and
`verify_replay_kit` do. `attestation` is the digest of the attestation. `supersedes` is the claim digest of the
edition it replaces. Raises `ValidationError` `field_unknown`, `source_invalid`, and the codes of
`validate_manifest` and `validate_contract`. No side effects.

One field binds the evidence and the audit to the claim digest, and is null in a draft. `audit_content_sha256` is the
SHA-256 of the canonical JSON of the whole audit but `made_by` and `inputs`, so it covers the digests of the packs of
evidence. What it leaves out names the session that made the evidence or what that session stored, so two sessions
over the same inputs give the same claim.

### `validate_manifest`

```python
validate_manifest(
    manifest: Mapping[str, Any],
    *,
    contract: Mapping[str, Any] | None = None,
    evidence: Iterable[Sequence[Mapping[str, Any]]] | None = None,
    audit: Mapping[str, Any] | None = None,
    formatter: FormatterAdapter | None = None,
    read_file: Callable[[str], bytes] | None = None,
) -> None
```

Checks the manifest, and derives again whatever the other arguments allow. It always checks the schema, the
draft rule, the file names, the source URLs and the claim digest. With `contract`, it checks the contract's
validity, hash and investigation, and the status its mode allows. With `read_file`, it checks the bytes of every
listed file. With `audit`, it checks the audit's schema, its contract hash and `audit_content_sha256`. With
`evidence` (packs, as under `bettong.audit`, needing `contract` and `audit`), it checks that they are the packs the
audit lists, under this contract, and rebuilds `evidence.csv`. With `formatter` (needing `evidence`), it checks every
field and the figure against the formatter's output. Nothing is derived for a draft.

Raises `ValidationError` `schema_invalid`, `draft_has_claims`, `file_name_invalid`, `source_invalid`,
`claim_digest_mismatch`, `contract_mismatch`, `status_not_allowed`, `file_mismatch`, `audit_mismatch`,
`duplicate_unit`, `evidence_mismatch`, `csv_mismatch`, `derivation_mismatch` or `figure_mismatch`, and the codes of
`validate_contract` and `check_evidence`. Raises `PreconditionError` `validation_input_missing` when `formatter` is
given without `evidence`, or `evidence` without `contract` and `audit`. Exceptions from `read_file` pass through. No
lasting side effects.

### `claim_digest_for`

```python
claim_digest_for(manifest: Mapping[str, Any]) -> str
```

Returns the digest of everything in the manifest except `status`, `attestation` and `claim_digest`. It is the same
for a candidate and for the promoted edition. Raises `ValidationError` `not_canonical`. No side effects.

## bettong.replaykit

### `build_replay_kit`

```python
build_replay_kit(
    out_dir: Path,
    *,
    contract: Mapping[str, Any],
    audit: Mapping[str, Any],
    evidence: Iterable[Sequence[Mapping[str, Any]]],
    manifest: Mapping[str, Any] | None = None,
    attestation: Mapping[str, Any] | None = None,
    workers: int | None = None,
    allow_private: bool = False,
) -> dict[str, str]
```

Writes a replay kit to `out_dir` and returns `{file name: SHA-256}` for every file that `SHA256SUMS` lists.
`evidence` gives the packs that `audit.packs` lists; it is read once, one pack at a time. The kit holds
`contract.json`, `audit.json`, `evidence/<sha256>.jsonl` for each pack (one record per line), and `manifest.json` and
`attestation.json` when given, with `SHA256SUMS`. Everything that `verify_replay_kit` checks, apart from the replay,
is checked before the first write to `out_dir`, on a copy in the system's temporary directory, which needs room for
the packs. `workers` is as in `verify_replay_kit` and changes no byte of the kit.
Raises `PreconditionError` `kit_not_empty`, `write_failed` or `file_unreadable`, `ValidationError`
`not_canonical`, and the codes of `verify_replay_kit`. Side effects: creates `out_dir` and its parents, and writes
the files. Audits with pipeline history require `pipeline.export_kit` (`ledger_required`). Restricted kits require `allow_private=True` and a private parent (`restricted_source`). `SHA256SUMS` is written last, so a failed build leaves a folder that does not verify. Delete it before
building again.

### `verify_replay_kit`

```python
verify_replay_kit(
    kit_dir: Path,
    *,
    solver: Callable[[str, float], SolverResult] | None = None,
    adapter: Callable[[Mapping[str, Any]], Verdict] | None = None,
    workers: int | None = None,
    trusted_digest: str | None = None,
) -> KitResult
```

For native kits supply the independently recorded `trusted_digest` or use
`bettong replay KIT --claim-digest SHA256`. A mismatch or missing required digest raises
`trusted_digest_mismatch`. The replay checks the stored Parquet frame and rows, recomputes the
complete native result tree and reports the installed executable digest as `replay_engine`.
It then replays every evidence record. The calling process holds the records of
one pack at a time and, with workers, what is kept of the records of the packs that wait their turn (at most twice
the workers); each worker holds one pack too, so `workers=1` is the way to limit memory to one pack. A record
whose solver or adapter is absent is inconclusive. A line over 16 MiB (a record, or one of the other files), a pack
over 1 GiB or over 1,000,000 lines is refused before it is parsed (`kit_too_large`). The checks include regular files
only, `SHA256SUMS` digests, one contract throughout, exactly the packs that `audit.packs` lists, the audit's counts
recounted from the packs, public source URLs, the manifest's claim digest and `evidence.csv`, its citations,
`audit.inputs.evidence` (every kit must hold it: the digest of `{made_by, observations, packs}`, from
`audit.made_by`, `audit.inputs` and `audit.packs`, or `kit_audit_mismatch`), and the
attestation, which must come from a session other than that of `audit.made_by`. A kit without a manifest binds
nothing to a claim. With an attestation, or a manifest that is attested, promoted or retired, a failed audit gate, or
an exploratory contract is `kit_not_qualified`. Raises `ValidationError` `kit_too_large`, `kit_path_unsafe`,
`kit_sums_invalid`, `kit_missing_file`, `kit_unlisted_file`, `kit_digest_mismatch`, `invalid_json`,
`contract_mismatch`, `kit_audit_mismatch`, `audit_mismatch` (the second reader's counts, with or without a manifest),
`duplicate_unit`, `join_mismatch` (with or without a manifest), `kit_not_qualified`, `kit_source_uncited`,
`source_invalid` or `attestation_mismatch`, and the codes of the validators it calls. Raises `PreconditionError`
`file_missing` or `file_unreadable`. No side effects.

`workers` is the number of processes that check the packs: `None` means the usable CPUs less two, bounded to 1 through 256. With
fewer than four packs none are started. They import Bettong only, so `solver` and `adapter` run in this process, and
the result and errors are the same for any number. Anything but `None` or an integer from 1 through 256 is
`ValidationError` `usage_invalid`; a worker that ends without an answer is `BlockedError` `worker_failed`
(retryable).

### `KitResult`

```python
KitResult(
    claim_digest: str | None,
    status: str | None,
    claims: dict[str, dict[str, Any]],
    verified: int,
    inconclusive: int,
    unverified: tuple[dict[str, str], ...],
    blocking: dict[str, str] | None,
    unproven: dict[str, int],
    second_reader: dict[str, Any],
    headline: dict[str, Any],
    history_checked: bool,
    private: bool = False,
    replay_engine: str | None = None,
    join_failures: tuple[str, ...] = (),
) -> None
KitResult.fully_replayed -> bool   # property
```

`claims` holds the eight counts and the `check` of each claim, recounted from the packs. `unproven` counts, for each
`linear` claim, the records in which some result rests on the solver's word, whether they count as verified or not: a
kit needs no solver, so it cannot check them. Qualification and attestation decide such units again. `verified` and `inconclusive` count records.
`unverified` holds the first 20 records that were not verified, in the order of `(claim_id, unit_ref)`, each with
`claim_id`, `unit_ref`, `digest`, `recorded` (the verdict the record holds), `status`, `verdict` and `detail`.
`blocking` is the first record that holds SAT or UNSAT and was not verified, in the same form, or None.
`fully_replayed` is True only when at least one record was verified and there is no blocking one.
`join_failures` holds `join_undecided` and `join_contradicted` where a kit without an attested manifest fails them;
`fully_replayed` says nothing about them.

`headline` is recounted from the records; `history_checked` is false. The kit has no ledger history, so late,
dropped, added and removed readings or units, changed data and earlier counts are as stated, not checked.

`second_reader` is the audit's: what the second reader agreed on, checked against the contract and the manifest's
claim digest, or why there was none. A kit holds the hashes of the program's files (in `contract.json`), not the
program, and no replay runs it.

`claim_digest` and `status` are those of the kit's manifest, and None without one. A full replay shows that the
records replay, not that they are the published claim, because anyone can make a kit that replays. Compare both
values with the publication or the ledger to know that. An edition that was corrected since also has a
`<slug>-<claim16>-retired.json` in the publication folder.

## bettong.regression

### `RegressionCase`

```python
RegressionCase(claim_id: str, unit_ref: str, expected: str, actual: str) -> None
RegressionCase.passed -> bool   # property
```

One golden pair of claim and unit: its expected verdict and the verdict the checker gave. `passed` is True when the
pair was reported and the two verdicts are equal.

### `check_golden`

```python
check_golden(
    contract: Mapping[str, Any],
    golden_path: Path,
    evaluate: Callable[[Path], Mapping[str, Mapping[str, str]]],
) -> list[RegressionCase]
```

Returns one case per pair of claim and unit in `regression.expected`, sorted by `(claim_id, unit_ref)`, after
checking that the golden file is unchanged. The file's SHA-256 must equal `regression.golden_sha256` before
`evaluate` is called, and `evaluate` returns `{claim_id: {unit_ref: verdict}}`. A pair that it did not report gets
actual `MISSING` and fails. A reported pair that is not listed is refused. Raises `PreconditionError`
`file_missing`, `file_unreadable` or `golden_drift`, and `ValidationError` `unexpected_unit`. No side effects beyond
reading the golden file.

### `NegativeControl`

```python
NegativeControl(
    name: str,
    claim_id: str,
    unit_ref: str,
    rows: dict[str, list[dict[str, Any]]],
    expected: Verdict,
) -> None
```

One input that a checker must answer with the expected verdict for one claim. `rows` is text in the reader's shape
without `unit_ref`, `{table: [{"ref", "values"}]}`, and is read as real data is.

### `run_negative_controls`

```python
run_negative_controls(
    checker: Callable[[str, str, dict[str, list[dict[str, Any]]], Mapping[str, Any]], ClaimResult] | None,
    controls: Sequence[NegativeControl],
    contract: Mapping[str, Any],
    *,
    spent: list[int] | None = None,
) -> list[dict[str, Any]]
```

Runs `checker` on each control and returns `{"name", "claim_id", "expected", "actual", "passed"}` for each. `spent`
receives the problems that each control of a `linear` claim gave the solver. The checker gets
deep copies, so it cannot change the controls or the contract. A checker that raises a non-Bettong exception fails
its control with actual `ERROR`, as does one that returns no `ClaimResult`. `actual` is the verdict after the rules
of `check_population`, without a second method: a control whose rows the data rules forbid cannot reach `SAT` or
`UNSAT`, so a control that expects one of them fails. A `BettongError` propagates. Raises `PreconditionError` `no_negative_controls`
when no control expects UNSAT. A golden unit alone cannot satisfy this requirement. Raises `ValidationError` `claim_unknown` or `rows_invalid` for a control that the contract
cannot read, and `BlockedError` `checker_missing` for a control of a `lab` claim without a checker. A control of a
`linear` claim is decided by Bettong. No side effects.

### `qualify`

```python
qualify(*, golden: Sequence[RegressionCase], controls: Sequence[Mapping[str, Any]]) -> GateResult
```

Returns the regression gate. Every golden case and every control must pass. Failures are collected, not raised.
Codes: `golden_regression` (a failed case, or no golden cases) and `negative_control_failed` (a failed control, no
control that expects UNSAT, or a claim without a golden case or control that expects SAT, or without one that
expects UNSAT). No side effects.

## bettong.leanbridge

### `LeanBridge`

```python
LeanBridge(command: Sequence[str], timeout_seconds: float, adapter: LeanAdapter) -> None
LeanBridge.decide(self, claim: Mapping[str, Any]) -> SolverResult
```

Runs a pinned re-decider, such as Lean, once per claim, without a shell. The constructor stores the settings and
runs nothing. It raises `ValidationError` `invalid_command` or `invalid_timeout`. `decide` sends the adapter's
serialised claim on stdin and returns a result with engine `lean`. Exit status 0 with output that the adapter
parses gives that verdict. A run past the timeout gives `TIMEOUT`. Bettong
stops the process group before reaping its leader, including on normal exit. A helper that starts another session
can survive. Its open output pipe does not extend the deadline. If the calling process is killed, its re-decider
can survive without a timeout. An adapter exception, another
exit status, output over 1 MiB, or an unparsable result gives `ERROR`. Raises `PreconditionError`
`redecider_missing` when the binary cannot be run. Side effects: one subprocess, given only `PATH`, `HOME` and
`LANG`, and a temporary file for its stdin.

### `LeanAdapter`

```python
LeanAdapter.serialize(self, claim: Mapping[str, Any]) -> str
LeanAdapter.parse(self, stdout: str) -> Verdict
```

Lab code that turns a claim into the re-decider's input, and its output into a `Verdict`. In the pipeline, `claim` is
the checker's `ClaimResult` without `population`, which sealed records do not hold, and with `reported`, the
published values as Bettong read them.

### `check_agreement`

```python
check_agreement(results: Mapping[str, Verdict]) -> Verdict
```

Returns the one verdict that the results of several methods, keyed by method name, support. With no results, any
`ERROR`, anything that is not a verdict, or both `SAT` and `UNSAT`, the result is `ERROR`. Otherwise an undecided
method wins, in the order `TIMEOUT`, `UNKNOWN`, `UNAVAILABLE`. Otherwise every method must agree. It raises
nothing and has no side effects.

## bettong.ledger

### `Actor`

```python
Actor(role: str, agent_id: str, session_id: str) -> None
Actor.to_dict(self) -> dict[str, str]
```

An agent acting in one role during one session. The ids are self-declared, not proven. Roles are `operator`,
`verifier`, `falsifier` and `scaffolder`, listed in `ROLES`. Raises `ValidationError` `actor_invalid` when the
role is unknown or an id is not a non-empty string.

### `Ledger`

```python
Ledger(path: Path) -> None
Ledger.append(self, event: Mapping[str, Any], *, expected_head: Mapping[str, Any] | None = None) -> dict[str, Any]
Ledger.verify(self, expected_head: Mapping[str, Any] | None = None) -> None
Ledger.events(self) -> list[dict[str, Any]]
Ledger.head(self) -> dict[str, Any] | None
```

An append-only JSONL file of hash-chained events. A missing file is an empty ledger, and its directory must exist.
Every read verifies the whole chain. Reads share a lock on the file, and appends take it exclusively.

- `append` verifies the chain, then adds `event` and returns the stored record. The caller gives `investigation`,
  `phase`, `actor`, `action`, `status`, and optionally `inputs`, `outputs` and `error`. The ledger sets the other
  fields. `expected_head` is what `head()` returned, or `{}` for an empty ledger, and the append is refused when the ledger
  has moved since.
  Raises `PreconditionError` `ledger_moved` (retryable), `ValidationError` `event_field_reserved`, `schema_invalid`
  or `not_canonical`. Side effects: creates the file if missing, and writes and fsyncs one line. A failed write
  is truncated away.
- `verify` checks every line and that `expected_head` (`{seq, hash}`) is still in the chain. A hash chain
  alone cannot show that the last events were dropped, or rewritten and hashed again, so pass the head saved in a `RunState`. Events after it are allowed.
- `events` returns every event in order, verified. `head` returns `{seq, hash}` of the last event, or None.

Every method raises `PreconditionError` `platform_unsupported`, `file_missing`, `ledger_symlinked`,
`file_unreadable`, `write_failed` or `ledger_torn` (a last line without a newline). It raises `ValidationError`
`ledger_tampered` when the chain does not verify. `verify`, `events` and `head` have no side effects.

### `RunState`

```python
RunState(
    investigation: str,
    contract_content_sha256: str,
    phase: str = '',
    digests: dict[str, str] = <factory>,
    counters: dict[str, int] = <factory>,
    ledger_head: dict[str, Any] | None = None,
) -> None
RunState.save(self, path: Path) -> None
RunState.load(path: Path, ledger: Ledger | None = None) -> RunState
```

The checkpoint from which a later session resumes, together with the ledger. `digests` maps names to SHA-256
digests. `counters` holds `total_bytes`, `objects`, `runtime_seconds` and `solver_calls`. `ledger_head` is the
ledger's `head()` at the checkpoint.

`save` validates the state first, raising `ValidationError` `schema_invalid` before anything is written. It then
replaces the file at `path` atomically, raising `PreconditionError` `write_failed` on failure. `load` reads a
saved state. With `ledger`, it also verifies the ledger against `ledger_head`. It raises `PreconditionError`
`file_missing` or `file_unreadable`, `ValidationError` `invalid_json` or `schema_invalid`, and the errors of
`Ledger`. `load` has no side effects.

### `build_attestation`

```python
build_attestation(
    *,
    subject_digest: str,
    actor: Actor,
    statements: Sequence[str],
    ledger_ref: str,
) -> dict[str, Any]
```

Returns an attestation about `subject_digest`, by `actor`, stamped with the current time. `statements` are the
checks the verifier has passed, taken from `STATEMENTS`. `ledger_ref` names the ledger event that recorded them.
A subset of `STATEMENTS` can be built; `verify_attestation` refuses one that lacks a statement it is asked for. Raises `PolicyDeniedError`
`not_verifier` when the actor is not a verifier, and `ValidationError` `schema_invalid`. No side effects.

### `verify_attestation`

```python
verify_attestation(
    attestation: Mapping[str, Any],
    *,
    subject_digest: str,
    operator_session_ids: Collection[str],
    statements: Collection[str] = ('evidence_replayed', 'second_reader_agrees', 'regression_passed', 'coverage_met'),
) -> None
```

Checks that a verifier, in a session that no operator used, attested the statements about `subject_digest`.
`operator_session_ids` are the sessions that operated on the subject, taken from the ledger. `statements` are the
ones needed: all four, for every contract that can be promoted. Extra statements are allowed. Raises `ValidationError`
`schema_invalid`, `attestation_subject_mismatch` or `attestation_incomplete`. Raises `PolicyDeniedError`
`not_verifier`, `same_session`, or `operator_unknown` when `operator_session_ids` is empty, is a bare string, or has
an entry that is not a non-empty string, because separation then cannot be shown. No side effects.

## bettong.pipeline

The phase functions run the investigation in this order, with the side paths below:

    freeze_contract -> register_sources -> acquire_sources -> decode_population -> validate_population ->
    compare_readers -> check_population -> build_audit_report -> qualify_investigation ->
    build_publication_candidate -> attest_publication -> promote_publication

Side paths: `replay_evidence_record` and `replay_evidence_records` at any time, and `open_correction` after a
promotion.

Roles allowed for each phase:

- `operator`: `freeze_contract`, `register_sources`, `acquire_sources`, `decode_population`,
  `validate_population`, `check_population`, `build_audit_report`, `build_publication_candidate`, `open_correction`.
- `operator` or `falsifier`: `compare_readers`, `qualify_investigation`.
- `falsifier`: `review_sheets`, `review_contradictions`, `record_finding`.
- `verifier`: `attest_publication`.
- `operator` or `verifier`: `promote_publication`, `export_summary`.
- Any role: `replay_evidence_record`, `replay_evidence_records`.

Every phase that takes a `Run` runs the same steps, which the `Run` entry describes. `freeze_contract` takes a
ledger and an actor instead. A failed phase is recorded in the ledger as a failed or blocked event, and the error is
then raised again.

### `ReaderAdapter`

```python
ReaderAdapter.expected_units(self, contract: dict[str, Any]) -> Iterable[tuple[str, str]]
ReaderAdapter.decode(self, raw_path: Path, contract: dict[str, Any]) -> Iterable[dict[str, Any]]
```

Lab code that knows the units of a population and reads them from a source file. `expected_units` returns a
`(claim_id, unit_ref)` tuple for every unit that each claim covers, each pair once, whether or not the unit has
data. A claim may cover only some units. `decode` yields the rows of one file, which it must not change, and names no
claim: a unit's rows serve every claim that expects it. A row has exactly `unit_ref`, `table`, `ref` and `values`.
`ref` tells where in the file the row is. `values` holds every declared field of the table, and no other, as the text
in the source. A cell that the source leaves out is `""`, which the contract must list as `missing` if it means that.
Preserve stored UTF-8 bytes including outer spaces. Bettong interprets the text after agreement.

A field whose text is one of its `missing` codes has no value. A number is otherwise an optional sign, digits with an
optional point and exponent, or `a/b`, in ASCII; anything else, such as `<5`, `1,234` or `NaN`, is invalid. Neither
ever becomes a number.

### `CheckerAdapter`

```python
CheckerAdapter.check(
    self,
    claim_id: str,
    unit_ref: str,
    rows: dict[str, list[dict[str, Any]]],
    contract: dict[str, Any],
) -> ClaimResult
```

Lab code that decides one `lab` claim for one unit. `rows` is `{table: [{"ref", "values"}]}` for the claim's tables,
each list in the order of its keys. `values` holds only the fields that the claim lists and the keys, each as
`{"raw", "value", "status", "reason"}`: `status` is `ok` (`value` is a rational in lowest terms such as `"5/2"`, or
the text of a text field), `missing` or `invalid` (`value` is null). It is called once for each expected pair with a
reported row, with fresh copies each time, and returns a `ClaimResult` that names the same claim and unit. The checker
has no access to other units, and cannot state a published value.

### `Adapters`

```python
Adapters(
    reader: ReaderAdapter,
    checker: CheckerAdapter | None = None,
    lean: LeanBridge | None = None,
    formatter: FormatterAdapter | None = None,
    solver: Callable[[str, float], SolverResult] = run_solver,
    replay: Callable[[Mapping[str, Any]], Verdict] | None = None,
    controls: Sequence[NegativeControl] = (),
) -> None
```

The lab code, and the second methods, that a run uses. Each field is described in its docstring. A phase that
needs a missing `checker` (a contract with a `lab` claim: `checker_missing`), `lean` or `replay` adapter is blocked,
not skipped.

### `PhaseResult`

```python
PhaseResult(phase: str, outputs: dict[str, str], data: dict[str, Any]) -> None
```

What a phase produced. `outputs` maps names to asset digests, and `data` holds a summary.

### `Run`

```python
Run.open(
    contract_path: Path,
    *,
    data_root: Path,
    ledger_path: Path,
    actor: Actor,
    adapters: Adapters,
    git_revision: str,
    workers: int | None = None,
    private_capacity: Callable[[], int] | None = None,
) -> Self
```

One session's work under one contract. `Run.open` returns a context manager that holds the store's writer lock
until it is closed. The state file is `data_root/state/<contract content sha256>.json`, so an edited contract
starts clean. The folder of `contract_path` holds the second reader's files. `data_root` must be absolute, and an
investigation has one data root. `git_revision` is recorded in
evidence. `workers` is the number of processes that check packs of evidence, as in `verify_replay_kit`; a phase
stops them when it ends, and the number is stored nowhere. A run resumes at the phase after the one saved in the state, or starts with `register_sources`. Raises
`ValidationError` `investigation_mismatch`, `state_mismatch`, `store_path_unsafe`, `ledger_tampered` or
`usage_invalid` (`workers`);
`PolicyDeniedError` `contract_version_frozen`; `PreconditionError` `write_failed` or `data_root_shared`; and the
errors of `load_contract`, `Store`, `Ledger` and `RunState.load`. Side effects: creates the data root and its state
folder when they are missing.

Call `run.status() -> RunStatus` while the session is open. The immutable
result gives the last recorded `phase` (empty before the first checkpoint),
the suggested `next_step`, permitted `roles`, known `missing` prerequisite
codes and the observed `ledger_hash`. Use `bettong explain CODE` to interpret
a code. The method reads the ledger and relevant stored review records.
It writes nothing and invokes no lab adapters. A corrupt ledger or changed
contract raises an error.

The suggestion is advisory. An empty list of blockers cannot authorize a
phase or certify historical findings. The phase itself rechecks evidence,
roles, budgets and policy. A completed edition or a preliminary exploratory
candidate has no further normal step. For `reopen`, close and reopen the run
to reconcile its checkpoint. For `restore_contract`, recover the frozen
version from version control. For `resume_delivery`, use the original or
replacement delivery recovery operation with independently trusted pins.
Private hourly delivery needs an operator. If the edition pointer was written
before an interruption, status still reports `resume_delivery` when the saved
attestation immediately precedes the promotion. An inconsistent checkpoint
or pointer raises `state_mismatch`. Restore the trusted state before retrying.
Only the operator can compare readers or qualify an hourly correction.

Every phase that takes a `Run` first checks that the store is open, the ledger head, the role, the phase before it
and the runtime left. It then does its work, stores its assets, appends one ledger event and saves the state. So
every phase may raise `store_closed`, `ledger_tampered`, `role_not_allowed`, `same_session`, `example_missing`, `phase_out_of_order` or
`budget_exceeded`, besides its own errors. A phase that reads evidence may also raise `BlockedError`
`worker_failed` (retryable).

### `freeze_contract`

```python
freeze_contract(contract_path: Path, *, ledger: Ledger, actor: Actor) -> PhaseResult
```

Freezes a contract file in place, and pins its version and content hash in the ledger. An exploratory contract
becomes frozen. A prospective one needs the previous version frozen first. The second reader's files, beside the
contract, must have the listed hashes (`second_reader_changed`, also for a missing one). The result's output is `contract`, the
content hash.

A version that the ledger has not pinned yet is checked first, in this order, and the files of a pinned one are not
read again: each document and its copy (`document_changed`) and each quote (`citation_not_found`); then, unless the
contract has no example, the example and its raw files (`example_changed`); an ok `record_example` event of this
example hash and this `rules_digest` (`example_missing`). The ledger must show a separate author session.
Only `record_example` is allowed for that session in this investigation. Attempts refused with `same_session`
or `role_not_allowed` do not count as other work.

For each earlier `worked_example_mismatch`, either this exact file had already been recorded successfully or
its author had made no recording attempt before that mismatch. This includes exploratory runs and earlier
rules. An author's failed self-check counts as an attempt but never as a mismatch. A violation is
`same_session`. After a contract correction the original author records the unchanged file again.
The remaining checks compare the author's rule against the contract's, then the
rows, outcomes and verdicts of the cases (`worked_example_mismatch`; the numbers of a case are held only against the
author's own rule, since the same rule written the other way has others); the author's objections
(`example_objection`); and the cases that the contract's rule needs (`example_incomplete`). Messages name places, never
data or a number of the contract. A freeze that reaches the record check stores the example hash and
`rules_digest`. Once it finds the record, `inputs.example_event` pins the hash of that exact earlier event.

`data.example_event` of the result is the sequence number of that record. Raises `PolicyDeniedError` `role_not_allowed` or `contract_version_frozen`, `PreconditionError`
`previous_version_not_frozen` or `ledger_moved` (retryable: another event was added in the meantime),
`ValidationError` `investigation_mismatch`, and the errors of `load_json`,
`validate_contract`, `Ledger` and `write_atomic`. Side effects: appends one freeze event, also for a failure, and
replaces the file. A draft that would not be valid once frozen is refused before either is touched.

### `draft_contract`

```python
draft_contract(path: Path) -> dict[str, Any]
```

Reads a draft with `tables`, `claims` and `documents`. It validates their shape, compiles the rule and
checks the document list. It returns the draft as written, without stamping it or checking unrelated sections.
It can raise the errors of `load_json`, `schema_invalid`, `rules_invalid` and `contract_invalid`. It writes nothing.
Use `load_contract` for full validation.

### `record_example`

```python
record_example(contract_path: Path, example_path: Path, *, ledger: Ledger, actor: Actor) -> PhaseResult
```

Records in the ledger that a session worked an example for the contract's tables, claims and documents, which
`freeze_contract` needs. `actor` is the example's author, as `author` of the example names it, in the role
`scaffolder`, in a session dedicated to this example. The example and its raw files lie below the folder of the contract.
Recording verifies document and copy hashes and checks the author's own rule. It leaves contract quote
matching to freeze. A wrong number or outcome of a case is
`worked_example_mismatch`, a missing place in the documents or a missing case `example_incomplete`. The contract need
not list the example yet. The outputs are `example` (its SHA-256) and `rules_digest`; `data.dropped` names the author's
tables that no claim uses. Raises `PolicyDeniedError` `same_session` and `role_not_allowed`; `ValidationError`
`example_outside`, `example_changed` (a raw file), `invalid_json`, `schema_invalid`, `reading_not_supported`,
`document_changed`, `worked_example_mismatch`, `example_incomplete`, `investigation_mismatch` and the errors of
`load_json` and `draft_contract`. A missing or unreadable file gives `file_missing` or `file_unreadable`.
Ledger errors also apply. Side effects: appends one event `record_example`, also for a failure, whose message gives no detail of the
example. It is no phase of the order.

### `register_sources`

```python
register_sources(run: Run, registry_path: Path) -> PhaseResult
```

Stores the data-sources registry as the asset `registry`. A frozen or prospective contract needs its freeze event
first. The registry may list hosts that this contract does not allow, because investigations share it. Raises
`PreconditionError` `correction_not_opened` when another edition is current and no correction was opened, and the
errors of `load_registry` and of every phase.

### `acquire_sources`

```python
acquire_sources(
    run: Run,
    requests: Sequence[Mapping[str, Any]],
    *,
    credentials: Callable[[str], Mapping[str, str]] | None = None,
    transport: Callable[[str, Mapping[str, str], float], Response] | None = None,
) -> PhaseResult
```

Fetches or copies each requested file into the store, and stores the asset `sources`. Each request has `source_id`,
which must be registered, and either `url` or `path`. The asset lists the `id`, `url` and `sha256` of each file,
sorted. A local file is recorded as `local:<source id>`. A download, including its redirects, may contact only
hosts that both the contract and the source's `endpoint_hosts` allow. Raises `ValidationError` `request_invalid`
and `duplicate_source`, `PolicyDeniedError` `source_not_registered`, and the errors of `fetch_url`, `public_url`,
`Store.ingest_file` and every phase. Side effects: network requests and stored objects.

### `decode_population`

```python
decode_population(run: Run) -> PhaseResult
```

Reads every source file with the lab's reader, and stores its rows in packs, listed by the asset `observations`:
`{"packs": [{"sha256", "units", "rows", "names"}]}`. A line of the pack `sha256` is one row,
`[unit_ref, table, source_sha256, ref, values]`, with `values` the texts in the order of the table's fields. Rows are
ordered by unit, table, key, source and `ref`, so the order of the reader changes nothing. A pack holds the rows of
whole units, and closes at 4,000 units or after the unit that brings it to 200,000 rows, whichever comes first.
`names` is a
pack of `[unit_ref, tables that have a row]`, one line for each unit. Rows are sorted on disk, in the store's scratch
folder, so only a bounded number of them is in memory.

Raises `ValidationError` `observation_invalid` for a row of the wrong shape, of an unknown table, or without exactly
the table's fields as text, `duplicate_record` (the same unit, table, source file and `ref` twice) or `unit_too_large`
(a unit with more than 1,000,000 rows, or whose rows of one claim would take more than 8 MiB of an evidence record or
hold more than 300,000 cells of number fields), naming positions and field numbers only, and the errors of the reader,
the store and every phase.

### `validate_population`

```python
validate_population(run: Run) -> PhaseResult
```

Checks the units of the packs against the expected pairs, and stores the assets `units` and `frame`. `frame` lists
the expected `[claim_id, unit_ref]` pairs, sorted. `units` is `{"expected": {claim_id: number of pairs}, "packs":
[sha256]}`: packs of at most 4,000 lines `[claim_id, unit_ref, present]`, in pair order. A pair is missing, `present`
false, when its unit has no row in any reported table of the claim. Missing pairs get no evidence but stay in the
frame. Raises `ValidationError` `expected_units_invalid`, `duplicate_unit` (a pair that `expected_units` lists twice)
or `out_of_frame` (a row whose table no expected claim of its unit uses), and the errors of the reader, the store and
every phase.

### `compare_readers`

```python
compare_readers(run: Run) -> PhaseResult
```

Runs the contract's second reader over the raw files, compares what it read with the packs of rows and the frame, and
stores the asset `second`, before any claim is decided. The program runs in a private folder of the store's `scratch/`,
below the data root, with copies of its listed files and of the raw files, with the path of `job.json` as its last argument, only `PATH`, `HOME`, `TMPDIR` and
`LANG`, and no standard input or output. `job.json` holds `sources` (the registry entry of each raw file, with `id`,
`sha256` and the `path` of a copy), `tables`, `claims`, `verdicts` (a boolean) and `output`, the file it writes, one JSON object per line:

- `{"rows": [unit_ref, table, source_sha256, [{field: text}, ...]]}`: every declared field, as text;
- `{"pairs": [claim_id, [unit_ref, ...]]}`: every unit each claim covers, with or without data;
- `{"verdicts": [claim_id, {unit_ref: word}]}`: for `lab` claims, `SAT`, `UNSAT`, `UNKNOWN` or `UNAVAILABLE`.

A claim may have several lines. Write at most 1,000 units or verdicts on a line. Bettong accepts at most
8 GiB for the output file and 64 MiB per line excluding its final newline. A larger output is
`second_reader_invalid`.

The rows of each unit must be the same multisets as ours, including exact stored UTF-8 bytes,
source attribution and multiplicity. Both ` 1.5` and `1.50` differ from `1.5`. Pairs must match the frame. This first pass sets `verdicts` to
false; a verdict line is `second_reader_invalid`. For `lab` claims, `build_audit_report` runs the program again
with `verdicts` true, compares rows and pairs again, and compares its verdicts with the records. The raw files of the store are hashed again after the program ran
(`object_corrupt`).

When the command's first word is not a listed file, the SHA-256 of the program it led to is in the event's outputs as
`second_reader_program`. Before relying on that comparison for audit, qualification, attestation or promotion,
Bettong requires the digest in both the matching comparison event and saved state, and checks the current
executable. Restore the original program if it changed. If an old comparison lacks a digest, repeat
`compare_readers` and all later phases. A missing or different pin gives `command_changed`. Finishing an
interrupted publication that already has a promotion event uses the sealed edition.

The asset holds `program_sha256`, `rows` by table, `pairs` by claim, `rows_sha256`,
`verdict_packs` and `differences`: for rows and pairs the counts by table or claim and the first 100, with their data.
Ledger and error messages carry counts only. With `none_because` no program runs, and the asset holds the reason.

Raises `ValidationError` `readers_disagree` (the asset is stored first and named in the failed event),
`command_changed`, `contract_drift`, `frame_mismatch`, `second_reader_changed` or `second_reader_invalid`; `BlockedError`
`second_reader_missing`, `second_reader_failed` or `second_reader_timeout`; `PolicyDeniedError` `budget_exceeded`,
also when the time left in the runtime budget cut the program's timeout short, or ran out while its output was read,
sorted or compared (the message names the second reader); and the errors of every phase. When Bettong itself is killed,
the program runs on, without a timeout; the next writer of the store removes its folder. A falsifier may run this
phase. A disagreement after attestation blocks promotion, as any failed phase does; a comparison that agrees is a new
result too, so it sends the investigation back to this phase, and every later phase runs again. The program's time and
output are limited to stop accidents: it runs as the same user, with the network and the disk, and from its folder
below the data root it could look into the store. This guards against accidents, not against an author who wants to
cheat. At a million units of 24 rows each comparison takes minutes, the program's own time apart.

### `check_population`

```python
check_population(run: Run, *, private_hourly: stream_correction.Request | None = None) -> PhaseResult
```

After preconditions and before deciding any unit, every attempt writes and fsyncs a fresh `results_started` ledger
event, including retries and exploratory runs. It pins the frame, units, observations, reading bases and an asset
containing the contract and Bettong version. A failed attempt proven to have completed zero decisions does not count
as exposure; an interrupted attempt without that proof does. Earlier missing assets block with `earlier_results_missing`.

Checks every expected pair that is not missing, a pack of rows at a time, and stores the asset `evidence`: `{"made_by",
"observations", "packs"}`. For each pack of rows and each claim with pairs in it, the sealed records are stored as one
pack of evidence, by `unit_ref`; a pack also closes after the record that brings it to 256 MiB of lines. A record whose
own line is over 16 MiB, which no replay kit takes, is `record_too_large`. `packs` lists them as `{claim_id, first,
last, records, sha256}`, sorted by `(claim_id, first)`. `made_by` holds `package`, `version`, `git_revision` and the
`actor` of this session. Raises `ValidationError` `frame_mismatch` unless the records and the missing pairs are the
pairs of `frame`, each once, and each pack's `names` are those of its rows. `decode_population`, `validate_population`,
`compare_readers`, `check_population` and the golden run raise `contract_drift` when `run.contract` was changed after the run was opened.
Bettong reads the unit's text for the claim, gives the checker the values, and writes `reported` into the record
itself: `{"table.field": value or null}` for every reported field the claim lists, null unless the table has exactly
one row for the unit and its text is readable. Published columns are named after these, such as `reported.days.mean`.

Each sealed record has `late` reading IDs and `dropped` earlier bases. All readings are decided, but `verdict`
uses only those in time. Missing values needed only by a late reading do not remove a timely decision.
`with_late` gives the result using all readings. With no timely reading the result is `UNKNOWN` with
`declared_late`. A dropped earlier reading prevents an `UNSAT` and gives `UNKNOWN` with `reading_dropped`.
The second reader compares the raw lab decisions. A decisive lab result must replay even when it was late.
The audit counts a decision with a missing or invalid listed record cell once under `decided_with_gaps`.
Qualification, attestation and promotion derive the marks from the ledger again and refuse a mismatch
(`lateness_mismatch`). Coverage and published CSV use the headline verdict.

For each unit, history starts at its earliest counting event in this investigation, across sessions and versions,
including golden pairs. Bettong compares with the one earlier claim sharing the most reading bases; ties prefer the
same claim ID, then the smallest ID. A basis hashes verdict-bearing declarations, used fields and table properties,
cited documents' effective dates and, for `lab` claims, checker files. Names and descriptions alone do not change it.
A lower timeout than an earlier one makes a reading late; a higher one does not. A new unit has no prior exposure.
A new claim on seen units is marked `added_after_results` and its pairs are UNKNOWN in the headline; coverage can
then block promotion. Changes to shared fields' row text are counted as `data_changed`, separately from lateness.
Earlier verdict changes are reported as not recorded when no completed earlier check is available.

A decisive checker verdict needs a second method to decide the same derivation: the solver for
`smtlib`, the re-decider for `lean-input`, or the replay adapter for `exact`. When `solver.independent.engine` is
`lean`, the re-decider decides every such unit too. Each method's verdict is recorded as a subclaim named
`method:<name>`. `check_agreement` combines them, so a disagreement is `ERROR`.

A `linear` claim runs no lab code: Bettong decides it from the contract's readings and the unit's rows, in the run's
worker processes, a pack of rows and claim at a time, and checks each decision before it stores it. Its record has
derivation kind `declared`, holds the decision as payload and the rows, and no second method runs here. When
`solver.independent.engine` is `lean`, `qualify_investigation` and `attest_publication` give every
certificate to the program of `solver.independent.command`, which speaks as `lean/` (`bettong-check`) does. A unit is `UNAVAILABLE` by the same rule 2 as below, for
every number that a reading uses. A unit whose solver timed out is decided once more, alone, after the others. Records
of `lab` claims hold the rows too. The results and stored bytes are the same for any number of workers.

The checker's verdict then goes through these rules, in this order. Golden units, negative controls and synthetic
cases go through them too.

1. `ERROR` stays `ERROR`.
2. The pair is `UNAVAILABLE` when a number the claim needs is not there: a reported number field that it lists is not
   `ok` in every row of its table, or the table has no row (a field that only another claim lists never helps); a
   record number field that it lists is `ok` in no row; or one of its record tables has no row for the unit.
3. Otherwise it is `UNKNOWN`, with a subclaim `data:<reason>`, when the rows cannot be relied on: `no_row` or
   `repeated_row` (a reported table), `missing_key`, `not_a_number` (a key of kind number), `repeated_key`, or a listed
   number or number key that breaks its field's `whole` (`not_whole`) or lies outside its `min` and `max` (`outside_range`). The
   value stays visible in the evidence.
4. Otherwise, differing expected and observed counts make `SAT`, `UNSAT` and `TIMEOUT` `UNKNOWN`.
5. A `SAT` or `UNSAT` without any `recomputed` value is `UNAVAILABLE`.

A number whose lowest-terms text is longer than 1,000 characters is `invalid`. Subclaim ids that start with `data:` or
`method:` are Bettong's. A name in `recomputed` may be `field` or `table.field`. A value is `claim_invalid` when it is
blank, when it is given for a `table.field` of a record table that is null in every row, or for a `field` that is null
in every row of every listed record table that has it; null means no value. A record's `source` names one file: with reported tables
from several files that is a known limit.

Solver and re-decider calls are charged to `solver_calls` before they run; for `linear` claims the most a pack can need
is reserved before it is decided, and settled with the true number afterwards. The run state is saved with every
charge before the call it pays for, so a process that is killed or interrupted leaves it spent. Raises `BlockedError` `checker_missing`
or `second_method_missing` (a `lab` claim), `PolicyDeniedError`
`command_not_allowed` or `budget_exceeded`, `ValidationError` `engine_mismatch`, `claim_invalid`, `command_changed`,
and the errors of
`build_evidence`, the adapters and every phase.

### `build_audit_report`

```python
build_audit_report(run: Run, *, window: str, private_hourly: stream_followup.Request | None = None) -> PhaseResult
```

In the development hourly profile with a frozen `x_stream_inventory`, the operator can audit the
first exposure of the daily mean and maximum. The private `stream_audit` asset uses
`bettong.hourly-first-audit/1`. It binds the decision event, ordered manifests, contract, engine,
documents and worked example. A fresh replay verifies each pair before the report counts verdicts,
reasons, wider fits and decisions with gaps. The phase returns counts, claims, headline and gate
failures. A successful audit can report a failed gate. Only audit retries may follow the decision
before a rebuild. Streaming corrections, restricted sources, promotion and kit export
remain unsupported. Reader staging uses at most six separate sandboxed processes and reduces
concurrency when the joint reservation exceeds the store cap.

Before running a new synthetic scale investigation, freeze a separate `truth.json` for each
edition. The contract extension `x_stream_truth` pins its canonical SHA-256. The
`bettong.scale-truth/1` object contains `inventory`, the digest of `stream.json`, the exact
`unknown` total and an ordered `parts` list. Each entry contains `part`, `unknown` and
`decision_sha256` over the independent uncompressed answer bytes, including reasons and flags.
Set `promotion.max_inconclusive` to that exact total. Budget two acquired source files per part.
Preserve the independent calculation and compare every answer byte separately during qualification.
The engine checks each digest and count against retained expectations during decision and replay.
Earlier unpinned diagnostics cannot qualify as scale trials.

For pack-based investigations, this phase audits the evidence against the pairs of the stored `frame`, and refuses (`frame_mismatch`) when the reader now
expects others, and stores the asset `audit`. `window` describes the
period covered. The frame kind follows the contract's mode. Low coverage is recorded here and stops
`qualify_investigation`. The audit's `headline` counts units, fits, contradictions, undecided and unavailable
pairs, fits per reading and the best single reading, reading dependence, late and dropped readings, verdict changes,
contradictions at wider limits and decisions with missing values. Its history reports added claims, changed data,
previously expected pairs that are no longer expected, and changes to promotion, golden verdicts and descriptions.
The manifest places the headline before formatter text and includes it in the claim digest.

Every claim is checked by now. If there are `lab` claims and a second reader, this phase runs it again with
`verdicts: true`, requires the same rows as the first pass, and stores `second_verdicts` as an output and audit input.
The second reader's verdicts of `lab` claims are compared with the records,
pair by pair: `SAT` against `UNSAT`, or a decided record without a verdict of the second reader, is a disagreement.
The audit's `second_reader` counts for each `lab` claim the pairs that both decided alike (`agreed`), and those that
only one side decided (`second_decides`, `first_decides`). Raises `ValidationError` `verdicts_disagree` (the counts and
the first 100 are an asset, the output `disagreement` of the failed event), and the errors of `build_audit`, the reader
and every phase.

The manifest's `result` ends with one sentence on the second reader, with the number of rows and pairs it agreed on,
and for `lab` claims the number of verdicts both decided alike. It goes on to count the verdicts that one reader only
decided, when there are any, and, when there are `linear` claims beside `lab` claims, to say that verdicts are compared
for `lab` claims only. Without a second reader it is `No second reader: <reason>`.

A contract that can be promoted is refused by the gate (`second_reader_undecided`, at qualification, attestation,
promotion and in a kit with an attestation or an attested, promoted or retired manifest) when a pair of a `lab` claim was decided by one reader only. Undecided on both sides passes.
The gate also holds the counts to the claims (`audit_mismatch`): `agreed` and `first_decides` add up to `compatible` and
`contradictory`, `second_decides` is at most the rest of `expected`, and each table of a claim has at least as many rows
as the claim has decided pairs. Verdicts of `linear` claims are not compared.

The documents are checked again (`document_changed`). With a worked example, both readers also read its raw files,
before the population, and their rows must be those of the cases (`worked_example_mismatch`, naming the case and the
side `reader` or `second_reader`). For each example file the second reader receives the same source
fields as for population files. Its synthetic registry entry identifies a static local file with no credentials.
The comparison and qualification events include the file hash in `inputs.example_file`. The `example` asset
contains the facts used to build the audit.

### `qualify_investigation`

```python
qualify_investigation(run: Run, *, golden_path: Path, private_hourly: stream_followup.Request | None = None) -> PhaseResult
```

For the closed hourly development profile, qualification requires frozen `x_stream_truth`.
It rechecks the documents and worked cases, golden cases, controls and installed proof,
runs the packaged checker on the worked and golden certificates, recomputes every decision
and compares the entire rebuilt audit with the latest successful audit. For each contradiction
it checks both answers against the independent reference and reconstructs the review entries
from exact source values. A private, size-limited index sorts full group membership hashes.
Only the selected entries and group digests persist in `review`. The `stream_qualification`
receipt binds these to the results, contract, audit and pre-qualification ledger head.
It grants no attestation or promotion authority. A verifier still has to draw a fresh
post-commit sample, repeat the independent read and all required checks on the candidate.
The remaining description covers the evidence-pack path.

Runs every gate that needs no attestation, and stores the assets `qualification` and `review`. Retrieve the latter with `run.store.get_asset(run.state.digests["review"])`. See [REVIEW.md](REVIEW.md) for selection and the review gate. Every phase from here on counts again
from the packs of evidence, and never trusts a stored count. A record of another source than the run acquired, or an evidence asset that is not an index of packs, is
`evidence_mismatch`,
here and in every later phase. The gates are those of `can_promote`, applied to an audit rebuilt from the evidence,
plus a replay of every decisive record and of every `declared` record. The documents are checked again, and every
case of the worked example is decided as a golden unit is, `lab` claims by the checker, charged in the same way; its
verdict must be the case's (`worked_example_mismatch`). A `declared` record in which some result
rests on the solver's word is decided again, and a different result is `verdict_mismatch`. The rows of every record,
`lab` or `declared`, must be exactly the unit's rows of the claim's tables in the packs of rows
(`evidence_mismatch`). The asset's `unproven` counts, per `linear` claim, what a replay kit counts: the records in
which some result rests on the solver's word, whatever deciding them again found. A solver that times out after less
than the contract's time, because the runtime budget is nearly spent, is `budget_exceeded`, never `UNKNOWN`: in every
phase that solves. When `solver.independent.engine` is `lean`, every certificate of every `declared` record,
and of every golden unit and worked case of a `linear` claim, also goes to the program that `solver.independent.command` names. It
reads one JSON line for each and answers `true` or `false`, as `lean/` (`bettong-check`) does: no adapter, one process
for a pack of records, within the command's `timeout_seconds`. `solver_calls` is charged one for each such record
before the first call. A certificate it does not accept is `verdict_mismatch`, a program that cannot start
`redecider_missing`, and another exit status, a time-out or anything but one answer for each line `redecider_failed`. A
line may carry the unit's rows (`lean/README.md`); a process that gets one is first given a known true line of that kind,
and unless it answers `true` the error is `checker_rows_unsupported`: pin the checker of this version of Bettong. This
program and a lab's re-decider get at most the runtime left; a time-out so shortened is `budget_exceeded`.
The golden run checks exactly the pairs of `regression.expected`: a unit of the
golden file that no claim lists is `unexpected_unit`. The same gates apply again in `attest_publication` and, except
the replay, in `promote_publication`. The golden file must be decodable by the reader. Raises `BlockedError`
`not_qualified`, naming every failed code. That is also the code when the budget or an interrupt cuts the replay short
after a failure was found. The asset is kept, and its digest is in the blocked event. Raises `PreconditionError`
`golden_drift`, `no_negative_controls` or `redecider_missing`, `BlockedError` `redecider_failed`, `ValidationError`
`audit_mismatch`, `frame_mismatch`, `verdict_mismatch`, `verdicts_disagree` or `command_changed`, and the errors of `check_population` and every phase.

### `build_publication_candidate`

```python
build_publication_candidate(run: Run) -> PhaseResult
```

The hourly development profile returns a private `bettong.hourly-candidate/1` asset in
`stream_candidate` and its logical `claim` digest. The operator must rebuild the qualified
selection and satisfy the independent review gate. A blocked review can receive further
findings before another attempt. The claim binds the frozen plan, inventory and frame,
ordered logical results, audit counts and headline, regression, review history and the
exact evidence CSV digest and byte length. The candidate separately binds the ledger
head and physical evidence. No publication pointer changes. Remove a custom formatter
after a `stream_formatter_unsupported` preflight refusal before retrying.

For evidence packs, the phase works as follows.

Builds the manifest and its files from the evidence after checking review coverage and findings, and stores the asset `manifest`, with the outputs `claim` (the
claim digest) and `audit`. A frozen or prospective contract needs qualification, and gives a candidate. An
exploratory one needs only the audit, and gives a preliminary manifest that can never be attested. Nothing is
written outside the store. Raises `PolicyDeniedError` `preliminary_not_allowed`, `PreconditionError`
`correction_not_opened`, and the errors of `derive_publication`, `build_manifest`, the store and every phase.

### `attest_publication`

```python
attest_publication(run: Run, *, golden_path: Path, trusted_claim: str | None = None,
                   trusted_head: Mapping[str, Any] | None = None) -> PhaseResult
```

The hourly development profile requires the independently obtained logical claim digest
and successful candidate event head (sequence and hash). A fresh verifier session reruns
the worked example, second reader, complete decision comparison, controls, golden cases,
audit and review selection. The random draw uses the committed claim and event. Every
Lean question consumes solver budget before its batch starts. A substantive disagreement
prevents another draw. The private `stream_verification` receipt records the sample,
reread and recomputation counts, plus the attestation about that exact subject. Older
private diagnostics without the CSV commitment remain ineligible for delivery.
No edition or publication pointer changes. After a
checkpoint write failure, close and reopen the run to reconcile the ledger before retrying.

For evidence packs, omit both trusted arguments.

Verifier only. It runs every check again in the verifier's session, using this session's adapters: the audit, the
replay of each decisive record and each `declared` record, the comparison of every record's rows with the packs of
rows, the golden regression, the negative controls, and the manifest. The second reader runs again over the raw files,
and its rows, pairs and verdicts are compared with the packs in the store; what the audit says of it must still hold
(`audit_mismatch`). Then it signs the candidate's claim digest. It stores the assets `verification`, `attestation` and
`attested`. The session that `audit.made_by` names may not attest, whatever the ledger says (`same_session`). The raw
files are hashed again. The documents, the example and its raw files must still have their hashes
(`document_changed`, `example_changed`), and unless the contract is exploratory the ledger must hold the record of the
example pinned by the freeze (`example_missing`). Attestation checks the author's identity and activity,
compares the two rules again and checks case arithmetic, outcomes, coverage and objections. It recomputes
case counts, reviewer notes, near-miss exceptions and ledger facts independently of the stored example asset.
A difference from the audit gives `audit_mismatch`. It does not rerun case adapters. Promotion checks the
ledger again, including when completing a previously recorded edition.
A machine without the listed files is `second_reader_missing`, as is one without the program that runs them.
Raises `PolicyDeniedError` `same_session` and `exploratory_not_promotable`, `BlockedError` `not_qualified`,
`second_reader_missing` or `formatter_missing`, `ValidationError` `candidate_mismatch`, `readers_disagree` (the asset
is the output `reread` of the failed event) or `verdicts_disagree`,
and the errors of `qualify_investigation`, `validate_manifest` and every phase.

### `promote_publication`

```python
promote_publication(run: Run, *, publication_dir: Path, allow_private: bool = False,
                    private_hourly: bettong.stream_edition.Request | None = None) -> PhaseResult
```

For a first private hourly edition, an operator supplies `allow_private=True` and
`bettong.stream_edition.Request(trust, deadline, reserve)`. Obtain the three SHA-256
values for `bettong.stream_kit.Trust(claim, candidate, verification)` independently.
The last two identify the successful ledger events. Use the original absolute monotonic
deadline. The reservation callback must admit each additional byte allowance against
the shared budget and keep it charged throughout the operation. It must raise on refusal.

Choose an unused absolute child of an existing private directory outside the store.
An occupied destination fails preflight with `stream_delivery_preflight`. A fresh
path may then be supplied. By default, successful delivery installs `edition.json` and
`evidence.csv` and sets only `stream_latest`. Subsequent phase calls refuse with
`edition_committed`. For an interrupted delivery after the ledger commit, reopen
the run and call `bettong.stream_edition.resume_delivery(run, destination, request,
trusted_event=promotion_hash)` against the independently retained promotion event.
A changed destination, failed binding or damaged file blocks recovery. The profile
supports opening a correction and private replacement delivery. Public distribution remains disabled.

A new frozen synthetic contract with pinned `x_stream_inventory` and `x_stream_truth` can set
`extensions.x_stream_csv` to `on-demand-v1` before freezing. This commits the mode, SHA-256
and byte length to the claim and installs only `edition.json`. Candidate creation, attestation,
promotion, recovery, inventory creation, export and replay regenerate and hash the complete CSV.
The raw evidence, results and original claim order remain required. Existing two-file deliveries
still require their original CSV.

To receive the CSV, use `bettong.stream_promoted.consume_csv(store, ledger, trust, work,
inventory=..., delivery=..., workers=..., deadline=..., reserve=..., write=...)` with a read-only
store, independently retained promotion trust and inventory, and an empty private work directory.
Pass the original delivery directory locally and `None` for a disconnected kit. The call replays
the edition first. The trusted private sink must reserve its own capacity and return the exact
number of bytes accepted for each chunk. Keep output private and provisional until the call
returns the final digest and length receipt. Discard provisional output on any failure.

For evidence packs, omit `private_hourly`. The call records the attested candidate as the current edition in the ledger, then writes it to `publication_dir`, which
must exist. The ledger event comes first, and it is added only if no other event was added since the gates were
judged. The edition is `<slug>-<claim16>.json` and its files are `<slug>-<claim16>-<name>`. A superseded edition
gets `<slug>-<old16>-retired.json`. Files already there must hold the same bytes. Running the call again finishes a
recorded edition that was cut short. Raises `BlockedError` `not_promotable`, `attestation_outdated` or
`formatter_missing`; `ValidationError` `attestation_not_recorded`, or `frame_mismatch` when the reader now expects
other pairs than `validate_population` judged, at a first promotion only, since finishing a recorded edition does not
ask the reader; `PolicyDeniedError` `same_session`; and
`PreconditionError` `ledger_moved` (retryable), `correction_not_opened`, `edition_elsewhere`, `edition_missing`,
`superseded_edition_missing`, `publication_conflict` or `write_failed`. Side effects: appends one event, writes the
files, and sets the store's `latest` pointer.

### `replay_evidence_record`

```python
replay_evidence_record(run: Run, digest: str) -> PhaseResult
```

Replays one evidence record, at any time and in any role, and leaves the state's phase and digests alone. A `declared`
record is checked against its own rows; the checker that qualification asks is not run here. `digest`
is the record's own digest (`invalid_digest` for anything else in form). It is looked for in the packs of every
evidence asset that the ledger names, the newest first, so records of earlier editions are found too
(`object_missing`). Each pack is hashed once per call. A pack or evidence asset that cannot be read is passed over;
when the record is not found elsewhere, its error is raised, since it may hold the record. The result's data holds `status`, `verdict` and `detail`, as in
`ReplayResult`. A `declared` record is checked against the contract of the run, and what rests on the solver's word
is decided again. An inconclusive replay is not an error. The event names the record's digest, also when the replay
fails. Raises the errors of the store, `replay_evidence`, the solver, the re-decider and the replay adapter, and every
phase. When
the re-decider decided the record, or `solver.independent.engine` is `lean`, it must derive the verdict again too: a different
verdict is `verdict_mismatch`, a missing binary `redecider_missing`, another program `command_changed`, and a missing
adapter `second_method_missing`. Neither this nor the batch gives the certificates of a `declared` record to the program
of `solver.independent.command`: only qualification and attestation do.

### `replay_evidence_records`

```python
replay_evidence_records(run: Run) -> PhaseResult
```

Replays every record of the state's evidence, once each and in the order of the packs, each as `replay_evidence_record`
does, holding one pack at a time, and records one event for all of them. It leaves the state's phase and digests alone.
The result's data holds the counts `verified`, `inconclusive` and `failed`; `unverified`, the first 20 records not
verified, each as `claim_id`, `unit_ref`, `digest`, `recorded`, `status`, `verdict` and `detail`; `blocking`, the first
record with a recorded `SAT` or `UNSAT` that was not verified, or None; and `stopped`, None or the code of what cut the
batch short (`budget_exceeded`, `object_corrupt`, `verdict_mismatch`, `interrupted`, `internal` and the like). A record
whose replay raises is `failed`, with the error code as its `detail`, and the batch goes on; then, unless something cut
it short, the first such error is raised. A `verdict_mismatch` ends the batch at once and is the error raised, so that
the contradiction is in the ledger before anything else is replayed. The event's outputs `replayed` and `replay` are
the evidence and data as assets, also on a failure; `replay` is absent when the data could not be stored. Raises
`PreconditionError` `evidence_missing`, the errors of `replay_evidence_record` on a record and of the state's packs,
and every phase.

### `open_correction`

```python
open_correction(run: Run, *, reason: str, private_hourly: stream_correction.Request | None = None) -> PhaseResult
```

For the private synthetic hourly profile, first freeze a higher contract version in the same ledger.
Supply a `bettong.stream_correction.Request` with the independently held original promotion trust,
inventory digest, original delivery directory, exact current ledger head hash, monotonic deadline and
joint reservation callback. Opening archives the original ledger prefix, freshly replays the predecessor
and commits its exposure, the superseded edition and a charged checkpoint. It keeps the original pointer.
After an interruption following the append, reopen as the same operator and call
`stream_correction.resume_opening(run, request, trusted_event=opening_event_hash)` with a fresh
deadline, the original setup head and an independently held hash of the committed opening.
With no new storage settings the development path stops at opening. For a new synthetic
correction, select on-demand CSV and bind `x_stream_selection` and `x_stream_delta` to
the canonical digests of `selection.json` and `delta.json` before freezing. Supply the
original inventory as `original.json` and the corrected inventory as `stream.json`.
Only the fixed synthetic generator profile is supported. Each part must contain at most
100,000 units in complete 24-hour groups. The independent selection must identify
exactly 1% of units in each part. Only those hour-00 values may increase by one tenth.

Pass `private_capacity` to `Run.open` for this mode. The callback returns the positive
store ceiling already reserved against the investigation budget. Hold the reservation
for the session. Account for physical allocation, all other investigations, ledger and
state files, staging and portable copies separately in the joint monitor.

After opening, register sources and pass the complete set of local patch files to
`acquire_sources`, each named with its SHA-256 followed by `.json`. The source ID
identifies the reconstructed target. Every attempt reserves and charges the full
logical request before installing patches. Failed and interrupted attempts retain the
charge. A new attempt requires a new reservation. Reader phases reconstruct private
copies from authenticated original files and patches. No corrected raw copy is retained.

After interruption between a sparse intake ledger append and checkpoint save, reopen
as the same operator and call `stream_correction.resume_phase(run, trusted_event=event_hash)`
with the independently recorded event hash. A committed reservation or failure leaves
the previous successful phase in place. Retry acquisition with a fresh budget check.
After both readers agree, pass a fresh request to `check_population` as `private_hourly`.
Use the independently held head after comparison, the original promotion pins, the original
delivery and the remaining deadline. The operator replays the predecessor, checks shared
rules and frames, then commits a fresh start before computing corrected results.
The transition records data and verdict changes per claim. Both decision lines must
match byte for byte outside the independently frozen selection.

Use `stream_successor.recompute(store, ledger, trusted, request, work, workers=n)` with
a read-only store, the independently held terminal head, the original request bindings,
a remaining deadline, reserved capacity and empty private scratch outside the store.
This reruns the predecessor and corrected calculations and checks the transition.
Recover a synced success with `stream_successor.resume_terminal(run, request, trusted_event=event_hash)`
as the original operator. A pre-start failure can use `resume_phase`. An unresolved
start blocks another attempt, including after a crash that left partial results.
For corrected audit, qualification, review sheets and findings, supply
`private_hourly=stream_followup.Request(prior, terminal, head)` to each phase.
Keep the comparison head in `prior` with the original promotion receipts, reservation
and remaining deadline. Pass the independently recorded corrected decision event
hash as `terminal`. Update `head` to the current trusted ledger hash after each step.
Use an operator session for audit and qualification and an independent falsifier
session for review. Each rebuild checks both editions against the transition.
A blocked qualification retains its completed failure report, review selection and
resource charge. It leaves the audit in place. Resume an interrupted state write
with `stream_followup.resume(run, request)` under the committing actor, with the
independently held hash of the new event as `head`.

The operator can then call `build_publication_candidate(run, private_hourly=request)`.
This rechecks historical relevance, current findings, both editions and the exact CSV.
Keep the returned claim digest and the new candidate event head independently.
Use a fresh verifier session and call `attest_publication` with `golden_path`,
`trusted_claim`, `trusted_head` (the candidate sequence and hash), and
`private_hourly` (the updated follow-up request with the current ledger hash).
The verifier repeats the reader comparison, rebuilds both editions and the corrected
claim, and checks a fresh global sample and bounded Lean certificates. A synced
attestation can be recovered with `stream_followup.resume` by the same verifier.
The predecessor pointer remains unchanged until private promotion completes.

Obtain the two independent receipts for the original promotion and corrected verifier.
Use `stream_corrected_kit.Trust(previous, previous_inventory, subject)` with a read-only
store and the verifier-ended ledger for `stream_corrected_kit.index`. Retain its digest
separately. Supply it to `stream_corrected_kit.replay`, `export` or `consume_csv`.
The paired kit verifies the historical sample receipt and recomputes both populations.
It cannot establish a later promotion.

For the private corrected delivery, use `stream_replacement.Request(paired, inventory,
previous_delivery, head, deadline, reserve)`. Keep the original delivery unchanged.
Pass the current independently held ledger hash as `head` and this request as
`private_hourly` to `promote_publication` with `allow_private=True`. The operator
replays both editions before committing. If interrupted after commitment, the same
operator calls `stream_replacement.resume_delivery(run, destination, request,
trusted_event=promotion_hash)` with the pre-commit head and remaining deadline.
Use `resume_failure` only to recover a synced failed attempt. The prior pointer
moves only after the new private directory is checked.

Retain `stream_replacement_kit.Trust(paired, inventory, edition, promotion)` and
the separate final inventory from `stream_replacement_kit.index`. Use these
with `stream_replacement_kit.export`, `replay` and `consume_csv` on the promoted ledger.
Pass the original directory as `previous_delivery` to export. Keep the destination
outside the store and both private deliveries. Treat all chunks sent to `write` as
provisional until the final receipt authenticates the exact CSV bytes.
For a disconnected export, set `delivery=None` and use an empty private work
directory outside the copy. Both editions and the exact corrected CSV are
recomputed. This development profile requires the pinned Parquet writer and
does not authorize public distribution.

For other profiles the operation works as follows.

Starts a new edition that supersedes the promoted one, under this contract or a newer version of it. The new
state keeps only `supersedes`, the asset of the edition to replace, and what was spent. Every phase must then run
again from `register_sources`. The old edition stays as it is until `promote_publication` retires it. `reason`
goes to the ledger for a public correction, so it must hold no data. Private corrections omit the reason. Raises `ValidationError` `reason_missing` or
`attestation_not_recorded`; `PreconditionError` `no_promoted_edition`, `edition_elsewhere` or
`contract_version_older`; and the errors of `Store.get_asset`, `validate_manifest` and every phase.

### `frozen_as`

```python
frozen_as(events: Iterable[Mapping[str, Any]], version: int) -> str | None
```

Not in `__all__`; the CLI uses it. Returns the content hash that the first freeze of `version` pinned, from the
ok `freeze_contract` events, or None. Pure.

### Review and private exports

```python
review_contradictions(run: Run, findings_path: Path, *, private_hourly: stream_followup.Request | None = None) -> PhaseResult
record_finding(run: Run, finding_path: Path) -> PhaseResult
review_sheets(run: Run, directory: Path, *, private_hourly: stream_followup.Request | None = None) -> PhaseResult
export_summary(run: Run, path: Path) -> PhaseResult
export_kit(run: Run, out_dir: Path, *, allow_private: bool = False, workers: int | None = None) -> dict[str, str]
```

In the first hourly development investigation, an independent falsifier can use
`review_sheets` and `review_contradictions` after successful qualification. Each attempt
checks the ledger suffix and rebuilds the qualification, including the golden and control
checks, complete replay and review membership. The reviewer environment needs the
regression adapters and solver. A private sheet set is installed as one directory only
after the selected records and all group identities have been checked. A partial submission
records only the listed findings. Streaming publication and promotion remain unavailable.

`review_contradictions` records a falsifier's strict JSON list, including a partial list. `record_finding` records one
rule finding after results. Both store validated findings privately and return the `findings` asset digest. They raise
`finding_invalid`, `citation_not_found`, `same_session` or `findings_missing` as applicable. `review_sheets` writes
private sheets to a new or empty mode-0700 directory outside Git and raises `same_session`, `restricted_source`,
`phase_out_of_order`, `findings_missing` or `write_failed`. All three also raise phase errors.

`export_kit` checks current ledger findings and restrictions before writing. A restricted kit requires
`allow_private=True` and a private parent directory. Verification checks the checksummed `PRIVATE` marker and returns
`KitResult.private`. A public review history that disagrees with its counts or digest gives `review_mismatch`.
Attestation counts must match the manifest (`attestation_mismatch`). `export_summary` writes a fixed aggregate for a current completed restricted edition to a new
path, after checking the ledger. It raises `disclosure_denied` when the disclosure rules fail and `restricted_source`
when restrictions have changed. The review gate also raises `contradictions_unreviewed`, `contradiction_in_doubt`,
`findings_missing` or `same_session`. Corrections can raise `correction_not_supported`. See [REVIEW.md](REVIEW.md)
for the input grammar, independence rules and disclosure limits. These calls also raise the errors of their phases.

## bettong.scaffold

### `init_investigation`

```python
init_investigation(slug: str, into: Path, *, data_env: str | None = None) -> InitResult
```

Writes the investigation tree into the repository folder `into`, and records one scaffold event in the
investigation's ledger. `slug` is lowercase letters, digits and hyphens. Its module name replaces hyphens with
underscores. `data_env` names the environment variable that holds the data root, by default `<MODULE>_DATA_DIR`.
All checks run before the first write. A failure part-way removes only what this call created. Raises
`ValidationError` `slug_invalid` (bad pattern, Python keyword, stdlib module name, `bettong` or `tests`) or
`data_env_invalid`; `PreconditionError` `target_missing`, `path_unsafe`, `scaffold_collision` (every colliding file
is listed), `shared_file_invalid` or `write_failed`. Side effects: creates folders and files with `O_EXCL`. It
never overwrites a file and never follows a symbolic link.

### `InitResult`

```python
InitResult(created: tuple[Path, ...], reused: tuple[Path, ...], data_env: str, next_action: str) -> None
```

`created` lists the absolute paths this call wrote, including the ledger. `reused` lists the valid shared files it
left untouched. `next_action` tells the agent what to do next.

## bettong.cli

`bettong compile CONTRACT --json` validates the declaration and prints its plan version, SHA-256,
claim IDs, routes, reasons and pair limits. It opens no source data and starts no reader or solver.
The development compiler accepts declared linear claims. It refuses lab callbacks with
`lab_claim_unsupported`, numeric `where` filters (`at_least`, `at_most`) with `range_filter_unsupported`, a `tested_by` table with
`tested_by_unsupported`, and invalid
or out-of-range slow limits with `slow_limit_invalid`.
A claim with joint equations, uncertain whole numbers, unbounded unknowns or potentially shared
extrema takes the slow route. The default is 100,000 pairs per slow claim. Set the claim's
integer limit in `extensions.x_slow_pair_limits` up to 1,000,000. Compilation alone authorizes no decisions.
See [logical tree encoding](TREES.md) for the development commitments.

The `bettong` command. Every command also takes `--json` and `--debug`. An empty path argument is a usage error
(`usage_invalid`, exit 2), in a lab's own command line too. When stdout does not take the envelope, for example
because its pipe is closed or it was closed at start, the log line has the code `write_failed`, and the exit code is not 0.

- `capabilities` prints the capability manifest.
- `review` writes or submits independent findings. See [Review contradictions](REVIEW.md) for the arguments and roles.
- `kit --contract FILE --ledger FILE --data-dir DIR --agent-id ID --session-id ID --out DIR
  [--workers N] [--solver {none,z3}] [--allow-private]` opens the current run for writing, exports its checked audit,
  then verifies the new kit. The default needs no solver. Use `--solver z3` for SMT and the lab's own `kit`
  command for exact or Lean payloads that need its adapter. An inconclusive replay leaves the kit in place and
  gives `replay_inconclusive` (exit 3). Missing methods for decisive records never count as verification.
  The result uses the same fields as replay, including `verified`, `inconclusive` and `fully_replayed`. Private
  output shows only the kind, privacy flag, overall replay status and limits. Use a new output directory.
  Export can also give the errors of `Run.open`, `export_kit` and `verify_replay_kit`.
- `doctor --data-dir PATH [--contract PATH]`: checks Python, the data directory, the store lock and a contract.
  Changes nothing.
- `init SLUG --into PATH [--data-env VAR_NAME]`: scaffolds an investigation into a consumer repository. Refuses to
  overwrite files.
- `validate {contract,registry,manifest,evidence} PATH [--formatter MODULE:ATTRIBUTE]`: validates one file. With
  `--formatter`, a file in the kit's `evidence/` that its audit does not list is `kit_unlisted_file`.
- `example --contract PATH (--print | --frame FILE | --example FILE) [--ledger PATH] [--agent-id A --session-id S]
  [--role R]`: the worked example of a contract, for a session that has not seen it. `--print` gives what the author is
  told in plain text, or `data.for_author` with `--json`. It includes a link to the guide. All forms accept
  unfinished drafts with valid tables, claims and documents. Recording also needs the investigation id.
  `--frame` writes an example with ids and nulls only
  (`file_exists` when FILE is there); `--example` is `record_example`, with `--role` `scaffolder` by default and the
  ledger of the investigation beside the contract's folder unless `--ledger` names one. The optional
  [compact form](EXAMPLE.md) expands into the full example before checking. The hash covers the original bytes.
- `check --repo PATH --data-dir PATH [--words] [--reader MODULE:ATTRIBUTE] [--checker MODULE:ATTRIBUTE]` checks the repository and one
  data root. Supply a trusted checker instance or no-argument class with `--checker` to check the pinned
  files of lab claims in the latest valid contract version per investigation. Older contracts and their frozen pins
  are still validated; they may have used a different checker. Supply a trusted reader instance or a class with a no-argument constructor to compare raw
  example files with the cases before freezing. It runs that code locally on temporary copies named by
  SHA-256, once per distinct file content as in the pipeline, and removes the temporary store. A missing import gives
  `reader_unavailable`, a bad interface `reader_invalid`, and different rows `worked_example_mismatch`.
  An adjacent `bettong.example/1` or `bettong.example-compact/1` file is skipped when listing contracts. A check's `status` may be `warn`, which fails nothing: `second_reader_imports_lab`, when a listed file of a
  second reader imports the lab's package or a module named `reader`. It is a plain text search, so only a hint.
  `digits_in_text`, another warning: a description or meaning of a contract holds a digit, which would reach the
  example's author. `--words` adds `data.words`, each contract in words, which is not for the example's author.
  `data.estimates` breaks down a fresh confirmatory pass by contract and claim. Supply `--pairs CLAIM=N`
  and `--controls CLAIM=N` once per claim to override the last audit and qualification counts. A hint
  applies to every contract with that claim id. Unknown ids, duplicates and invalid nonnegative counts
  give `usage_invalid`. Null means an input was unavailable. Sensitive runs, failed checks and unverifiable saved audits omit the estimates.
  For D expected pairs, G golden pairs, C controls, E worked cases, R readings and L equal to one for Lean
  and zero otherwise, allow `(1+L)(3D+2G+E)` calls for lab claims and
  `2R(D+2G+2C+E)+L(2D+2G+E)` for declared claims. The suggestion adds spent calls to this estimate.
  It assumes no retry or timeout. Lab exact adapters can spend fewer calls. Budget extra for retries or
  repeated passes. The record ceiling is D times 16 MiB for uncompressed evidence. Size downloads, packs,
  scratch and the kit separately. The contract bytes budget applies to acquisitions, including retries.
- `replay PATH [--solver {z3,none}] [--contract PATH] [--workers N]`: replays one evidence record saved as a JSON
  file, or a replay kit. A `declared` record file needs `--contract`; a kit holds its own. `--workers` is the number of processes that check a kit's packs (1 to 256, defaulting to the usable CPUs less two within those bounds). For a kit
  the data hold the counts of each claim (`claims`) and the first 20 records that were not verified (`unverified`),
  not every record, `unproven`, and `second_reader`, with a note that the kit does not hold the program and it was not
  run. Exit 0 only when verified, which means that the records replay. To know that a kit is the published claim, compare `claim_digest` and `status`
  in the data (null without a manifest) with the publication or the ledger.

A lab's own command line, from `lab_main`, has these verbs: `doctor`, `freeze`, `fetch`, `audit --window W`
(which compares the readers), `compare-readers`, `qualify`, `review`, `candidate`, `attest`, `promote`, `export-summary PATH`,
`correct --reason R`, `kit --out DIR [--solver {lab,none}] [--allow-private]`, `replay` and `demo`.

A request function runs on fetch only, before registration. It receives a copy of the parsed contract and the
selected data directory. Failures give `adapter_failed` or the adapter's Bettong error. With no synthetic cases
demo gives `no_synthetic_cases` (exit 5). Public reader and checker exceptions identify the exception type,
lab line and up to five involved input hashes with one-based registry positions when known. This context stays
out of the ledger. Private runs suppress it. Where the Lean method fails or contradicts the checker,
`check_population` includes separate `lean.ERROR` and `lean.opposite_verdict` counts. Both block a decisive result.

### `capability_manifest`

```python
capability_manifest() -> dict[str, Any]
```

Returns the capability manifest: every command with its inputs, outputs, exit codes and side effects; the
package's modules, schemas, verdicts and contract modes; and the limits, which are all `0`. It is built from the
same command table as the parser. Raises `ValidationError` `schema_invalid` if the manifest breaks its schema. No
side effects.

### `main`

```python
main(argv: Sequence[str] | None = None) -> int
```

Runs the `bettong` console script. `argv` defaults to `sys.argv[1:]`. Returns the exit code. `--help` exits through
`SystemExit(0)`. It reads no stdin and prompts for nothing. Side effects are those of the command: the envelope on
stdout, and the log line on stderr.

### `lab_main`

```python
lab_main(
    argv: Sequence[str],
    *,
    slug: str,
    data_env: str,
    repo: Path,
    adapters: Adapters,
    requests: Sequence[Mapping[str, Any]] | Callable[[dict[str, Any], Path], Sequence[Mapping[str, Any]]] = (),
    credentials: Callable[[str], Mapping[str, str]] | None = None,
    synthetic: Mapping[str, SyntheticCase] = SYNTHETIC_CASES,
) -> int
```

Runs a lab's own command line for one investigation, with one envelope for each verb. `data_env` names the variable
for the data root, used when `--data-dir` is absent. `requests` are the sources that `fetch` acquires, and
`synthetic` are the cases that `demo` runs. The shared flags are `--data-dir`, `--contract`, `--agent-id`,
`--session-id`, `--role` (default `operator`; `attest` defaults to `verifier`), `--git-revision`, `--workers N` (as
`Run.open`), `--json` and `--debug`. Returns the exit code. It raises nothing itself, except that `--help` exits through `SystemExit(0)`.

### `run_command`

```python
run_command(name: str, work: Callable[[], CommandResult], *, debug: bool, pretty: bool, plain_key: str | None = None, sensitive: bool = False) -> int
```

Runs `work`, prints its envelope on stdout, writes one log line on stderr, and returns the exit code. It is the only
place that prints an envelope. With `plain_key`, a successful call prints the named text field alone. While `work` runs, stdout goes to `os.devnull`, so nothing else can break the
document. A `BettongError` becomes an entry in `errors`. Any other exception becomes `internal`.

### `CommandResult`

```python
CommandResult(data: dict[str, Any], artifacts: Sequence[Path] = (), errors: Sequence[BettongError] = ()) -> None
```

What a command produced: `data`, which must be JSON-serialisable, the paths of the files it wrote, and the errors
that make it fail.

## bettong.testing

Helpers for a lab's offline tests. Each name below is in `testing.__all__`.

- `FEASIBLE`, `INFEASIBLE`, `EMPTY`: the built-in unit cases, each a tuple of the published value and its readings.
- `SYNTHETIC_CASES`: the built-in cases of `run_synthetic`, keyed by name.
- `SYNTHETIC_EXPECTED`: the verdict each built-in case must give: `feasible` is `SAT`, `infeasible` is `UNSAT`,
  and `empty` is `UNAVAILABLE`.
- `FakeSolver`: the same class as `bettong.solver.FakeSolver`.

### `exploratory_contract`

```python
exploratory_contract(**changes: Any) -> dict[str, Any]
```

Returns a fresh, valid, unsealed contract with one claim, `mean`: a widget's published mean equals the mean of its
readings. Its tables are `published` (field `mean`) and `readings` (fields `n`, the key, and `reading`).
Each keyword replaces a whole top-level field, and the result is not validated. The golden digest is a placeholder of
zeros, so a test that qualifies must replace `regression`. No side effects.

### `frozen_contract`

```python
frozen_contract(**changes: Any) -> dict[str, Any]
```

Returns `exploratory_contract(**changes)` in frozen mode, unless `changes` sets `mode`, and sealed. A contract
that can be promoted needs a second reader, documents and a worked example: unless `changes` gives them, it names
`second_reader.py`, `manual.pdf` with its copy `manual.txt` and `example.json`, all with hashes of zeros, so a test
that freezes or runs it must replace them. Without `documents`, every reading and `lab` claim cites that manual and is
undated. No side effects.

### `observations`

```python
observations(published: str | None, readings: Sequence[str], *, unit_ref: str = 'widget-1') -> list[dict[str, Any]]
```

Returns the rows a reader yields for one unit of `exploratory_contract`: the published mean in the table `published`,
then one row per reading in `readings`. `published` and each reading are exact rationals as text, kept as written. A
published value of None is a blank cell. Raises `ValidationError` `invalid_rational` for any other text. No side
effects.

### `unit_rows`

```python
unit_rows(rows: Iterable[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]
```

Returns one unit's reader rows as `{table: [{"ref", "values"}]}`, the shape of `NegativeControl.rows` and
`SyntheticCase.rows`. No side effects.

### `claim_result`

```python
claim_result(
    published: str | None, readings: Sequence[str], *, unit_ref: str = 'widget-1', claim_id: str = 'mean'
) -> ClaimResult
```

Returns the result that a correct checker gives for the same case, with a payload that Z3 can decide. The verdict is
`SAT` when the published value equals the exact mean of the readings, `UNSAT` when it does not, and `UNAVAILABLE`
when there is no published value or no reading. Raises `ValidationError` `invalid_rational`. No side effects.

### `SyntheticCase`

```python
SyntheticCase(
    contract: dict[str, Any], claim_id: str, unit_ref: str, rows: dict[str, list[dict[str, Any]]]
)
```

A named tuple: one claim of one synthetic unit for `run_synthetic`, with its contract, claim id, unit and text rows.

### `run_synthetic`

```python
run_synthetic(
    checker: CheckerAdapter | None,
    solver: Callable[[str, float], SolverResult] = run_solver,
    cases: Mapping[str, SyntheticCase] = SYNTHETIC_CASES,
    replay: Callable[[Mapping[str, Any]], Verdict] | None = None,
) -> dict[str, str]
```

Runs a lab's checker on each case, and returns each case's verdict as `{case name: verdict value}`. Each case's text
rows are read as in the pipeline, and each result goes through `build_evidence` and the rules of `check_population`,
so a case whose rows the data rules forbid cannot reach `SAT` or `UNSAT`. Each decisive verdict is derived again by
`replay_evidence`. A decisive verdict that is not verified becomes `ERROR`. A result that names another claim or unit
than its case is `claim_invalid`. A case of a `linear` claim is decided by Bettong and checked as a record is; it
needs no checker (`checker_missing` for a `lab` claim without one). Raises the `BettongError` from the reading, the checker, the solver, the adapter or
`build_evidence`, unchanged. Writes nothing. Side effects: whatever the checker, solver and adapter do.

### `StubResponse`

```python
StubResponse(body: bytes = b'', *, status: int = 200, headers: Mapping[str, str] | None = None) -> None
StubResponse.read(self, n: int, /) -> bytes
StubResponse.close(self) -> None
```

A scripted HTTP response. `Content-Length` is added unless the headers give a length or an encoding already.

### `StubRequest`

```python
StubRequest(url: str, headers: dict[str, str], timeout: float) -> None
```

One request that a `StubTransport` received.

### `StubTransport`

```python
StubTransport(*script: StubResponse | Exception) -> None
StubTransport.__call__(self, url: str, headers: Mapping[str, str], timeout: float) -> StubResponse
```

A transport for `fetch_url` that serves its script in order, and records each request in `requests`. An exception in
the script is raised. A call past the end of the script raises `AssertionError`, which `fetch_url` reports as
`fetch_failed`, so check the number of requests as well.

## Private projected comparisons

These module functions operate on ordered, bounded projections. They do not
open files or attest an investigation. See [the examples](RULES.md#compare-a-bounded-set-of-reports)
for row shapes, selection and interpretation.

`bettong.correspondence.compare(frame: tuple[str, ...], primary: Iterable[tuple[str, tuple[str, ...], tuple[int, ...]]], secondary: Iterable[tuple[str, tuple[str, ...], tuple[int, ...]]], *, fields: int, allow_empty: bool = False) -> Comparison`

Checks two ordered streams and returns every joint match and signed difference.

`bettong.correspondence.compare_positions(frame: tuple[tuple[str, str], ...], primary: Iterable[tuple[str, str, tuple[str, ...], tuple[int | None, ...]]], secondary: Iterable[tuple[str, str, tuple[str, ...], tuple[int | None, ...]]], *, fields: int) -> tuple[Position, ...]`

Checks both streams, retaining missing slots and excluding same-subject hits.

`bettong.sensitivity.substitution(frame: tuple[str, ...], primary: Iterable[tuple[str, tuple[int, ...], tuple[int, ...], bool]], secondary: Iterable[tuple[str, tuple[int, ...], tuple[int, ...], bool]], *, published: tuple[int, ...], tolerance: int) -> Sensitivity`

Returns the original totals, selected shifts, component bounds and strict mean comparison. Invalid inputs raise `sensitivity_invalid`.

`bettong.projection.record(frame: tuple[str, ...], primary: Iterable[tuple[str, tuple[str, ...], tuple[int, ...]]], secondary: Iterable[tuple[str, tuple[str, ...], tuple[int, ...]]], *, names: tuple[str, ...], units: tuple[str, ...], sources: tuple[tuple[str, str], ...], fields: int, allow_empty: bool = False) -> bytes`

Encodes a private comparison in canonical JSON with the field and source declarations.

`bettong.projection.replay(data: bytes, trusted_digest: str) -> Comparison`

Verifies a separately trusted SHA-256 digest and recomputes all differences and matches. No consumer code or source paths are loaded.

Invalid comparison rows and frame disagreements raise `correspondence_invalid`.
Invalid receipt metadata, trust failures and inconsistent results raise
`projection_invalid`. Canonical encoding can raise `not_canonical`.
Reader exceptions propagate.

The command `bettong projection PATH --digest SHA256 --json` reads a single
private receipt of at most 8 MiB. The success envelope contains scope,
SHA-256, candidate count and match count. Error messages redact private paths.
Exit codes are 0 for success, 2 for invalid inputs including a missing or
non-file path, 5 for errors opening or reading a file and 1 for unexpected
errors. Trust the digest through a separate channel.
Replay covers the supplied rows only. It cannot establish the conversions,
reader independence or search coverage.

### Verify exact unit conversions

Call `bettong.conversion.verify(rows, rules)` on each reader's report rows
before comparison. Each rule is an occurrence ID paired with a tuple of
integer triples, one per field. A triple `(m, b, d)` requires the converted
integer to equal `(raw * m + b) / d` exactly. Use a nonzero multiplier and
positive divisor. For example, `(10, 0, 1)` converts the original spelling
`"-0.5"` to `-5` tenths. The function returns `None` on success and raises
`conversion_invalid` on disagreement. Reader errors propagate.

Freeze the rules independently of the readings. Supply 1 to 1,025 distinct,
ordered nonblank string IDs of at most 128 characters with a common width
of 1 to 64 fields. Integers have a 4,096-bit magnitude limit. Decimal tokens
are at most 640 characters, with optional minus, ASCII digits and an optional
point followed by digits. Preserve the original token for reader comparison.
The verifier checks arithmetic. It cannot establish whether the study chose
the correct source unit or whether a supplied token came from the source.

### Compare two report editions without dropping unmatched keys

`bettong.editions.record(plan, plan_digest, primary, secondary)` returns
canonical receipt bytes. `bettong.editions.replay(receipt, digest, plan_digest)`
checks the two independently trusted SHA-256 digests and returns a tuple
of results, one per key. Pass canonical UTF-8 JSON bytes without a newline
using `bettong.canonical.canonical_json_bytes`. Each input and the receipt
must fit 8 MiB. Invalid data raises `editions_invalid`.

Freeze the plan independently of the comparisons. Its exact object has
these fields.

| Field | Required contents |
| --- | --- |
| schema | `bettong.editions.plan.v1` |
| editions | Two distinct labels, earlier then later |
| sources | Two inventories in edition order, each with 1 to 1,024 unique name and SHA-256 pairs |
| fields | 1 to 64 distinct measurement labels |
| components | 1 to 16 distinct component labels such as value, flag and report type |
| frame | 1 to 1,024 ordered triples of composite key, earlier occurrence IDs and later occurrence IDs |

Keys have a common width of 1 to 16 labels and must be unique. All labels and
IDs are printable nonblank strings up to 128 characters. An occurrence list
can be empty. IDs must be unique within each key and edition. Allow at most
1,024 observations in total on each side.

Each reader supplies an array of two arrays of rows, one per edition. Follow
the frame order and then occurrence order. Each row is an array containing the
key array, the occurrence ID and a field-by-component matrix of strings up to
640 characters or null. A null is distinct from an empty string and from
whitespace. The complete reader projections must agree.

Results contain `key`, earlier and later `counts`, `status` and `changes`.
A count above one makes the key `ambiguous`. Otherwise status is `empty`,
`earlier_only`, `later_only` or `paired`. Only paired observations yield
changed cells, listed as zero-based field and component coordinates. Record
the receipt digest externally before providing it to a verifier. The receipt
checks agreement within the declared frame. Establish external coverage,
source bytes, per-occurrence lineage and reader independence separately.
This diagnostic cannot authorize supersession or promotion.

## Private report evidence

Use these module functions with a new private store and ledger. The input domain and completeness
of the declared frame are the investigator's responsibility. A successful recheck has no publication authority.

- `bettong.reports.freeze(store: Store, ledger: Ledger, actor: Actor, contract: bytes, pin: str, sources: tuple[bytes, ...]) -> str` authenticates canonical bytes against a separately trusted SHA-256, ingests every source and appends the first event as operator.
- `bettong.reports.commit(store: Store, ledger: Ledger, actor: Actor, head: str, readers: tuple[bytes, bytes]) -> str` runs the two programs, commits agreement and records a candidate. The original operator can retry from the agreement head after interruption. Authenticate that head before retrying. Never edit an earlier event.
- `bettong.reports.recheck(store: Store, ledger: Ledger, actor: Actor, head: str, readers: tuple[bytes, bytes]) -> str` requires a separate verifier identity and session. It draws a fresh salt, runs both readers again, checks every conversion and difference with rational arithmetic and records the result. Each of these three functions returns a new ledger head. Hold the store's writer context for each operation.
- `bettong.reports.replay(store: Store, ledger: Ledger, head: str, readers: tuple[bytes, bytes]) -> dict[str, Any]` recomputes against an externally trusted checked head and returns the candidate, including all matching occurrence IDs and signed target minus candidate differences.
- `bettong.reports.export(store: Store, ledger: Ledger, head: str, readers: tuple[bytes, bytes]) -> bytes` replays before serializing the ledger, four assets and original inputs. This private bundle may contain sensitive data. Keep its SHA-256 and the checked head outside the bundle.
- `bettong.reports.replay_bundle(bundle: bytes, digest: str, head: str, readers: tuple[bytes, bytes]) -> dict[str, Any]` rebuilds a temporary store from data only, replays and removes the temporary copy. Supply the trusted reader scripts separately.

The canonical contract has schema `bettong.reports.lean/1`, investigation slug, edition, ordered sources
`[label, sha256, bytes]`, readers (two distinct script hashes), names and units for each column, fields
(the number of leading columns to match jointly) and frame. Frame rows are
`[occurrence, subject, locator, scales]`. Put the target first, followed by zero to 1,024 candidates.
For each field declare a scale `[m, b, d]` giving the exact integer value `(token × m + b) / d`.
The checker tests matches and differences for every candidate plus three fixed controls. The proof covers
the integer relation. Extraction, conversion authority and completeness remain separate obligations.
Active runs, export and default replay require the same pinned checker and proof. The legacy
`bettong.reports/1` schema is a Python diagnostic.

Only offline Lean bundle replay can use a separately qualified build. Pass
`reports.replay_bundle(bundle, digest, head, readers, trusted_proofs=(original, local))`.
Obtain each full `installed_proof(installed_engine())` receipt from an independently trusted installation
and authenticate both distributions outside the evidence. Never take trust pins from a bundle.
The checker hashes must differ. Only checker and engine hashes may differ between the receipts.
The local checker repeats all questions and controls. The original candidate, verifier receipt and ledger
remain intact. The return value includes an additional `offline_replay` entry with the trusted head,
original candidate digest, both proof digests and local checker hash. Do not treat this annotated return
value as the original candidate or infer binary equivalence from matching source hashes.

Each reviewed Python script reads files `0.raw`, `1.raw` and so on from its private working directory
and prints a JSON array of `[occurrence, subject, locator, original decimal strings, exact integers]` rows.
Only run trusted scripts. Isolated Python with the standard library and a fresh working directory still has
the caller's file and network privileges. Each reader has 60 seconds, less than 8 MiB output and a 1 GiB
address-space limit on Linux or peak RSS watchdog on macOS. Monitor the complete investigation separately.
At most 64 sources totaling 64 MiB are supported. Invalid bindings, disagreement and failed checks raise
`reports_invalid`. Store, ledger, conversion and checker errors retain their own codes. Stop and reconcile the
original pins and source bytes on refusal. A changed contract starts a new investigation.

## Ordered population search

`bettong.population.search(spec: Search, targets: tuple[BinaryIO, BinaryIO], candidates: tuple[BinaryIO, BinaryIO], agreed: Callable[[str], None], sink: BinaryIO) -> dict[str, int | str]`

Supply independently derived, seekable binary streams for each table. Freeze
`Search(provenance, targets, candidates, fields, shifts, output_bytes)` with a SHA-256 binding the raw
source inventory, eligibility, units and projections. Each table uses `Projection(sha256, size, rows)`.
The caller authenticates provenance and verifies reader independence. Input records are ASCII TSV with LF,
signed UTC epoch minute, occurrence key, subject and 1–32 canonical integer fields. Sort by numeric minute then
bytewise unique occurrence key within that minute. A blank candidate field makes the observation ineligible.
Keep at most 65,536 records per minute, 4,096 bytes per record and 16 distinct increasing minute shifts.
Use a private, readable, writable empty binary sink. The callback must durably record the supplied digest
or raise. It runs only after complete byte agreement and validation of both tables.

Each output line is a canonical JSON array of original minute, occurrence, subject, shift and all matching
occurrence and subject pairs in source order. Results sort by shifted minute, shift and occurrence.
The search excludes the target subject, retains repeated other subjects and emits empty matches.
On success the receipt binds output bytes, length, coverage and multiplicities. Discard the entire sink on
any exception, including `population_invalid` for invalid projections or limits. This calculation alone cannot
attest a study. Recheck source completeness, recompute independently and verify the final receipt before use.

### Run the synthetic panel

Use the [panel driver](../examples/synthetic-comparison/checked_panel.py) from a source checkout with
an isolated proof-bearing installation. Pass an absolute private working path that does not exist yet.
Have the operator inspect and pin the declaration before running the readers. The verifier obtains the
candidate head independently, inspects the actual evidence and supplies a different agent and session.
The exporter and offline participant use the trusted checked head. Never infer approval from a role label.

```sh
driver=examples/synthetic-comparison/checked_panel.py
python -I "$driver" declare "$work"
python -I "$driver" operator "$work" --agent "$agent" --session "$session" --pin "$contract"
python -I "$driver" verifier "$work" --agent "$verifier" --session "$other_session" --head "$candidate"
python -I "$driver" export "$work" --head "$checked"
python -I "$driver" replay "$work/bundle" --head "$checked" --pin "$digest"
```

The two matching instrument readings remain distinct. The third field is a control with signed differences
of −10 and 0. For a disconnected repeat, copy just the bundle and supply the independently trusted
driver, installation and two pins in a clean environment.

## Independent population recount

`bettong.population_check.recheck(spec, root, targets, candidates, investigation, candidate_head, verifier, destination)`

Use a fresh verifier process with an independently supplied frozen `Search`, investigation name and
candidate ledger hash. The verifier is an `Actor` with role `verifier`. Both its agent and session IDs
must differ from the operator's. The caller must establish the identities and source provenance.
Use private directories. Each pair of paths in `targets` and `candidates` must identify distinct
regular files generated by independent readers. No symlinks or shared inodes.
After syncing the verification ledger, the verifier checks the inputs and published event again.
Only trust a head returned by a successful call. A failed final check can leave a file on disk.
Preserve that attempt and use a new destination for a retry.

The candidate directory contains canonical `contract.json` (schema `bettong.population/1` plus the
fields of the frozen search), canonical `result.json` from search, the complete `results.jsonl` and
a dedicated `history.jsonl`. Limit each JSON document to 8,192 bytes and history to 65,536 bytes.
The three successful population events must have one operator and bind the contract digest in
`inputs.contract`. Freeze records `outputs.provenance`, agreement records the contract digest in
`outputs.agreement` and candidate records the result receipt digest in `outputs.candidate`.
The agreement event must be durable before the search emits a result.

The verifier compares both pairs to EOF, independently recomputes all occurrences for every shift,
checks ordered result bytes and counters, and rechecks file identities and hashes. Supply a fresh path
for the verifier ledger at `destination`. The return value is its recount event. Treat any exception,
including a file error or `population_invalid`, as failure. Preserve failed attempts separately.
This check establishes consistency with the trusted projections. Raw acquisition, exclusions, scientific
review and promotion remain separate obligations.

## Replay a projected search offline

Use `bettong.population_transfer.projection_digest(files, deadline=...)` on a trusted inventory.
Map the four candidate-directory filenames described above, the verifier ledger
`verification.jsonl`, and `target-a.tsv`, `target-b.tsv`, `candidate-a.tsv` and `candidate-b.tsv`
to separate regular files. Keep source files private (mode 0600) inside private directories
(mode 0700). Retain the digest outside the delivery together with the frozen search,
investigation name and independently trusted candidate and verifier event hashes.

Call `bettong.population_transfer.export_projection(files, destination, trusted=digest,
deadline=deadline, reserve=reserve)` with an absolute monotonic deadline. The callback
must reserve the requested bytes against the whole investigation or raise. Charge outstanding
staging until cleanup, and keep charging delivered files. Use an exclusively controlled private
parent. Retrying a completed copy verifies all bytes and accepts only an identical delivery.
A crash before the atomic rename can leave a private staging directory. Count it until cleanup
and use the original trusted inputs to retry. Never promote staging as an export.

In a fresh disconnected environment, check the delivered inventory against the external digest.
Call `bettong.population_replay.replay_projection(spec, root, investigation, candidate_head,
verifier_head, scratch)` with a separate private scratch directory. It compares both reader
outputs, recomputes every result and checks the original verifier event. It returns that event
without recording a new attestation. Reject any exception. This scope starts at the projections.
It does not establish raw acquisition, scientific review, publication readiness or promotion.

For a command-line recount, keep the SHA-256 of the canonical frozen contract and both
ledger heads in the trusted record. The example uses a private parent and a separate scratch
directory. Supply the trusted values from outside the kit.

```sh
bettong population "$KIT" --investigation "$STUDY" --contract-digest "$CONTRACT_SHA256" \
    --candidate-head "$CANDIDATE_HEAD" --verifier-head "$VERIFIER_HEAD" \
    --scratch "$SCRATCH" --json
```

The command verifies the contract before interpreting it and checks every projected
occurrence against the committed evidence. A successful response reports
`projected_population_only` and `recounted`. Retain the transport digest separately for
inventory checks. A failed recount requires investigation. Never derive replacement trust
values from a failed delivery.

### Recounting a search with an independent review

Call `bettong.population_replay.replay_reviewed(spec, root, investigation, candidate_head,
verifier_head, scratch, operator=..., verifier=..., reviewer=..., review=...,
review_digest=..., evidence=...)` to check a recorded review and repeat the complete
projection recount. Supply all three authorized actors, both heads and the review digest
from independent records. The operator, verifier and falsifier must have different
agent and session IDs. The replay checks the operator and verifier against their ledgers.
An actor declaration alone cannot authenticate a person or process.

The falsifier supplies canonical JSON bytes with schema `bettong.population.review/1`.
Include the exact `investigation`, `candidate_head`, frozen `contract` digest,
`provenance`, both projection descriptions (`targets` and `candidates`), the
`reviewer` actor dictionary, `decision` equal to `PASS` and an `evidence` map.
Each of its six keys names the SHA-256 of the corresponding supplied bytes.
The keys are `inventory`, `coverage`, `decoding`, `coordinates`, `findings` and
`controls`. Keep the review within 65,536 bytes and each nonempty evidence item
within 64 MiB. Keep these records separate from the nine-file projection kit.

The coverage item is canonical JSON of at most 1 MiB. Its schema is
`bettong.population.coverage/2`. Include a list of unique `documented_gaps`
and two objects named `targets` and `candidates`. Each object has five nonnegative
integer counts. Both `projection_rows` and `retained` equal the frozen row count.
The sum of `retained` and `excluded` equals `raw_total`, and `unexplained` must be
zero. Include an `exclusion_reasons` map of up to 1,024 mutually exclusive categories.
Each nonblank printable name has at most 256 characters and a positive integer count.
The counts must sum to `excluded`. Supply an empty map for zero exclusions. Classify
each excluded occurrence once and retain the evidence for that classification.
For example, excluding one report with two missing fields counts as one exclusion
when the projection contains reports. Subtracting the retained count from the input
count cannot establish why an occurrence was excluded.

The return value binds the review, results and heads and sets `raw_recomputed` to
`false`. This check authenticates the other five items as opaque bytes. A separate
investigator must evaluate their contents. An error blocks acceptance. Full raw
replay still requires the source objects, trusted programs and fresh decoding.
This operation cannot promote or publish a result.

Earlier development builds used `bettong.population.coverage/1` without categorized
exclusions. Keep those checks in the isolated environment pinned to that investigation.
A new review requires fresh classification and independent evaluation under version 2.
Changing the version string on an old receipt cannot establish coverage.

### Commit an ordered population search

Use `bettong.population_run.run_search(spec, investigation, operator, destination,
targets, candidates)` on macOS and Linux. Supply a frozen `Search`, a nonempty
investigation name, an operator `Actor`, a new directory name under a private
owner-only directory, and two pairs of independent input paths. Keep exclusive
control of the directory and its ancestors. Reserve space for the result bound,
metadata and any retained failed attempts before calling. The caller must enforce
the deadline and resource limits.

The runner records the freeze and synchronously commits agreement on both
projections before computing any matches. It syncs the results, commits the
candidate and installs the directory without replacing an existing destination.
Keep the returned ledger hash independently for `population_check.recheck`.
No raw acquisition, scientific judgment, promotion or publication is implied.

An exception leaves the attempt unconfirmed. Preserve the private stage or
destination, including any interrupted ledger. A failure after rename can leave
a complete-looking directory. Never infer success from its presence. Retry with
a fresh destination and independent checks. Do not recover a hash from an
untrusted directory and then use that hash as its trust anchor.

When the digest in `spec.provenance` refers to an extraction receipt, pass
`provenance_path=path` to hold and authenticate that receipt through publication.
It must be a nonempty regular file of at most 1 MiB, with one link and a
distinct identity. Without this argument the runner binds only the supplied
digest. The adapter still owns the receipt's meaning and source validation.

### Bind independent evidence before computing results

Use `bettong.population_bound.run_bound` with the six positional arguments of
`run_search` and required keywords `provenance_path`, `evidence` and `trusted`.
The adapter must first check the scientific meaning, completeness and shared
identities of the receipts. Supply one to 32 evidence paths keyed by distinct
names of one to 32 lowercase ASCII letters. Each file and the separate provenance
receipt must be a nonempty regular file of at most 1 MiB with one link.
Keep each receipt distinct from every target and candidate projection. The operator checks
the opened file identities before recording `results_started`.

Obtain the manifest digest from an independent record. Its construction uses
the approved search and independently checked receipt hashes in this form.

```python
from dataclasses import asdict
from bettong.canonical import digest_of

contract = digest_of({"schema": "bettong.population/1", **asdict(spec)})
trusted = digest_of({
    "schema": "bettong.population-evidence/1",
    "investigation": investigation,
    "operator": operator.to_dict(),
    "contract": contract,
    "evidence": receipt_hashes,
})
```

The operator stores the manifest and a lifecycle ledger alongside the
`projection` directory. The lifecycle records `evidence_bound`, then
`results_started` with the projection agreement hash before the first result,
then `candidate` with the published projection head. Keep the **returned
lifecycle head** independently. It differs from the projection head. An
exception can leave all three events on disk. A retained directory without
external confirmation must stay unconfirmed. Keep all original inputs and
receipts for independent verification. This API authenticates recorded
evidence and performs the search. It grants no scientific or publication
approval.

### Verify and replay a receipt-bound search

Use `bettong.population_recount.recheck_bound(spec, root, targets, candidates,
investigation, candidate_head, verifier, destination, *, operator, lifecycle_head,
trusted, evidence, provenance_path)`. The root contains the lifecycle ledger,
manifest and projection directory. The candidate head belongs to the projection.
Keep the independently confirmed lifecycle head and manifest digest in separate
trusted records. Use a distinct verifier and session, a fresh verification file
in a private directory and both original pairs of inputs. Save the returned
verification event's hash externally only after successful completion.

`bettong.population_recount.replay_bound` takes the same arguments and requires
the additional keywords `scratch` and `verifier_head`. Supply the existing
verification file as `destination` and a private scratch directory. Replay
performs a fresh independent recount, compares its content and returns the
original authenticated verification event. It cannot confer a new verifier
judgment. A legacy projection-only verification ledger is insufficient.

Both checks require the supplied evidence files, full projection and externally
trusted bindings. The adapter must independently verify the research inputs,
their provenance and the scientific scope. Neither API establishes that
original sources have been freshly read or that findings have been promoted.

### Identify the exact verification a reviewer examined

Use `population_recount.replay_review_bound` when the same candidate can have
more than one verifier event. Supply the arguments to `replay_bound` plus
`reviewer`, `review`, `review_digest` and `review_evidence`. The latter maps
the six independent evidence labels described above to their exact bytes.
Keep the reviewer's digest separate from the kit. The reviewer must examine
the committed verification and supply the SHA-256 of these canonical bytes.

```python
review = canonical_json_bytes({
    "schema": "bettong.population.review/2",
    "review": judgment,
    "operator": operator.to_dict(),
    "verifier": verifier.to_dict(),
    "lifecycle_head": lifecycle_head,
    "verifier_head": verifier_head,
    "manifest": manifest_digest,
})
```

Here `judgment` is the complete version 1 review object, including its
reviewer identity and evidence digests. The complete version 2 document is
limited to 65,536 bytes. Changing the verification event requires a new
review. Earlier version 1 reviews remain usable with `replay_reviewed`
for the original projection scope.

The function checks the judgment before and after the fresh recount. The
returned receipt identifies the result, review and ledger heads. Its
`raw_recomputed` field is false. Decoding the sources, authenticating the
participants and approving publication remain separate responsibilities.

### Transfer compressed population evidence

Import the transport functions explicitly.

```python
from bettong.population_compressed import export_compressed, replay_compressed
```

Use `export_compressed(files, destination, *, trusted, deadline, reserve)`
for a new private export. Supply `candidate-a.tsv`, `candidate-b.tsv`,
`target-a.tsv`, `target-b.tsv`, `contract.json`, `history.jsonl`, `result.json`, `results.jsonl`
and `verification.jsonl`. Map each filename to its own private file.
Set `trusted` to the independently frozen `digest_of` of the mapping from
filename to `{"bytes": size, "sha256": digest}` for the original bytes.

The exporter measures the encoded streams before requesting a reservation.
Each of the five large streams uses independently checked 1 MiB chunks.
The writer checks every chunk against the first pass. Keep the returned
envelope digest separately from the kit. An existing destination must
match the complete export for a retry to succeed.

Call `replay_compressed(spec, root, investigation, candidate_head,
verifier_head, scratch, *, envelope_digest, deadline, reserve,
expected_operator=None)` with the trusted heads, a private scratch directory
outside the kit and the external digest. Both operations take an absolute
monotonic deadline and a callback that must reject unavailable storage
before writing. Keep the reservation until allocations are accounted for
and scratch cleanup has been verified.

Replay recounts the projected search. The caller must separately authenticate
the review, verify raw inputs and repeat the independent decoding and comparison.

### Transfer private raw sources

Use `bettong.source_transfer.export_sources(files, manifest, trusted, destination,
*, deadline, reserve)` to copy a frozen set of source bytes under a single
reservation. `files` maps lowercase SHA-256 digests to canonical absolute paths
of regular, single-link files. The domain adapter retains the ordered source
identities separately. It must explicitly resolve any authorized historical
locators before passing paths to Bettong.

Construct the manifest from independently verified metadata. For example, an
adapter can encode the contents of a frozen retrieval log as follows.

```python
from bettong.canonical import canonical_json_bytes

manifest = canonical_json_bytes({
    "schema": "bettong.sources/1",
    "investigation": investigation,
    "retrieval": approved_log_sha256,
    "objects": approved_sizes_by_sha256,
})
```

Supply the externally trusted SHA-256 of these canonical bytes as `trusted`.
Keep the manifest within 1 MiB and include 1 to 1,024 distinct nonempty objects.
Use a private parent directory and an absolute monotonic deadline. The caller
must prevent concurrent modification and enforce the aggregate capacity limit
across retained files, staging, failed attempts, concurrent workers and exports.
The callback `reserve(bytes_needed)` must raise on refusal before staging starts.
The return value is the final allocation in bytes. Retain the reservation until
the supervisor has checked all writers and reconciled the durable allocation.
A failure can leave a private stage that must still be charged. An existing
destination is checked against all source bytes on retry.

In a separate environment, call `verify_sources(destination, trusted,
deadline=deadline)` to check the private directory, complete inventory,
manifest and every object. It returns the verified manifest. Allow enough
open descriptors for the whole inventory and, during export, its source files.
Keep the verified inputs read-only through their subsequent use. This check
establishes byte identity. The domain adapter must also verify the retrieval
log, reconstruct the complete frame and repeat the scientific checks.

## Private group reconciliation

The [reconciliation commands](CLI.md#reconcile-groups) return versioned JSON in the usual CLI envelope.
The plan digest binds both inputs, their interpretation, installed code and the checker receipt.
The `sources` field in plans and detailed results includes `records` and `reports` digests.
For Parquet, it also includes `records_export` or `reports_export` for each required CSV.
A change to the export bytes appears in the comparison's `sources` factor even when the
decoded rows and verdicts are unchanged.
The checkpoint pins the agreed records and the evidence pins the decisions and questions.
A proof establishes arithmetic on those operands. Source interpretation, independent findings and
qualification remain separate. Existing lab APIs and promotion requirements are unchanged.


## Private reconciliation in 4.1

`bettong capabilities --task tables|balance|census|revision|suite` returns a short profile recipe.
Use `bettong capabilities --task start` for a single response with all five examples and a shared workflow, or `bettong capabilities --task index` to choose a single installed recipe. The full installed guide remains available with `--task reconciliation`. See [the installed recipes](../src/bettong/SKILL.md).

`bettong plan --details` expands individual suite plans. Use `bettong plan --freeze --summary` for a `bettong.plan-receipt/1` with the plan, ordered child pins for suites,
freeze descriptor and replay workflow. Retain the full private freeze and pin its digest outside the store.
This option cannot be combined with details or pre-run revision staging.
Pass both external pins to `bettong investigate --plan P --frozen F --verify --handoff --summary`.
The optional `--frozen F` requires a saved, private matching receipt before calculation and after fresh replay.
It cannot establish the history of the files or the operator's authority. The pre-run receipt must be retained
externally. Without this option, the handoff can still create a copy of the bindings after calculation. The investigation summary includes
zero-based indexes into the saved report. Table operands start with their source ordinal. Use the complete
report for every omitted entry and keep child evidence for independent verification.
A suite binds the ordered child plans and complete
manifest in one digest. Shared fields are explicit, shallow and disjoint. Each job has a unique direct child
directory. The limits are eight jobs, 64 KiB of declaration, 8 MiB per asset and 8 MiB of combined child
results. Individual limits still apply. Use the same private directory and preserve every child store.

`bettong investigate --plan PLAN --verify` saves local evidence then freshly reruns the readers, calculations
and eligible proofs. It excludes checkpoint, resume and retry modes. A success returns a compact `bettong.reconciliation-handoff/1` with
pending review. With `--details`, the handoff includes private findings. Nested pairs contain verdict and
signed difference in that order. Census checks cover population, total sum, partition count and each category's
count and sum. Original files, declarations, approved installation and both pins are needed for offline
`bettong verify --plan PLAN --evidence EVIDENCE --details`. Local checks cannot promote a result.

Each proof batch contains at most 64 questions and 512 KiB, within the original calculation deadline.
The bundled checker echoes each claim and question ordinal and exact question. Missing, rejected, reordered
or altered responses block the pass. There is no cross-pass cache. Use the original installation for older pins.
Keyed revision checks can verify a declared deletion-only correction and the restored bytes without running
untrusted programs. Missing-state transitions remain visible even for inconclusive value comparisons.


### Private records and individual findings

Use `bettong plan --freeze` to save a `bettong.reconciliation-freeze/1` asset in the private store.
It contains the declaration, expanded bindings, source digests and current plan. Suite bindings follow
manifest order. The returned `freeze` has a relative path and SHA-256. Retain both and the plan digest
externally. All commands validate the current inputs. A receipt never supplies the trusted plan.

For keyed revisions, add a nonblank `change` statement with intended scope to the initial declaration.
Before running any code, use `bettong plan --before-revision` with the original program, its declared
digest and all edition sources. No outputs or restored copy are needed yet. Keep the resulting private
`bettong.before-revision/1` record. After the authorized disposable run and restoration, add its externally
retained `before` digest to the same declaration together with any optional `repair`. The final plan and
replay require the matching record and unchanged original, sources, population, policy and planned names.
The operator and independent reviewer remain responsible for establishing authority and chronology.
For a key present in both tables, `changed_missing_state` records a change in the number of empty
values, including when a duplicate appears or disappears. Population gaps and unknown values remain separate.

For edition sources in a direct child directory use `bettong plan --before-revision --stage TARGET --sources DIR`.
Place the declaration and original program in the current private directory outside Git. TARGET must be a
new direct child. DIR must already exist. Use plain names. This copies only the declared sources, program
and declaration, creates a working copy named by `restored`, and returns a receipt path relative to the
invocation directory. It never executes the program. Continue the disposable work in TARGET. On failure
keep originals intact and use a new target for a new attempt. Never trust a receipt without its external pin.

Add `--handoff` to `investigate --verify` to generate a deterministic private text report after fresh
replay. It returns `report` and `freeze` paths and SHA-256 values plus a finding count. Only an explicit
pre-run freeze establishes a record before calculation. The report includes sensitive source values,
locations, checks, limitations and the independent review task. Keep the entire private store. Each asset
is limited to 8 MiB. A failed report write does not invalidate already sealed evidence. Retain failures.

Use `bettong verify --plan PLAN --evidence EVIDENCE --finding N` for one authorized private finding after
complete fresh replay. Use `--details` separately for all results. The `bettong.reconciliation-finding/1`
response binds the index to both pins and the job. Indexes start at zero in report order, across jobs.
Tables sort by group. Nested parents and units retain extraction order, including parent gaps.
The census lists the population, sorted buckets and then source rows. Each revision edition lists source,
proposed and repaired tables followed by source updates. An absent index is an error.

### Structure discovery and private summaries

Use `bettong inspect --structure a.json b.json` before declaring mappings. The ordered files list includes
source digests. Each path lists observed types. A null path component denotes an array item. Missing lists
zero-based file positions with an absent field or unavailable ancestor, including within-file variation.
Variants identify files with a narrower set of types. Field names and paths can be sensitive. This command
does not extract values or infer a population. It accepts up to 32 distinct local JSON names, 2 MiB total,
100,000 nodes, 16 levels, 2,048 paths and 20,000 bytes of default JSON data. Exceeding a limit stops discovery.

Every saved handoff requires successful local reconstruction from the pinned sources after fresh proof replay.
This uses the installed readers and a separate calculation. It cannot provide independent acceptance.
Use `bettong investigate --plan PLAN --frozen FREEZE --verify --handoff --summary` in an authorized private session for
`bettong.reconciliation-summary/1`. The output includes all job pins, verdict counts and an indexed preview.
Check `omitted_entries` for preview overflow. Valid census rows are listed in the full report and identified separately by inclusive zero-based `report_only_ranges`. Revision
restoration notes have no finding index. Omit `--summary` to suppress the private preview. Use `--details`
instead for expanded private results. Output limits refer to default JSON formatting.


Within each period, term IDs must be distinct and nonblank. Keep padding on valid IDs. Blank or
duplicate IDs leave the balance unknown without blocking a separately supported inequality.

For nested balances, `mapping.item_unit_field` and `mapping.item_unit_value` form an optional pair.
When supplied, every selected milestone and term item must contain that exact text unit. A missing or
incompatible item unit prevents calculation of the affected relation. The separate parent-level
`unit_field` and `unit_value` check a parent unit when present. Declare both pairs when both apply.

## Trusted reconciliation workflow

The trusted host controls the case, eligibility decisions, grants and external receipts. Use
a dedicated process in a private case directory outside Git. Keep private output, paths and
digests away from untrusted operators. CLI flags and file permissions alone cannot isolate
an operator running with the same account. Independent review and qualification remain pending.

For a threshold census or keyed revision, a successful full `verify` reports
`proof_execution: fresh` when the checker ran a nonempty batch and the reconstructed
evidence matched the retained pin. The marker covers the checked arithmetic only.
A revision proof covers population counts. Review value comparisons, authorization and
restoration independently.

### Prepare a declaration

Use `reconcile_compile.compile_intent(intent, template=None, pin=None)` in a dedicated,
authorized working directory. The explicit declaration supplies scientific choices. With a
trusted template, intent contains permitted overrides. The compiler expands shared fields
and resolves supported formats from local metadata. It returns `ready` or
`awaiting_decisions` with field and job diagnostics. An invalid mapping, hostile file,
ambiguous population or unsupported format cannot authorize any computation.
The returned expansion retains `original_intent`, the expanded declaration and provenance.

For a single nested JSON source, `parents` in the intent may instead specify
`{"each_authorized":["studies"],"groups":["A","B"],"id_field":"id","ids":["01","02"]}`.
Pass this selector as one object. Reserve lists for explicit path and group entries.
Use this only after an independent eligibility freeze has authorized **every** element
of that array and its structural metadata. Supply a host-screened projection when
other entries are excluded or unresolved. The compiler never filters an unauthorized file.
The path contains up to seven object keys. For an unkeyed array omit both ID fields.
For a keyed array the supplied unique text IDs must exactly match all source IDs.
The compiler emits explicit paths in the requested ID order, stores the original
intent and indices, and pins the exact bytes in `source_sha256`. Any source change
requires renewed authorization and compilation. An explicit list of parents still works.

Fresh handoffs include `completion.observations` after the source cross-check.
For table jobs, each digest covers the mapped records or reports in source order,
including groups, exact text operands and duplicates. Format-specific ordinal offsets
remain in the evidence and are excluded from these sequence digests. Compare only explicitly
corresponding observations. Agreement cannot establish independent provenance or completeness.
For unknown sum groups, the observed difference includes every present record and
requires one unambiguous report and valid integer operands. Otherwise it is unavailable.
For validated inline-text sheets, `validated_inline_text_rectangles` records the sheet
and bounds by role. For configured parent units, `parent_unit_labels` records each
locator, case-sensitive expectation and status (`matched`, `absent`, `mismatch` or
`parent_unavailable`). An optional label can be absent without proving the unit.
For censuses, row count minus control includes all source rows. Whole-number and
nonnegative checks require a nonempty snapshot without gaps. These observations
cannot change verdicts or proof coverage. Check `omitted_jobs` for bounded output.
Resume requires the pinned code environment. Use the original build for prior receipts.

`reconcile_compile.inspect_workspace(names, brief=False)` accepts one to eight shallow
directories. Use `.` only in an authorized flat case. The compact form returns
`bettong.workspace-brief/1` with a `directories` map. JSON structure retains missing
and mixed-type markers. Full inspection includes delimiter and column-type metadata.
Repeated file or directory flags share the same batch limit. One invalid input blocks the batch.
Names, headers and structure can identify outcomes. The supervisor must approve and screen
them before release. Local validation cannot establish eligibility or authenticity.

- `bettong prepare --schema PROFILE` returns the structural schema for `tables`,
  `nested-balance`, `threshold-census`, `keyed-revision` or `suite`. Run `bettong prepare`
  to validate `reconcile.json`. Scientific assumptions still need explicit review.
- `bettong inspect --metadata FILE` takes one to eight authorized basenames. A single input returns
  `bettong.metadata/1`. Multiple inputs return `bettong.metadata-batch/1` with `items` in
  argument order. Add `--brief` to encode JSON and JSON Lines paths as a
  `bettong.metadata-tree/1` tree. Each node lists observed types. The `object` entry
  holds named fields and `array` holds the merged element shape. Scalar types,
  `empty_array`, `empty_object` and inherited `missing` are indicated by true flags.
  A plain text count control returns only the format `txt`, with no value or validation.
  For workbook declarations, use the namespace base ending in `/`. For example,
  `http://schemas.example/spreadsheetml/2006/main` has base `http://schemas.example/`.
  The reader checks the base locally. A bare label or a complete spreadsheet namespace
  fails declaration validation before freeze.
  One invalid input blocks the batch. Screen filenames, sheets,
  headers, counts and paths for sensitive information before releasing any metadata.
- `bettong prepare --template FILE PIN OVERRIDES` expands a `bettong.declaration-template/1`
  object with exactly `schema`, `declaration` and `overrides`. The latter lists replaceable
  top-level fields, for example `["records"]`. PIN is `bettong.canonical.digest_of(template)`.
  OVERRIDES names a JSON object such as `{"records":"items.csv"}`. Add `--write` to create
  a new declaration and private expansion receipt. Keep the prior edition intact.
  For delimited tables a permitted `columns` override can use `bettong.header-selection/1`.
  Supply `schema`, `records` and `reports`. Each role takes `metadata` from the screened
  inspection and `positions` with distinct zero-based indexes. Select `group`, `id` and
  `amount` for records and `group` and `total` for reports. Both group headers must match.
  Expansion retains the selection and resolves the column names without reopening sources.
- `bettong prepare --diff OLD NEW` compares declarations. Preserve the previous freeze and
  exposure record. Add `--pins OLD_PIN NEW_PIN` when comparing complete freeze documents.
  Supply externally retained freeze digests. Source and execution changes require
  revalidation under a new reference. The comparison cannot establish exposure history.
- `bettong prepare --scope FILE` checks the decision record against the declaration before
  reading outcomes. The result lists job indexes, member counts and unresolved fields.
  A complete decision record still requires independent authority and verification of the
  actual inputs. Neither state can grant access.
- `bettong prepare --control FILE` requires the same declaration and an independently authored
  packet with exactly `declaration`, `sources` (basename to synthetic UTF-8 content) and
  `expected` (complete projected findings). Use inline text tables, single-document nested
  balances, threshold censuses, pre-execution keyed revisions or suites of these profiles.
  Prefix each suite source with its job directory and a slash. A revision requires `change`
  and synthetic original and edition files. Omit `before`, `repair` and the restored copy.
  The child process creates its own before record and restoration copy in temporary storage.
  It never executes a supplied program. A match grants no authority.

### Scope and authorization

`bettong capabilities --task scope` describes the private contract. Supply a scope file
with exactly `schema` set to `bettong.scope/1`, `declaration` set to the canonical digest of
the expanded declaration, and `jobs` in freeze binding order. Each job requires the following.

| Fields | Requirement |
| --- | --- |
| `id`, `authority`, `selection`, `units`, `interpretation` | Unique question ID and explicit nonblank decisions made before exposure. |
| `edition`, `required_edition`, `extracted` | Editions must match. Supply a timezone-aware extraction timestamp in UTC. |
| `members` | Each entry has a unique text `id`, `authority`, `basis` and `decision` of `included` or `excluded`. Unresolved decisions block execution. Supply an authorized subset if a file mixes populations. |
| `sources` | Copy exactly those of `source`, `sources`, `control`, `exports`, `original` and `restored` present in that job's binding. Check each against the authorized originals. |
| `checks` | Every requested relation exactly once. Compare to the assignment independently. |

Use `group/G` for each table group G. For nested parent I and group G require both
`parent/I/inequality/G` and `parent/I/balance/G`. Census requires `population`, `total_sum_proof`,
`partition_count_proof` and both `B/count_proof` and `B/sum_proof` for each of `below`,
`at_or_above` and `empty`. Revision requires `edition/I/R` for every edition and role
`source`, `proposed`, `repaired`. Indices start at zero.

An optional `inventory` contains an independent `origin`, matching `edition` and complete
`ids` including exclusions. Without it, scope is limited to the supplied snapshot. Reviewers
must authenticate the inventory separately. Revisions require an `executor` object with
`authority`, the pinned `before` digest, `conditions` set to `matched`, `outputs` matching
the source bindings and `restored` matching the original digest. Verify execution independently.

### Execute and recover

Use `bettong run --vault DIR --ref NAME --scope FILE` for trusted local execution. DIR must
already exist, be owner-only (0700), outside Git and disjoint from the case. NAME begins with
a lowercase letter followed by up to 47 lowercase letters, digits, underscores or hyphens.
Use `--exploratory` in place of scope only for authorized snapshot exploration. Revisions
always require scope. A local run does not demonstrate operator isolation.

For externally isolated execution, the supervisor must pin an existing freeze, the policy and
members before dispatch through `bettong.reconcile_host.HostCase`. Its live session callback
must match the private `bettong.host-grant/1` record. The grant binds `operation` (reconcile),
`session`, `policy` digest, `members`, `plan`, `freeze`, UTC `expires` and `revoked`.
The supervisor must independently control all operator tools and storage. Host dispatch returns
only an opaque status. Never expose the trusted CLI or these records to that operator.
A grant-backed reference requires host dispatch for resume. The host can retrieve a finding
through `reconcile_workflow.lookup(vault, ref, ordinal=N, authorize=host.authorize)`. The same
scope digest must still be authorized before and after the read. Direct CLI lookup is restricted
to locally created references.

Repeat with `--resume` after interruption. Commit points are frozen, investigated, replayed and
handed off. Resume verifies the retained bindings and repeats proof replay. Use `--status`
with just the vault and reference for stored state. Keep the case and external vault intact.
A scoped report commits to the policy and the coverage asset linking checks to findings.

Use `bettong lookup --vault DIR --ref NAME --finding N` for an original zero-based ordinal.
Add `--job J` to require that job. Without a finding, use `--offset N --limit L` to page through
exceptions (default 10, maximum 100). Preview omissions identify global ordinals and exception
page offsets. Lookup checks retained file identities and selected record hashes. Use `verify`
with the original plan and evidence pins for fresh replay.


### Handoff and trusted adapters

Read `completion` on a successful run. It counts verified checks, unresolved checks and
unresolved relations, including missing nested parents. With no decisive checks, local
reconstruction may complete without checker execution. Keep underlying facts unresolved.
Use `lookup(..., all_rows=True, offset=N, limit=K)` to read a global range, including
valid census rows and full revision operands. The default still selects exceptions.

`reconcile_tools.protected_host(host)` exposes only the operations allowed by the current
checkpoint. `approved_preparation` takes fixed inputs, a supervisor recheck and a screening
callback. It issues no grant. Tool definitions are available through `definitions()` and
`strict_definitions()` where supported. The PyPI wheel contains the library and CLI.
For the optional [agent skill](../skills/bettong/SKILL.md), [MCP adapter](../scripts/reconcile_mcp.py)
and [revision executor](../scripts/revision_executor.py), use a verified checkout of
[`v4.1.0`](https://github.com/hypertrial/bettong/tree/v4.1.0) alongside the matching wheel.
Configure a local trusted factory for MCP. Never pass a client-selected factory.

For protected revision jobs, the supervisor authenticates receipts before returning them
through `HostCase.revision_receipts`. Include their ordered digests in the grant under
`revision_receipts`. The host rechecks session, authority, declaration, program, source,
repair and restoration bindings. A plain scope file is a local declaration only.
`scripts/revision_executor.py` is a trusted supervisor helper. Run disposable code only in
the pinned, offline backend. Discard an interrupted transfer and recheck all protected
inputs before a new execution. Transfer operator access by replacing the session grant,
keeping the case and external vault intact. Never infer a new grant from a stored receipt.
