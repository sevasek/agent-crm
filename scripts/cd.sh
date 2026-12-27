#!/usr/bin/env bash
# Deploy the live instance over SSH. Run from the main checkout, up to date.
#   scripts/cd.sh                 dry run: what would deploy (changes nothing live)
#   scripts/cd.sh --apply <sha>   deploy exactly the commit the dry run showed
#   scripts/cd.sh --status        what is live now
#   scripts/cd.sh --rollback      redeploy the version before the last deploy
#
# Extra flags:
#   --apply <sha> --accept-migration-changes   the migration dry run failed and
#                          you have checked that the differences are intended
#   --rollback --restore-db   the last deploy changed the schema, so also restore
#                          the backup taken when it started. Loses changes since.
#
# The server's address is read from ~/.secrets/agent-crm/sevasek/deploy.env.
set -euo pipefail
cd "$(dirname "$0")/.."

CONFIG="$HOME/.secrets/agent-crm/sevasek/deploy.env"
STATE=.cd-state
MAX_AGE=3600

die() { echo "ERROR: $*" >&2; exit 1; }
usage() { sed -n '2,15s/^# \{0,1\}//p' "$0" >&2; exit 2; }

mode=dry-run
sha=""
accept_migration=0
restore_db=0
case "${1:-}" in
  "") ;;
  --status) mode=status; shift ;;
  --apply)
    mode=apply
    sha=${2:-}
    [[ $sha =~ ^[0-9a-f]{40}$ ]] || die "--apply needs the full 40-character SHA from the dry run"
    shift 2
    if [[ ${1:-} == --accept-migration-changes ]]; then accept_migration=1; shift; fi
    ;;
  --rollback)
    mode=rollback
    shift
    if [[ ${1:-} == --restore-db ]]; then restore_db=1; shift; fi
    ;;
  *) usage ;;
esac
[[ $# -eq 0 ]] || usage

# --- server address ---------------------------------------------------------

if [[ ! -f $CONFIG ]]; then
  cat >&2 <<MSG
ERROR: $CONFIG not found. Create it (chmod 600) with these lines:
  DEPLOY_HOST=   server hostname, or a Host alias from ~/.ssh/config
  DEPLOY_USER=   SSH user; must be able to run docker and write the checkout
  DEPLOY_PATH=   absolute path of the checkout on the server
MSG
  exit 1
fi
setting() {
  local value
  value=$(sed -n "s/^$1=//p" "$CONFIG" | tail -n 1)
  [[ -n $value ]] || die "$1 is not set in $CONFIG"
  # These end up in a remote command line, so allow plain characters only.
  [[ $value =~ ^[A-Za-z0-9._/-]+$ ]] || die "$1 in $CONFIG has unexpected characters (no quotes or spaces)"
  printf '%s' "$value"
}
DEPLOY_HOST=$(setting DEPLOY_HOST)
DEPLOY_USER=$(setting DEPLOY_USER)
DEPLOY_PATH=$(setting DEPLOY_PATH)

# --- what runs on the server ------------------------------------------------
# Sent on stdin. It is one function called with stdin closed, so bash has read
# all of it before any command inside could consume the rest.

read -r -d '' REMOTE <<'REMOTE_SCRIPT' || true
set -euo pipefail
die() { echo "ERROR (server): $*" >&2; exit 1; }
dc() {
  docker compose -f docker-compose.yml -f docker-compose.prod.yml \
    -f docker-compose.traefik.yml "$@"
}
# One-off job on the live image. staleness-cron has the app's volumes, user and
# image, but no Traefik labels, so no web traffic is routed to the job.
job() { dc run --rm --no-deps -T staleness-cron python "$@"; }
schema_of() { git show "$1:app/database.py" | sed -n 's/^SCHEMA_VERSION = //p'; }
note() { git config "crm-deploy.$1" "$2"; }
noted() { git config "crm-deploy.$1" || true; }
forget() { git config --unset "crm-deploy.$1" || true; }

# Take a verified backup and set $backup to its path in the container.
# The high keep-days stops a deploy from pruning older backups.
take_backup() {
  echo "Backing up the database"
  backup=$(job -m app.backup --keep-days 36500 | grep '^/app/backups/.*\.db$' | tail -n 1) || return 1
  echo "Backup: $backup"
}

# Check out and build $1. If that fails, put the checkout back: the containers
# have not been touched yet.
prepare() {
  before=$(git rev-parse HEAD)
  trap 'git checkout -q --detach "$before"; echo "Stopped before touching the containers; the checkout is back on $before" >&2' EXIT
  git checkout -q --detach "$1"
  dc build
  trap - EXIT
}

start_stack() {
  if ! dc up -d --no-build --wait --wait-timeout 180; then
    dc ps || true
    dc logs --tail 40 app || true
    die "the new version did not become healthy. Fix forward, or run: scripts/cd.sh --rollback"
  fi
  forget unfinished
}

main() {
  local action=$1 path=$2 target=${3:-} expected_live=${4:-} restore_db=${4:-}
  local live previous db_version backup
  cd "$path"
  live=$(git rev-parse HEAD)

  if [[ $action == status ]]; then
    echo "live=$live"
    echo "subject=$(git log -1 --format='%cs %s')"
    echo "previous=$(noted previous)"
    echo "unfinished=$(noted unfinished)"
    echo "dirty=$(git status --porcelain --untracked-files=no | wc -l)"
    dc ps --format '{{.Service}}: {{.Status}}'
    return
  fi

  # One deploy at a time, and never over someone's uncommitted server edits.
  exec 9> "$(git rev-parse --git-dir)/crm-deploy.lock"
  flock -n 9 || die "another deploy is running"
  [[ -z $(git status --porcelain --untracked-files=no) ]] \
    || die "the server's checkout has uncommitted changes; sort those out first"

  case $action in
    migration-check)
      git fetch -q origin
      scripts/migration-dryrun.sh "$target"
      ;;
    apply)
      [[ $live == "$expected_live" ]] || die "the live version changed to $live since the dry run"
      git fetch -q origin
      take_backup || die "backup failed; nothing was changed"
      prepare "$target"
      [[ $(noted unfinished) == "$live" ]] || note healthy "$live"
      # Going back means going to the last version that was healthy. That is the
      # live one, unless its first deploy failed; then keep what is recorded, as
      # when only rebuilding the live version.
      if [[ $live != "$target" && $(noted healthy) == "$live" ]]; then
        note previous "$live"
        note backup "$backup"
      fi
      note unfinished "$target"
      start_stack
      echo "Live: $target"
      ;;
    rollback)
      previous=$(noted previous)
      [[ -n $previous ]] || die "no previous version recorded (cd.sh records it on --apply)"
      db_version=$(job -c 'import sqlite3; print(sqlite3.connect("file:data/crm.db?mode=ro", uri=True).execute("PRAGMA user_version").fetchone()[0])' | tail -n 1)
      if [[ $restore_db != 1 && $db_version -gt $(schema_of "$previous") ]]; then
        die "the database is at schema $db_version, which $previous refuses to open. To also restore the backup taken at the start of the deploy ($(noted backup)) and lose every change made after that backup, run: scripts/cd.sh --rollback --restore-db"
      fi
      if [[ $restore_db == 1 ]]; then
        job -c 'import sys; from app.backup import assert_sqlite_snapshot as check; check(sys.argv[1])' "$(noted backup)" \
          || die "the backup to restore, $(noted backup), is missing or damaged; nothing was changed"
      fi
      echo "Rolling back from $live to $previous"
      take_backup || die "backup failed; nothing was changed"
      prepare "$previous"
      if [[ $restore_db == 1 ]]; then
        # Back up again now that nothing can write: the restore replaces the
        # database, and the app kept running during the build.
        if ! { dc stop && take_backup; }; then
          git checkout -q --detach "$live"
          dc start || true
          die "could not back up the stopped database, so nothing was restored and $live was started again"
        fi
      fi
      # If this rollback fails, its target and backup must stay as they are.
      forget healthy
      note unfinished "$previous"
      if [[ $restore_db == 1 ]]; then
        job -m app.backup --restore "$(noted backup)" --restore-dest data/crm.db \
          || die "the restore failed and the app is stopped. The database as it was is in $backup"
        echo "The database as it was before the restore is in $backup"
      fi
      start_stack
      forget previous
      forget backup
      echo "Live: $previous"
      ;;
  esac
}
REMOTE_SCRIPT

on_server() {
  ssh -o BatchMode=yes -o ConnectTimeout=15 "$DEPLOY_USER@$DEPLOY_HOST" bash -s -- "$@" \
    <<< "$REMOTE"$'\n''main "$@" < /dev/null'
}

# --- local side -------------------------------------------------------------

read_status() {
  status=$(on_server status "$DEPLOY_PATH") || die "could not read the live version"
  live=$(sed -n 's/^live=//p' <<< "$status")
  [[ $live =~ ^[0-9a-f]{40}$ ]] || die "could not read the live version"
  unfinished=$(sed -n 's/^unfinished=//p' <<< "$status")
}
warn_unfinished() {
  [[ -z $unfinished ]] || echo "WARNING: the last deploy or rollback, to $unfinished, did not finish healthy"
}
read_head() {
  # Ask GitHub, not the local branch: the default branch's head right now.
  head=$(git ls-remote origin HEAD | cut -f1)
  [[ $head =~ ^[0-9a-f]{40}$ ]] || die "could not read the head of the default branch"
}
# Empty when the commit is not in this repo.
schema_of() { { git show "$1:app/database.py" 2>/dev/null || true; } | sed -n 's/^SCHEMA_VERSION = //p'; }

require_main_checkout() {
  [[ $(git rev-parse --absolute-git-dir) == $(realpath "$(git rev-parse --git-common-dir)") ]] \
    || die "run this from the repo's main checkout, not a worktree"
}

case $mode in
  status)
    read_status
    echo "$status" | sed -e 's/^live=/Live version: /' -e 's/^subject=/  /' \
      -e 's/^previous=$/Rollback target: none recorded/' -e 's/^previous=/Rollback target: /' \
      -e '/^unfinished=/d' -e '/^dirty=0$/d' \
      -e 's/^dirty=/WARNING: files with uncommitted changes on the server: /'
    warn_unfinished
    ;;

  dry-run)
    rm -f "$STATE"
    read_head
    git fetch -q origin
    read_status
    warn_unfinished
    echo "Would deploy: $head  $(git log -1 --format='%cs %s' "$head")"
    if git cat-file -e "$live^{commit}" 2>/dev/null; then
      echo "Live now:     $live  $(git log -1 --format='%cs %s' "$live")"
      if [[ $live == "$head" ]]; then
        echo "Already live: applying would only rebuild and restart it."
      else
        if ! git merge-base --is-ancestor "$live" "$head"; then
          echo "WARNING: these live commits are not on the default branch and would be lost:"
          git log --oneline "$head..$live"
        fi
        echo
        echo "Commits:"
        git log --oneline --first-parent "$live..$head"
        echo
        echo "Files:"
        git diff --stat "$live" "$head"
      fi
    else
      echo "Live now:     $live"
      echo "WARNING: that commit is not in this repo, so the changes can't be listed."
    fi

    migration=none
    from=$(schema_of "$live")
    to=$(schema_of "$head")
    if [[ -z $from || $from != "$to" ]]; then
      echo
      [[ -n $from ]] || echo "The live version's schema can't be read from this repo, so assuming it differs."
      echo "Schema: ${from:-unknown} -> ${to:-unknown}. Trying the migration on a copy of the live database."
      if on_server migration-check "$DEPLOY_PATH" "$head"; then
        migration=pass
      else
        migration=fail
        echo "WARNING: the migration dry run failed. If every difference above is intended,"
        echo "add --accept-migration-changes to the apply."
      fi
    fi

    printf 'sha=%s\nlive=%s\ntime=%s\nmigration=%s\n' "$head" "$live" "$(date +%s)" "$migration" > "$STATE"
    echo
    echo "Dry run only. To deploy, within the hour:"
    echo "  scripts/cd.sh --apply $head"
    ;;

  apply)
    require_main_checkout
    [[ -f $STATE ]] || die "no dry run recorded. Run scripts/cd.sh first"
    saved() { sed -n "s/^$1=//p" "$STATE"; }
    [[ $sha == "$(saved sha)" ]] || die "the dry run was for $(saved sha), not $sha"
    age=$(($(date +%s) - $(saved time)))
    [[ $age -ge 0 && $age -le $MAX_AGE ]] || die "the dry run is over an hour old. Run it again"
    [[ $(saved migration) != fail || $accept_migration -eq 1 ]] \
      || die "the migration dry run failed. See its output, then --accept-migration-changes if intended"
    read_head
    [[ $sha == "$head" ]] || die "$sha is no longer the head of the default branch. Run the dry run again"
    git diff --quiet "$sha" -- scripts/cd.sh || die "this scripts/cd.sh is not the version in $sha. Update the main checkout"
    read_status
    [[ $live == "$(saved live)" ]] || die "the live version changed to $live since the dry run. Run it again"
    rm -f "$STATE"
    on_server apply "$DEPLOY_PATH" "$sha" "$live"
    ;;

  rollback)
    require_main_checkout
    rm -f "$STATE"
    on_server rollback "$DEPLOY_PATH" - "$restore_db"
    ;;
esac
