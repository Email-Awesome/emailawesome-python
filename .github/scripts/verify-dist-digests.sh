#!/usr/bin/env bash
# Verifies the downloaded dist against the digests the build job recorded.
# Inputs (environment): EXPECTED (the build job's sorted sha256sum listing), DIST_DIR (default: dist).
set -euo pipefail
export LC_ALL=C

dist="${DIST_DIR:-dist}"

if [ -z "${EXPECTED:-}" ]; then
  echo "::error::The build job published no dist digests"
  exit 1
fi
if [ ! -d "$dist" ]; then
  echo "::error::Missing $dist directory"
  exit 1
fi

actual="$(cd "$dist" && sha256sum -- * | sort -k2)"
if [ "$actual" != "$EXPECTED" ]; then
  echo "::error::Downloaded dist does not match the build job digests (mismatch, missing or extra file)"
  printf 'expected:\n%s\nactual:\n%s\n' "$EXPECTED" "$actual"
  exit 1
fi
