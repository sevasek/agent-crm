# Cutting a release

This page is for publishing a version of the software. It is not part of using
the CRM.

The first published image should be `v0.1.0`. Do this on a clean `main`
after reviewing `[Unreleased]` in [`CHANGELOG.md`](../CHANGELOG.md).
Do not retag.

## 1. Move the changelog

Cut the current Added/Changed/Fixed bullets out of `## [Unreleased]`
and put them under a dated version heading:

```markdown
## [Unreleased]

## [0.1.0] - YYYY-MM-DD

### Added
…
```

Leave the `## [Unreleased]` heading in place (empty is fine) so later
PRs have somewhere to land. At the bottom, point the compare links at
the new tag:

```markdown
[Unreleased]: https://github.com/sevasek/agent-crm/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/sevasek/agent-crm/releases/tag/v0.1.0
```

Commit that changelog edit on `main` before tagging. Later versions
do the same: move Unreleased under `v0.2.0` (and so on) and add a
compare link from the previous tag.

## 2. Tag

```bash
git checkout main
git pull origin main
git tag v0.1.0
git push origin v0.1.0
```

Prerelease tags use a hyphen (`v0.1.0-rc.1`). Those still build an
image, but they do not move `:latest`.

## 3. Publish the image

Run it from the same checkout once the tag is on `origin`:

```bash
scripts/release.sh v0.1.0 --dry-run   # builds both platforms, pushes nothing
scripts/release.sh v0.1.0
```

[`scripts/release.sh`](../scripts/release.sh) builds the tagged commit for
`linux/amd64` and `linux/arm64` and pushes to GHCR:

- `ghcr.io/sevasek/agent-crm:v0.1.0` (the tag name)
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
