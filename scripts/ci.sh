#!/usr/bin/env bash
# Every pre-merge check in one command.
#   scripts/ci.sh           full run; needs a clean tree, Docker, Node and network
#   scripts/ci.sh --quick   lint, config checks and tests only; dirty tree allowed.
#                           For use while coding, never as the pre-merge run.
# The full run checks a fresh clone of HEAD, so a file that is ignored or was
# never committed can't make it pass.
# Its venv, gitleaks download and logs (logs/<check>.log) are in .ci/, gitignored.
set -euo pipefail
cd "$(dirname "$0")/.."

quick=0
case "${1:-}" in
  "") ;;
  --quick) quick=1 ;;
  *) echo "usage: scripts/ci.sh [--quick]" >&2; exit 2 ;;
esac

# The browser tests skip without Chromium, unless CI is set: then they fail.
[[ $quick -eq 1 ]] || export CI=1
# Shared by this repo's checkouts, but not Playwright's usual folder: an install by another
# project locks that one, and can delete this browser from it.
export PLAYWRIGHT_BROWSERS_PATH="${XDG_CACHE_HOME:-$HOME/.cache}/agent-crm/ms-playwright"

sha=$(git rev-parse HEAD)
if [[ $quick -eq 0 && -n "$(git status --porcelain)" ]]; then
  echo "FAIL: the working tree is dirty. Commit first, or use --quick while coding." >&2
  git status --short >&2
  exit 1
fi

# Two runs in one checkout would share the venv and logs.
mkdir -p .ci
exec 9> .ci/lock
flock -n 9 || { echo "FAIL: another ci.sh is running in this checkout" >&2; exit 1; }

logs=$PWD/.ci/logs
venv=$PWD/.ci/venv
# One tag per checkout. Holding the lock means no live run is using it, or the
# scratch directory noted by the last run, so anything there is from a killed run.
image="agent-crm:ci-$(sha256sum <<< "$PWD" | cut -c1-12)"
remove_leftovers() {
  local old
  old=$(cat .ci/work-dir 2>/dev/null || true)
  [[ ${old##*/} != agent-crm-ci.* ]] || rm -rf -- "$old" || true
  rm -f .ci/work-dir
  docker image rm -f "$image" >/dev/null 2>&1 || true
}
remove_leftovers
work=$(mktemp -d -t agent-crm-ci.XXXXXX)
echo "$work" > .ci/work-dir
export TMPDIR=$work
rm -rf "$logs"
mkdir -p "$logs"

names=()
pids=()
cleanup() {
  local pid
  for pid in "${pids[@]}"; do kill "$pid" 2>/dev/null || true; done
  wait
  remove_leftovers
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# A fresh clone of the commit under test: committed files only, with git history.
clone_head() {
  git clone -q --shared --no-checkout . "$1" && git -C "$1" checkout -q --detach "$sha"
}
if [[ $quick -eq 1 ]]; then
  src=$PWD
else
  src=$work/src
  clone_head "$src"
fi

# start NAME COMMAND...: run a check in the background, log it, record its time.
start() {
  local name=$1
  shift
  (
    began=$SECONDS
    rc=0
    "$@" > "$logs/$name.log" 2>&1 &
    child=$!
    trap 'kill "$child" 2>/dev/null' TERM
    wait "$child" || rc=$?
    echo $((SECONDS - began)) > "$work/$name.time"
    exit "$rc"
  ) &
  names+=("$name")
  pids+=("$!")
}

# Called in an `if`, where bash ignores `set -e`, so each step returns its own
# failure. The functions below do the same.
install_deps() {
  # Rebuilt every run, so a package dropped from the requirements is really gone.
  rm -rf "$venv" || return 1
  # 3.12, as in the Dockerfile and ci.yml. Never the system Python.
  if command -v uv >/dev/null; then
    uv venv -q --python 3.12 "$venv" || return 1
    uv pip install -q --python "$venv/bin/python" -r "$src/requirements-dev.txt" || return 1
    uv pip check --python "$venv/bin/python" || return 1
  elif command -v python3.12 >/dev/null; then
    python3.12 -m venv "$venv" || return 1
    "$venv/bin/python" -m pip install -q -r "$src/requirements-dev.txt" || return 1
    "$venv/bin/python" -m pip check || return 1
  else
    echo "Python 3.12 not found. Install uv (it fetches 3.12 itself) or python3.12." >&2
    return 1
  fi
  "$venv/bin/python" -c 'import sys; assert sys.version_info[:2] == (3, 12), sys.version' || return 1
  # The Chromium that the pinned Playwright expects, as on GitHub: a system one behaves differently.
  if [[ $quick -eq 0 ]] && grep -q '^playwright' "$src/requirements-dev.txt"; then
    "$venv/bin/python" -m playwright install chromium || return 1
  fi
}

lint() {
  local f
  cd "$src" || return 1
  # Real errors only (syntax, bad comparisons, undefined names), not style.
  "$venv/bin/ruff" check --select E9,F63,F7,F82 . || return 1
  for f in scripts/*.sh .github/scripts/*.sh; do
    bash -n "$f" || return 1
  done
}

docs() {
  # Its own clone: the build writes into the tree, including docs/WELCOME.md.
  clone_head "$work/docs" && cd "$work/docs" || return 1
  npm ci --no-audit --no-fund && npm run docs:test || return 1
  git diff --exit-code -- docs/WELCOME.md || {
    echo "docs/WELCOME.md index is stale: run npm run docs:build and commit it" >&2
    return 1
  }
}

image_checks() {
  # Its own clone: the hygiene check plants a fake .env and database in it.
  clone_head "$work/image" && cd "$work/image" || return 1
  CHECK_IN_SCRATCH_COPY=1 .github/scripts/check-image-hygiene.sh "$image" || return 1
  .github/scripts/check-entrypoint-restart.sh "$image"
}

pytest_with_db() {
  local n=$1
  shift
  cd "$src" || return 1
  env SECRET_KEY=ci-test-key DATABASE_URL="sqlite:///$work/tests-$n.db" \
    "$venv/bin/python" -m pytest -q -p no:cacheprovider --basetemp="$work/pytest-$n" "$@"
}

# Write the test files to run, largest first, to $work/test-files. Ask pytest
# rather than globbing, so that nothing `pytest tests/` would run is missed.
collect_tests() {
  (pytest_with_db collect --collect-only --disable-warnings tests/) > "$work/collected" \
    || { cat "$work/collected"; return 1; }
  (cd "$src" && sed -n 's/^\(tests\/[^:]*\)::.*/\1/p' "$work/collected" | sort -u | xargs -r -d '\n' ls -S --) \
    > "$work/test-files" || return 1
  [[ -s $work/test-files ]]
}

echo "ci.sh$([[ $quick -eq 1 ]] && echo ' --quick') on $sha"

start config "$src/.github/scripts/check-config.sh"
if [[ $quick -eq 0 ]]; then
  start secrets .github/scripts/scan-secrets.sh
  start docs docs
  start image image_checks
fi

installed=0
collected=0
if install_deps > "$logs/install.log" 2>&1; then
  installed=1
  echo "$("$venv/bin/python" --version) in .ci/venv"
  start lint lint
  if [[ $quick -eq 0 ]]; then
    start audit "$venv/bin/pip-audit" -r "$src/requirements.txt" --progress-spinner off
  fi
  if collect_tests > "$logs/collect.log" 2>&1; then
    collected=1
    # Up to four groups, dealt out in size order so they take about as long.
    mapfile -t files < "$work/test-files"
    for n in 0 1 2 3; do
      group=()
      for ((i = n; i < ${#files[@]}; i += 4)); do group+=("${files[i]}"); done
      [[ ${#group[@]} -eq 0 ]] || start "tests-$n" pytest_with_db "$n" "${group[@]}"
    done
  fi
fi

failed=0
if [[ $installed -eq 1 ]]; then
  echo "PASS  install"
  if [[ $collected -eq 0 ]]; then
    echo "FAIL  collect, so no tests ran"
    tail -n 30 "$logs/collect.log" | sed 's/^/      /'
    failed=1
  fi
else
  echo "FAIL  install, so lint, tests and audit did not run"
  tail -n 20 "$logs/install.log" | sed 's/^/      /'
  failed=1
fi
for i in "${!names[@]}"; do
  name=${names[i]}
  rc=0
  wait "${pids[i]}" || rc=$?
  note=""
  [[ $name == tests-* ]] && note="  $(tail -n 1 "$logs/$name.log")"
  if [[ $rc -eq 0 ]]; then
    echo "PASS  $name  $(cat "$work/$name.time")s$note"
  else
    failed=1
    echo "FAIL  $name  (log: .ci/logs/$name.log)$note"
    tail -n 30 "$logs/$name.log" | sed 's/^/      /'
  fi
done
pids=()

# The result only counts for $sha if nothing moved underneath the run.
if [[ $quick -eq 0 && ( "$(git rev-parse HEAD)" != "$sha" || -n "$(git status --porcelain)" ) ]]; then
  echo "FAIL  HEAD or the working tree changed during the run"
  git status --short
  failed=1
fi

label=$([[ $quick -eq 1 ]] && echo "QUICK (not a pre-merge run)" || echo FULL)
if [[ $failed -ne 0 ]]; then
  echo "CI FAILED  $label  $sha  ${SECONDS}s"
  exit 1
fi
echo "CI PASSED  $label  $sha  ${SECONDS}s"
