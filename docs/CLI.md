# The `crm` CLI

A command line over the REST API (`/api/v1`), for agents with a shell and for
the operator. One file, `scripts/crm.py`, Python 3.11+, standard library only.
It carries no list of endpoints: it reads `/openapi.json` from your CRM, so a
new endpoint is a new command with no change to the CLI.

Prefer raw HTTP? The same API is documented at `/docs` on your instance.

## Install

Copy `scripts/crm.py` anywhere on a machine with Python 3.11+ (or clone this
repo) and run it, or link it onto your PATH:

```bash
ln -s "$PWD/scripts/crm.py" ~/.local/bin/crm
```

## Configure

Create a key in **Account Settings → API keys**. A key has a scope:
`read` (look things up), `write` (change records) or `admin` (change
configuration such as stages, services and offers). Each scope includes the
ones before it.

```bash
export CRM_URL=https://crm.example.com
export CRM_KEY=<your key>
```

Or put both in `~/.config/crm/config.json`:

```json
{"url": "https://crm.example.com", "key": "<your key>"}
```

Environment variables win over the file. There is deliberately no `--key`
flag: a key on the command line shows up in shell history and `ps`. The URL
must be `https`, except for `localhost` and `127.0.0.1`.

## Command rules

`crm <resource> <action> [ID...] [--flags]`. Names come from the API path and
HTTP method, always the same way:

| Rule | Example |
|---|---|
| The resource is the first path segment after `/api/v1`. | `/api/v1/deals/12` → `deals` |
| `GET` a collection → `list`; `GET` one record → `get`; `POST` a collection → `create`; `PATCH` → `update`; `DELETE` → `delete`. | `crm deals get 12` |
| A path with a fixed word after the resource or id uses that word as the action for `GET` and `POST`. | `crm leads convert 5`, `crm calls queue`, `crm leads duplicates` |
| For `PUT`, `PATCH` and `DELETE` that word gets a `set-`, `update-` or `delete-` prefix. | `crm deals set-stage 12 --stage won`, `crm partners update-tags 3 --add-tags hot` |
| `POST /api/v1/leads` is called `ingest`. It takes a JSON file. | `crm leads ingest leads.json` |
| Path parameters are positional, in path order. | `crm deals set-owner 12 --owner-key sam` |
| Query parameters and body fields are `--flags`; underscores become hyphens. | `--due-only true`, `--service-slug web` |

Flag values: numbers and booleans (`true` / `false`) are checked; list and
object fields take JSON text (`--tags '["a","b"]'`).

`--body` gives the whole request body as JSON text, `@file.json`, or `-` for
stdin. Use it for anything awkward on a command line. Field flags are applied
on top of `--body`. (`--json` is taken: it controls output.)

`crm help` lists the resources. `crm <resource> --help` lists the actions with
their one-line summaries, and `crm <resource> <action> --help` shows the HTTP
call, positional arguments, and every flag with its description. These come
from the live OpenAPI document.

The OpenAPI document is cached for an hour under `~/.cache/crm/`. After the
server is upgraded, add `--refresh` to refetch it.

## Output and exit codes

The default output is for reading: a list is a compact table, one record is
`key: value` lines. Add `--json` for the raw response.

| Exit | Meaning |
|---|---|
| 0 | Success |
| 1 | The API said no (the `error` code and message go to stderr), or the server could not be reached |
| 2 | Usage error: bad flags, missing arguments, no config, an `http` URL that is not localhost |

A `401 invalid_api_key` means the key is unknown. A `403 insufficient_scope`
means the key is valid but its scope is too low for that command.

## Common workflows

```bash
# Today's call queue
crm calls queue --limit 10

# Record what happened on a call
crm deals call-outcome 12 --outcome no_answer --note "Left a message"

# Log a note, email or meeting on a deal's timeline
crm activities create --deal-id 12 --type note --body "Asked for a quote by Friday"

# Look a lead up, then convert it
crm leads get 5
crm leads convert 5 --service-slug web-design

# Create a partner and a deal
crm partners list --q "Acme"                      # search before you create
crm partners create --name "Acme Pty Ltd" --email info@acme.example
crm deals create --partner-id 7 --service-slug web-design --next-action "Send proposal"

# Move a deal, then see the follow-ups due
crm deals set-stage 12 --stage won
crm followups list

# Ingest leads from a file ({"leads": [...]})
crm leads ingest leads.json

# Complex body from a file or stdin
crm deals bulk-update --body @changes.json
echo '{"name": "Acme"}' | crm partners create --body -
```

## Not part of the CLI

`scripts/inject_leads.py` and `scripts/import_clients.py` run **in-process
against the database** by default, to load many records on the server itself.
That is a different job from calling the API, so they stay separate.
`inject_leads.py --http URL` posts to the API and reads its key from
`CRM_KEY` (a `write`-scope key; `CRM_API_KEY` still works but is deprecated).
