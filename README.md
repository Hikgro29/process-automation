# Clockwork Kingdoms — automation portfolio

> Work in progress. This is a **demo on simulated data**: Clockwork Kingdoms is a fictional
> mobile strategy game, and every player, creator, payment and message here is made up.

The repository shows business-process automations around a mobile game studio:
creator (partner) intake, player segmentation and win-back, support triage, daily
reporting and server capacity. It is built with n8n, PostgreSQL, Chatwoot,
Google Sheets, Telegram and the Claude API.

## What works so far

- PostgreSQL and n8n run in Docker.
- A simulator fills the game database with a believable 90-day history: about
  13,750 players in three kingdoms, sessions, in-app purchases, rewarded ads and
  game events.
- **Partners module.** Creator applications from a website form, a Telegram bot,
  Discord and email land in one Google Sheet CRM: duplicates merged, every creator
  scored by the team's own rules and given a manager. Managers get Telegram alerts,
  reminders and a morning digest; failed steps are retried and the admin is alerted.
  With a Claude API key, Claude reads free-text applications. How it works:
  [docs/partners.md](docs/partners.md).
- The n8n workflows live in git as JSON files in `workflows/` and are deployed with
  one command.

## Run it locally

You need Docker, Python 3.11 or newer, and `make`. The Partners module also needs
outside accounts ([how to set them up](docs/partners.md#before-the-first-run)):

- **Google: a service account and one spreadsheet.** Required. The spreadsheet is the
  CRM the team works in: n8n reads the scoring rules and the managers from it and
  writes a row per creator.
- **Telegram: a bot and a group.** Required. Creators write to the bot; the team's
  notifications and the admin's alerts go to the group.
- **A Claude API key.** Optional. Claude reads free-text applications. Without a key,
  simple rules parse them and flag them for manual review. A prepaid key without
  auto-reload keeps the cost capped.

1. `cp .env.example .env`, then fill it in. `N8N_ENCRYPTION_KEY`, `N8N_DB_PASSWORD`
   and `PARTNER_INTAKE_TOKEN` need long random strings, for example from
   `openssl rand -hex 32`. Set `N8N_ENCRYPTION_KEY` before the first `make up`:
   n8n encrypts its credentials with it. The Google, Telegram and Claude values are
   needed from step 8 on.
2. `make up` starts PostgreSQL (port 5433) and n8n (http://localhost:5678), both
   reachable from this computer only.
   - `make tunnel` is only for the Telegram bot and needs step 3 first. It opens the
     webhook addresses (`/webhook/...`) to the internet through a temporary
     Cloudflare tunnel, writes the new address into `.env` and restarts n8n.
     Everything else stays closed. `make down` stops it all.
3. `make venv` creates the Python environment.
4. `make migrate` brings the database up to date: the tables, the SQL functions and
   the database role n8n works under.
5. `make backfill` generates the game history.
   Running it again rebuilds only the game history: partner data and automation logs are kept.
6. `make partners-history` adds 90 days of creator applications, processed by the
   same SQL functions as live ones. It runs only while there are no partners yet.
7. `make partners-csv` writes `build/partners/applications.csv`. Load it and the two
   templates from `sheets/partners/` into the spreadsheet
   ([steps](docs/partners.md#before-the-first-run)).
8. `make n8n-setup` writes the settings and credentials from `.env` into the database
   and n8n; run it again after you change those values. `make n8n-deploy` loads the
   workflows from `workflows/` into n8n and publishes them.
9. Run the demos, for example `make demo-partner-multichannel`
   ([what each one shows](docs/partners.md#run-the-demos)).

More commands:

- `make stats` prints a summary of the game database.
- `make test` runs the tests (PostgreSQL must be running).
- `make n8n-export` writes changes made in the n8n editor back into `workflows/`.
- To look at the workflows and their runs, open http://localhost:5678 and create the
  owner account (any email: n8n sends none). The `make` commands work without it.
