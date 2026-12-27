# Native package release

Keep the candidate private until scientific acceptance and explicit publication approval. Use a protected
main branch, protected version tags and the tag-only PyPI environment. Freeze the release commit and
run the full project, Rust, Lean, assurance and consumer checks. Recheck the main commit before tagging.

Build the sdist and two proof-bearing Python 3.12 wheels locally. Use macOS ARM64 and a local Linux x86-64
VM. Verify wheel compatibility, platform tags, RECORD, executable permissions, engine and checker digests,
and clean installs of each wheel and the sdist. Run the CLI smoke test, cross-platform replay, negative
tests and complete investigation on the exact candidate. Inspect distribution contents for private material.
Record the receipts privately. Never change the candidate bytes after verification.

Create a draft for the new version tag at the verified main commit, containing only these three public
files. Keep the tag uncreated while staging. The approved annotated tag message must contain precisely
three lines of lowercase SHA-256, two spaces and basename, as produced by running the following inside
the isolated distribution directory. Keep the manifest outside that directory.

```sh
shasum -a 256 bettong-*.whl bettong-*.tar.gz > ../approved.sha256
```

After approval, use the reviewed manifest as the complete annotated tag message with
`git tag -a "$tag" -F "$manifest" "$commit"`. Verify its contents before pushing only that tag.
Do not push a lightweight tag. Tag creation starts the release workflow. It checks the version and suite,
requires an annotated tag at main, checks the matching draft and downloads assets by ID. Only this
staging job needs push access to see drafts. The PyPI job checks main, the tag object and the downloaded
bytes again and publishes just the three approved names. No draft asset executes with a publishing token.

On failure inspect the failed gate and compare published PyPI hashes before taking further action.
Never replace a released file or move an existing tag. Treat partial publication as an incident.
After upload verify the index and files, repeat clean consumer installation and disconnected replay
before cutover, and keep the isolated previous implementation available for rollback.

The proof build copies the inventoried Lean sources, lock file and configuration into a fresh
private directory. It rejects symlinked project inputs and checks both inventories for drift.
Keep the original project available until the build finishes.

On macOS use a clean build directory. The wheel hook sets the deployment target for Cargo and Lake
to the build host's major version with minor version zero. Leave `MACOSX_DEPLOYMENT_TARGET` unset
or set that exact value. The hook checks the actual architecture, platform, minimum OS version
and dynamic library paths. It also checks the deployment target of generated Lean project objects.
Reject stale binaries and rebuild from a clean source snapshot on failure.
Verify installation on the advertised minimum OS before release.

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
