from datetime import date

from simulator.backfill import run
from simulator.stats import collect_stats, format_stats


def test_stats_summarise_the_world(conn):
    history = run(
        conn,
        end_date=date(2026, 12, 18),
        days=20,
        target_players=600,
        seed=1,
        capacity=250,
    )
    stats = collect_stats(conn)
    assert stats["players_total"] == len(history.players)
    assert [k["id"] for k in stats["kingdoms"]] == [1, 2, 3]
    assert stats["kingdoms"][0]["fill_pct"] == 100.0
    assert stats["retention_pct"]["d1"] is not None
    assert stats["retention_pct"]["d30"] is None  # the history is only 20 days long
    assert stats["revenue_net"] <= stats["revenue_gross"]
    assert len(stats["dau_last_7"]) == 7
    text = format_stats(stats)
    assert "Clockwork Kingdoms" in text
    assert "Kingdom 3" in text
