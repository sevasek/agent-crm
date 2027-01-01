# Privacy policy

Replace `ops@example.com` with your own address before you give this page to anyone.

This CRM stores information about leads and contacts, and about the person who logs in.

## What is stored

- Name, email, phone number, and company.
- What they were interested in, which stage a deal is in, and notes.
- Research notes, which may include the web address where the information was found.
- A log of calls, notes, and status changes, with the time of each one.
- For the person who logs in: an email address and a password stored so it cannot be read back.

## Why

To keep track of who you have contacted, what they want, and what to do next.

## Who can see it

People with a login to this CRM, and any agent or automation you have given a key. [SECURITY.md](../SECURITY.md) describes how those keys work.

## How long it is kept

For as long as this CRM is in use. [Offboarding](OFFBOARDING.md) is how the database is exported or deleted when an instance is shut down.

## If this CRM has information about you

Write to the operator at `ops@example.com`. You can ask to see your record, correct it, or have it deleted.

There is no button in the app for that. The operator does it by hand:

1. Search under Partners and under Leads.
2. To correct something, edit that page.
3. To delete one person's record, take a backup, then delete it through the API as described in [Data model](DATA_MODEL.md) under Deleting records. Use `cascade=true` when the record has history. [Offboarding](OFFBOARDING.md) is how an instance is exported or shut down.

## Questions

`ops@example.com`
