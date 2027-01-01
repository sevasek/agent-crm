# Architecture

A map of how the CRM fits together. Where the code is: `app/` (routers,
services, templates), `scripts/` (CLI jobs), `tests/` (pytest;
`test_button_layout_browser.py` renders pages in Chromium through Playwright, a
dev-only dependency).

The interface colours are tokens at the top of `app/static/style.css`, one
`light-dark()` line each (Chrome or Edge 123, Safari 17.5, Firefox 120), with a
light-only fallback for older browsers. `tests/test_palette.py` checks their
contrast.

## 1. What exists

```
Browser (operator) ─┐
Scripts / bots ─────┼─→ FastAPI app ─→ services ─→ sqlite (one file)
crm CLI (REST) ─────┘   (routers)      (app/services)   (app/database.py)
                                     ↘ outbound webhooks (optional)
scripts/*.py (cron, import) ─────────→ services ─→ sqlite
```

One process, one sqlite database. No queue, no second service.

## 2. Who owns what

| Component | Owns |
|---|---|
| `app/routers/admin.py`, templates | Operator web UI (HTML forms, CSRF) |
| `app/dates.py` | How the web UI shows dates and times: stored UTC in the `TZ` timezone, date-only values unconverted |
| `app/routers/messages.py` | The one message a page shows about the last action: `flash()` in a route, delivered by the middleware (signed cookie after a redirect, `HX-Trigger` for htmx) |
| `app/routers/listing.py`, `admin/_list.html` | What the Leads, Deals and Partners pages share: page, sort, links that keep the filters, filter form, empty message. The services return every matching row in order; `ListPage.show` cuts it, and details such as tags and fit are looked up after that |
| `app/routers/auth.py`, `services/auth.py` | Login, sessions, passwords, rate limits |
| `app/routers/api.py` | `/api/v1` REST: lead ingest, pipeline stages |
| `app/routers/api_common.py`, `api_<group>.py` | `/api/v1` shared auth/body/pagination helpers, and one router per resource group (partners, deals, ...) |
| `app/serialize.py` | Compact JSON shapes for partners, deals and activities, shared by the REST routers |
| `services/actor.py` | Who is making the current change (user, API key or system). `services/activities.py`, the only writer of activities, stamps it on each one |
| `services/api_keys.py` | Per-user API keys and their scope (`read` < `write` < `admin`) |
| `scripts/crm.py` | `crm` CLI: stdlib-only client that builds its commands from `GET /api/v1/openapi.json` and calls `/api/v1` (no endpoint list of its own; `docs/CLI.md`) |
| `scripts/ci.sh`, `.github/scripts/` | Pre-merge checks, run locally; there are no GitHub Actions workflows. Its tests run in a loopback-only network namespace, so containers starting on the machine can't break the browser tests; where the system doesn't allow one, they run on the machine's network and `ci.sh` says so. The test databases go in `/dev/shm`, or in `TMPDIR` with a note when that can't be used or there isn't enough free memory. The tests are dealt one by one, not by file, over four parallel `pytest` processes, so slow browser tests are spread evenly; a test ID that can't be read fails the run. `ci.sh` skips the tests, docs build or image checks (including the Trivy scan) when nothing they read differs from `origin/main`. `tests/conftest.py` stops a run with browser tests at once if `TMPDIR` is too long for a system Chromium |
| `scripts/release.sh` | Publishing the multi-arch image for a version tag to GHCR, from a laptop (`docs/RELEASE.md`) |
| `scripts/cd.sh` | Deploying, status and rollback of the live instance over SSH (`docs/DEPLOY.md`). Server address in `~/.secrets/`, rollback target in the server checkout's git config |
| `app/services/*` | All business rules: partners, deals, leads, stages, campaigns, scoring |
| `app/services/search.py`, `matching.py` | The bar's search (`/search`), and the one matching rule it shares with the partner and lead lists |
| `app/services/staleness.py` | Follow-ups: what is due, and completing or moving one (`change_follow_up`, which refuses if the next action is not the one the person saw, or the record is no longer open). "Today" in the installed timezone |
| `app/services/board.py` | The pipeline board: its filters, column totals, and where a card dropped on a filtered board goes |
| `app/database.py` | Schema and numbered migrations (`PRAGMA user_version`) |

## 3. What may depend on what

```
routers / scripts → services → database
crm CLI → /api/v1 (HTTP only; imports nothing from app/)
```

- ✕ Routers and scripts must not run SQL themselves for business
  rules. They call a service, so every entry point behaves the same.
- ✕ Services must not import routers or know about HTTP.
- ✕ The UI must not call `/api/v1`; it calls services directly.

Existing exceptions are tracked in #223: `services/deal_tags.py` imports from
`routers/admin`, `services/client_ip.py` imports a starlette `Request`, and
`scripts/opportunities_to_leads.py` writes `deals` with raw SQL.

## 4. How data moves

- **Operator action:** form POST → `admin.py` (session + CSRF check) →
  service → sqlite → redirect/re-render. Every route that changes something
  calls `flash()` with a message naming the record. A form refused for what was
  typed comes back with it and its error, and does not flash. A form whose CSRF
  token has expired gets a page that holds what was typed and can send it again
  (`check_expired_form`). That page carries a new token, so it is shown only when
  Origin or Referer names this host and no field is a secret (password, API key,
  webhook address). Any other form gets a message, and its route refuses it.
- **Errors in a browser:** `main.py` answers an unknown address with
  `not_found.html` and a crash with `server_error.html`, for requests that accept
  HTML and are not htmx or `/api`. A route whose record is missing returns
  `not_found_page()` (`admin.py`). The server-error page must not read the
  database, so neither may `base.html`.
- **Page titles:** a page's `title` block holds only its own part, naming the
  record if it shows one. `base.html` adds the product name.
- **Tables on a phone:** a table with the class `cards` shows each row as a card
  below 44rem (`style.css`, last block), in CSS only. The first cell is the title,
  each `td` with a `data-label` is a line named after its column, and a last cell
  without one holds the row's action. Leave no space inside an empty cell, or its
  name shows. `test_phone_layout_browser.py` opens every page at 390px.
- **Definitions pages:** a list of plain rows, and one form page per record that
  extends `admin/_definition_form.html` (`_definition_form()` in `admin.py`).
- **Saving a deal in the web UI:** both deal forms post what they first showed
  (`was`, JSON). `_merge_changes` in `admin.py` keeps the current value of every
  field the person left alone, and a field that someone else changed too is a 409
  with the form again. A new field on a deal form must be in `_shown_values`.
- **Moving a deal in the web UI:** a move to Won or Lost without an answer gets
  409 and the question (`admin/_confirm_move.html`), which `app.js` opens in a
  `<dialog>` and a plain form post shows as a page. A new control that sets a
  stage needs no extra markup. A refused htmx request is always a 4xx. A refused
  form post with a note gets the page an expired form gets, so the note is kept.
  `app.js` sends htmx POSTs one at a time, with each question answered before
  the next goes out, because a response can redraw the element another came from.
  A repeat of a waiting request is ignored. One that can no longer be sent, or that
  fails, always shows an error, and the page is then not reloaded.
- **Live refresh:** the part of a page marked `data-live="{{ request.state.live_version }}"`
  (the board, the call list) is redrawn when the database has changed. `app.js`
  asks for the page again every 20 seconds, with the version it shows, and
  `live_version` in `admin.py` answers 204 while that is current. The version is a
  hash of the contents of the database file and its write-ahead log
  (`change_stamp` in `database.py`). Those files are read twice and read again
  if they changed. An unconfirmed pair is not used: if the files keep changing
  through the retry budget, the stamp is a fresh value, so the page looks
  again rather than treating the check as unchanged. The stamp runs no query,
  and is combined with the session, the date and the hour. It is read before
  the page's data, never after. Every full answer renews the page's form tokens, so a
  page left open can still save. Only children that differ from what the server
  last sent are replaced. That waits during a drag, a press, an open menu, a text
  selection or while a field has the focus, but the checks go on, and after three
  the notice line (`#live-notice`) says the page is waiting. A save, with its Won
  or Lost question, stops the checks too.
  Typed text, focus and scroll are put back, by `data-deal-id`. A check does not
  extend a session or send a message; signed out, or after a minute without an
  answer, the notice line says so.
- **Messages beside call outcomes** take no room in the layout. One that moved the
  list would put another deal under the pointer. They take the clicks on them, so
  none reaches an outcome underneath. Without JavaScript, which closes them, they
  stand above the page as elsewhere.
- **Bot/script call:** `X-API-Key` → the `/api/v1` router (IP allowlist on
  ingest and stages only; every call still needs a scoped key → rate limit →
  body cap) → service → sqlite → JSON.
- **CLI call:** `crm <resource> <action>` → `GET /api/v1/openapi.json` (cached, read key) to
  find the endpoint → `/api/v1` with `X-API-Key` (from `CRM_KEY`) → as a bot call.
- **Side effects:** a stage change runs saved stage automations; nurture,
  delegated-task and won-deal webhooks POST out when configured.

## 5. What must stay true

- Business logic has one owner: the service layer. A new entry point (REST
  endpoint, CLI command) wraps a service, never re-implements one.
- Every `/api/v1` route requires a key whose scope covers it: `read` for
  lookups (including the stage GETs), `write` for changes, `admin` for
  configuration such as changing stages.
- Every activity goes through `insert_activity` (`log_activity` calls it), which
  records the actor. Only a checked credential sets the actor; no request field
  can. New work the app does by itself during a request runs in `as_system()`.
- Secrets stay server-side; API keys are stored only as hashes and are read
  from headers only, never the query string.
- Schema changes go through a new numbered migration with an upgrade test,
  never by editing a shipped one.
- A deploy backs up the database before it touches the running containers, and
  the repo (public) never names the server.
- The CRM holds data and plain formulas; judgement stays with the agent
  (`docs/SCOPE.md`).
- One operator, one login. No roles or per-user permissions beyond key scope.

## 5a. REST conventions

Every new `/api/v1` resource follows these. `app/routers/api_partners.py` is
the model to copy.

- **One file per resource group:** `app/routers/api_<group>.py` with
  `router = api_router(tags=["<group>"])` from `api_common.py`, registered in
  `app/main.py`. `api_router(config=True)` is for configuration resources.
- **Auth is the `X-API-Key` header only,** a per-user key. `api_router` checks it
  before the body is read: GET needs `read`; POST/PUT/PATCH/DELETE need `write`
  on records (partners, deals, leads, activities, campaigns, tasks) or `admin`
  on configuration (services, offers, lost reasons, ICP criteria, stage
  automations, tag definitions, deal fields, stages). The old `CRM_API_KEY` and
  `CRM_STAGES_API_KEY` env keys are gone. An unknown key is `401
  invalid_api_key`; a valid key with too low a scope is `403
  insufficient_scope`.
- **Rate limit, body cap (1 MiB) and JSON content-type check** are in
  `api_router`'s gate. Do not repeat them in an endpoint.
- **Shapes:** one record is `{"<singular>": {...}}`; a list is
  `{"<plural>": [...], "has_more": bool}` taking `limit` (default 50, max 200)
  and `offset` (`LimitQ`, `OffsetQ`, `slice_page`). `has_more` means "ask for
  the next offset" and nothing else; a capped batch operation says
  `truncated`. A small set that is not a page (a partner's tags) is
  `{"tags": [...]}`.
- **`status` only on create:** 201 `created`, or 200 `existing` /
  `duplicate_open_deal` when it would duplicate. Updates and other changes
  return just the record: the HTTP code says it worked.
- **Status codes:** 201 on create, 200 on delete with
  `{"deleted": {"id": N, ...}}` (partners and deals add counts and
  `merge_sources_unlinked` / `merge_targets` lists; never 204), 404 `not_found`, 409 for a state conflict
  (`blocking` holds counts), 411 `length_required` for a body with no
  Content-Length, 422 for validation, 403 `insufficient_scope` / 401
  `invalid_api_key` for auth (a valid key with too low a scope is 403, counted
  in that key's own rate-limit bucket; an unknown key is 401). Unknown paths
  and wrong methods under `/api/v1` are `{"error": "not_found"}` /
  `{"error": "method_not_allowed"}`.
- **Errors** are `{"error": "<code>"}` (`json_error`), optionally with
  `message`. Pydantic validation errors become
  `{"error": "validation_error", "details": [...]}`; malformed JSON is
  `{"error": "invalid_json"}`; an unknown query parameter is a 422
  `validation_error` (the gate checks it against the endpoint's declared
  parameters). All of these are `ErrorOut` in OpenAPI.
- **Request bodies are Pydantic models** that extend `ApiModel` (unknown fields
  are a 422, NaN and Infinity are rejected), so `/openapi.json` documents them.
  `null` is the only way to clear a nullable field (partner PATCH: only with
  `fill_empty_only=false`, since the default never changes a non-empty field); declare a field without
  `| None` (`name: str = None`) when null must be rejected. Use
  `model_fields_set` to tell "sent null" from "not sent".
- **Every endpoint declares `response_model=`** (subclass `Out` from
  `api_common.py`; name the keys a client relies on, extras pass through) and
  lists extra 2xx outcomes in `responses=`. `api_router` already adds the
  `X-API-Key` security scheme and the shared `ErrorOut` responses
  (401/403/404/409/411/413/415/422/429). `tests/test_api_common.py` fails if a
  route lacks them, or if an `/api/v1` route bypasses `api_router`.
- **Configuration resources** live in `app/routers/api_config.py`
  (`api_router(config=True)`): `/catalog`, `/services`, `/offers`, `/lost-reasons`,
  `/icp-criteria`, `/stage-automations`, `/tags`, `/deal-fields` (addressed by key, archived rather
  than deleted). Refusals the web UI makes are 409s
  with a code (`offer_in_use`, `campaign_tag`, `exists`, `duplicate_name`, `duplicate_field`). A tag has no
  numeric id: it is addressed by slug, and its delete body is `{"deleted": {"deals": N}, "tag": slug}`.
- **Endpoints are plain `def`** and call the service layer. No SQL in routers.
  Reuse `app/serialize.py` for response shapes. `slice_page` loads the whole
  list then slices (marked `ponytail:`); move to LIMIT/OFFSET in the service
  when a table gets large.

- **Leads** are deal rows with `type = 'lead'`. Create is the legacy
  `POST /api/v1/leads` ingest (`app/routers/api.py`, scoped `write` key, with request and response models in OpenAPI); the
  routes in `api_leads.py` are `GET /leads`, `GET /leads/duplicates`,
  `GET|PATCH /leads/{id}`, `POST /leads/{id}/convert` and `POST /leads/{id}/merge`
  (a lead's lost / restore are `POST /deals/{id}/lost` and `/restore`). A
  convert conflict is a 409 with `blocking` (`candidates` or `deal_id`).
  Dates (`next_action_date`, `expected_close`) are `IsoDate` (YYYY-MM-DD or `""`),
  422 `invalid_date`. `PATCH` `tags: null` clears every tag.
  `api_activities.py` holds `/activities` and the call workflow (`/calls/queue`,
  `POST /deals/{id}/call-outcome`, `/followups`).

- **Naming choices:** campaigns, delegated tasks and partner metrics are records
  (`write`), not configuration. A state change that is not an edit is a POST
  sub-resource (`/campaigns/{id}/archive`, `/delegated-tasks/{id}/complete`). Recording
  metrics is `POST /partner-metrics` with a list, since a batch may span partners.

## 6. When to stop

Stop and ask before a change that would:

- add a second datastore, process, queue or external dependency;
- let an entry point bypass the service layer or the key-scope check;
- add an auth mechanism other than session login and scoped API keys.

Explain the conflict, show the impact, and propose the smallest change.
