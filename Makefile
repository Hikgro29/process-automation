.PHONY: up down venv test backfill stats psql

up: ; docker compose up -d
down: ; docker compose down
venv: ; python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt
test: ; .venv/bin/pytest -q
backfill: ; .venv/bin/python -m simulator.backfill --reset
stats: ; .venv/bin/python -m simulator.stats
psql: ; docker compose exec postgres psql -U game -d game
