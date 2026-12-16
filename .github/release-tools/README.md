# Release tools: hash-locked requirement files

| File | Used by | Contents |
|---|---|---|
| `requirements.txt` | CI `package` job, release `build` job | build toolchain (`build`, `hatchling`, ...) |
| `audit-requirements.txt` | CI `package` job, release `build` job | `pip-audit` and its full closure |
| `runtime-requirements.txt` | CI `package` job, release `build` job | the SDK's runtime closure (`httpx` and its dependencies), installed before the wheel with `--no-deps` |
| `dev-requirements.txt` | release gate, `smoke.yml` | the `dev` extras of `pyproject.toml` plus the SDK's runtime dependencies |

Every file is installed with `pip install --require-hashes --only-binary :all: -r <file>`, so a
changed or substituted artifact fails the job. The dev tools are installed together with
`requirements.txt` (it holds the `hatchling` backend), then the project itself with
`pip install --no-deps --no-build-isolation -e .`.

## Re-locking

Dependabot opens version bumps for `requirements.txt`, but it cannot add hashes for the closure of
`audit-requirements.txt` or `dev-requirements.txt` (they are generated, not hand-written), and a
Dependabot bump that leaves a stale hash fails `--require-hashes`. Re-lock by hand:

```bash
scripts/relock.sh        # needs uv and network access; rewrites the audit-, dev- and runtime-requirements.txt locks
git diff .github/release-tools
```

The script runs `uv pip compile --generate-hashes --python-version 3.12 --python-platform linux`
for `pip-audit==2.10.1`, for `pyproject.toml --extra dev` and for `pyproject.toml` alone (the runtime
closure). Each lock is written to a temp file and moved into place only after uv succeeds, so a failed
resolve leaves the committed locks untouched; `# via` comments are repo-relative. The script checks
that `uv --version` equals the `expected_uv` it pins (currently 0.9.22) and exits otherwise. To bump pip-audit, edit the version in
`scripts/relock.sh` and in the `test_the_lock_files_cover_what_they_name` test, then re-lock. To bump
`requirements.txt`, take Dependabot's PR, then re-lock the others so shared pins (`packaging`,
`pytest`-side `pluggy`, `pathspec`, `build`) stay equal: a mismatch fails the install loudly.
Re-lock after every change to the `dev` extras in `pyproject.toml`.

Locks are resolved for CPython 3.12 on Linux, the interpreter and OS of the jobs that use them.
