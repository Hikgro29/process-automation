"""Fill the game database with a believable history.

Usage: python -m simulator.backfill --reset [--days 90] [--players 13750]
       [--capacity 5000] [--seed 42] [--end-date 2026-12-18]

The game history is rebuilt, and with it what the Players module computes
from it (simulator.players_history): VIP levels, and the segments and
campaigns of the last 30 days. Partner data, the inbox, the automation log and
the settings stay as they are.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone

from simulator import config as cfg
from simulator import players_history
from simulator.cli import positive_int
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
    """Generate a history and write it; with reset=True it replaces the old one.

    The history is generated before the database is touched. Then one
    transaction empties the history tables, writes the new history and
    rebuilds the Players data from it, so a failure at any point leaves the
    database as it was.
    """
    apply_schema(conn)
    # A read in its own short transaction, so the write below starts a new one.
    with conn.transaction():
        players = conn.execute("SELECT count(*) FROM players").fetchone()[0]
    if players and not reset:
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
    with conn.transaction():
        if reset:
            reset_game_tables(conn)
        write_history(conn, history)
        players_history.run(conn, end_date, seed, days)
    return history


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Generate the game history")
    parser.add_argument(
        "--reset", action="store_true", help="replace the game history if it exists"
    )
    parser.add_argument("--days", type=positive_int, default=cfg.HISTORY_DAYS)
    parser.add_argument("--players", type=positive_int, default=cfg.TARGET_PLAYERS)
    parser.add_argument(
        "--capacity",
        type=positive_int,
        default=cfg.KINGDOM_CAPACITY,
        help="players per kingdom",
    )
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
            conn,
            end_date,
            args.days,
            args.players,
            args.seed,
            args.capacity,
            reset=args.reset,
        )
        players = players_history.summarize(conn)
    print(
        f"History {history.start_date} .. {history.end_date}: "
        f"{len(history.players)} players, {len(history.sessions)} sessions, "
        f"{len(history.payments)} payments, {len(history.ad_views)} ad views, "
        f"{len(history.events)} game events, {len(history.kingdoms)} kingdoms"
    )
    print(players_history.format_summary(players))


if __name__ == "__main__":
    main()
