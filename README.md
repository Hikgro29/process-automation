# Clockwork Kingdoms — automation portfolio

> Work in progress. This is a demo on **simulated data**: Clockwork Kingdoms is a fictional
> mobile strategy game, and every player, payment and message here is made up.

The repository shows business-process automations around a mobile game studio:
creator (partner) intake, player segmentation and win-back, support triage, daily
reporting and server capacity. It is built with n8n, PostgreSQL, Chatwoot,
Google Sheets, Telegram and the Claude API.

## What works so far

- PostgreSQL and n8n run in Docker.
- A simulator fills the game database with a believable 90-day history: about
  13,750 players in three kingdoms, sessions, in-app purchases, rewarded ads and
  game events.

## Run it locally

You need Docker, Python 3.11 or newer, and `make`.

1. `cp .env.example .env`, then put a long random string into `N8N_ENCRYPTION_KEY`.
2. `make up` starts PostgreSQL (port 5433) and n8n (http://localhost:5678).
3. `make venv` creates the Python environment.
4. `make backfill` generates the history.
   Running it again rebuilds only the game history: partner data and automation logs are kept.
5. `make stats` prints a summary.
6. `make test` runs the tests (PostgreSQL must be running).
