#!/usr/bin/env bash
# Regenerate the hash-locked requirement files under .github/release-tools/.
# Usage: scripts/relock.sh   (needs `uv` on PATH and network access; run from any directory)
# Locks are resolved for CPython 3.12 on Linux, the interpreter and OS of the release and smoke jobs.
# Each lock is written to a temp file and moved into place only after uv succeeds, so a failing
# resolver never truncates an existing lock. Only repo-relative paths reach the `# via` comments.
set -euo pipefail
expected_uv="0.9.22"   # the uv release the committed locks were generated with
actual_uv="$(uv --version | awk '{print $2}')"
if [ "$actual_uv" != "$expected_uv" ]; then
  echo "relock.sh expects uv $expected_uv, found $actual_uv (bump expected_uv together with the re-lock diff)" >&2
  exit 1
fi
cd "$(dirname "$0")/.."
root="$(pwd)"
tools=.github/release-tools
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
common=(--generate-hashes --python-version 3.12 --python-platform linux --no-header -q)

# lock <output name> <header line 1> <header line 2> <directory to run uv from> <uv args...>
lock() {
  local name="$1" h1="$2" h2="$3" dir="$4"
  shift 4
  {
    echo "$h1"
    echo "$h2"
    (cd "$dir" && uv pip compile "${common[@]}" "$@")
  } > "$work/$name.out"
  mv "$work/$name.out" "$root/$tools/$name"
}

echo "pip-audit==2.10.1" > "$work/audit.in"
lock audit-requirements.txt \
  "# pip-audit and its dependency closure, hash-locked (CI package job, release build job)." \
  "# Regenerate with scripts/relock.sh; see README.md in this directory." \
  "$work" audit.in

lock dev-requirements.txt \
  "# The dev extras of pyproject.toml plus the SDK's runtime dependencies, hash-locked" \
  "$(printf '%s\n%s' "# (release gate and live smoke job). Install with --require-hashes, then 'pip install --no-deps --no-build-isolation .'." "# Regenerate with scripts/relock.sh; see README.md in this directory.")" \
  "$root" pyproject.toml --extra dev

lock runtime-requirements.txt \
  "# The SDK's runtime dependency closure (what 'pip install dist/*.whl' resolves), hash-locked" \
  "# (CI package job, release build job). Regenerate with scripts/relock.sh; see README.md in this directory." \
  "$root" pyproject.toml
