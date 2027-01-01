# The `crm` CLI

A command line over the REST API (`/api/v1`), for agents with a shell and for
the operator. One file, `scripts/crm.py`, Python 3.11+, standard library only.
It carries no list of endpoints: it reads the API schema from your CRM, so a
new endpoint is a new command with no change to the CLI.

The schema comes from `GET /api/v1/openapi.json`, which needs a key (any scope).
Production instances hide `/docs` and `/openapi.json`, but this route is always
there. On a local development instance `/docs` also shows it interactively.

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

Or put both in `~/.config/crm/config.json`, and keep it private:

```json
{"url": "https://crm.example.com", "key": "<your key>"}
```

```bash
chmod 600 ~/.config/crm/config.json
```

The CLI warns if the file is readable by other users.

The URL and key always come from the same place: if `CRM_URL` is set, `CRM_KEY`
must be set too, and the file is not read. That way a key is never sent to a
URL it was not saved with. There is deliberately no `--key` flag: a key on the
command line shows up in shell history and `ps`. The URL must be `https`, except
for `localhost`, `127.0.0.1` and `::1`, and it has no query string or fragment.
The CLI never follows a redirect (it would carry the key to another host); a
redirect is an error.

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
| Query parameters and body fields are `--flags`; underscores become hyphens. | `--due-only true`, `--service-slug web-design` |

Flag values: numbers and booleans (`true` / `false`) are checked. A field that
holds a list of plain values takes the flag repeated (`--tag hot --tag cold`,
`--add-tags hot --add-tags east`); a JSON list also works for body fields
(`--add-tags '["hot","east"]'`). Other list and object fields take JSON text.

`--data` gives the whole request body as JSON text, `@file.json`, or `-` for
stdin, like `curl --data`. Use it for anything awkward on a command line.
Field flags are applied on top of `--data`. A field flag cannot send `null`
(which clears a nullable field); use `--data '{"next_action": null}'`.

`crm help` lists the resources. `crm help <resource>` (or
`crm <resource> --help`) lists the actions with their summaries, and
`crm <resource> <action> --help` shows the HTTP call, positional arguments, and
every flag with its description. `crm help` without a configured URL and key
prints the setup instructions.

The schema is cached for an hour under `~/.cache/crm/`. An unknown command
refetches it once automatically. After a server upgrade you can add `--refresh`
to refetch it yourself; a 404 prints that hint too.

## Output and exit codes

The default output is for reading: a list is a compact table, one record is
`key: value` lines. Control characters in data are shown as spaces, and long
values are cut (40 characters in a table, 200 in a record). Add `--json` for
the raw response with the full values: use it whenever a script or agent needs
the exact text.

| Exit | Meaning |
|---|---|
| 0 | Success (a 2xx answer) |
| 1 | The API said no (the `error` code and message go to stderr), a redirect, or the server could not be reached |
| 2 | Usage error: bad flags, missing arguments, no config, an `http` URL that is not local |

A `401 invalid_api_key` means the key is unknown. A `403 insufficient_scope`
means the key is valid but its scope is too low for that command. A
`429 rate_limited` says how many seconds to wait (the `Retry-After` header).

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

# Tag a partner (repeat the flag for more than one tag)
crm partners update-tags 3 --add-tags hot --add-tags east

# Move a deal, then see the follow-ups due
crm deals set-stage 12 --stage won
crm followups list

# Filter by several tags
crm deals list --tag hot --tag east

# Ingest leads from a file ({"leads": [...]}). Omitted type defaults to lead;
# send "type": "opportunity" for the partner and opportunity path (docs/DATA_MODEL.md).
crm leads ingest leads.json

# Complex body from a file or stdin
crm deals bulk-update --data @changes.json
echo '{"name": "Acme"}' | crm partners create --data -
```

## Not part of the CLI

`scripts/inject_leads.py` and `scripts/import_clients.py` run **in-process
against the database** by default, to load many records on the server itself.
That is a different job from calling the API, so they stay separate.
`inject_leads.py --http URL` posts to the API and reads its key from
`CRM_KEY` (a `write`-scope key).
Like the CLI, it never follows a redirect and refuses `http` URLs that are not local.
