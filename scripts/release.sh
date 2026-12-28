#!/usr/bin/env bash
# Publish the multi-arch image for a version tag to GHCR. See docs/RELEASE.md.
#   scripts/release.sh v1.2.3             build and push
#   scripts/release.sh v1.2.3 --dry-run   build both platforms, push nothing
# The tag must already be on origin. Needs Docker with buildx, and QEMU binfmt
# for the other architecture. The login is read from
# ~/.secrets/agent-crm/sevasek/ghcr.env (GHCR_USER=, GHCR_TOKEN= with write:packages).
set -euo pipefail
cd "$(dirname "$0")/.."

# RELEASE_IMAGE is for trying this against a throwaway registry on localhost.
IMAGE=${RELEASE_IMAGE:-ghcr.io/sevasek/agent-crm}
SOURCE=https://github.com/sevasek/agent-crm
CONFIG="$HOME/.secrets/agent-crm/sevasek/ghcr.env"

die() { echo "ERROR: $*" >&2; exit 1; }
usage() { echo "usage: scripts/release.sh vX.Y.Z [--dry-run]" >&2; exit 2; }

tag=${1:-}
[[ $tag =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.-]+)?$ ]] || usage
dry_run=0
case "${2:-}" in
  "") ;;
  --dry-run) dry_run=1 ;;
  *) usage ;;
esac
[[ $# -le 2 ]] || usage

sha=$(git rev-parse -q --verify "refs/tags/$tag^{commit}") || die "no local tag $tag"
remote_tags=$(git ls-remote --tags origin) || die "could not read the tags on origin"
# An annotated tag lists the commit on its ^{} line.
remote_sha=$(awk -v ref="refs/tags/$tag" '$2 == ref {plain = $1} $2 == ref "^{}" {peeled = $1}
  END {print peeled ? peeled : plain}' <<< "$remote_tags")
[[ -n $remote_sha ]] || die "$tag is not on origin. Push it first: git push origin $tag"
[[ $remote_sha == "$sha" ]] || die "$tag is $sha here but $remote_sha on origin"

# :latest only for the newest stable version, so publishing an older tag can't move it back.
newest=$(sed -n 's|.*refs/tags/\(v[0-9]*\.[0-9]*\.[0-9]*\)$|\1|p' <<< "$remote_tags" | sort -V | tail -n 1)
names=("$IMAGE:$tag")
[[ $tag != "$newest" ]] || names+=("$IMAGE:latest")
tags=()
for name in "${names[@]}"; do tags+=(--tag "$name"); done

# A login, builder and source tree of its own, all removed on the way out.
work=$(mktemp -d -t agent-crm-release.XXXXXX)
builder="agent-crm-release-$$"
cleanup() {
  docker buildx rm "$builder" >/dev/null 2>&1 || true
  rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
export DOCKER_CONFIG="$work/docker"
mkdir -p "$DOCKER_CONFIG"

if [[ $dry_run -eq 0 && $IMAGE == ghcr.io/* ]]; then
  [[ -f $CONFIG ]] || die "$CONFIG not found (chmod 600; GHCR_USER= and GHCR_TOKEN=)"
  user=$(sed -n 's/^GHCR_USER=//p' "$CONFIG" | tail -n 1)
  token=$(sed -n 's/^GHCR_TOKEN=//p' "$CONFIG" | tail -n 1)
  [[ -n $user && -n $token ]] || die "GHCR_USER and GHCR_TOKEN must both be set in $CONFIG"
  docker login ghcr.io -u "$user" --password-stdin <<< "$token"
fi

git clone -q --shared --no-checkout . "$work/src"
git -C "$work/src" checkout -q --detach "$sha"

network=()
[[ $IMAGE != localhost:* ]] || network=(--driver-opt network=host)
docker buildx create --name "$builder" --driver docker-container "${network[@]}" >/dev/null

output=(--push)
[[ $dry_run -eq 0 ]] || output=(--output type=cacheonly)
labels=()
for label in "source=$SOURCE" "url=$SOURCE" "revision=$sha" "version=$tag" \
  "created=$(date -u +%Y-%m-%dT%H:%M:%SZ)" title=agent-crm licenses=MIT \
  "description=A small CRM your AI agent can run"; do
  labels+=(--label "org.opencontainers.image.$label")
done

echo "Building $tag ($sha) for linux/amd64 and linux/arm64"
docker buildx build --builder "$builder" --platform linux/amd64,linux/arm64 \
  "${tags[@]}" "${labels[@]}" "${output[@]}" "$work/src"
if [[ $dry_run -eq 1 ]]; then
  echo "Dry run: built, nothing pushed. It would push: ${names[*]}"
else
  echo "Published: ${names[*]}"
fi
