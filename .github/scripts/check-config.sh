#!/usr/bin/env bash
# Static checks on the compose files and the entrypoint. Run by ci.yml and
# scripts/ci.sh. Works in a temp copy, so it never touches a real .env.
set -euo pipefail
cd "$(dirname "$0")/../.."

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cp docker-compose*.yml "$tmp/"
cp .env.example "$tmp/.env"
(
  cd "$tmp"
  docker compose -f docker-compose.yml config --quiet
  docker compose -f docker-compose.yml -f docker-compose.prod.yml config --quiet
  CRM_HOST=crm.example.com TRAEFIK_NETWORK=proxy \
    docker compose -f docker-compose.yml -f docker-compose.prod.yml \
    -f docker-compose.traefik.yml config --quiet
  CRM_PORT=8001 CRM_ENV_FILE=.env CRM_DATA_DIR=./data CRM_BACKUP_DIR=./backups \
    docker compose -f docker-compose.yml -f docker-compose.prod.yml \
    -f docker-compose.port.yml -f docker-compose.instance.yml config --quiet
)
echo "compose files ok"

# The entrypoint must start as root to chown ./data, then gosu.
if grep -qE '^USER ' Dockerfile; then
  echo "ERROR: Dockerfile USER would run the entrypoint as non-root" >&2
  exit 1
fi
if grep -E '^[[:space:]]+-[[:space:]]*DAC_OVERRIDE' docker-compose.prod.yml; then
  echo "ERROR: do not re-add CAP_DAC_OVERRIDE (issue 70)" >&2
  exit 1
fi
sh -n docker-entrypoint.sh
sh -n docker-entrypoint-lib.sh
need() {
  grep -qF -- "$1" "$2" || { echo "ERROR: $2 no longer contains: $1" >&2; exit 1; }
}
need 'ENTRYPOINT ["/app/docker-entrypoint.sh"]' Dockerfile
need 'PYTHONDONTWRITEBYTECODE=1' Dockerfile
need 'pip install --no-cache-dir --upgrade pip' Dockerfile
need 'exec gosu' docker-entrypoint.sh
need 'umask 077' docker-entrypoint.sh
need 'chmod 600' docker-entrypoint-lib.sh
need 'cap_drop' docker-compose.prod.yml
need 'no-new-privileges:true' docker-compose.prod.yml
need 'read_only: true' docker-compose.prod.yml
echo "entrypoint assertions ok"
