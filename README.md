# Clockwork Kingdoms — automation portfolio

**English** · [Русский](README.ru.md)

> This is a **demo on simulated data**: Clockwork Kingdoms is a fictional mobile strategy game, and
> every player, creator, payment and message here is made up.

Business-process automations for a small mobile game studio. Two modules work end to end:
**Partners** brings creator applications from four channels into one CRM, and **Players** sorts
players into segments, runs win-back campaigns with a control group and rewards loyalty with VIP
levels. Each module has demos that check themselves and print PASS or FAIL, and both have run with
real Telegram messages and Google Sheets. Built with n8n, PostgreSQL, Google Sheets, Telegram, the
Claude API, Python (the game simulator and the tests) and Docker.

![A creator applies through the website form, then writes on Discord and by email, both simulated: one row in the CRM sheet, an instant Telegram message to the manager and "wrote again" notes](docs/img/partners-demo.gif)

<sub>A real run of `make demo-partner-multichannel`: one creator writes through the website form, then on
Discord and by email (both played by the simulator) and stays one partner in the CRM. The manager
gets a Telegram message at once and a "wrote again" note each time.</sub>

<p align="center">
  <a href="docs/players.md#a-night-and-a-morning-step-by-step"><img src="docs/img/readme-telegram.png" alt="Telegram: a task about a whale at risk and a New VIP message for the VIP manager" width="32%"></a>
  <a href="docs/players.md#a-night-and-a-morning-step-by-step"><img src="docs/img/readme-vip-tab.png" alt="Google Sheets: the VIP players tab" width="32%"></a>
  <a href="docs/players.md#in-the-n8n-editor"><img src="docs/img/readme-n8n.png" alt="n8n: part of the Players · Campaigns workflow" width="32%"></a>
</p>
<p align="center"><sub>The Players module: a whale task and a New VIP message in Telegram · the VIP players tab · the Campaigns workflow in n8n</sub></p>

**Contents:** [What it automates](#what-it-automates) · [The modules](#the-modules) ·
[How it fits together](#how-it-fits-together) · [Reliability](#reliability) ·
[Run it locally](#run-it-locally) · [Designed, not built](#designed-not-built) ·
[What a larger studio would use](#what-a-larger-studio-would-use) ·
[Repository layout](#repository-layout) · [What I would improve next](#what-i-would-improve-next)

## What it automates

| Automation | Module | What runs | Demo |
|---|---|---|---|
| Lead management | Partners | Applications from a website form, a Telegram bot, Discord and email land in one CRM sheet. | `make demo-partner-multichannel`, `make demo-partner-stream` |
| Deduplication | Partners | Three messages of one creator, through three channels, merge into one CRM row. | `make demo-partner-multichannel` |
| Lead scoring | Partners | The team's rules in a sheet score each creator: hot, warm or cold. | `make demo-partner-stream` |
| Lead routing | Partners | Each creator gets a manager by language and workload; hot ones are announced at once. | `make demo-partner-stream` |
| Customer segmentation | Players | Every night each player gets a stage, from new to churned, and a value. | `make demo-night-and-morning` |
| RFM analysis | Players | Every payer gets recency, frequency and money scores from 1 to 5, and a group. | `make demo-night-and-morning` |
| Churn prediction | Players | Churn risk compares each player's recent play with their own usual play. | `make demo-whale-leaving` |
| Reactivation | Players | Comeback gift and favourite pack pushes at 10:00 in each player's time zone, with a 10% control group. | `make demo-night-and-morning` |
| Loyalty | Players | A payment may raise the player's VIP level, with a reward; the top level gets a VIP manager. | `make demo-vip-level-up` |

Four more automations are [designed, not built](#designed-not-built).

## The modules

### Partners

Creators (bloggers and streamers) apply for partnerships through four channels. Applications get
lost, one creator writes three times, and nobody counts what a partner brings.

- Each application is saved first, then becomes one row per creator in a Google Sheet CRM.
  Duplicates merge by channel link, then nickname, then contact.
- The team's rules score creators hot, warm or cold; a manager is picked by language and workload.
- A new hot creator reaches their manager in Telegram at once, warm and cold ones in the morning
  digest. Hourly checks send reminders and escalations.
- With a Claude API key, Claude reads free-text applications; SQL rules still score them.
- Every night each row shows how many players used the partner's code and what they paid.

8 n8n workflows. [How it works](docs/partners.md#how-it-works) ·
[Screenshots](docs/partners.md#in-the-n8n-editor) · [Demos](docs/partners.md#run-the-demos):
`make demo-partner-multichannel`, `make demo-partner-stream`, `make demo-partner-outage`,
`make demo-partner-ai-check` (with a Claude API key).

### Players

Every player gets the same messages, the studio learns too late that a player is leaving, and nobody
brings back those who left. The most valuable players get no personal attention.

- Every night each player gets a stage, a value and a churn risk; payers also get RFM scores.
- Win-back campaigns, the comeback gift and the favourite pack, go out at 10:00 in each player's
  time zone.
- A control group, 10% of the chosen players, gets no push, so each campaign's effect is measured.
  The players' responses are simulated: this shows the method, not a real effect.
- A whale (a player who pays a lot) at high churn risk gets no push; the VIP manager gets a task.
- A payment may lift a player to a new VIP level and its reward; the top level gets the VIP manager.

5 n8n workflows, no AI. [How it works](docs/players.md#how-it-works) ·
[Screenshots](docs/players.md#in-the-n8n-editor) · [Demos](docs/players.md#run-the-demos):
`make demo-night-and-morning`, `make demo-whale-leaving`, `make demo-vip-level-up`.

## How it fits together

```mermaid
flowchart LR
  F[Website form] --> N8N[n8n workflows]
  T[Telegram bot, private chats] --> N8N
  D[Discord, simulated] --> N8N
  E[Email, simulated] --> N8N
  GAME[Game simulator: history, make live, the demos] -->|sessions, payments| DB[(PostgreSQL: game data and SQL rules)]
  GAME -->|a payment, by webhook| N8N
  N8N -->|calls the SQL rules| DB
  SH[Google Sheets: CRM, settings, VIP list, results] -->|rules, texts, edits| N8N
  N8N -->|CRM rows, VIP list, results| SH
  N8N -->|notifications, tasks| TEAM[Telegram: team group]
  N8N -->|alerts| ADMIN[Telegram: admin]
  N8N -->|free text| AI[Claude: extract fields]
```

The design rule: the database computes, n8n connects. The logic lives in SQL functions covered by
pytest tests; n8n calls them, moves the data and sends the messages. The workflows live in git as
JSON: `make n8n-deploy` loads them into n8n, and `make n8n-export` brings editor changes back.

## Reliability

- **Save first.** Every application and payment is in the database before any processing.
- **Safe retries.** Database, Google Sheets and Telegram steps make up to 3 tries; a failed
  application gets up to 10 attempts. The same application message sent twice is stored once, and a
  payment reported twice changes nothing.
- **One alert per failure,** not one per retry: the admin gets the step, the reason and a link to
  the run in Telegram. `make demo-partner-outage` shows it.
- **A nightly check.** At 03:30 it finds the VIP levels a lost webhook missed and raises them.
- **Stale data pauses the campaigns.** After 36 hours without a game session, the admin is alerted.

## Run it locally

You need Docker, Python 3.11 or newer, and `make`. The Partners and Players modules
also need outside accounts (how to set them up:
[Partners](docs/partners.md#before-the-first-run),
[Players](docs/players.md#before-the-first-run)):

- **Google: a service account and two spreadsheets.** Required. The Partners
  spreadsheet is the CRM the team works in: n8n reads the scoring rules and the
  managers from it and writes a row per creator. The Players spreadsheet holds the
  campaign settings and texts, the VIP levels, the VIP manager's list and the
  campaign results.
- **Telegram: a bot and a group.** Required. Creators write to the bot; the team's
  notifications and the admin's alerts go to the group.
- **A Claude API key.** Optional. Claude reads free-text applications. Without a key,
  simple rules parse them and flag them for manual review. A prepaid key without
  auto-reload keeps the cost capped.

1. `cp .env.example .env`, then fill it in. `N8N_ENCRYPTION_KEY`, `N8N_DB_PASSWORD`,
   `PARTNER_INTAKE_TOKEN` and `GAME_WEBHOOK_TOKEN` need long random strings, for
   example from `openssl rand -hex 32`. Set `N8N_ENCRYPTION_KEY` before the first
   `make up`: n8n encrypts its credentials with it. The Google, Telegram and Claude
   values come later: steps 7 to 9 say where to get them, and `make n8n-setup`
   (step 11) reads them.
2. `make up` starts PostgreSQL (port 5433) and n8n (http://localhost:5678), both
   reachable from this computer only.
3. `make venv` creates the Python environment.
4. `make migrate` brings the database up to date: the tables, the SQL functions and
   the database role n8n works under.
5. `make backfill` generates the game history and rebuilds what the Players module
   computes from it: VIP levels, 30 days of segments and campaigns, and the measured
   campaign weeks. Running it again rebuilds both and replaces the VIP manager's
   contacts and notes; partner data and automation logs are kept.
6. `make partners-history` adds 90 days of creator applications, processed by the
   same SQL functions as live ones. It runs only while there are no partners yet.
7. `make partners-csv` writes `build/partners/applications.csv`. Create the Partners
   spreadsheet, load that file and the two templates from `sheets/partners/` into it,
   save the Google service account key in `secrets/`, and put the spreadsheet's id
   into `.env` ([steps](docs/partners.md#before-the-first-run)).
8. Create the Players spreadsheet, load the five templates from `sheets/players/`
   into its tabs, share it with the same service account, and put its id and the gid
   of its `VIP players` tab into `.env` as `PLAYERS_SHEET_ID` and `PLAYERS_VIP_GID`
   ([steps](docs/players.md#before-the-first-run)).
9. Telegram: put the bot's token into `.env`, add the bot to the team group and run
   `make telegram-chat-id`. It lists the chats that wrote to the bot; put the group's
   id into `.env`. Do this before the first deploy: Telegram hands the chats out this
   way only while the bot has no webhook
   ([steps](docs/partners.md#before-the-first-run)).
10. `make tunnel`, only if you want the Telegram bot to receive messages. Telegram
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
11. `make n8n-setup` writes the settings and credentials from `.env` into the
    database and n8n; run it again after you change those values. Check its
    `Credentials:` line: it must name all six (Game database, Partner intake token,
    Game webhook token, Studio bot, Google service account, Claude API key). Without
    the Google key file the Google credential is skipped silently. The next line says
    `AI extraction: on.` with a Claude key and `AI extraction: off (...)` without
    one. Then `make n8n-deploy` loads the workflows from `workflows/` into n8n and
    publishes them. Its last line says whether Telegram sends the bot's messages to
    the tunnel.
12. Run the demos, for example `make demo-partner-multichannel` or
    `make demo-whale-leaving` (what each one shows:
    [Partners](docs/partners.md#run-the-demos),
    [Players](docs/players.md#run-the-demos)).

More commands:

- `make stats` prints a summary of the game database.
- `make test` runs the tests (PostgreSQL must be running).
- `make n8n-export` writes changes made in the n8n editor back into `workflows/`.
- `make live` plays the game in real time, 20 times faster, until Ctrl+C: players
  play and pay, and every payment is reported to n8n
  ([live mode](docs/players.md#live-mode)).
- `make demo-night-and-morning`, `make demo-whale-leaving` and
  `make demo-vip-level-up` show the Players module and check themselves
  ([what each one checks](docs/players.md#the-demos)).
- To look at the workflows and their runs, open http://localhost:5678 and create the
  owner account (any email: n8n sends none). The `make` commands work without it.

## Designed, not built

These automations are designed for the same studio in the same way, but are not built here.

- **Player support.** A ticket from the in-game chat or a support bot lands in Chatwoot. n8n looks
  the player up in the database, and Claude sorts the ticket by topic, urgency and language and
  drafts a reply. Then:
  - a payment that went through without its crystals is credited and answered automatically;
  - a refund request for an App Store purchase gets instructions, since Apple refunds it; one for
    Google Play goes to a person;
  - other tickets go to the team that speaks the player's language, to the agent with the fewest
    open tickets, due in 1 hour for VIPs and payments and in 24 hours for the rest;
  - five or more bug reports about one app version within an hour raise one alert.
- **Store reviews.** Every hour a 1–2 star review becomes a support ticket with a draft public
  reply, which a person publishes. A clear rise in bad reviews of a new version raises an alert.
- **Morning report.** At 09:00 the studio head gets 6–7 key numbers of yesterday in Telegram,
  against the same day last week, and a "needs attention" line: revenue down 20% or more, tickets up
  50% or more, a kingdom 80% full, overdue tickets. Incomplete data is flagged, not shown as zeros.
- **Kingdom capacity.** A kingdom is a game server for 5,000 players. Every hour n8n forecasts when
  the open one fills up: at 80% the team is warned, at 90% the database prepares the next kingdom,
  at 100% new players go there.

## What a larger studio would use

A larger studio would use these services, and n8n would pass data to them:

- **Helpshift or Zendesk** for player support, instead of Chatwoot.
- **Braze or OneSignal** for push and in-game messages.
- **Amplitude** for product analytics.

## Repository layout

- `db/` — the game schema, the migrations and the SQL functions that hold the rules.
- `simulator/` — the fictional game in Python: its history, live mode and the demos.
- `workflows/` — the n8n workflows as JSON files.
- `sheets/` — CSV templates for the tabs of the two Google Sheets.
- `ops/` — n8n setup, deploy and export, and the tunnel for the Telegram bot.
- `tests/` — pytest tests of the SQL rules, the workflows, the simulator and the docs.
- `docs/` — a page for each module, with screenshots.
- `proxy/` — the Caddy proxy that lets only webhooks through the tunnel.
- `docker-compose.yml` — PostgreSQL and n8n; the proxy and the tunnel start with `make tunnel`.
- `Makefile` — all project commands.

## What I would improve next

- **Real pushes.** A push is a row in the database; a real game would hand it to a push service.
- **A fixed address for the bot.** Messages sent while the quick tunnel is down are lost; a named
  Cloudflare tunnel keeps one address, and Telegram delivers the waiting messages.
- **An outside uptime check.** While PostgreSQL is down, no alert goes out.
- **An alert for a missed run.** Without the nightly run, the campaigns wait all day unnoticed.
