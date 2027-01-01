# Using the CRM

This is the day-to-day guide: the words on the screen, and what you do with them.
Installing the app, connecting an agent, and the database fields are separate pages.

## The words

A **partner** is a person or a company you have confirmed is real. A person can sit under their company.

A **lead** is someone you might contact who is not confirmed yet. A name and a phone number are enough. A lead is not on the pipeline board, and it does not have to be a partner yet.

A **deal** is a qualified pursuit of one service for one partner. It can come from converting a lead, or be created directly. It moves through the pipeline. In the database this is called an opportunity. On screen it is a deal.

**Lost** means you stopped. You pick a reason from Lost reasons. The deal leaves the open board. You can bring it back if that was a mistake. A reason can be a disqualification (the wrong kind of business, too small, out of area). That deal shows as disqualified instead of lost. You can change the reason later; the date it closed stays.

## The screens

Signing in opens Today. The same bar is on every page: Today, Calls, Leads, Pipeline, Contacts, Campaigns, Settings and Logout. Contacts opens Partners. The Board and List buttons switch between Pipeline and Deals and keep the tag, due and lost filters. Services, Stages, Deal fields, Automations, Tags, Lost reasons, Offers and ICP are in a second menu under Settings, next to Activity and a link to the help guide.

The search box in the bar finds partners, leads, deals and campaigns by name, company, email or phone number, and deals by their card title. Press `/` (when you are not typing in a field) or Ctrl+K (Cmd+K on a Mac) to go to it. Results appear as you type: move with the up and down arrows, open one with Enter, close the list with Escape. Enter in the box opens the results as a page. Every word you type must match, so "jane acme" finds Jane at Acme. Spaces and brackets in phone numbers don't matter, and 0412 345 678 finds +61 412 345 678. A number typed with its country code finds one saved without it only once you have typed all of it, and only if the phone field holds nothing else, such as a second number or an extension. If you search for two phone numbers at once, type each without spaces. Only the first 100 characters of a search count. Accents don't matter either: "zoe" finds Zoë. Lost and merged records and archived campaigns are included with a label, after the open ones.

- **Today** — what needs doing now, in four short lists: follow-ups that are due or overdue (deals and leads, oldest first), the top calls, open delegated tasks, and what agents logged since the start of yesterday. Each list says how many there are in all and links to the full list. Click an entry to open it. Done and Move work on a follow-up from the list (see Follow-ups below).
- **Partners** — companies and people. A partner's page starts with the contact details and open deals, then the box to log a note, call, email or meeting, the timeline, and the people at a company. Won and lost deals are under Closed deals. Intel, the readings an agent or you record, comes last; the links at the top go straight to it. To add a reading yourself, open Record a reading by hand.
- **Calls** — who to phone, with the offer to pitch and buttons for the outcome. On a phone, each deal is a card: call and log the outcome from it, or tap the card for the call view, where the outcome buttons stay at the bottom of the screen (unless the screen is very small or its text very large).
- **Pipeline** — the board. Drag a deal from one column to another, or open the arrow on its card and pick a stage. A card shows the deal or person, the company, the value, the service, and the next action with its date. Below that come its tags and any deal fields set to show on the card. Click a tag to list the deals that have it. To take a tag off, use its × on the deal's page or in the Deals list. A tag with a colour (set under Settings → Tags) shows in that colour, and hovering it shows its description. Under each stage name is the total value of the deals shown in that column. A deal with no value adds nothing and is counted beside the total, as in "$12,000 · 2 without a value". The row above the board searches by name, company, email or phone, and filters by tag, service, owner, open or lost, and due or overdue. The filters combine, stay in the address, and apply to the totals too. The board updates by itself within about 20 seconds when someone else, such as an agent, changes something. It waits while you drag, answer a question, have a menu open or have text on it selected. If that takes more than a minute, it says so, except during a question.
- **Deals** — the same deals as a list. Choose Open, Due or Lost, and narrow it by stage or tag. Lost shows every lost deal, whatever stage it was in.
- **A deal's page** — click a deal's name on the board, in the list or in search. Change its stage, card title, company, value and next step there, mark it Won or Lost, and log a note, call, email or meeting on its timeline. The company belongs to the contact, so changing it changes all of that contact's deals. Edit all fields opens the full form, and saving that takes you back to the page you came from. Saving changes only the fields you edited. If someone else, such as an agent, changed one of the same fields after you opened the page, nothing is saved: the page shows the newer value, keeps what you typed, and saving again replaces it.
- **Leads** — people you are still researching. Open a lead to add notes, or turn it into a deal when you want to pursue it.
- **Campaigns** — a planned push with one audience, one offer, and one opener. Deals and leads join a campaign when they have its tag (`campaign:` plus the slug). The list shows status, deadline, how much of the target is done, whether the pace is ahead or behind, and win/loss. Open a campaign to read the script, the counts, and the leads and deals. Start calls from there to phone the campaign. Notes about one lead stay on that lead. The period table can be grouped by week, month, or year. Hover a number to see what went into it. Weeks start on Monday, and the dates use the timezone chosen when the CRM was installed.
- **Activity** — what was logged on every record, newest first, with a link to each one. Show everything, or only what agents did, what you did, or what the system did. Most edits to a record's details are not logged, so they are not here.
- **Services** — what you sell. This page and the ones below list each record on a row. Edit opens that one record in its own form, which is also where you delete, archive or rename it.
- **Stages** — the columns on the board, and what each one does. Drag a row by its handle to change the order, or use the arrows. If the new order can't be saved, the row goes back and a message says so.
- **Deal fields** — your own details to record on deals, such as a room or a start date. Pick the type, which services it is for, whether it is required, and whether it shows on the pipeline card. One text field can be the card title, which names the deal on the board, the deals list and the partner page. A contact can then have several open deals for the same service, as long as their titles differ. Archiving a field hides it and keeps what was entered.
- **Offers** — the price and the short pitch you use on a call.
- **Automations** — optional. When a deal enters a stage, the CRM can create a task or a follow-on deal. A new install has none of these.
- **Tags** — every tag with its description, colour and how many leads and deals have it. The count includes active leads and deals, including won deals. Add a tag, change its description or colour, rename it, or delete it from every lead and deal. The page asks first and confirms “It is removed from” that number of deals, for example “removed from 3 deals.” Renaming a tag to one that already exists merges them: the page asks first, and a lead or deal that had both keeps one. A tag typed on a deal or lead that is not on the list yet is added with no description. The Tags box on the deal and lead forms suggests the tags on this list as you type. On an upgrade, tags already on leads and deals are added, and tags starting with `missing:` get yellow.
- **Lost reasons** — the list you pick from when a deal is lost. "Not now" can also notify your nurture tool, if you have set one up. Tick Disqualification when that reason should show as disqualified rather than lost. A new install includes a Disqualified reason with that tick on. "Lost stage (migrated)" is what the app records when an agent moves a deal to a Lost stage without a reason, or creates one there. It is not offered to you unless you tick Active on it.
- **ICP** — fit rules. Each matching rule adds the points you gave it. There is no pass mark. You, or your agent, decide. A rule can also award points when the company has a tag, or when the lead itself has a tag. Pick Company has tag or Lead or deal has tag, operator "has this tag", and the tag (for example google-ads). One rule per tag. A rule can also use a company metric (for example google-rating at least 4.5, or google-review-count up by 20 over 90 days). The readings live on the company page, each with the time it was captured. A person uses their company's readings.
- **Settings** — your password, your currency, and the keys an agent or an import uses. Amounts show in the currency you choose; changing it does not convert them. An offer keeps its own currency. Under Workspace, choose what a company is called here, such as Organisation or Family. That applies to everyone.

Leads, Deals and Partners show the total, 50 to a page. Click a column header to sort by it, and again to turn the order around. A search or filter applies when you press Enter or leave the box, and a tick or a choice from a list applies at once. If a change to a row is still being saved, the filter waits for it. On Leads, the filters are behind the Filters button, which says how many are on. Clear filters shows everything again, still sorted the same way.

A new install starts with seven stages: New, Contacted, Qualified, Nurture, Proposal, Won, and Lost. You can rename them, and every page then shows the new name, including older entries on a timeline. It does not start with your services, offers, or fit rules. You add those.

## Follow-ups

A deal or a lead can have a next step and a date. When that date is today or earlier, the record shows as due. Today lists due leads and deals. Once a day the CRM writes a note on the timeline for each due opportunity. Lost records are skipped. "Today" uses the timezone chosen when the CRM was installed.

On the Today page, Done completes a follow-up: it clears the next step and its date, and adds a "Follow-up done" note to the timeline with what the step was and when it was due. Pick a date and press Move to put the follow-up off; the step stays the same, and nothing is added to the timeline. If the step or its date was changed after you opened the page, nothing is saved and the page shows the newer one. The same goes for a deal or lead that was closed or merged in the meantime; after a merge, the message links to the record it was merged into. Done has no Undo: the note keeps the step and the date, so you can enter them again.

## Who did what

Each entry on a timeline says who made it:

- **You**, for something you did in the CRM.
- The name of an API key followed by "(agent)", for anything done with that key. The name stays after you delete the key. Give each agent or import its own key, so you can tell them apart.
- **System**, for what the CRM does by itself, such as the daily follow-up check or an automation. If someone's action set it off, the entry names them.

Entries from before this was added show no name. The label Update marks text the CRM wrote about a change, such as a stage move, whoever made it.

## Dates and times

Something from the last day shows as "2 hours ago". Older entries show the date, such as "27 Dec", with the year when it is not this year. Hover to see the full date and time, in the timezone chosen when the CRM was installed. A follow-up date or a deadline is a plain date and is the same in every timezone.

## The call list

Calls are ordered by a score out of 100. The points come from the deal value, where the contact came from, how complete the contact details are, and how recently the stage changed. The formula does not change on its own, and it does not decide who you should pursue.

Each call has an outcome button. The first three apply on one tap; Won and Lost ask first:

- **No answer** — leaves the deal where it is, so it comes back up in today's call list for a same-day retry.
- **Warm** — the contact is interested but not ready yet. Moves the deal into nurture.
- **Meeting Scheduled** — you have a meeting booked. Moves the deal to the Proposal stage.
- **Won** — the contact became a customer. Asks you to confirm, because it can notify another tool, then moves the deal to the Won stage.
- **Lost** — the contact is not interested. Asks for a lost reason, then takes the deal off the open board.

The list updates by itself, like the board, but not while you are in a note or have text in it selected. If a deal leaves the list while you have a note typed for it, the list waits and a line at the top says so: log or clear the note to go on. If it has just changed when you press an outcome, nothing is logged and a message asks you to press again.

## Messages and undo

After you save, move or delete something, a message at the top of the page says what was done and to which record. If something was not saved, the message says so, and a card you moved goes back to its column.

A form left open for more than eight hours can no longer be saved directly. When you save it, a page shows what you typed: press **Send again** to save it, or discard it. A password is never shown, so type that again.

After a move the message can offer **Undo**. It puts the deal back in its old stage and place, and replaces the timeline entries from the move with one line that says it was undone. Undo is not offered when the move notified another tool or ran an automation, because those can't be taken back. It stops working once the deal has been changed again, or after an hour.

Won and Lost ask first everywhere: the call list, the call page, the pipeline, the deal page and the partner page. Lost always needs one of your lost reasons.

## What an agent can do

If you connect an AI agent, it can search contacts, work the call list, log calls, update leads, and move deals. With a `write` key it can also delete records through the API. It cannot send email, or decide who is allowed to log in. There is no delete button in the web UI.

Turning a lead into a deal is still a decision. The CRM can show the fit score and the call score. It does not make the call.

## What this CRM does not do

It does not send or receive email. Log the conversation yourself, or let the agent log it.

It does not have its own phone app. Open the site in the phone's browser.

It is built for one person logged in, not a team with different permissions.

It does not draw charts. The board and the deals list are the view.

It does not connect to the rest of your software in general. You can optionally notify another tool in three cases: a deal enters nurture, a task is handed to someone, or a deal is won. Leave the address blank and nothing is sent. Invoice status does not come back into the CRM.

## If someone asks about their information

There is no button for a contact to download their own record. Search Partners and Leads, edit the page if something is wrong, and use the privacy page as the text you send them. Put your own email address on that page first.

## The other pages

- [Privacy policy](PRIVACY.md) — what is stored, and how someone asks about their record.
- [Scope](SCOPE.md) — the same boundaries, in a shorter list.
- [Data model](DATA_MODEL.md) — every database field.
- [The crm CLI](CLI.md) — connecting an agent or script.
- [Deploy](DEPLOY.md) and [New client instance](CLIENT_DEPLOY.md) — putting it on a server.
- [Offboarding](OFFBOARDING.md) — shutting an instance down.
