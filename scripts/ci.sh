#!/usr/bin/env bash
# Every pre-merge check in one command.
#   scripts/ci.sh           pre-merge run; needs a clean tree, Docker, Node and network
#   scripts/ci.sh --all     the same, with no check skipped
#   scripts/ci.sh --quick   lint, config checks and tests only; dirty tree allowed.
#                           For use while coding, never as the pre-merge run.
# The pre-merge run skips the tests, docs build or image checks when nothing they
# read differs from origin/main (see "what to run" below).
# It checks a fresh clone of HEAD, so a file that is ignored or was
# never committed can't make it pass.
# Its venv, gitleaks download and logs (logs/<check>.log) are in .ci/, gitignored.
set -euo pipefail
cd "$(dirname "$0")/.."

quick=0
all=0
case "${1:-}" in
  "") ;;
  --quick) quick=1 ;;
  --all) all=1 ;;
  *) echo "usage: scripts/ci.sh [--quick | --all]" >&2; exit 2 ;;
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
checkout=$(sha256sum <<< "$PWD" | cut -c1-12)
image="agent-crm:ci-$checkout"
# The test databases go in RAM: SQLite syncs every commit, which on disk is gigabytes
# of writes a run. A fixed name, so a killed run's folder is found without a note.
ram=/dev/shm/agent-crm-ci-$checkout
remove_leftovers() {
  local old
  old=$(cat .ci/work-dir 2>/dev/null || true)
  [[ ${old##*/} != agent-crm-ci.* ]] || rm -rf -- "$old" || true
  rm -f .ci/work-dir
  rm -rf -- "$ram" 2>/dev/null || true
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

# --- what to run ------------------------------------------------------------
# Compare with where this branch left origin/main. Run everything with --all, when
# there is no origin/main, and on main itself, where nothing differs. A stale
# origin/main only makes the list longer. Secrets, config, lint and audit are
# quick, and new advisories appear without any change here, so they always run.
run_tests=1
run_docs=1
run_image=1
if [[ $quick -eq 0 && $all -eq 0 ]] && base=$(git merge-base origin/main "$sha" 2>/dev/null); then
  changed=$(git -c core.quotePath=false diff --name-only --no-renames "$base" "$sha")
  if [[ -n $changed ]]; then
    # A check is skipped only if every file is one it can't be affected by, so
    # unknown files run it. The image is a `COPY . .`, so almost anything does.
    run_tests=0
    run_docs=0
    run_image=0
    while IFS= read -r path; do
      case $path in
        docs/CLI.md | docs/WELCOME.md) run_tests=1 ;;
        docs/* | README.md | ARCHITECTURE.md | CHANGELOG.md | SECURITY.md | LICENSE) ;;
        *) run_tests=1 ;;
      esac
      case $path in
        docs/* | tests/* | README.md | ARCHITECTURE.md | CHANGELOG.md | SECURITY.md | LICENSE) ;;
        *) run_image=1 ;;
      esac
      case $path in
        docs/* | app/static/* | eleventy.config.js | generate-help-index.js | check-docs.js | package*.json | .gitignore | scripts/ci.sh)
          run_docs=1 ;;
      esac
    done <<< "$changed"
  fi
fi

# Report-only, as it was on GitHub (issue 272): findings don't fail the run, a
# scan that can't run does. Pinned by digest. It reads a saved copy of the image,
# so it never gets the Docker socket.
trivy_image=aquasec/trivy@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36
trivy_scan() {
  local cache=${XDG_CACHE_HOME:-$HOME/.cache}/agent-crm/trivy
  mkdir -p "$cache" || return 1
  docker save -o "$work/image.tar" "$image" || return 1
  docker run --rm --user "$(id -u):$(id -g)" -v "$cache:/cache" -v "$work/image.tar:/image.tar:ro" \
    "$trivy_image" image --cache-dir /cache --input /image.tar \
    --severity HIGH,CRITICAL --ignore-unfixed --format table > "$logs/trivy.txt"
}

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
  # 3.12, as in the Dockerfile. Never the system Python.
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
  # The Chromium that the pinned Playwright expects: a system one behaves differently.
  if [[ $quick -eq 0 && $run_tests -eq 1 ]] && grep -q '^playwright' "$src/requirements-dev.txt"; then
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
  .github/scripts/check-entrypoint-restart.sh "$image" || return 1
  trivy_scan
}

# Chromium drops requests in flight, even to 127.0.0.1, whenever a network
# interface or address changes, as when Docker starts a container (the image
# checks do). A page then loses a script and a browser test fails (issue 344).
# So the tests get a network of their own with only loopback, where the system
# allows it: root in a new namespace brings loopback up, then hands the tests
# back to this user.
own_network=()
loopback_only=(unshare --map-root-user --net bash -c
  'ip link set lo up && exec unshare --map-user="$1" --map-group="$2" -- "${@:3}"'
  loopback-only "$(id -u)" "$(id -g)")
if "${loopback_only[@]}" true 2>/dev/null; then
  own_network=("${loopback_only[@]}")
else
  no_own_network="NOTE  no private network here, so browser tests can fail when the machine's network changes"
  echo "$no_own_network"
fi

# Free space in a tmpfs is only a limit, so ask for that much free memory too, or the
# databases would push other programs into swap. A run needs about 500 MB. Try a script
# there too: tests run stubs from their temporary folder, which a noexec mount refuses.
ram_needed=2048
dbs=$work
if free=$(df -m -t tmpfs --output=avail /dev/shm 2>/dev/null | tail -n 1) &&
  [[ ${free:-0} -ge $ram_needed ]] &&
  awk -v mb="$ram_needed" '/^MemAvailable:/ { ok = $2 >= mb * 1024 } END { exit !ok }' /proc/meminfo 2>/dev/null &&
  mkdir -m 700 "$ram" 2>/dev/null &&
  { printf '#!/bin/sh\n' > "$ram/probe" && chmod +x "$ram/probe" && "$ram/probe"; } 2>/dev/null; then
  dbs=$ram
elif [[ $run_tests -eq 1 ]]; then
  echo "NOTE  test databases are on disk: no folder in /dev/shm that can run scripts, with $ram_needed MB of memory free"
fi

pytest_with_db() {
  local n=$1
  shift
  cd "$src" || return 1
  "${own_network[@]}" env SECRET_KEY=ci-test-key DATABASE_URL="sqlite:///$dbs/tests-$n.db" \
    "$venv/bin/python" -m pytest -q -p no:cacheprovider --basetemp="$dbs/pytest-$n" "$@"
}

# Write the tests to run, one ID per line, to $work/tests. Ask pytest rather than
# globbing, so that nothing `pytest tests/` would run is missed, and check that every
# test it counted was read.
collect_tests() {
  local total kept
  (pytest_with_db collect --collect-only --color=no --disable-warnings tests/) > "$work/collected" \
    || { cat "$work/collected"; return 1; }
  grep -a '^tests/[^:]*::' "$work/collected" > "$work/tests"
  kept=$(wc -l < "$work/tests")
  total=$(sed -nE 's/^([0-9]+)(\/[0-9]+)? tests? collected.*/\1/p' "$work/collected" | tail -n 1)
  [[ $kept == "$total" ]] || {
    echo "pytest collected ${total:-an unknown number of} tests, but $kept test IDs could be read. Is there a ':' in a test file's name?"
    return 1
  }
}

echo "ci.sh$([[ $quick -eq 1 ]] && echo ' --quick') on $sha"

start config "$src/.github/scripts/check-config.sh"
if [[ $quick -eq 0 ]]; then
  start secrets .github/scripts/scan-secrets.sh
  [[ $run_docs -eq 0 ]] || start docs docs
  [[ $run_image -eq 0 ]] || start image image_checks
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
  if [[ $run_tests -eq 1 ]]; then
    if collect_tests > "$logs/collect.log" 2>&1; then
      collected=1
      # Up to four groups. Deal out single tests, not files: a browser test can take
      # ten times as long as another, and this spreads each file's over all the groups.
      mapfile -t tests < "$work/tests"
      for n in 0 1 2 3; do
        group=()
        for ((i = n; i < ${#tests[@]}; i += 4)); do group+=("${tests[i]}"); done
        [[ ${#group[@]} -eq 0 ]] || start "tests-$n" pytest_with_db "$n" "${group[@]}"
      done
    fi
  fi
fi

failed=0
if [[ $installed -eq 1 ]]; then
  echo "PASS  install"
  if [[ $run_tests -eq 1 && $collected -eq 0 ]]; then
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

skipped=()
if [[ $quick -eq 0 ]]; then
  [[ $run_tests -eq 1 ]] || skipped+=(tests)
  [[ $run_docs -eq 1 ]] || skipped+=(docs)
  [[ $run_image -eq 1 ]] || skipped+=(image)
  for name in "${skipped[@]}"; do echo "SKIP  $name  (nothing it reads differs from origin/main)"; done
  if [[ -s $logs/trivy.txt ]] && grep -qE '(HIGH|CRITICAL): [1-9]' "$logs/trivy.txt"; then
    echo "NOTE  trivy found HIGH/CRITICAL fixes available, report only: .ci/logs/trivy.txt"
  fi
fi

# The result only counts for $sha if nothing moved underneath the run.
if [[ $quick -eq 0 && ( "$(git rev-parse HEAD)" != "$sha" || -n "$(git status --porcelain)" ) ]]; then
  echo "FAIL  HEAD or the working tree changed during the run"
  git status --short
  failed=1
fi

# Again here, where it is read: the line at the start scrolls away.
[[ -z ${no_own_network:-} || $run_tests -eq 0 ]] || echo "$no_own_network"

label=$([[ $quick -eq 1 ]] && echo "QUICK (not a pre-merge run)" || echo FULL)
[[ ${#skipped[@]} -eq 0 ]] || label="SELECTED (skipped: ${skipped[*]})"
if [[ $failed -ne 0 ]]; then
  echo "CI FAILED  $label  $sha  ${SECONDS}s"
  exit 1
fi
echo "CI PASSED  $label  $sha  ${SECONDS}s"
