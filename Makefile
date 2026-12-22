.PHONY: up down tunnel venv test migrate backfill partners-history partners-csv stats psql n8n-setup n8n-deploy n8n-export telegram-chat-id demo-partner-send demo-partner-multichannel demo-partner-stream demo-partner-digest demo-partner-outage demo-partner-ai-check live demo-night-and-morning demo-whale-leaving demo-vip-level-up

up: ; docker compose up -d
down: ; docker compose --profile tunnel down
tunnel: ; .venv/bin/python -m ops.tunnel sync
venv: ; python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt
test: ; .venv/bin/pytest -q
migrate: ; .venv/bin/python -m simulator.migrate
backfill: ; .venv/bin/python -m simulator.backfill --reset
live: ; .venv/bin/python -m simulator.live $(if $(SPEED),--speed $(SPEED))
partners-history: ; .venv/bin/python -m simulator.partner_history
partners-csv: ; .venv/bin/python -m simulator.partner_history --csv build/partners/applications.csv
stats: ; .venv/bin/python -m simulator.stats
psql: ; docker compose exec postgres psql -U game -d game
n8n-setup: ; .venv/bin/python -m ops.n8n setup
n8n-deploy: ; .venv/bin/python -m ops.n8n deploy
n8n-export: ; .venv/bin/python -m ops.n8n export
telegram-chat-id: ; .venv/bin/python -m ops.n8n telegram-chat-id
CHANNEL ?= form
demo-partner-send: ; .venv/bin/python -m simulator.demo partner-send --channel $(CHANNEL) $(if $(SEED),--seed $(SEED))
demo-partner-multichannel: ; .venv/bin/python -m simulator.demo partner-multichannel
demo-partner-stream: ; .venv/bin/python -m simulator.demo partner-stream
demo-partner-digest: ; .venv/bin/python -m simulator.demo partner-digest-now
demo-partner-outage: ; .venv/bin/python -m simulator.demo partner-outage
demo-partner-ai-check: ; .venv/bin/python -m simulator.demo partner-ai-check
demo-night-and-morning: ; .venv/bin/python -m simulator.demo players-night-and-morning
demo-whale-leaving: ; .venv/bin/python -m simulator.demo players-whale-leaving
demo-vip-level-up: ; .venv/bin/python -m simulator.demo players-vip-level-up
