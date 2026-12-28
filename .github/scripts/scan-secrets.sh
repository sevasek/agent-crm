#!/usr/bin/env bash
# Scan the history of HEAD with a pinned, checksum-verified gitleaks. Run by
# ci.yml and scripts/ci.sh. The download is cached in .ci/ (gitignored).
# Binary rather than gitleaks-action, which needs a licence on org repos.
set -euo pipefail
cd "$(dirname "$0")/../.."

# A shallow checkout would pass after scanning only part of the history.
if [[ "$(git rev-parse --is-shallow-repository)" != false ]]; then
  echo "ERROR: the full history is needed; run: git fetch --unshallow" >&2
  exit 1
fi

version=8.30.1
sha256=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb

if [[ "$(uname -sm)" != "Linux x86_64" ]]; then
  echo "ERROR: only the Linux x86_64 gitleaks build is pinned; add a checksum for $(uname -sm)" >&2
  exit 1
fi
mkdir -p .ci
tarball=".ci/gitleaks_${version}_linux_x64.tar.gz"
if ! echo "$sha256  $tarball" | sha256sum -c --status 2>/dev/null; then
  curl -fsSL --retry 3 -o "$tarball" \
    "https://github.com/gitleaks/gitleaks/releases/download/v${version}/${tarball##*/}"
  echo "$sha256  $tarball" | sha256sum -c -
fi
tar -xzf "$tarball" -C .ci gitleaks
# HEAD only: other local branches and stashes are not part of this change.
.ci/gitleaks detect --source . --log-opts=HEAD --verbose --redact --exit-code 1 --no-banner
