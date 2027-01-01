# Cutting a release

This page is for publishing a version of the software. It is not part of using
the CRM.

Cut the next tag after the latest released version in [`CHANGELOG.md`](../CHANGELOG.md).
Do this on a clean `main` after reviewing `[Unreleased]`. Do not retag.

## 1. Move the changelog

Cut the current Added/Changed/Fixed bullets out of `## [Unreleased]`
and put them under a dated version heading. Replace `X.Y.Z` with the new
version:

```markdown
## [Unreleased]

## [X.Y.Z] - YYYY-MM-DD

### Added
…
```

Leave the `## [Unreleased]` heading in place (empty is fine) so later
PRs have somewhere to land. At the bottom, point the compare links at
the new tag, and keep the previous release's compare link:

```markdown
[Unreleased]: https://github.com/sevasek/agent-crm/compare/vX.Y.Z...HEAD
[X.Y.Z]: https://github.com/sevasek/agent-crm/compare/vPREV...vX.Y.Z
```

Commit that changelog edit on `main` before tagging. Later versions
do the same: move Unreleased under the new version and add a
compare link from the previous tag.

## 2. Tag

```bash
git checkout main
git pull origin main
git tag vX.Y.Z
git push origin vX.Y.Z
```

Prerelease tags use a hyphen (`vX.Y.Z-rc.1`). Those still build an
image, but they do not move `:latest`.

## 3. Publish the image

Run it from the same checkout once the tag is on `origin`:

```bash
scripts/release.sh vX.Y.Z --dry-run   # builds both platforms, pushes nothing
scripts/release.sh vX.Y.Z
```

[`scripts/release.sh`](../scripts/release.sh) builds the tagged commit for
`linux/amd64` and `linux/arm64` and pushes to GHCR:

- `ghcr.io/sevasek/agent-crm:vX.Y.Z` (the tag name)
- `ghcr.io/sevasek/agent-crm:latest`, only for the highest version tag on
  `origin` that has no `-`

It needs Docker with buildx, QEMU binfmt handlers for the architecture your
machine is not, and a GitHub token with `write:packages` in
`~/.secrets/agent-crm/sevasek/ghcr.env` (mode 600):

```env
GHCR_USER=
GHCR_TOKEN=
```

The default compose path remains `build: .`. To run the published
image instead of building locally, see
[Production](../README.md#production).
