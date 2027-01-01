# Welcome

New to this CRM? Every heading below explains one thing in this software in
plain language — no technical background assumed. Each page in the app
links to the section about the thing it shows you.

<!-- GENERATED:HELP-INDEX:START -->
- [Getting around](#getting-around)
- [Today](#today)
- [Tasks](#tasks)
- [Partners](#partners)
- [Leads](#leads)
- [Deals](#deals)
- [Pipeline](#pipeline)
- [Campaigns](#campaigns)
- [Calls](#calls)
- [Services](#services)
- [Stages](#stages)
- [Deal fields](#deal-fields)
- [Offers](#offers)
- [Automations](#automations)
- [Lost reasons](#lost-reasons)
- [Tags](#tags)
- [ICP](#icp)
- [Activity](#activity)
- [Settings](#settings)
- [Want more detail?](#want-more-detail)
<!-- GENERATED:HELP-INDEX:END -->

## Getting around

The same bar is at the top of every page: Today, Calls, Leads, Pipeline, Contacts,
Campaigns and Settings. Today is where you start: follow-ups that are due, who to
call, open tasks, and what your agents did. Pipeline shows your deals as a board; the Board and
List buttons there switch between that and the deals list. What you set up
once, such as services, stages and tags, is in the second menu under
Settings.

The search box in the bar finds people, companies, leads, deals and campaigns
by name, email or phone number. Press `/` to go to it.

## Today

Today is the first page after you sign in: the follow-ups that are due, the
first few people to call, the tasks that are still open, and what your agents
logged since yesterday. Mark a follow-up as done, or move it to another date,
without leaving the page.

## Tasks

A delegated task is a piece of work on one deal that is handed to a person or
an agent, such as "Prepare the quote". An agent or an automation creates it,
and it stays open until it is marked done or cancelled.

## Partners

A partner is a person or a company you've confirmed is real — the record
this CRM treats as your actual customer or prospect. A person can sit under
their company.

## Leads

A lead is someone you might contact who hasn't been confirmed yet — a name
and a phone number is enough to get started. A lead isn't on the pipeline
board, and creating one doesn't create a partner.

## Deals

A deal is a qualified pursuit of one service for one partner. It can come
from converting a lead, or be created directly. It moves through the
pipeline toward Won or Lost. In the database this is called an opportunity;
on screen it's called a deal.

## Pipeline

The pipeline is the board view of your open deals, grouped into columns by
stage. Drag a deal from one column to another to move it forward, or pick
a stage from the arrow on its card. Lost
deals drop off the board, and leads never appear here.

## Campaigns

A campaign is one planned push: a single audience, one offer, and one
opening line for the call. Deals and leads join a campaign by carrying its
tag, and the campaign page shows how far along it is against its targets.

## Calls

The call list is today's queue of deals worth phoning, ranked by a score,
with one-tap buttons for the outcome of each call. The score comes from the
deal's value, where the contact came from, how complete its details are,
and how recently the stage changed — it's a formula, not a prediction, and
it doesn't decide who you should call.

## Services

A service is one of the things you sell. Every opportunity is attached to
one service. A lead or an offer may have none.

## Stages

A stage is one column on the pipeline board, marking where a deal is in
your process — for example New, Contacted, or Won. A few special roles
tell the CRM which stage new deals start in, which stage feeds the call
list, and which stages close a deal.

## Deal fields

A deal field is a detail you want to record on deals that this CRM
doesn't have built in, such as a child's first name, a date of birth, or a
room. You pick the type (text, number, date, yes/no, or a list of
choices), and whether it applies to every service or only some. One text
field can be the **card title**: the pipeline then shows that value, for
example the child's name, instead of the contact's name. One contact can
have several open deals for the same service when their titles differ, so
two children from one family can both be on the same waitlist. Archiving a
field hides it but keeps what was entered.

## Offers

An offer is the price and the short pitch for a service that you use on a
call — what you actually say and charge. A service can have several
offers; one is marked as the default a new deal starts on.

## Automations

An automation is an optional rule that creates a task or a follow-on deal
automatically when a deal enters a chosen stage. A brand-new CRM has none
set up — you add them when you want something to happen on its own.

## Lost reasons

A lost reason is the explanation you pick when you stop pursuing a deal —
for example "Went with a competitor" or "Not now." One reason, "Not now,"
can also notify your nurture tool automatically, if you've set one up.
A reason marked as a disqualification (the wrong kind of business, too
small, out of area) shows the deal as disqualified rather than lost.

## Tags

A tag is a short label on a deal or lead, such as `missing:bond` or
`referral`. The Tags page lists every tag, with a description of what it
means and an optional colour for its pill, so everyone (and any AI agent)
spells it the same way. Typing a new tag on a deal or lead adds it to the
list on its own. You can rename a tag, merge two tags into one, or delete a
tag from every lead and deal.

## ICP

ICP (Ideal Customer Profile) fit criteria are the rules this CRM uses to
score how well a lead or deal matches the kind of customer you actually
want. Each matching rule adds the points you gave it — there's no pass or
fail line, you or your agent decide what score is good enough. A rule can
also check a tag: the company's tags, or the lead's own tags. One rule per
tag, and those points add up with the rest. A rule can also check a number
recorded about the company, such as its Google rating, or how much that
number changed over a stretch of days. Each reading keeps the time it was
taken.

## Activity

Activity lists what was logged on every record, newest first, and who did
it: you, an agent (anything that uses an API key), or the CRM itself. Pick
Agents to check what your agent has been doing. It is under Settings.

## Settings

Settings is where you manage your own password, your currency, and the
keys an agent or an import uses to connect to this CRM. There's no team
management here — this CRM is built for one person logged in.
Under Workspace you can choose what a contact that groups people is
called, such as Company, or Family when parents sit under one family.
That wording applies to everyone.

## Want more detail?

This page is deliberately short. For the fuller day-to-day guide, see
[Using the CRM](USING.md). For the complete field-by-field reference, see
[Data model](DATA_MODEL.md). For connecting an agent, see
[The crm CLI](CLI.md).
