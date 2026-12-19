"""A short summary of the game database: does the history look real?

Usage: python -m simulator.stats
"""

from __future__ import annotations

from simulator import config as cfg
from simulator.db import connect

KINGDOMS_SQL = """
SELECT k.id, k.name, k.status, k.capacity, count(p.id) AS players
FROM kingdoms k
LEFT JOIN players p ON p.kingdom_id = k.id
GROUP BY k.id
ORDER BY k.id
"""

RETENTION_SQL = """
WITH last_day AS (SELECT max(started_at)::date AS d FROM sessions),
cohort AS (
    SELECT p.id, p.registered_at::date AS reg
    FROM players p, last_day
    WHERE p.registered_at::date + %(n)s::int <= last_day.d
)
SELECT count(*) AS cohort,
       count(*) FILTER (WHERE EXISTS (
           SELECT 1 FROM sessions s
           WHERE s.player_id = cohort.id AND s.started_at::date = cohort.reg + %(n)s::int
       )) AS returned
FROM cohort
"""


def retention(conn, n: int) -> float | None:
    cohort, returned = conn.execute(RETENTION_SQL, {"n": n}).fetchone()
    return round(100.0 * returned / cohort, 1) if cohort else None


def collect_stats(conn) -> dict:
    kingdoms = [
        {
            "id": row[0],
            "name": row[1],
            "status": row[2],
            "capacity": row[3],
            "players": row[4],
            "fill_pct": round(100.0 * row[4] / row[3], 1),
        }
        for row in conn.execute(KINGDOMS_SQL).fetchall()
    ]
    players_total = conn.execute("SELECT count(*) FROM players").fetchone()[0]
    payers = conn.execute(
        "SELECT count(DISTINCT player_id) FROM payments WHERE status = 'success'"
    ).fetchone()[0]
    gross, net = conn.execute(
        "SELECT coalesce(sum(amount_gross), 0), coalesce(sum(amount_net), 0) "
        "FROM payments WHERE status = 'success'"
    ).fetchone()
    ad_revenue = conn.execute(
        "SELECT coalesce(sum(revenue), 0) FROM ad_views"
    ).fetchone()[0]
    dau = conn.execute(
        "SELECT started_at::date AS day, count(DISTINCT player_id) "
        "FROM sessions GROUP BY 1 ORDER BY 1 DESC LIMIT 7"
    ).fetchall()
    return {
        "game": cfg.GAME_NAME,
        "kingdoms": kingdoms,
        "players_total": players_total,
        "payers": payers,
        "payer_share_pct": round(100.0 * payers / players_total, 1)
        if players_total
        else 0.0,
        "retention_pct": {
            "d1": retention(conn, 1),
            "d7": retention(conn, 7),
            "d30": retention(conn, 30),
        },
        "revenue_gross": gross,
        "revenue_net": net,
        "ad_revenue": ad_revenue,
        "dau_last_7": [(day.isoformat(), players) for day, players in reversed(dau)],
    }


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value}%"


def format_stats(stats: dict) -> str:
    lines = [f"{stats['game']} — database summary", "", "Kingdoms:"]
    for k in stats["kingdoms"]:
        lines.append(
            f"  {k['name']}: {k['players']} / {k['capacity']} players ({k['fill_pct']}%), {k['status']}"
        )
    r = stats["retention_pct"]
    lines += [
        "",
        f"Players: {stats['players_total']}, paying: {stats['payers']} ({stats['payer_share_pct']}%)",
        f"Retention: day 1 {_pct(r['d1'])}, day 7 {_pct(r['d7'])}, day 30 {_pct(r['d30'])}",
        f"In-app revenue: ${stats['revenue_gross']} gross, ${stats['revenue_net']} after store fees",
        f"Ad revenue: ${stats['ad_revenue']}",
        "Daily active players, last 7 days: "
        + ", ".join(f"{day[5:]} {players}" for day, players in stats["dau_last_7"]),
    ]
    return "\n".join(lines)


def main() -> None:
    with connect() as conn:
        print(format_stats(collect_stats(conn)))


if __name__ == "__main__":
    main()
