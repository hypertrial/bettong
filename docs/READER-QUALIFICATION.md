# Qualifying the independent reader

Use a separate supervisor-owned export and a clean verifier process. The host
authenticates the release commit, launcher and interpreter **before** launching
code. The pins file by itself cannot authenticate a checkout.

1. From the verified commit export only `uv.lock`, `scripts/qualify_reader.py`
   and `scripts/independent_reader.py`, preserving their relative paths. Compare
   each file with its committed blob. Record the full commit ID in `REVISION`
   followed by one LF. Protect this tree from both roles. Retain the matching
   platform wheel for DuckDB from the lock. Retain the approved Python 3.12
   runtime, including its standard library and native dependencies.
2. Store one JSON object with fields `commit` (full Git ID), `version` (Python
   patch version), `interpreter` (executable SHA-256), `reader`, `launcher`,
   `lock` and `wheel` (SHA-256 of each exact file). Pin the file's byte digest
   separately in the host policy. Never derive the expected digest from an
   incoming request.
3. Disable network access and ambient package paths. Use a fresh private
   temporary directory and run the authenticated interpreter as follows.

```sh
"$PYTHON" -IBS "$EXPORT/scripts/qualify_reader.py" "$EXPORT" "$WHEEL" "$PINS" "$EXPECTED"
```

The launcher checks the version, executable, scripts, lock and exact wheel.
It installs the retained wheel by expanding it in a fresh directory, with
no installer hooks or site startup. It checks where both DuckDB modules
loaded. Every run repeats the clean and changed controls. Repeat this step
on restore. The controls cover comma and tab delimited text, JSON records,
JSON Lines, text Parquet, a single selected CSV in ZIP or gzip and restricted
inline worksheets. Other shapes require their own qualification.

The supervisor retains and pins the returned control record. For actual
observations use the same verified installation procedure in an isolated
worker with `reconstruct(..., bind_members=True)`. The host must authenticate
the observation's source, projection and installation. Call `check_scope`
with its exact observation, the retained controls and their canonical digest.
Each shared decoder requires a separately verified check of that exact subject.
The callback returns its evidence digest only after verification. An absent
check, changed member, changed projection or changed installation requires a
fresh decision. A control pass alone supplies no independent acceptance.
The default reader still produces the original version 1 records.

## Measuring serial work

Freeze a work roster with separate role budgets and a total budget before
observing results. Bind each operation to a digest of its canonical arguments
and evidence. Keep purposes and session IDs out of this digest. The supervisor
authenticates the plan and complete journal separately and supplies both pins
to `scripts/trajectory.py` via `audit_work`. Preserve the same journal across
restarts. The journal includes every call, even failed calls, retries, and
cache hits. Use stable storage IDs for newly retained immutable objects.
The supervisor reconciles reservations and records measured peaks before
sealing. Unknown peak history blocks qualification.

The aggregate clock includes pauses, and each role spans its first through
last call. Category durations cover active calls only. A second role's required
recomputation counts toward cost. Reusing the first role's cached answer
invalidates a trace. A second successful call for unchanged work in the same
role cannot pass the efficiency gate by changing a purpose label. The cost
report is separate from the scientific decision and the legacy comparison score.
