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
   n8n encrypts its credentials with it. The Google, Telegram and Claude values come
   later: steps 7 and 8 say where to get them, and `make n8n-setup` (step 10) reads
   them.
2. `make up` starts PostgreSQL (port 5433) and n8n (http://localhost:5678), both
   reachable from this computer only.
3. `make venv` creates the Python environment.
4. `make migrate` brings the database up to date: the tables, the SQL functions and
   the database role n8n works under.
5. `make backfill` generates the game history.
   Running it again rebuilds only the game history: partner data and automation logs are kept.
6. `make partners-history` adds 90 days of creator applications, processed by the
   same SQL functions as live ones. It runs only while there are no partners yet.
7. `make partners-csv` writes `build/partners/applications.csv`. Create the
   spreadsheet, load that file and the two templates from `sheets/partners/` into it,
   save the Google service account key in `secrets/`, and put the spreadsheet's id
   into `.env` ([steps](docs/partners.md#before-the-first-run)).
8. Telegram: put the bot's token into `.env`, add the bot to the team group and run
   `make telegram-chat-id`. It lists the chats that wrote to the bot; put the group's
   id into `.env`. Do this before the first deploy: Telegram hands the chats out this
   way only while the bot has no webhook
   ([steps](docs/partners.md#before-the-first-run)).
9. `make tunnel`, only if you want the Telegram bot to receive messages. Telegram
   delivers messages only to a public HTTPS address, and the tunnel gives n8n one.
   It is a temporary Cloudflare quick tunnel: no Cloudflare account is needed. The
   command needs steps 2 and 3 done first. It writes the new address into `.env` and
   restarts n8n. Only the webhook addresses (`/webhook/...`) are opened to the
   internet; everything else stays closed. Run it before `make n8n-deploy`, so that
   the bot's webhook is registered at the public address. If the bot stops getting
   messages, run `make tunnel` and `make n8n-deploy` again: a quick tunnel can die
   after a long network break, and `make tunnel` then starts a new one
   ([why](docs/partners.md#known-limits)). `make down` stops everything, the tunnel
   included.
10. `make n8n-setup` writes the settings and credentials from `.env` into the
    database and n8n; run it again after you change those values. Check its
    `Credentials:` line: it must name all five (Game database, Partner intake token,
    Studio bot, Google service account, Claude API key). Without the Google key file
    the Google credential is skipped silently. The next line says
    `AI extraction: on.` with a Claude key and `AI extraction: off (...)` without
    one. Then `make n8n-deploy` loads the workflows from `workflows/` into n8n and
    publishes them. Its last line says whether Telegram sends the bot's messages to
    the tunnel.
11. Run the demos, for example `make demo-partner-multichannel`
    ([what each one shows](docs/partners.md#run-the-demos)).

More commands:

- `make stats` prints a summary of the game database.
- `make test` runs the tests (PostgreSQL must be running).
- `make n8n-export` writes changes made in the n8n editor back into `workflows/`.
- To look at the workflows and their runs, open http://localhost:5678 and create the
  owner account (any email: n8n sends none). The `make` commands work without it.
