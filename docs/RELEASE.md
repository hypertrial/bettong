# Native package release

## Version 4.2.1

Release only `bettong-4.2.1-py312-none-macosx_27_0_arm64.whl`, the Python 3.12 Apple Silicon
wheel with the Rust engine and Lean checker. The deployment target is macOS 27.0. Testing used
macOS 27.3 only. macOS 27.0 itself was not tested. There is no Linux wheel or source distribution
for this version. Tests on the workflow runner check the project and do not qualify another platform.

A manual run of the release workflow (`gh workflow run release.yml --ref <branch>`) runs only the
verification job on Linux, and cannot stage or publish. Use it before tagging. GitHub offers it once the
trigger is on main.

Use protected main and version tags and a tag-only PyPI environment. Run the required checks in
[the release checklist](../AGENTS.md#11-releasing) before merging and recheck the exact main commit.
Build from a clean snapshot of verified main using `BETTONG_PROOF_BUILD=1`. Verify RECORD, internal
and external tags, architecture, deployment targets, dynamic dependencies, executable permissions,
proof and engine digests. Inspect the distribution for private material. Check a fresh installation,
the CLI, representative disconnected replay, negative cases and the investigation. Retain private
receipts. Recheck affected behavior when the bytes change. Never rebuild after acceptance.

Stage only that wheel in an unpublished draft for `v4.2.1`. Set `target_commitish` to the verified
40-character main commit SHA. A branch name will fail validation. Leave the tag uncreated.
Recheck the returned `target_commitish` against that SHA before tagging. Download the draft asset by
ID and compare the bytes with the accepted wheel.
Keep the approval manifest outside the isolated distribution directory. From inside that directory
generate the single line containing lowercase SHA-256, two spaces and the exact basename.

```sh
shasum -a 256 bettong-4.2.1-py312-none-macosx_27_0_arm64.whl > ../approved.sha256
```

Obtain explicit publication approval for this exact main commit and manifest before creating any tag.
After approval, use the reviewed manifest as the complete annotated tag message with
`git tag -a "$tag" -F "$manifest" "$commit"`. Verify its contents before pushing only that tag.
Do not push a lightweight tag. Tag creation starts the release workflow. It checks the version and suite,
requires an annotated tag at main, checks the matching draft and downloads assets by ID. Only this
staging job needs push access to see drafts. The PyPI job checks main, the tag object and the downloaded
bytes again and publishes only the approved wheel. No draft asset executes with a publishing token.

On failure inspect the failed gate and compare published PyPI hashes before taking further action.
Never replace a released file or move an existing tag. Treat partial publication as an incident.
After upload verify the index and files, repeat clean consumer installation and disconnected replay
before cutover, and keep the isolated previous implementation available for rollback.

The proof build copies the inventoried Lean sources, lock file and configuration into a fresh
private directory. It rejects symlinked project inputs and checks both inventories for drift.
Keep the original project available until the build finishes.

The wheel hook builds the engine with path remapping and rejects a wheel whose files contain the
builder's home directory or a build directory. It also refuses
Cargo `rustflags` settings that the remapping would override, and build paths too short to scan for. The checker keeps source paths from Lean's prebuilt
runtime, which begin `/Users/runner/` and name no build machine of ours.

On macOS use a clean build directory. The wheel hook sets the deployment target for Cargo and Lake
to the build host's major version with minor version zero. Leave `MACOSX_DEPLOYMENT_TARGET` unset
or set that exact value. The hook checks the actual architecture, platform, minimum OS version
and dynamic library paths. It also checks the deployment target of generated Lean project objects.
Reject stale binaries and rebuild from a clean source snapshot on failure.

## Future Linux and source distribution checks

These instructions do not apply to 4.2.1. Revisit the release validator and workflow before adding platforms.

On Linux, build the proof-bearing wheel in a clean x86-64 environment, then repair it with the
pinned `auditwheel` and retain both the original and repaired artifacts. For a `manylinux_2_34`
candidate, run the following in that environment, substituting the exact wheel paths and recording
the command, tool versions and resulting JSON receipt:

```sh
auditwheel repair -w repaired dist/bettong-<version>-py312-none-linux_x86_64.whl
python scripts/check_linux_wheel.py dist/bettong-<version>-py312-none-linux_x86_64.whl repaired/bettong-<version>-py312-none-manylinux_2_34_x86_64.whl > linux-wheel-check.json
```

The check validates both RECORDs, internal tags, unchanged package contents and executable modes,
engine and proof bindings, and captures `readelf` headers, dynamic dependencies and version requirements
for both executables. It requires `auditwheel show` to report the advertised baseline. Review the
captured dependency and version requirements and the auditwheel result; a renamed wheel or this check
alone does not establish compatibility. Install the exact repaired wheel into a clean Python 3.12
environment on the advertised minimum Linux baseline and run the complete release checks, including
the engine, proof checker and disconnected replay. Also build the sdist from a clean source snapshot,
build and install from that sdist in a clean environment with the required native toolchains, and test
it separately. Retain the output and hashes for all artifacts; test the exact repaired bytes that will
be published. A different baseline requires a separately reviewed validator and qualification.
