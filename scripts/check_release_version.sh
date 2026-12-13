#!/usr/bin/env bash
# Verify that the checked-out tree is ready to be released as X.Y.Z: the
# version is X.Y.Z, pyproject.toml carries it, CHANGELOG.md has its section,
# the tag vX.Y.Z does not exist on origin yet, and the version is higher than
# every release tag there. Shared by release.yml and scripts/release_start.sh,
# so both agree on what releasable means. Does not touch git state.
#
# Usage: scripts/check_release_version.sh X.Y.Z
set -euo pipefail

VERSION="${1:?usage: check_release_version.sh X.Y.Z}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

fail() {
  echo "::error::$1" >&2
  exit 1
}

[[ "$VERSION" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] ||
  fail "$VERSION is not an X.Y.Z version"

# Poetry keeps the version under [project] or, in older layouts, under
# [tool.poetry]; either is read.
project_version="$(python3 -c '
import sys, tomllib
with open("pyproject.toml", "rb") as f:
    data = tomllib.load(f)
print(data.get("project", {}).get("version") or data.get("tool", {}).get("poetry", {}).get("version") or "")
')"
[[ "$project_version" == "$VERSION" ]] || fail "pyproject.toml has '$project_version', not $VERSION"

grep -qE "^## \[${VERSION//./\\.}\]" CHANGELOG.md || fail "CHANGELOG.md has no '## [$VERSION]' section"

tags="$(git ls-remote --tags --refs origin 'refs/tags/v*' | sed -E 's|.*refs/tags/v||')"
if grep -qxF "$VERSION" <<<"$tags"; then
  fail "tag v$VERSION already exists on origin"
fi

# A release never goes backwards: the version must sort above every X.Y.Z
# release tag, so vX.Y and latest always move forward.
newest="$(grep -E '^[0-9]+\.[0-9]+\.[0-9]+$' <<<"$tags" | sort -V | tail -n 1 || true)"
if [[ -n "$newest" && "$(printf '%s\n%s\n' "$newest" "$VERSION" | sort -V | tail -n 1)" != "$VERSION" ]]; then
  fail "$VERSION is not higher than the newest release v$newest"
fi

echo "Ready to release $VERSION."
