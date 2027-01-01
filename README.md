# agent-crm

**A small CRM your AI agent can run.** It exposes a REST API and a `crm` CLI so an agent
can search contacts, run the call queue, log calls and move deals. A `write` key
can also delete records through the API. The agent cannot send email. A plain
web app shows you everything it did. There is no delete button in the web UI.

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

![Pipeline board with deals in New, Contacted, Qualified, Nurture and Proposal stages](docs/images/pipeline.png)

FastAPI, sqlite, Jinja2, Docker. One container, one database file, no external services.

> **Status: 2.0.** Breaking changes to the API or schema are now
> called out in [`CHANGELOG.md`](CHANGELOG.md) under a major version bump.
> Back up `data/crm.db` before upgrading.

## Who it's for

**A good fit** if you are one person (a solo consultant, a small clinic, or
a one-person trade business) who sells through calls and follow-ups, and you
want an agent to do the CRM busywork while you keep a clear view of the pipeline.

**Not a fit** if you need multiple users with roles and permissions, email sent
and received inside the CRM, reports and dashboards, or a native mobile app.
These are left out on purpose; see [`docs/SCOPE.md`](docs/SCOPE.md).

## Quick start

For trying it out. `docker-compose.yml` is a development setup with live reload;
see [Production](#production) for a real deployment.

```bash
git clone https://github.com/sevasek/agent-crm.git && cd agent-crm
cp .env.example .env
docker compose up --build -d
docker compose exec app python scripts/create_admin.py you@example.com "Your Name"
docker compose exec app python scripts/seed_services.py   # optional example services
```

Open http://localhost:8000 and log in.

The web app needs Chrome or Edge 123, Safari 17.5, Firefox 120, or later. Older
browsers get the light colours only.

## Connect an agent

Agents use the REST API (`/api/v1`; its schema is `GET /api/v1/openapi.json` with any key, since `/docs` is hidden in production) or the `crm` CLI,
which wraps it. Create a key in **Account Settings → API keys** (`read`,
`write` or `admin` scope), then:

```bash
export CRM_URL=http://localhost:8000 CRM_KEY=<your key>
python scripts/crm.py calls queue                      # today's call queue
python scripts/crm.py partners list --q acme           # search before you create
python scripts/crm.py deals set-stage 12 --stage won
python scripts/crm.py deals list --json                # raw JSON for a script
```

Commands are generated from that schema, so every endpoint has one. Config,
naming rules and workflows: [`docs/CLI.md`](docs/CLI.md). An agent can search
contacts, pull the call queue, record call outcomes, log activities and move
deals. Tell it to search before it creates; partner updates fill empty fields
instead of overwriting yours.

## What's inside

- Companies and people in one table; people link to their company.
- Leads, kept off the pipeline until you convert them, with their own list,
  notes, tags and follow-ups.
- Deals on a pipeline you define: stage names, order and roles are data.
- A next action and date on deals and leads, with due and overdue flags. Today
  lists due leads and deals. A daily check logs each due opportunity follow-up
  on the contact's timeline.
- A daily call list ranked out of 100 by a fixed formula you can read (deal
  value, source, contact completeness, recency).
- A phone-first call view with tap-to-call, the offer to pitch, and one-tap outcomes.
- Weighted fit rules, a service catalogue and priced offers you configure.
- Lead ingest over an API or CLI, with duplicate matching.
- Tags on deals and leads (a campaign, a region, anything else you want to filter by),
  set from those pages or from the agent.
- Follow-on (post-sale) work is another deal linked with `parent_deal_id`, plus delegated tasks — not a separate fulfilment module.
- Delegated tasks to hand work to another agent or a person, with an optional webhook.
- An optional webhook when a deal enters a nurture stage.
- An optional webhook when a deal is won, for invoice hand-off.

It starts empty apart from a starter pipeline: services, offers and fit rules
are yours to define. Judgement lives in your agent, not in the CRM; scores are
plain formulas, not a model.

## Production

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```

Standing up a separate client (its own database, secrets, admin, and
domain) is [`docs/CLIENT_DEPLOY.md`](docs/CLIENT_DEPLOY.md). The app binds
to `127.0.0.1:${CRM_PORT:-8000}` (default 8000). Put a
TLS-terminating reverse proxy in front and forward everything. Working Caddy and nginx configs, header forwarding, and
`TRUSTED_PROXIES` notes are in [`docs/DEPLOY.md`](docs/DEPLOY.md). A host that
already runs Traefik adds [`docker-compose.traefik.yml`](docker-compose.traefik.yml)
on top of the prod file. In `.env`:

- `SECRET_KEY`: a real one, not the placeholder.
- `SECURE_COOKIES=true` and `BASE_URL=https://your.domain`.
- `TRUSTED_PROXIES`: your proxy's IP, a CIDR (e.g. the compose network `172.18.0.0/16`), or a hostname, so rate limits use the real client IP.
- `TZ`: decides what "today" means for follow-ups, and the timezone of the
  times shown in the web UI.
- `CRM_PORT` and `COMPOSE_PROJECT_NAME`: set these when more than one
  instance shares a host (see [Multiple instances on one host](#multiple-instances-on-one-host)).

Security defaults: login uses expiring session cookies with CSRF protection;
login and API endpoints are rate limited (failed auth is counted per IP;
authenticated API traffic has a larger per-key bucket); each endpoint refuses
all requests until a key is created. Set `BOOTSTRAP_ADMIN_EMAIL` and `BOOTSTRAP_ADMIN_PASSWORD_FILE`
(preferred; wins over `BOOTSTRAP_ADMIN_PASSWORD`) once to create the first
admin without shell access — the file is not visible in `docker inspect`.
That first password is one-time: it must be changed at first login (until
then the account can only reach the change-password form) and it expires
after `ONE_TIME_PASSWORD_TTL_HOURS` (default 24). Reset a lapsed one with
`scripts/create_admin.py --reset <email>`.
`/health` checks that sqlite is writable and returns 503 if it is not, and
also 503s (`{"status": "low_disk_space"}`) once free space on the DB's
filesystem drops below `HEALTH_MIN_FREE_MB` (default 200), ahead of an
actual write failure.

The `staleness-cron` service runs the follow-up check on start and daily at 08:00.

Production compose rotates json-file logs at 10 MB × 5 files and caps the app
at 256 MB RAM. `docker stop` / `docker kill` leave the container stopped under
`restart: unless-stopped` — a maintenance stop is not a crash, so start it
again with `docker compose ... up -d` when you are done.

You can run a published multi-arch image instead of building from the
working copy (`build: .` stays the default). How to cut a tag and what gets published: [`docs/RELEASE.md`](docs/RELEASE.md).

```yaml
# compose override (a third -f file, or docker-compose.override.yml)
services:
  app:
    image: ghcr.io/sevasek/agent-crm:vX.Y.Z
    build: !reset
    pull_policy: always
  staleness-cron:
    image: ghcr.io/sevasek/agent-crm:vX.Y.Z
    build: !reset
    pull_policy: always
```

Then `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d`
(no `--build`) so Compose pulls the published image instead of building locally.

See [`CHANGELOG.md`](CHANGELOG.md) for what changed between tags.

### Deploying an update

`scripts/cd.sh` updates one running instance over SSH (Traefik setup). Run it
from the main checkout, not a worktree:

```bash
scripts/cd.sh                  # dry run: commits, files and schema change to deploy
scripts/cd.sh --apply <sha>    # deploy that commit; the dry run prints this line
scripts/cd.sh --status         # what is live
scripts/cd.sh --rollback       # back to the version before the last deploy
```

`--apply` takes a database backup first. It refuses if the commit is not the one
from the dry run or not the head of `main`, if the live version has changed since,
or if the dry run is over an hour old. The server address comes from a file
outside the repo; setup and the details are in
[`docs/DEPLOY.md`](docs/DEPLOY.md#deploying-with-scriptscdsh).

### Backup and restore

All data is one sqlite file, `./data/crm.db`, in WAL mode. Do not `cp` it while
the app runs: you can copy a torn database. Use the shipped online-backup
script (sqlite's backup API, safe under load; files are mode 0600 and land
in `./backups/`, not `./data/`):

```bash
./scripts/backup.sh
```

It prefers host Python against the bind-mounted file. If your user can't read
that file, it takes the backup in a one-off `staleness-cron` container, as the
owner of `./data`. If your user can't write to `BACKUP_DIR` either (in production
`./backups` belongs to `APP_UID`), the container writes the snapshot there. Your
user then can't read it, so a configured off-host copy fails with an error: point
`BACKUP_DIR` at a directory of your own, or run the script as root.
It verifies `PRAGMA integrity_check` and prunes snapshots older than
`BACKUP_KEEP_DAYS` (default 14).

Nothing leaves the host until you set an off-host hook — pick one:

```bash
# restic / any command; the backup path is appended (or substitute {})
export BACKUP_REMOTE_CMD='restic -r s3:s3.amazonaws.com/your-bucket backup'
# or rclone
export BACKUP_RCLONE_DEST='remote:crm-backups'
# or aws s3
export BACKUP_S3_URI='s3://your-bucket/crm'
```

Do not put cloud credentials in CI; these are operator-only. Install a
schedule from the examples (not just this README):

- `scripts/backup.cron.example` — crontab / `/etc/cron.d`
- `scripts/crm-backup.service.example` + `scripts/crm-backup.timer.example` — systemd, 03:00

Restore (stops the stack, copies the current database aside as
`crm.db.pre-restore-<stamp>.db`, drops WAL/SHM, copies the snapshot, starts).
Run with `sudo`, it gives both files to the owner of the data directory.
It stops if that copy fails:

```bash
./scripts/restore.sh backups/crm-YYYY-MM-DDTHHMMSSZ.db
```

From a damaged database, or on a host without Python, the copy can be two files,
`.db` and `.db-wal`. Keep them together.

The entrypoint repairs ownership of `./data` on first boot when it can
traverse the volume; later restarts skip that step so `cap_drop: ALL`
survives a restart. If start fails on an unreadable bind-mount, `chown`
the host `./data` to `APP_UID` (see `docs/DEPLOY.md`). Check `docker compose ps`
shows `healthy` and you can log in.

Optional sub-minute RPO: run [Litestream](https://litestream.io/) beside the
app to replicate `data/crm.db` to S3/GCS. It is not bundled and not required.

### Multiple instances on one host

`scripts/new-instance.sh NAME TZ EMAIL` allocates the next free `CRM_PORT`
(from `instances/ports.tsv`, starting at 8000), writes a mode-600
`instances/$NAME/.env` with fresh `secrets.token_hex(32)` values, sets
`COMPOSE_PROJECT_NAME=crm-$NAME`, starts the stack with
`docker-compose.port.yml` + `docker-compose.instance.yml`, waits for
`/health`, creates the admin via `create_admin.py` (one-time password
printed once, expiring after `ONE_TIME_PASSWORD_TTL_HOURS`, default 24 —
`BOOTSTRAP_ADMIN_PASSWORD` is not left in the env), and
prints a Caddy site block.

`CRM_PORT` is interpolated as `127.0.0.1:${CRM_PORT:-8000}:8000`.
`COMPOSE_PROJECT_NAME` keeps container and network names from colliding
when two instances share a host. `TRUSTED_PROXIES` is set to the compose
network CIDR (`172.16.0.0/12`). Use `--dry-run` to generate the env
without Docker.

Backup and restore default to `./data/crm.db` and the default compose
project. For an instance, point them at that instance or they will copy
or `down` the wrong stack:

```bash
export CRM_DB_PATH=instances/acme/data/crm.db
export COMPOSE_PROJECT_NAME=crm-acme
export CRM_ENV_FILE=instances/acme/.env
export BACKUP_DIR=instances/acme/backups
./scripts/backup.sh
./scripts/restore.sh instances/acme/backups/crm-YYYY-MM-DDTHHMMSSZ.db
```

## Ingest leads

`POST /api/v1/leads` with `X-API-Key: <key>` (header only), or from the CLI.
Create the key in **Account Settings → API keys** with the `write` scope.
The old shared `CRM_API_KEY` env secret no longer works.
`inject_leads.py --http URL` reads its key from `CRM_KEY`.
Each item may set `"type": "lead"` (default) or `"type": "opportunity"`.
Default ingest creates a **lead** and does not create a partner. Jobs that
still need a partner and an opportunity must send `"type": "opportunity"`
or pass `--type opportunity`.

```bash
python scripts/inject_leads.py --dry-run tests/fixtures/leads/example.json
python scripts/inject_leads.py tests/fixtures/leads/example.json
python scripts/crm.py leads ingest leads.json   # over the API, with CRM_URL / CRM_KEY
python scripts/inject_leads.py --type opportunity tests/fixtures/leads/example.json
```

`service_slug` must already exist in your catalogue when the item needs a
service. Field meanings and matching rules are in
[`docs/DATA_MODEL.md`](docs/DATA_MODEL.md). To load confirmed clients from
markdown files, see `scripts/import_clients.py` (still opportunity by
default; `--type lead` is opt-in).

## API

`/api/v1` is the REST API. Send `X-API-Key: <key>` (header only), with a key
from **Account Settings → API keys**: `read` for GET, `write` to change
records, `admin` to change configuration. `GET /api/v1/openapi.json` (any key; `/openapi.json`
and `/docs` are hidden in production) lists every endpoint and request body,
including leads, partners, deals (including delete, with `?cascade=true` for
erasure), activities, calls and follow-ups, campaigns, delegated tasks,
partner metrics, catalog and configuration. Errors are `{"error": "<code>"}`.

```bash
curl -H "X-API-Key: $KEY" "http://localhost:8000/api/v1/partners?q=jane"
```

## Docs

[`USING.md`](docs/USING.md) the screens, in plain language ·
[`SCOPE.md`](docs/SCOPE.md) what's in and out ·
[`ARCHITECTURE.md`](ARCHITECTURE.md) how the parts fit together ·
[`DATA_MODEL.md`](docs/DATA_MODEL.md) entities, schema and ingest rules ·
[`CLIENT_DEPLOY.md`](docs/CLIENT_DEPLOY.md) new client instance on a VPS ·
[`DEPLOY.md`](docs/DEPLOY.md) reverse proxy and TLS ·
[`OFFBOARDING.md`](docs/OFFBOARDING.md) removing a cancelled customer's instance ·
[`PRIVACY.md`](docs/PRIVACY.md) what the CRM collects, why, and how to ask about it ·
[`RELEASE.md`](docs/RELEASE.md) how to cut a version tag

Those files also build into a static manual that uses the same CSS as the app.
The running app does not use Node, and the image does not include the manual
build. To build it locally:

```bash
npm ci
npm run docs:build   # writes ./_site
npm run docs:serve   # live-reload at http://localhost:8080
npm run docs:test    # build and check the output
```

## Contributing

Open an issue before a pull request that adds a feature. The scope is narrow
on purpose. Bug fixes can go straight to a pull request. Run the checks first:

```bash
scripts/ci.sh --quick   # while coding: lint, config checks and tests
scripts/ci.sh           # before merging, on a clean tree
scripts/ci.sh --all     # the same, skipping nothing
```

These run on your machine; there are no checks on GitHub. The pre-merge run adds a
secrets scan of the history, `pip-audit`, the docs build, and an image build with its
hygiene and restart checks and a Trivy scan (report only). It skips what a change can't
affect, comparing with `origin/main`: a docs-only change skips the image and usually the
tests. It checks a fresh clone
of `HEAD`, so an uncommitted or ignored file can't make it pass. It needs Docker, Node,
network access, and [`uv`](https://docs.astral.sh/uv/) or `python3.12`. Its own
Python 3.12 venv, downloads and logs go in `.ci/` (gitignored). It also installs the
Chromium that the pinned Playwright expects, in `~/.cache/agent-crm/`, so the pre-merge browser
tests always run in the same browser. `--quick` uses that one or a system `chromium`, and
skips those tests without either. It prints a
pass/fail line per check and the commit it ran on, and exits non-zero on a failure.
Keep `TMPDIR` to 42 characters or fewer: a system `chromium` can't start in a longer
path, so the run stops with a message that says so.

The tests run in four groups at once. Each file's tests are dealt out over the groups, so
they take about as long as each other, and a test can't rely on another in its file.
Parameters need the same order in every process, or IDs that show their value.

`ci.sh` runs the tests in a network namespace with only loopback (`unshare` and `ip`),
because Chromium drops requests in flight when the machine's network changes, as when
Docker starts a container. Where that isn't allowed, it prints a `NOTE` and runs them on
the machine's network. A `pytest` you start yourself is not isolated, so a browser test
can fail that way while containers are starting.

The test databases go in RAM, in `/dev/shm`, which saves gigabytes of disk writes a run.
They take about 500 MB and are removed at the end, or by the next run in that checkout if
one is killed. With less than 2 GB of memory free, or a `/dev/shm` that is missing
or can't run scripts, it prints a `NOTE` and keeps them on disk in `TMPDIR`.

## Support and security

Questions and bugs: open an issue. To report a vulnerability, use the
[private security report form](https://github.com/sevasek/agent-crm/security/advisories/new)
rather than a public issue (see [`SECURITY.md`](SECURITY.md)).

## License

[MIT](LICENSE)
