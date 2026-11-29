# Architecture

A map of how the CRM fits together. Where the code is: `app/` (routers,
services, templates), `scripts/` (CLI jobs), `tests/`.

## 1. What exists

```
Browser (operator) ─┐
Scripts / bots ─────┼─→ FastAPI app ─→ services ─→ sqlite (one file)
MCP clients ────────┘   (routers)      (app/services)   (app/database.py)
                                     ↘ outbound webhooks (optional)
scripts/*.py (cron, import) ─────────→ services ─→ sqlite
```

One process, one sqlite database. No queue, no second service.

## 2. Who owns what

| Component | Owns |
|---|---|
| `app/routers/admin.py`, templates | Operator web UI (HTML forms, CSRF) |
| `app/routers/auth.py`, `services/auth.py` | Login, sessions, passwords, rate limits |
| `app/routers/api.py` | `/api/v1` REST: lead ingest, pipeline stages |
| `app/routers/api_common.py`, `api_<group>.py` | `/api/v1` shared auth/body/pagination helpers, and one router per resource group (partners, deals, ...) |
| `app/serialize.py` | Compact JSON shapes for partners, deals and activities, shared by REST and MCP |
| `services/api_keys.py` | Per-user API keys and their scope (`read` < `write` < `admin`) |
| `app/routers/mcp.py`, `app/mcp/` | `/mcp` agent endpoint (being removed, #220) |
| `app/routers/oauth.py`, `services/mcp_oauth.py` | OAuth 2.1 server for hosted MCP connectors (being removed, #220) |
| `app/services/*` | All business rules: partners, deals, leads, stages, campaigns, scoring |
| `app/database.py` | Schema and numbered migrations (`PRAGMA user_version`) |

## 3. What may depend on what

```
routers / mcp / scripts → services → database
```

- ✕ Routers, MCP tools and scripts must not run SQL themselves for business
  rules. They call a service, so every entry point behaves the same.
- ✕ Services must not import routers or know about HTTP.
- ✕ The UI must not call `/api/v1` or `/mcp`; it calls services directly.

Existing exceptions are tracked in #223: `services/deal_tags.py` imports from
`routers/admin`, `services/client_ip.py` imports a starlette `Request`, and
`scripts/opportunities_to_leads.py` writes `deals` with raw SQL.

## 4. How data moves

- **Operator action:** form POST → `admin.py` (session + CSRF check) →
  service → sqlite → redirect/re-render.
- **Bot/script call:** `X-API-Key` → `api.py` (IP allowlist → key + scope
  check → rate limit → body cap) → service → sqlite → JSON.
- **Agent call (legacy):** Bearer key or OAuth token → `mcp.py` → tool in
  `app/mcp/` → service → sqlite.
- **Side effects:** a stage change runs saved stage automations; nurture,
  delegated-task and won-deal webhooks POST out when configured.

## 5. What must stay true

- Business logic has one owner: the service layer. A new entry point (REST
  endpoint, CLI command) wraps a service, never re-implements one.
- Every `/api/v1` route requires a key whose scope covers it: `read` for
  lookups (including the stage GETs), `write` for changes, `admin` for
  configuration such as changing stages.
- Secrets stay server-side; API keys are stored only as hashes and are read
  from headers only, never the query string.
- Schema changes go through a new numbered migration with an upgrade test,
  never by editing a shipped one.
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
  automations, tag definitions, stages). The deprecated env keys are not
  accepted on new routes. An unknown key is `401
  invalid_api_key`; a valid key with too low a scope is `403
  insufficient_scope`.
- **Rate limit, body cap (1 MiB) and JSON content-type check** are in
  `api_router`'s gate. Do not repeat them in an endpoint.
- **Shapes:** one record is `{"<singular>": {...}}`; a list is
  `{"<plural>": [...], "has_more": bool}` taking `limit` (default 50, max 200)
  and `offset` (`LimitQ`, `OffsetQ`, `slice_page`). A small set that is not a
  page (a partner's tags) is `{"tags": [...]}`. Create returns the record and a
  `status` (`created`, or `existing` / `duplicate_open_deal` with 200 when it
  would duplicate); updates return the record and `status`.
- **Status codes:** 201 on create, 204 on delete, 404 `not_found`, 409 for a
  state conflict (`blocking` holds counts), 422 for validation.
- **Errors** are `{"error": "<code>"}` (`json_error`), optionally with
  `message`. Pydantic validation errors become
  `{"error": "validation_error", "details": [...]}`.
- **Request bodies are Pydantic models** that extend `ApiModel` (unknown fields
  are a 422), so `/openapi.json` documents them. Use `model_fields_set` to tell
  "sent null" from "not sent".
- **Endpoints are plain `def`** and call the service layer. No SQL in routers.
  Reuse `app/serialize.py` for response shapes.

## 6. When to stop

Stop and ask before a change that would:

- add a second datastore, process, queue or external dependency;
- let an entry point bypass the service layer or the key-scope check;
- add an auth mechanism other than session login and scoped API keys;
- grow `/mcp` or OAuth (they are being removed, see #221).

Explain the conflict, show the impact, and propose the smallest change.
