"""Fill the game database with a believable history.

Usage: python -m simulator.backfill --reset [--days 90] [--players 13750] [--seed 42] [--end-date 2026-12-18]
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone

from simulator import config as cfg
from simulator.db import apply_schema, connect, reset_game_tables, write_history
from simulator.model import History, generate_history


def run(
    conn,
    end_date: date,
    days: int = cfg.HISTORY_DAYS,
    target_players: int = cfg.TARGET_PLAYERS,
    seed: int = 42,
    capacity: int = cfg.KINGDOM_CAPACITY,
    reset: bool = False,
) -> History:
    apply_schema(conn)
    if reset:
        reset_game_tables(conn)
    elif conn.execute("SELECT count(*) FROM players").fetchone()[0] > 0:
        raise RuntimeError(
            "The database already has players. Run with --reset to rebuild the history."
        )
    history = generate_history(
        end_date=end_date,
        days=days,
        target_players=target_players,
        seed=seed,
        capacity=capacity,
    )
    write_history(conn, history)
    return history


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Generate the game history")
    parser.add_argument(
        "--reset", action="store_true", help="wipe the game tables first"
    )
    parser.add_argument("--days", type=int, default=cfg.HISTORY_DAYS)
    parser.add_argument("--players", type=int, default=cfg.TARGET_PLAYERS)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--end-date",
        help="last day of the history, YYYY-MM-DD (default: yesterday, UTC)",
    )
    args = parser.parse_args(argv)
    end_date = (
        date.fromisoformat(args.end_date)
        if args.end_date
        else datetime.now(timezone.utc).date() - timedelta(days=1)
    )
    with connect() as conn:
        history = run(
            conn, end_date, args.days, args.players, args.seed, reset=args.reset
        )
    print(
        f"History {history.start_date} .. {history.end_date}: "
        f"{len(history.players)} players, {len(history.sessions)} sessions, "
        f"{len(history.payments)} payments, {len(history.ad_views)} ad views, "
        f"{len(history.events)} game events, {len(history.kingdoms)} kingdoms"
    )


if __name__ == "__main__":
    main()
