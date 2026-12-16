# Actions lock

Every third-party action is pinned to a full commit SHA; the trailing comment names the release the
SHA was taken from. Update a pin by changing both together (Dependabot does this). The SHAs below
are the ones used in `.github/workflows/`; this file is hand-maintained until the generated
lockfile (needs `gh`) replaces it.

| Action | SHA | Release | Used in |
|---|---|---|---|
| `actions/checkout` | `3d3c42e5aac5ba805825da76410c181273ba90b1` | v7.0.1 | release.yml, smoke.yml, codeql.yml, ci.yml |
| `actions/dependency-review-action` | `2031cfc080254a8a887f58cffee85186f0e49e48` | v4.9.0 | ci.yml |
| `actions/download-artifact` | `9000827ccba6bdab643e8b6fd33ac0654aef8333` | v8.0.2 | release.yml |
| `actions/setup-node` | `949feb2413d6458794dcd2491c4babbbce0c15c1` | v7.1.0 | release.yml, ci.yml |
| `actions/setup-python` | `6d4fd22b20465ccc0f7354476588e8df7c9ca0e0` | v7.1.0 | release.yml, ci.yml, smoke.yml |
| `actions/upload-artifact` | `cf430e030ddbb5b0abf93d22962f4752f3646cd9` | v7.0.2 | release.yml |
| `github/codeql-action/analyze` | `915412ff23e8b7659517e607487dbeae018f2934` | v4.39.5 | codeql.yml |
| `github/codeql-action/init` | `915412ff23e8b7659517e607487dbeae018f2934` | v4.39.5 | codeql.yml |
| `pypa/gh-action-pypi-publish` | `7245906fb61fa33a13554f9d5fb856fe61758086` | v1.14.3 | release.yml |

`github/codeql-action/init` and `analyze` also run the `actions` language (matrix in `codeql.yml`)
with the same SHA; no new action was added for it.

Python tooling is hash-pinned separately in `.github/release-tools/`: `requirements.txt` (build
toolchain), `audit-requirements.txt` (pip-audit and its closure; `ci.yml` and `release.yml`) and
`dev-requirements.txt` (dev extras and runtime dependencies; the release gate and `smoke.yml`). All
are installed with `--require-hashes`. See `.github/release-tools/README.md` for the re-lock steps.
