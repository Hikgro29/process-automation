.PHONY: up down venv test migrate backfill partners-history partners-csv stats psql

up: ; docker compose up -d
down: ; docker compose down
venv: ; python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt
test: ; .venv/bin/pytest -q
migrate: ; .venv/bin/python -m simulator.migrate
backfill: ; .venv/bin/python -m simulator.backfill --reset
partners-history: ; .venv/bin/python -m simulator.partner_history
partners-csv: ; .venv/bin/python -m simulator.partner_history --csv build/partners/applications.csv
stats: ; .venv/bin/python -m simulator.stats
psql: ; docker compose exec postgres psql -U game -d game
