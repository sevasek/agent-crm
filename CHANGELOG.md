# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Tagged releases publish a multi-arch image to
[`ghcr.io/sevasek/agent-crm`](https://github.com/sevasek/agent-crm/pkgs/container/agent-crm)
as `vX.Y.Z` and `latest`, as documented in the README.

## [Unreleased]

### Fixed

- Social and profile URLs are kept only when they are `http://` or `https://`,
  on write and when a partner page renders a link.
- Login CSRF tokens are bound to a nonce cookie, and `POST /auth/login` checks
  Origin/Referer even when no session cookie is present.
- An https `BASE_URL` forces Secure cookies even if `SECURE_COOKIES=false`.
- Authenticated HTML responses are sent with `Cache-Control: no-store`.
- Live refresh looks again when it cannot get a stable read of the database
  and WAL. The stamp hashes those files and rereads them if they changed. It
  does not return an unconfirmed pair after the retry budget; that path uses a
  fresh value so a check is not treated as unchanged. The stamp no longer uses
  the file's time and size, which can stay the same when SQLite rewrites pages
  in place and the filesystem has not ticked mtime yet (#392, #410).
- On a phone at 352×552 and 360×552, the sticky call-outcome bar no longer
  covers the Call button (#393).
- `scripts/backup.sh` works when only the container can read the database, as in
  production: it takes the backup in a one-off `staleness-cron` container. If an
  off-host copy is configured but your user can't read the snapshot, it now fails
  with an error. A run that was killed no longer leaves a copy of the database in
  `./data` for good: a later run through the container removes it (#298).
- Backups no longer leave `.db-wal` and `.db-shm` files next to each snapshot, and
  pruning removes old ones whose snapshot is gone. A backup that fails leaves no
  empty snapshot behind (#298).
- A restore run with `sudo` gives the database and its `.pre-restore-*` copy to the
  owner of the data directory, even if the old database belonged to root (#353).
- A request body nested too deeply to parse is a 422 `invalid_json` on
  `POST /api/v1/leads` and the stages routes, not a 500 (#356).
- A deal created in a lost stage through `POST /api/v1/deals` is now marked lost,
  and one created in a won stage gets a close date (#322).
- Links in the delegated-task webhook open again. `crm_links.call` is `null`
  for a lead, which has no call page (#319).
- Saving a lead no longer clears a service that has been made inactive (#302).
- Text that is not valid Unicode is refused by `/api/v1` instead of causing a
  500: a 422, or `status: invalid` for that item in `POST /api/v1/leads` (#297).
- A stage or a list filter chosen while the page is still loading is now applied.
  It used to look chosen, but nothing was saved (#347).
- Converting a lead straight to another stage counts as a move to it: Won sets the
  close date, and webhooks and automations run. The web form asks before Won.
  Through the API, converting to a lost stage marks the deal lost (#308).
- The copy that a restore makes of the current database includes changes still in
  the WAL, and the restore stops if that copy fails. A damaged database can still
  be replaced: its files are copied as they are (#300). Run with `sudo`, a restore
  no longer leaves the database to root, where the app could not open it.
- Merging two leads into each other at the same moment closed both. One merge is
  now refused, and a merge that breaks off changes nothing (#335).
- Notes typed on Today's calls stay when another row's outcome redraws the list,
  and so does the focus. If the deal has left the list, a message shows the note
  (#317).
- A slow double-click on a call outcome logged a second call, often for the deal
  above or below. A click just after the list has changed is now ignored, and
  messages there no longer move the list (#315).
- Moving a card that was already moved elsewhere no longer leaves a second copy
  in its old column (#326).
- The Partners list no longer scrolls sideways when an email is very long, and the
  one-line call note in the call view is one line high (#288).
- The Definitions forms ask before another button or a link throws away typed
  changes. A changed tick now counts as a change on every form that asks, and an
  untouched one no longer does (#328).
- The page for an expired Won question no longer lists "Confirm: won" (#292).
- A card dropped on a filtered board lands beside the card it was dropped by,
  not at that number among all the cards (#285).
- After a move by keyboard, the focus stays on the card. An arrow key on a
  closed stage menu opens it instead of moving the deal (#285).
- Two cards dragged out of a column go back in their old order when both moves
  fail or are cancelled (#316).
- The Definitions forms, Mark lost, Change lost reason and the workspace label
  keep what was typed when they are refused, and mark the field. A new offer,
  tag or service whose name or slug is taken is refused instead of dropping
  what was typed, and an offer price that is not a number is an error (#301).
- A form sent after its page expired shows what was typed and can be sent again.
  Forms holding a secret, such as a password, get only a message (#301).
- The leads list, on the page and in `GET /api/v1/leads`, looks up tags, fit and
  notes for the rows it returns, not for every lead: about 0.3 seconds instead
  of 27 with 35,000 leads. Results and order are the same (#276).
- An empty list says whether there are no records, none open, or none that match
  the filters, with a link that clears them (#286).
- A failed tag removal on the Leads and Deals lists names the record (#316).
- Saving a deal without touching its value keeps the cents, and the deal and
  lead convert forms accept them. A value that is not a number is refused with
  a message; the edit form used to ignore it and the new deal form failed (#304).
- A stage move, call outcome or tag removal that fails now shows why, and a
  moved card goes back to its place. A refused move is a 4xx for htmx, not a
  200, and an expired form or a signed-out session is an error, not silence (#274).
- A double-click on a call outcome logs one call, also when a question follows.
- Forms on the page shown after a password change work (#212).
- An empty note, or a new offer without a name on the call page, comes back with
  what was typed and an error beside the field.
- A renamed stage shows its new label everywhere in the web UI: the deals
  list, partner, deal, campaign, call and automation pages, and stage changes
  on a timeline. Stored history and the API keep the stage key. `{stage}` in
  an automation's task title or brief is now the label too; existing tasks
  keep their text. Stage pills show the label exactly as typed (#277).
- Amounts use Settings → Currency, with thousands separators (`€25,000`), and
  are right-aligned in tables. Forms name the currency's code. An offer added
  in the web UI starts in that currency, and a price anchor filled from the
  price uses the offer's own currency instead of always `$` (#278).
- A rejected form comes back with everything you typed. The deal forms lost
  most fields on an invalid tag, parent, offer, service or custom field, and
  the lead edit, lead convert, partner, service and partner reading forms had
  the same fault. The message says which field is wrong, and the field is
  marked for screen readers (#273).
- The quick next-action form on the partner page shows an error for a date it
  can't read and keeps the saved one, instead of clearing it (#264).
- Saving a deal or lead no longer clears a stored next-action date such as
  `2026/9/1`: the form shows it as `2026-09-01`. A stored value that can't be
  read as a date, such as `1/9/2026`, shows as text with a hint and is kept
  until you change it. The deal and lead forms reject a new date they can't
  read (#265).
- A new version's CSS and JavaScript show up right after a deploy. `/static/*`
  is now sent with `Cache-Control: no-cache`, so browsers check for a newer
  file instead of reusing an old copy (#199).
- "Log out of all other sessions" in Settings and the delete buttons on
  Definitions pages have the same space below them as the other buttons (#198).
- Hover text on the campaigns list and campaign pages is in plain words, with
  amounts and dates formatted as on the page. `/api/v1` is unchanged (#311).
- The deal edit form no longer runs extra queries for each follow-on deal (#321).
- Without JavaScript, a call outcome or stage move that is refused shows the note
  you typed, and you can send it again (#341).

### Changed

- Documentation and comments now match the lead and opportunity model: delete
  through the API, lead ingest identity and matching, conversion, follow-ups
  on leads, tags and campaigns on deal records, archived campaign status,
  and the current release version. Nurture skips silently when
  `NURTURE_WEBHOOK_URL` is unset, including when the service has no list
  slug or the partner has no email.
- Checks and releases run locally; the GitHub Actions workflows and Dependabot
  updates are gone. `scripts/ci.sh` now includes the Trivy scan and skips checks
  whose inputs did not change (`--all` runs everything). Publish an image with
  `scripts/release.sh <tag>`; pushing a tag no longer does it.
- On a phone, tables are shown as cards, one per row, with the column's name
  beside each value, so no page scrolls sideways apart from the board (and the
  campaign's period figures, in their own box). On Calls, a card has a Call
  button and the outcome buttons, and tapping the rest of it opens the call view.
  There, the note and the outcome buttons stay at the bottom of the screen,
  unless the screen is very small or its text very large.
  Fields no longer make an iPhone zoom in, and small links are easier to tap (#288).
- Signing in, `/` and `/admin` open Today instead of Partners. `?next=` works as
  before (#282).
- The partner page puts work first: contact details, open deals, the activity
  box, the timeline and the people at a company, then Intel. On a wide screen
  the activity box and timeline stand beside the deals. The form to record a
  reading by hand is closed until you open it, and opens by itself after an
  error. Won and lost deals are in a closed list under the open ones; lost deals
  were not on the page before. A deal's pain points and goals are on the deal's
  own page. Email is a link, and a phone number that can't be dialled is shown
  as text (#287).
- Pipeline cards are shorter, so at least five per column show at 1440x900, and
  show the company, the value and the next action with its date. The stage
  dropdown is now a small menu, and tags on a card have no × (use the deal page
  or the Deals list). Columns scroll inside themselves, so their headers stay
  visible, and show the total value and how many deals have none. The board can
  be searched, and filtered by service, owner and due as well as by tag and
  lost (#285).
- The Definitions pages list plain rows, with full offer names and pitches, and
  an Edit link to a form for that one record, as Services did. Editing one can
  no longer lose edits to another. Delete, archive, rename and merge are on the
  edit page (#290).
- Stages reorder by dragging a row. The arrows still work, also without
  JavaScript. An order that can't be saved goes back and says so (#290).
- "Lost stage (migrated)" is no longer offered as a lost reason (migration 21).
  `/api/v1` still records it; tick Active on it to offer it again (#309).
- Leads, Deals and Partners: the search or filters are one line above the table
  and apply as soon as one changes. Old links with filters still work. On Deals,
  stage and tag are lists, and there is one Lost filter: every lost deal, and any
  in a lost stage, which is also what `?stage=lost` now opens. Rows with nothing
  in the sorted column come last (#286).
- Saving the full deal form returns to the page it was opened from, not always
  the partner (#280).
- The Partners and Leads searches, and `q` / `query` in
  `GET /api/v1/partners` and `/leads`, use the same rule as the new search:
  every word must match, in any field, whatever its case or accents,
  phone numbers match however they are written, and `%` and `_` are plain
  characters. Partners are also found by their company's name (#281).
- Lost asks for one of the configured lost reasons on every screen, and Won
  asks for confirmation before any webhook or automation runs. The server
  refuses both without an answer. `/api/v1` is unchanged (#275).
- A lead can no longer be converted straight into the Lost stage in the web
  app. Use Mark lost, which records the reason.
- One navigation bar on every page (Calls, Leads, Pipeline, Contacts,
  Campaigns, Settings) replaces the Apps page; `/apps` redirects to the
  landing page. The Definitions pages keep their addresses and sit in a second
  menu under Settings. Board and List buttons switch between Pipeline and
  Deals (#289).
- One accent colour instead of one per section. The colours are three
  analogous hues calculated in OKLCH from the original blue, listed at the top
  of `style.css`. Text and button labels reach 4.5:1, control borders and
  focus rings 3:1, in light and dark; `tests/test_palette.py` checks the
  ratios (#279, #289). Browsers older than Chrome 123, Safari 17.5 or
  Firefox 120 get the light colours only.
- The screens say "deal" everywhere instead of "opportunity", and show words
  instead of internal codes. API names and database values are unchanged (#289).
- The offer picker, call note and New offer fields on the call page have
  labels (#279).
- Times in the web UI read "2 hours ago" for the last day, then "27 Dec" (with
  the year when it isn't this year). Hovering shows the full time in the
  install's timezone (`TZ`) instead of raw UTC. Date-only values such as a
  follow-up date are never converted. The API still returns stored values
  (part of #292).
- The open-deal duplicate check (`POST /api/v1/deals`, lead ingest, client
  import, lead convert) compares the card title when a title field is
  defined, so one partner can have several open deals for a service, one
  per title. A record sent without a title, as ingest and import do, still
  matches any open deal. Converting a lead is then blocked only by an open
  opportunity, not by another lead. Without a title field nothing changes (#205).

### Added

- The board and Today's calls update by themselves within about 20 seconds when
  an agent or another tab changes something. They wait during a save, a question,
  a drag or an open menu, while a note has the focus and while text is selected.
  For the last four they say so after a minute. Typed notes, focus and scroll are kept, and a page
  left open for more than eight hours can still save. Signed out, or without an
  answer from the server, the page says it is no longer up to date (#291).
- A Today page, `/today`: due and overdue follow-ups for deals and leads, the top
  calls, open delegated tasks, and what agents logged since yesterday. Each list
  says how many there are and links to the full one, including a new list of all
  open tasks, `/today/tasks`. Done clears a follow-up and notes it on the
  timeline, and Move gives it another date; neither replaces a next action that
  was changed after the page was opened, or touches a record closed or merged
  since (#282).
- Leads, Deals and Partners show how many there are and come in pages of 50, with
  links that keep the filters and the sort. Leads used to show the first 50 and
  not say so (#276).
- Leads and Deals sort by their column headers, as Partners did, and have an
  Updated column (Leads also Added) in place of the Sort list. The headers stay
  in view on long lists (#286).
- A tab icon, and page titles that name the record: "Jane Doe — agent-crm",
  "Edit offer: Audit — agent-crm" (#292).
- Not-found and server-error pages with the menu, instead of raw JSON or plain
  text. A partner, deal, lead or campaign that doesn't exist says so instead of
  opening the list. For a missing record, htmx and scripts now get a 404 too,
  where they got a redirect. Their other answers, and all of `/api/v1`, are as
  before (#292).
- The login form starts in the email box and works with password managers (#292).
- A page for each deal, `/crm/deals/{id}`: stage, card title, company, value and
  next action to change in place, Won and Lost buttons, a box to log activity,
  and the deal's details and timeline. Board cards, list rows, search and the
  other pages open it, with the partner as a second link. An unknown id is a 404
  page. A new or converted deal opens there too (#280).
- Saving a deal writes only the fields you changed. If one of them was changed
  by someone else since the page was opened, the save is refused, with the newer
  value shown and your text kept (#280).
- The browser asks before leaving a deal or partner page with a half-typed note
  or other unsaved text (#280, #287).
- A search box in the bar on every page, for partners, leads, deals and
  campaigns: name, company, email, phone, deal card title. `/` or Ctrl+K
  (Cmd+K on a Mac) goes to it, results show while typing, and without
  JavaScript it opens a results page, `/search` (#281).
- Every activity records who made it: the signed-in user, the API key (by its
  label, kept after the key is deleted) or the system, with who set it off
  (migration 20). Timelines show it, and Settings → Activity lists recent
  activity on every record, filtered to agents, you or the system. `/api/v1`
  returns it as a read-only `actor` on activities. Existing entries show no
  author. The "System" label on entries such as a stage move is now "Update",
  because a person or an agent may have made it (#283).
- A message after every create, save, move and delete in the web app names the
  record. It is announced to screen readers and shown once (#284).
- Undo in the message after a stage move or call outcome, unless the move ran
  a webhook or an automation (#275).
- Definitions → Deal fields: custom fields on deals (migration 19,
  `deal_fields` plus `deals.custom_fields`). Types: text, long text,
  number, date, yes/no, choice, multi-choice. A field can apply to every
  service or only some, be required, show on the pipeline card, or be the
  **card title**. Fields are archived, not deleted. The deal form shows
  them under Details (#203).
- REST for custom deal fields: `GET`, `POST` and `PATCH /api/v1/deal-fields`
  (changes need an `admin` key). `POST` and `PATCH /api/v1/deals` take
  `custom_fields`; `GET /api/v1/deals` filters with `custom_field=key:value`,
  repeatable. Deals return `custom_fields` and `card_title`, and
  `GET /api/v1/catalog` returns `deal_fields`.
- Card titles: when a title field is set, the pipeline card, deals list
  and partner page name the deal by it (for example a child's first name),
  with the contact underneath.
- Settings → Workspace: an organisation label (singular and plural) for
  company-type partners, such as Family / Families. It changes the
  wording on the partner pages, and `GET /api/v1/catalog` and
  `GET /api/v1/partners/{id}` return it as `organisation_label`. Default
  Company / Companies (#204).
- `scripts/ci.sh` runs every pre-merge check locally (`--quick` while coding), and
  `scripts/cd.sh` deploys the live instance with a dry run, `--apply`, `--status`
  and `--rollback` (#294).
- Browser tests stop at once, with the reason, when `TMPDIR` is too long for
  a system Chromium to start (#332).

## [2.0.0] - 2026-11-30

### Removed

- MCP and the OAuth server (part of #220, closes #177): `POST /mcp`, `/oauth/*`,
  `/.well-known/*`, the `CRM_MCP_API_KEY` setting, and `docs/MCP.md`. Use the
  REST API or the `crm` CLI. Migration 18 drops the `mcp_oauth_clients` and
  `mcp_oauth_used_codes` tables. Reverse proxies no longer need to forward
  those paths.
- `CRM_API_KEY` and `CRM_STAGES_API_KEY` no longer authenticate. `/api/v1`,
  including `POST /api/v1/leads` and the stages routes, accepts only scoped
  per-user keys. **Before upgrading**, switch every caller (n8n, scripts,
  `inject_leads.py --http`) to a key from Account Settings: `write` for
  ingest, `admin` for stages. Callers still sending the old secret get 401.
  `inject_leads.py` no longer falls back to `CRM_API_KEY`; use `CRM_KEY`.

### Added

- `GET /api/v1/openapi.json`: the `/api/v1` schema behind a `read` key, because
  production hides `/openapi.json` (#251). The CLI reads it.
- `crm` CLI (`scripts/crm.py`, stdlib only, #219): `crm <resource> <action>`
  commands generated from `/openapi.json`, readable output or `--json`, config
  from `CRM_URL` / `CRM_KEY` or `~/.config/crm/config.json`. See `docs/CLI.md`.
- REST API for leads, activities and the call workflow under `/api/v1` (part of
  #218): list, read, update, convert and merge leads, and find duplicates
  (`/leads`, `/leads/duplicates`, `/leads/{id}`, `/leads/{id}/convert`,
  `/leads/{id}/merge`); list and log activities (`/activities`); the call queue
  (`/calls/queue`), `POST /deals/{id}/call-outcome` and due follow-ups
  (`/followups`). Creating a lead stays `POST /api/v1/leads`; lost and restore
  are the deal endpoints. `GET /leads` pages by `offset`, so
  `list_leads` no longer caps `limit` at 50 itself.
- REST API for partners and deals under `/api/v1`: search and read partners,
  create and update them (empty fields only, unless `fill_empty_only` is
  false), edit partner tags; list, read, create and update deals, set stage
  and owner, bulk update, mark lost, restore. Per-user keys only: `read` for
  GET, `write` for changes; the env keys are not accepted. Shared
  helpers live in `app/routers/api_common.py`, and the conventions in
  `ARCHITECTURE.md` (part of #218). OpenAPI declares the `X-API-Key` scheme,
  response models and a shared error body for them.
- REST API for campaigns, delegated tasks and partner metrics (part of #218):
  `/api/v1/campaigns` (list, read with metrics and deals, create, update, rename
  by `slug`, `archive`, `unarchive`), `/api/v1/delegated-tasks` (list, read, create,
  update, `complete`; the task webhook fires as it does for the service) and
  `/api/v1/partners/{id}/metrics` plus `POST /api/v1/partner-metrics` (append
  1 to 50 snapshots, all or nothing). All need `write` to change, `read` to read.
- Delete a partner or deal: `DELETE /api/v1/partners/{id}` and
  `DELETE /api/v1/deals/{id}`. A delete that would orphan linked records is
  refused with 409; `?cascade=true` removes the record's own dependents and
  is the privacy-erasure path; it answers 200 with what was deleted, and other
  partners' merged records are kept and listed by id. Rules in `docs/DATA_MODEL.md` (#209).
- REST API for configuration under `/api/v1`, changes need an `admin` key
  (part of #218): `GET /catalog`; list, create and update services, offers
  (and delete), lost reasons, ICP criteria (and delete), stage automations (and
  delete); list, define, update, rename (or merge) and delete tag definitions.
  Refusals match the web UI: an offer in use, a duplicate name or a `campaign:` tag
  is a 409 with a code.
- API keys have a scope: `read`, `write` or `admin` (migration 17). Choose it
  when creating a key in Account Settings. Lead ingest needs `write`;
  `/api/v1/stages` changes need `admin`, so a per-user key can now configure
  the pipeline; the stage GETs accept `read`. A valid key with too low a scope
  gets 403 `insufficient_scope` (not 401) and its own rate-limit bucket, and
  its `last_used_at` is not updated. Existing keys become `write` and keep
  their lead-ingest access.
- Definitions → Tags: a `tags` table (migration 16) gives each deal tag a
  description and an optional palette colour. The page lists every tag with
  its deal count, and can add, edit, rename, merge (renaming onto an
  existing tag, after a confirm; no duplicate tags on a deal) and delete
  (after a confirm that shows the count). The migration defines every tag
  already on a deal and makes `missing:` tags yellow.
  `campaign:` tags can't be renamed or deleted there, because they are
  campaign membership; use the Campaigns page.
- Applying a tag anywhere (deal and lead forms, lead ingest, the API,
  bulk updates, campaign slug renames) defines it if it is new. Tags are
  never rejected for lacking a definition.
- A tag's pill uses its colour, with black text on every palette slot
  (at least 4.76:1 in light and dark), and shows its description on hover.
- The Tags box on the deal and lead forms suggests defined tags for the
  tag being typed.
- Each deal tag pill (pipeline cards, deals list, partner page, leads list,
  call view) has an × button that removes that tag from the deal in place,
  without reloading the page (`POST /crm/deals/{id}/tags/remove`).
- The new `/api/v1` resource routes (not the legacy `/api/v1/leads` and
  `/api/v1/stages`) validate request bodies strictly: `5.0` or `"5"` in an
  integer field, `1` in a boolean field and `true` in an integer field are
  422. Integers beyond SQLite's 64-bit range are a 422, not a 500, and an
  empty `?status=` or `?period=` filter means no filter (part of #218).

### Changed

- `POST /api/v1/leads` now has a documented request and response model in
  OpenAPI. Behaviour is unchanged (#236).
- `scripts/inject_leads.py --http` reads its key from `CRM_KEY`, and the
  unset-key error says to create a write-scope key (#226). It also refuses redirects and `http` URLs
  that are not local (#250).
- Docs: agent guidance leads with the CLI and REST API.
- `GET /api/v1/tags` includes tags that are defined but on no deal yet
  (`count` 0). It used to list only tags in use.
- `/docs`, `/redoc` and `/openapi.json` are hidden when `SECURE_COOKIES` is on or
  `BASE_URL` is set to anything but localhost, 127.0.0.1 or ::1, unless
  `DISABLE_DOCS` says otherwise. Setting an API key env var no longer hides
  them on its own.

### Fixed

- Tag descriptions are cleaned and capped at 300 characters in the UI and
  REST. Descriptions already stored over 300 characters are not shortened.
- Long names cut at a length limit no longer keep a trailing space, so a
  repeated long offer name dedups. Offers, lost reasons and stage automations
  already stored with a trailing space still match their name.

## [1.1.0] - 2026-11-23

### Security

- One-time passwords now expire. The bootstrap admin password
  (`BOOTSTRAP_ADMIN_PASSWORD[_FILE]`) and the one `scripts/new-instance.sh`
  generates used to keep working until someone changed them, so an
  unchanged setup password stayed a live credential forever. They now stop
  working `ONE_TIME_PASSWORD_TTL_HOURS` after being issued (default 24).
  Until the password is changed, logging in only reaches the change-password
  form: no CRM pages, API keys, or MCP OAuth approval.
  `scripts/create_admin.py --reset <email>` issues a new one.
  **Upgrade note:** migration 14 treats every user who has never changed
  their password (`session_version` 0) as being on a one-time password, with
  the window starting at the upgrade. Change it within 24 hours of deploying,
  or reset it afterwards.

### Added

- Company intel snapshots. A partner can store many timestamped readings per
  metric key (`google-rating`, `google-review-count`, and any later slug),
  each with a number and/or a note, a source (`google-maps`), and the time
  it was captured. A new reading is appended. Older readings stay.
  Migration 15 adds `partner_metric_snapshots` (empty on existing databases)
  and nullable `metric_key` / `period_days` columns on `icp_criteria`.
  Existing partners, deals, and fit rules are unchanged.
  MCP: `record_partner_metric`, `record_partner_metrics`, `list_partner_metrics`.
  `get_partner` includes `latest_metrics`. The partner page shows the latest
  readings and can record one. An ICP **Company metric** rule scores the
  company's latest number (`gte` 4.5 on `google-rating`) or the change over
  `period_days` (review count `gte` 20 over 90 days). A person uses the
  parent company's snapshots, same as a company-tag rule.
- ICP fit rules can test a tag. On ICP, choose **Company has tag** or
  **Lead or deal has tag**, operator `has_tag`, and one tag slug (for
  example `google-ads`). The weight adds into the fit score the same way
  as any other rule, including conversion readiness and fit sort. Company
  means the linked company partner, or the parent company when the linked
  partner is a person. No schema change: the slug is stored in the existing
  `icp_criteria` row (schema stays at 14). MCP:
  `list_icp_criteria`, `create_icp_criterion`, `update_icp_criterion`,
  `delete_icp_criterion`.
- Partner tags are readable and writable over MCP. `list_partner_tags` and
  `update_partner_tags` (`tags` replaces, `add_tags` / `remove_tags` merge)
  use the same slug rules as deal tags. `search_partners` accepts `tag` /
  `tags`, and `get_partner` / search results include `tags`.
- Lost reasons have an `is_disqualification` flag, editable on Lost reasons
  and via `create_lost_reason` / `update_lost_reason`. A deal lost with that
  reason is reported as disqualified on the deal page, deal lists, and MCP
  payloads (`outcome` of `open` / `won` / `lost` / `disqualified`, plus
  `is_disqualified`). The value comes from `deal_outcome` in
  `app/services/deal_outcome.py` and is not stored. A Disqualified reason
  is seeded idempotently (insert-or-ignore by name, then set the flag).
  `mark_lost` can change the reason on an already-lost deal and keeps
  `closed_at`.
- Straight-line campaign metrics (`app/services/campaign_metrics.py`):
  results, win/loss with disqualified deals excluded, pacing rates, and a
  week/month/year breakdown. Each number includes the formula and the inputs
  behind it.
- Campaigns. A `campaigns` record holds the shared pitch (audience, service or offer, angle, opener, channel, status, dates, and optional targets). Deals join through the existing `campaign:<slug>` tag, so tags already in the database become campaign rows on upgrade (migration 13, after the disqualification flag in migration 12). The CRM nav has a Campaigns list and a detail page (results, win/loss, pacing, and a week/month/year breakdown). Deal and lead pages link back. `list_campaigns`, `get_campaign`, `create_campaign`, and `update_campaign` are MCP tools, and `get_call_queue` accepts a campaign. Closes #154.
- Campaigns can be archived from the campaign page or with the
  `archive_campaign` MCP tool. An archived campaign is hidden from the
  Campaigns list (Show archived brings it back) and from `list_campaigns`
  unless `status=archived` or `include_archived`. An optional tick-box
  (`close_untouched`) also marks the campaign's open records with only
  system timeline entries lost with the reason Campaign cancelled. Records
  someone worked on stay open. Unarchive sets the status to paused.

### Fixed

- Signed-in form submissions (changing your password, saving any form) no
  longer fail with "Cross-origin request blocked". `Referrer-Policy:
  no-referrer` made browsers send `Origin: null` on form POSTs; it is now
  `same-origin` (#153, #195).
- A person's partner page now shows the company they belong to (their
  `parent_id`), as a link after their title.
- Record pages link the records they are connected to. A partner page shows
  the partner's tags, linked leads, and delegated tasks. Each deal card shows
  its offer, owner, and campaigns, and links its parent deal. A company page
  lists its people's deals and their recent activity. A deal page links its
  partner and company, and shows the deal's activity and delegated tasks. A
  lead page links its partner. Opening a converted lead's URL goes to the
  opportunity it became. The partners list has a sortable Company column.
  The Services and Offers pages show the open deals, leads, and campaigns
  that use each one.
- Templates no longer use inline `onclick` / `onchange` / `onkeydown`
  handlers, which the `script-src 'self'` CSP blocked (a console error on
  every interaction). They use `data-autosubmit`, `data-confirm`,
  `data-call-tap`, and `data-copy-target`, bound in `app.js` and
  `call-tap.js`, instead of regex-parsing the blocked attributes. A test
  fails if a template reintroduces an inline handler.

### Changed

- The Help tile on Apps uses the palette's violet in place of the dark
  green that stood out from the other tiles, so it takes the same black
  icon as the rest.
- The CRM menu is ordered Campaigns, Leads, Pipeline, Deals.
- Dependencies: FastAPI 0.143.0 → 0.163.1, Starlette 1.7.0 → 1.10.0,
  `python-multipart` 0.0.32 → 0.0.34, `tzdata` ≥ 2026.6; pytest ≥ 9.2.0 for
  tests.

## [1.0.0] - 2026-10-17

### Added

- Setup banner on every admin page while `SECRET_KEY` is still the
  placeholder value or secure cookies are off, plus a pointer to Settings
  for first-time account setup. Disappears once the env is fixed and the
  container is recreated. Closes #118.
- Searchable partner picker on the new-deal form (vendored Tom Select 2.6.2
  under `/static/vendor/`). The native `<select name="partner_id">` stays in
  the form. Other selects are unchanged.
- Lead / opportunity model. One `deals`
  table with `type`, nullable `partner_id` / `service_id`, `lost_reasons`,
  `mark_lost` / `restore_deal` / `convert_lead` / `merge_leads`, MCP lead
  tools, admin Leads and Lost reasons pages.
- Optional `scripts/opportunities_to_leads.py` to move early-stage
  opportunities back to leads (dry-run by default).
- Pipeline kanban drag-and-drop (SortableJS 1.15.7, vendored). Drop posts
  to the existing `/deals/{id}/stage` form with an optional `position`
  field so stage automations still run. Deals have a `board_position`
  column. The per-card stage dropdown stays as the keyboard / no-JS fallback.
- Stage automations. Named rules, empty until an operator adds
  one in Admin → Automations or via `list`/`create`/`update`/`delete_stage_automation`.
  Entering the chosen stage can create a delegated task and/or child deals
  (`source` `automation:<automation id>`, no price). Re-entry does not
  duplicate an open task or an open child. `scripts/seed_example_automations.py`
  loads two example rules; it does not run on boot.
- `docker-compose.traefik.yml`: no published host port, network alias `crm`
  so other containers can call `http://crm:8000`, Traefik labels.
- `LEADS_IP_ALLOWLIST` and `STAGES_IP_ALLOWLIST`. Unset means no IP
  restriction. `/mcp` is not on either list.
- `DELEGATED_TASK_OWNERS`. When set, `list_catalog` returns
  `delegated_task_owners`.
- Production compose bind-mounts `./backups` at `/app/backups` so
  `scripts/backup.sh` can write on a read-only root. The entrypoint
  chowns that directory when it exists.
- `.github/workflows/deploy.yml`, skipped unless repository variables
  `DEPLOY_ENABLED=true` and `DEPLOY_REPOSITORY` equals this repository.

### Changed

- Admin UI follows `prefers-color-scheme` again. The Phase 1
  `data-theme="light"` lock is gone; custom colors (`--bg-alt`, pills, nav,
  cards, errors, call-outcome chips) have light/dark pairs using the same
  selectors Pico 2.1.1 uses. Filled brand buttons stay `#2c5aa0`. Closes #87.
- **Breaking.** `POST /api/v1/leads`, MCP `ingest_leads` and
  `inject_leads.py` default to `type=lead` and no longer create a partner.
  Send `"type": "opportunity"` (CLI `--type opportunity`) to keep the old
  path. Omitting `type` on REST sets a Deprecation header and
  `type_defaulted`. Client import is unchanged (opportunity) unless
  `--type lead`.
- **Breaking.** `list_deals` (and the admin deals list / pipeline) hide
  lost records (`active=0`) by default. Pass `include_lost=true` or use
  the Lost filter. The seeded Lost column is empty unless that filter is
  on.
- **Breaking.** `set_deal_stage` and `record_call_outcome` reject a lead
  (`not_an_opportunity`) and a lost record (`deal_lost`).
- **Breaking.** `not_interested` marks the opportunity lost with reason
  "Not a fit" and does not move it to the lost stage.
- **Breaking.** Creating a new `is_lost` stage is refused
  (`invalid_stage_role`). The seeded Lost stage label can still be edited.
  Lost is `active=0` plus a lost reason, not a stage.

## [0.1.0] - 2026-10-06

### Added

- `scripts/new-instance.sh` now also prints a per-instance systemd service
  and timer that runs `scripts/backup.sh` daily, alongside the Caddy block
  it already printed. Backups for a new client instance no longer require a
  separate manual setup step; off-host copy is still opt-in
  (`BACKUP_RCLONE_DEST` / `BACKUP_S3_URI` / `BACKUP_REMOTE_CMD`).

- [`docs/CLIENT_DEPLOY.md`](docs/CLIENT_DEPLOY.md): runbook for a new client
  instance on a VPS (own database, secrets, admin, domain, OAuth issuer).
- `scripts/new-instance.sh` writes `APP_UID` / `APP_GID` into the instance
  `.env` and refuses to continue if it cannot chown the data directory to
  those ids.
- `.dockerignore` so `.env`, `.git`, and `./data` (including sqlite files) are
  not copied into the image. CI builds a dirty context and fails if those paths
  exist in `/app`.
- Production compose log rotation (`json-file`, 10m × 5 files), `mem_limit`,
  and `pids_limit` on `app` and `staleness-cron`.
- Entrypoint `umask 077` plus ownership and mode-bit repair on `/app/data`
  (directories 0700, files 0600). Clear startup error if the database path is
  not writable.
- Dependabot for pip, Docker, and GitHub Actions.
- `pip-audit` (gating) and a Trivy image scan (HIGH/CRITICAL, report-only)
  in CI.
- Release workflow: pushing a `v*` tag builds and pushes
  `ghcr.io/sevasek/agent-crm:<tag>` and, for non-prerelease tags, `:latest`
  for `linux/amd64` and `linux/arm64`.
- Production reverse-proxy + TLS examples (Caddy and nginx) in
  [`docs/DEPLOY.md`](docs/DEPLOY.md).
- Deal tags (`deal_tags`): campaign slugs and other labels on deals, with
  MCP / ingest / UI filter and write support.
- Online sqlite backup and restore (`./scripts/backup.sh`,
  `./scripts/restore.sh`): backup API (safe under load), `PRAGMA
  integrity_check`, mode-0600 files in `./backups/`, `BACKUP_KEEP_DAYS`
  pruning, and an optional restic/rclone/S3 hook. Cron and systemd
  examples ship beside the scripts.
- Operator notes for cutting the first `v*` tag and what the GHCR
  workflow publishes, in [`docs/RELEASE.md`](docs/RELEASE.md).
- Optional `DEAL_WON_WEBHOOK_URL` / `DEAL_WON_WEBHOOK_TOKEN`: when
  `set_deal_stage` first moves a deal into an `is_won` stage, the CRM POSTs
  partner, service, offer and value to an invoicing tool. Unset is a no-op.
  Invoice status is not written back.
- Admin deal form can set or clear a parent deal and lists children on edit.
  Pipeline cards show follow-on linkage. Post-sale work is child deals plus
  delegated tasks (closes #10; no fulfilment module).
- Admin UI accessibility: skip link to `#main`, `aria-current="page"` on the
  matching top-nav item, visible focus styles, announced login/MCP authorize
  errors, and read-only deal tags on the call view.
- Vendored Pico.css 2.1.1 (`app/static/vendor/pico.min.css`) as the admin UI
  baseline: one `<link>` in `base.html`, `--pico-primary*` mapped to the
  existing brand blue, `data-theme="light"` locked so Pico's auto dark mode
  does not clash with hand-picked pill colors (closes #43).
- Vendored htmx 2.0.11. Pipeline stage-move returns the two affected
  columns as `hx-swap-oob` fragments when the request has `HX-Request`,
  so a card jumps columns without a full reload. No-JS still POSTs the
  same form.
- Call-outcome buttons on the queue and call view swap a fragment
  instead of reloading the page (closes #45). Plain POST still
  redirects.
- `DISABLE_DOCS` plus hiding `/docs`, `/redoc`, and `/openapi.json` when
  any `CRM_*_KEY` is set, not only when `BASE_URL` is https (issue 59).
- Per-database `install_id` (schema v5) mixed into the session cookie
  signer. `scripts/new-instance.sh` refuses a `SECRET_KEY` that matches
  a sibling instance or the `.env.example` default. Production intent
  (https `BASE_URL` or `SECURE_COOKIES=true`) refuses to boot on that
  default (issue 55).

### Removed

- Unused `rate_limit_hits` sqlite table (schema v3). Rate limiting stays
  in-memory (`app.services.auth`). Existing v2 databases drop the table on
  startup; new databases never create it.
- Unused helpers `get_user_by_id` and `list_clients` (no app callers).

### Fixed

- `scripts/new-instance.sh` passes `./instances/<name>/data` as the bind
  mount. Without the `./`, Compose treated the path as a named volume and
  refused to start the instance.
- `scripts/new-instance.sh` creates the first admin with `compose exec -u
  APP_UID`. A plain `exec` is root, and root cannot write the `0700` data
  volume once `CAP_DAC_OVERRIDE` is dropped.
- The Caddy block printed by `scripts/new-instance.sh` uses the hostname
  from `BASE_URL_HINT`, not `<name>.example.com`.
- Production `cap_drop: ALL` no longer crash-loops the container on
  restart. The entrypoint skips ownership repair when `/app/data` is
  already owned by `APP_UID`, and prints a host `chown` command instead
  of retrying a repair that cannot succeed without `CAP_DAC_OVERRIDE`
  (issue 70). The issue 60 hardening (`cap_drop`, `no-new-privileges`,
  read-only rootfs) is unchanged. `scripts/new-instance.sh` chowns the
  instance data dir to `APP_UID`/`APP_GID` before the container starts.

### Changed

- Custom admin CSS sits on Pico's primitives: drop duplicate input/`<button>`/
  `<details>` rules, keep `.btn` for link-buttons, make `.btn-secondary` a
  full outlined chip so deal-stage filters match Pico's scale (closes #44).
- Unset `NURTURE_WEBHOOK_URL` / `DEAL_WON_WEBHOOK_URL` no longer writes a
  `system` activity that looks like a webhook failure. Real send failures
  still log.
- Share `row_to_dict` from `app.database` instead of duplicate `_row`
  helpers in pipeline, ICP, and offers services.
- Production port bind is `127.0.0.1:${CRM_PORT:-8000}:8000` so a second
  instance on the same host can set `CRM_PORT` instead of a third compose file.
- Base image is `python:3.12-slim` pinned by its multi-arch index digest.
  Dependabot can bump the digest; a floating `3.12-slim` tag is no longer used.
- `python-multipart` 0.0.20 → 0.0.31 and `python-dotenv` 1.0.1 → 1.2.2 (safe
  pin bumps for known CVEs).
- FastAPI 0.115.0 → 0.133.0 and pin Starlette 1.3.1 (smallest release that
  clears current pip-audit; 0.115.0 requires `starlette<0.39`, and even
  0.115.12 only allows `<0.47`). uvicorn stays 0.30.6. Jinja2
  `TemplateResponse` calls use the Starlette 1.x `(request, name, context)`
  order. Offer name fields use `Form("")` so an empty HTML input still
  reaches handler validation (Starlette 1.x treats `name=` as missing).
- Image build upgrades `pip` before installing requirements, and sets
  `PYTHONDONTWRITEBYTECODE=1` so a read-only rootfs does not try to write
  `.pyc` (issue 58).
- Production compose: `cap_drop: ALL` with the four caps the entrypoint
  needs for chown + `gosu`, `no-new-privileges`, read-only rootfs, and
  `tmpfs` `/tmp` on `app` and `staleness-cron` (issue 60).
- Remaining admin HTML required fields (partner/service name, stage
  key/label, ICP field/operator, login email/password, new-deal
  partner/service) also use `Form("")` so an empty posted control hits
  the handler's HTML 4xx instead of Starlette 1.x JSON 422. Empty call
  outcome and call-view offer name no longer 422 (they still 303). CSRF
  tokens stay required (`Form(...)`).
- New-deal parent picker lists only that partner's candidates when a
  partner is selected (`/deals/new?partner_id=` or the posted partner);
  with no partner yet, options are grouped by partner name so the list
  is usable without JavaScript. Pipeline cards count every child deal,
  including children hidden by the current tag filter.
- Rate limits: failed login, lead/stages ingest, MCP, and OAuth
  register/token/authorize-POST count toward a per-IP guessing bucket. A
  valid key or OAuth token uses a larger bucket keyed on the key/token
  id (`env:CRM_*`, `userkey:{id}`, `oauth:{client_id}`). Successful
  dynamic client registration uses the larger authenticated bucket
  keyed on IP (each 201 mints a unique `client_id`). A flood of bad
  keys cannot lock out the agent. Authorize GET (the form) and
  well-known metadata are not counted.

### Security

- CSRF tokens are now bound to the session cookie they were minted for
  (`generate_csrf_token`/`validate_csrf_token` in `app/services/auth.py`).
  Previously the token only proved recency, not which session issued it, so
  a token minted from a logged-out `GET /auth/login` could be replayed
  against a separately-authenticated session. Cookie-authenticated
  POST/PUT/PATCH/DELETE requests are also now rejected with 403 if their
  `Origin`/`Referer` names a different host than the request's own `Host`
  (defense-in-depth; requests that send neither are unaffected).
  `GET /auth/logout` is now `POST /auth/logout`, and that POST validates
  the session-bound CSRF token (the nav form includes the hidden field).
- `Content-Security-Policy` allows same-origin scripts and styles only
  (vendored Pico + htmx under `/static/vendor/`; `call-tap.js` / `app.js`
  replace the former inline `<script>` so `script-src` does not need
  `'unsafe-inline'`). `Strict-Transport-Security` is sent only when
  cookies are Secure or `BASE_URL` is https, not on plain http localhost.
  Production session cookies are named `__Host-session` (Secure, Path=/,
  no Domain); local http keeps `session`.
- Self-service password change (`/settings`, `POST /settings/password`) and
  session revocation. `users.session_version` (schema v5) is embedded in the
  session cookie and checked on every request; changing your password or
  using the new "Log out of all other sessions" button
  (`POST /settings/logout-everywhere`) bumps it, so a stolen or leaked
  session cookie stops working immediately instead of staying valid for the
  full 30-day cookie lifetime. The browser that made the change stays
  logged in; every other outstanding cookie is invalidated.
- OAuth authorization codes are single-use (OAuth 2.1). Each code carries a
  `jti`; the first presentation of a valid code persists it in
  `mcp_oauth_used_codes` (schema v4) and a second exchange returns
  `invalid_grant`. A failed PKCE or client check still burns the code.
- CI `pip-audit` is now gating (leftover from #22). The FastAPI bump clears
  Starlette findings that blocked the job: PYSEC-2026-1943 (multipart DoS,
  0.40.0), PYSEC-2026-1941 (large multipart files, 0.47.2), PYSEC-2026-161
  (Host header / `request.url.path`, 1.0.1), PYSEC-2026-2280 / 2281
  (HTTPEndpoint method dispatch, 1.1.0), PYSEC-2026-248 (path in authority,
  1.3.0), and PYSEC-2026-249 (urlencoded `request.form()` limits, 1.3.1).

[Unreleased]: https://github.com/sevasek/agent-crm/compare/v2.0.0...HEAD
[2.0.0]: https://github.com/sevasek/agent-crm/compare/v1.1.0...v2.0.0
[1.1.0]: https://github.com/sevasek/agent-crm/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/sevasek/agent-crm/compare/v0.1.0...v1.0.0
[0.1.0]: https://github.com/sevasek/agent-crm/releases/tag/v0.1.0
