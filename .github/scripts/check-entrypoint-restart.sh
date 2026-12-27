#!/usr/bin/env bash
# The entrypoint survives a restart with the production capability set
# (issue 70). Run by ci.yml and scripts/ci.sh. Usage: ... IMAGE
set -euo pipefail

image=${1:?usage: check-entrypoint-restart.sh IMAGE}
tmp=$(mktemp -d)
# The data dir ends up owned by uid 1000, so remove it as root in a container.
trap 'docker run --rm -v "$tmp:/t" alpine rm -rf /t/data; rm -rf "$tmp"' EXIT

caps=(--cap-drop ALL --cap-add CHOWN --cap-add FOWNER --cap-add SETUID --cap-add SETGID
  --security-opt no-new-privileges:true)

mkdir -p "$tmp/data"
echo x > "$tmp/data/crm.db"
# Post-first-boot volume: APP_UID 1000, mode 0700.
docker run --rm -v "$tmp/data:/app/data" alpine \
  sh -c 'chown -R 1000:1000 /app/data && chmod 700 /app/data'
# Control: the issue-70 alpine repro still fails (we did not re-add DAC_OVERRIDE).
if docker run --rm "${caps[@]}" -v "$tmp/data:/app/data" alpine \
    sh -c 'chown -R 1000:1000 /app/data'; then
  echo "ERROR: expected chown -R to fail without CAP_DAC_OVERRIDE" >&2
  exit 1
fi
# Real image + prod caps: skip repair, gosu, succeed.
out=$(docker run --rm "${caps[@]}" --read-only --tmpfs /tmp:mode=1777 \
  -v "$tmp/data:/app/data" "$image" id)
echo "$out"
[[ $out == *uid=1000* ]]
# Second start on the same volume (the restart that used to crash-loop).
docker run --rm "${caps[@]}" --read-only --tmpfs /tmp:mode=1777 \
  -v "$tmp/data:/app/data" "$image" true
echo "entrypoint restart ok"
