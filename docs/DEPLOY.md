# Production reverse proxy and TLS

This page is for putting the CRM on a server. Day-to-day use is
[Using the CRM](USING.md).

To stand up a new client instance end to end (env, compose, admin, TLS,
bot access), follow [`CLIENT_DEPLOY.md`](CLIENT_DEPLOY.md). This file
is the proxy and cookie detail that runbook points at.

The production compose file binds the app to `127.0.0.1:${CRM_PORT:-8000}` on
the host. Put a TLS-terminating reverse proxy in front of that loopback port.
This file is a minimal Caddy (auto-TLS) example and an nginx equivalent.

Forward **everything** to the app. `/api/v1` uses its own keys rather than a
session, so **do not** add HTTP basic auth or an extra login at the proxy.

Set `BASE_URL=https://your.domain` and `SECURE_COOKIES=true` in `.env`.
`SECRET_KEY` must be a unique random value per instance — not the
`.env.example` default, and not copied from another tenant's `.env`.
`scripts/new-instance.sh` generates a fresh key and refuses to start if
that key already belongs to a sibling instance. Session cookies are also
bound to a per-database `install_id`, so a copied key alone is not enough
to replay a session onto another sqlite file.

`/docs`, `/redoc`, and `/openapi.json` are hidden when `SECURE_COOKIES=true`
or `BASE_URL` is set to anything but localhost, 127.0.0.1 or ::1. Force the hide with
`DISABLE_DOCS=true`; `DISABLE_DOCS=false` is an explicit show (including
on https).

Production compose drops all Linux capabilities except the four the
entrypoint needs to chown a still-root-owned `./data` and `gosu` to
`APP_UID` (`CHOWN`, `FOWNER`, `SETUID`, `SETGID`), sets
`no-new-privileges`, and runs a read-only root filesystem with `tmpfs`
on `/tmp`. The sqlite volume stays writable. `CAP_DAC_OVERRIDE` is not
granted.

The entrypoint only repairs ownership and mode of `/app/data` when it
can traverse that directory and it is not already owned by `APP_UID`.
After the first successful boot the volume is `APP_UID` mode `0700`;
later restarts skip the repair and drop privileges, so
`docker compose restart`, crash recovery (`restart: unless-stopped`),
and host reboots keep working.

If the bind-mount is already `0700` and owned by a *different* uid,
root cannot traverse it without `CAP_DAC_OVERRIDE`. The entrypoint
exits with an error instead of crash-looping on `chown: Permission
denied`. Fix the host directory, then start the container:

```bash
chown -R 1000:1000 ./data   # or whatever APP_UID:APP_GID you set
chmod 700 ./data
```

`scripts/new-instance.sh` chowns the instance data dir to
`APP_UID`/`APP_GID` (default 1000:1000) on the host before the
container starts, so first boot does not need `CAP_DAC_OVERRIDE`.

**Never set a cookie `Domain=` for the session cookie**, and never configure
the proxy to rewrite it in. The session cookie is host-only by default
(scoped to the exact hostname), which is what stops a session or CSRF token
from one customer's subdomain being replayable against a sibling subdomain
on a multi-tenant host. Widening it to a parent domain removes that
protection silently.

When `SECURE_COOKIES=true` (or https `BASE_URL`), the cookie is named
`__Host-session`: Secure, Path=/, no Domain. Browsers reject a `__Host-`
cookie that breaks any of those, so a proxy must not rename it, drop
Secure, change Path, or add Domain. Local http keeps the name `session`
so a browser and the TestClient can still store it.

The app sends a Content-Security-Policy that allows same-origin scripts
and styles only (vendored Pico, htmx, and Tom Select under `/static/vendor/`).
Do not add a CDN `<script>` or `<link>`, and do not strip the CSP header at
the proxy.

## Deploying with scripts/cd.sh

`scripts/cd.sh` deploys the operator's live instance from a laptop over SSH.
The server's address is not in this
repo: put it in `~/.secrets/agent-crm/sevasek/deploy.env` (mode 600), without
quotes:

```env
DEPLOY_HOST=
DEPLOY_USER=
DEPLOY_PATH=
```

`DEPLOY_HOST` can be a `Host` alias from `~/.ssh/config`, which is also where the
key belongs. The host key must already be known. `DEPLOY_USER` must be able to run
`docker` and write to the checkout at `DEPLOY_PATH`.

| Command | What it does |
|---|---|
| `scripts/cd.sh` | Dry run. Shows the commits and files between live and the head of `main`. If `SCHEMA_VERSION` differs, also runs the [migration dry run](#migration-dry-run) on the server. |
| `scripts/cd.sh --apply <sha>` | Backs up the database, checks out that commit, builds, restarts, and waits for the containers to be healthy. |
| `scripts/cd.sh --status` | Shows the live commit, the rollback target and the container state. |
| `scripts/cd.sh --rollback` | Backs up, then redeploys the version that was live before the last deploy. One step back only. |

- If the backup or the build fails, the running containers are not touched and
  the checkout goes back to the live commit.
- If the migration dry run fails, `--apply` is refused. When every difference it
  lists is intended (a migration that drops a table, say), add
  `--accept-migration-changes`.
- Older code refuses to open a database with a newer schema, so `--rollback`
  after a migration stops and says so. `--rollback --restore-db` also restores
  the backup `--apply` took at its start, before the build. **Every change made
  after that backup is lost from the live database**, including any made while
  the new version was building. Before restoring, it stops the app and takes a
  second backup, prints its path, and restores nothing if that backup fails.
- Applying the commit that is already live rebuilds and restarts it, and keeps the
  recorded rollback target.
- The live version is the commit checked out on the server. A deploy never prunes
  backups.

### By hand

The same steps on the server, if the script can't be used:

```bash
cd <deploy path>
git fetch
scripts/migration-dryrun.sh <sha>   # schema changes only; must print PASS
git checkout --detach <sha>
docker compose -f docker-compose.yml -f docker-compose.prod.yml \
  -f docker-compose.traefik.yml up -d --build
```

Always pass all three files; the server's `.env` sets no `COMPOSE_FILE`.
A bare `docker compose up` would bring up the dev compose: `--reload`,
`./app` bind-mounted, a public port 8000, and none of the hardening above.

### Migration dry run

`scripts/migration-dryrun.sh <sha>` runs that commit's `init_db()` against
a copy of the live database and touches nothing in production:

1. Takes an online sqlite backup of live `data/crm.db` inside the running
   app container, as the owner of `/app/data` (`APP_UID`), and streams it
   out. `docker cp` can't read the container's tmpfs `/tmp`.
2. Builds a throwaway image from `git archive <sha>`.
3. Runs `init_db()` on the copy with `--network none` and a writable
   `/app/backups` mount.
4. Checks that `PRAGMA user_version` equals `SCHEMA_VERSION`,
   `integrity_check` is `ok`, `foreign_key_check` reports no violations that
   were not already present before `init_db()`, and row counts of existing
   tables are unchanged.
5. Deletes the copy and the image, pass or fail.

It exits non-zero on `FAIL` and lists each problem. A migration that drops
or merges rows on purpose fails the row-count check; confirm that is the
intended change before deploying. Set `CRM_CONTAINER` if the app isn't the
compose service `app` in the current directory.

## `TRUSTED_PROXIES`

Rate limits key on the client IP. Behind a proxy, uvicorn sees the proxy (or
the Docker gateway) as the TCP peer, so every caller would share one bucket
unless the app trusts forwarding headers.

`TRUSTED_PROXIES` is a comma-separated list. Empty (the default) ignores
`X-Forwarded-For` / `X-Real-IP`.

**Literal IP (works today):** the TCP peer the container actually sees. For a
proxy on the host talking to `127.0.0.1:8000`, that is usually the compose
network **gateway**, not `127.0.0.1`:

```bash
docker inspect \
  "$(docker compose -f docker-compose.yml -f docker-compose.prod.yml ps -q app)" \
  --format '{{range .NetworkSettings.Networks}}{{.Gateway}}{{end}}'
```

Put that address in `.env`:

```env
TRUSTED_PROXIES=172.18.0.1
```

If Caddy or nginx runs as a container on the same compose network and proxies
to `app:8000`, use that proxy container's IP instead of the gateway.

**CIDR or hostname (preferred for Docker):** name the whole compose network
instead of a single gateway IP that changes when the project is recreated,
for example `TRUSTED_PROXIES=172.18.0.0/16`. Hostnames are resolved once at
startup. A literal IP still works.

Only list addresses you control. A client that can connect from a listed
address can spoof the forwarding headers.

## Caddy (auto-TLS)

Install Caddy on the host. A five-line site block is enough; Caddy obtains
and renews Let's Encrypt certificates and sets `Host`, `X-Forwarded-For`, and
`X-Forwarded-Proto` on the upstream request.

```caddy
crm.example.com {
	reverse_proxy 127.0.0.1:8000
	# HSTS: Caddy's automatic HTTPS redirects HTTP to HTTPS but does not
	# send Strict-Transport-Security. The app sends it when cookies are
	# Secure or BASE_URL is https. Do not strip that response header.
}
```

If you set `CRM_PORT` to something other than 8000, change the upstream to
match (`127.0.0.1:8001`, …). Recreate the CRM container after editing `.env`
so `BASE_URL` and `TRUSTED_PROXIES` take effect.

**Recreate, not `restart`, after any `.env` change** — including rotating
`SECRET_KEY` or any `CRM_*_KEY`. Compose only interpolates `.env` into the
container at creation time; `docker restart <container>` reuses the already-
materialized environment and silently keeps the old value. Use
`docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d`
(no `--build` needed for a config-only change) so the container is recreated.
Rotating `SECRET_KEY` this way immediately invalidates every existing session
cookie and CSRF token for that instance — expected, and the reason to warn
users first if you're doing it outside a compromise response.

## nginx

Terminate TLS with certbot (or your own certificates) and proxy the whole
site. Header forwarding is not automatic; set it explicitly.

```nginx
server {
    listen 80;
    server_name crm.example.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    server_name crm.example.com;

    ssl_certificate     /etc/letsencrypt/live/crm.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/crm.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
        # The app already sends this when cookies are Secure. Repeat it here
        # so a browser still sees HSTS if something in front drops upstream
        # headers. includeSubDomains covers names under this server_name
        # only — do not put the CRM on an apex that still has HTTP-only
        # subdomains.
        add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
    }
}
```

Change `proxy_pass` if `CRM_PORT` is not 8000. Reload nginx after edits:
`sudo nginx -t && sudo systemctl reload nginx`.

## Traefik

When Traefik is already the proxy, add `docker-compose.traefik.yml` on top
of the prod file. That overlay removes the loopback port publish, joins an
external network (`TRAEFIK_NETWORK`, default `proxy`), and gives the app the
network alias `crm` so other containers call `http://crm:8000`. Traefik
labels route `CRM_HOST` to container port 8000.

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml \
  -f docker-compose.traefik.yml up -d --build
```

`LEADS_IP_ALLOWLIST` and `STAGES_IP_ALLOWLIST` are optional app-level lists
for `POST /api/v1/leads`, and for all `/api/v1/stages` methods. Leave them
unset unless you need them. Set `TRUSTED_PROXIES` to the Docker network
Traefik uses so the allowlist sees the real client.

`APP_UID` and `APP_GID` default to 1000. A data directory owned by another
uid and mode `0700` will not start under the prod capability set. Set the
two variables to that uid and gid.

The prod file bind-mounts `./backups` at `/app/backups` (the entrypoint
chowns it when the directory exists) so `scripts/backup.sh` can write on
the read-only root filesystem. The app container
is capped at 256 MB (`mem_limit: 256m`).

## Offboarding a customer

There is no export or delete route in the app — only pipeline stages, offers,
ICP criteria, and a user's own API keys have delete endpoints. Deleting a
customer's data end to end is a manual operator checklist today:

1. Stop the instance's containers (`docker compose -p crm-<name> down`).
2. Delete the instance's data directory (`./instances/<name>/data`, or
   wherever `CRM_DB_PATH`/the bind mount points).
3. Delete the instance's local backups (`scripts/backup.sh`'s output
   directory for that instance).
4. Purge the instance's off-host backup destination — S3, `rclone`, `restic`,
   or whatever was configured. **The app has zero visibility into this
   step**; it is easy to forget and there is no in-app guardrail.
5. Delete the instance's `.env` (`./instances/<name>/.env`).
6. Remove the instance's reverse-proxy site block and any DNS/registry entry.

If any backup of the instance was ever taken with an older image build that
predates a `.dockerignore` (see the note on baked-in secrets), also check
whether that image was ever pushed anywhere retrievable — deleting the
running instance and its data does not delete a copy that shipped inside an
image layer.

## Monitoring (substantiating "99.9% uptime")

Nothing external watches an instance today. To make the uptime promise
defensible rather than aspirational, run an external probe (not on the same
host) against `https://<name>.../health` — the DB-aware check, not just a
TCP connect — every 60 seconds per customer, alerting on 2 consecutive
failures. Also alert on: backup age > 26h, off-host backup age (if tracked),
disk usage > 80%, container restart count, the staleness-cron gap (no run
logged in 25h), and TLS certificate expiry < 14 days. The probe's monthly
uptime report is the only evidence that would hold up if a customer asked
for one.
