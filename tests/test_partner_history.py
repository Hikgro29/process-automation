"""The partner history: applications and the team's work through the module SQL."""

import csv
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

import pytest

from simulator import config as cfg
from simulator.partner_history import (
    APPLICATIONS_HEADERS,
    EXISTING_PARTNERS,
    SHEETS_DIR,
    export_csv,
    generate_applications,
    load_sheet_rows,
    main,
    run,
)

END = date(2026, 12, 18)
SMALL = dict(end_date=END, days=10, seed=7)
START = datetime(2026, 12, 9, tzinfo=timezone.utc)  # the first day of SMALL
FINISH = datetime(2026, 12, 19, tzinfo=timezone.utc)  # the moment SMALL ends


def rows(conn, query: str, *params) -> list[tuple]:
    return conn.execute(query, params).fetchall()


def test_applications_come_every_day_and_some_creators_write_again():
    applications = generate_applications(END, days=10, seed=7)
    assert applications == generate_applications(END, days=10, seed=7)
    received = [a.received_at for a in applications]
    assert received == sorted(received)
    per_day = Counter(moment.date() for moment in received)
    assert sorted(per_day) == [END - timedelta(days=n) for n in range(9, -1, -1)]
    assert all(5 <= count <= 10 for count in per_day.values())
    by_creator = defaultdict(list)
    for application in applications:
        by_creator[application.creator.nickname].append(application)
    repeats = [pair for pair in by_creator.values() if len(pair) > 1]
    assert repeats and all(len(pair) == 2 for pair in repeats)
    for first, again in repeats:
        assert again.channel != first.channel
        assert first.has_link and again.has_link  # the same link merges them
        assert 1 <= (again.received_at.date() - first.received_at.date()).days <= 10
    existing = {creator.nickname for creator in EXISTING_PARTNERS}
    assert existing.isdisjoint(by_creator)


def test_existing_partners_come_from_their_codes():
    assert [creator.nickname for creator in EXISTING_PARTNERS[:4]] == [
        "IronWolf",
        "GearQueen",
        "BaronPlays",
        "KnightMD",
    ]
    for creator, code in zip(EXISTING_PARTNERS, cfg.PARTNER_CODES):
        assert creator.nickname.upper() == code
        assert creator.email == f"{code.lower()}@example.com"


def test_every_application_goes_through_the_module(conn):
    summary = run(conn, **SMALL)
    inbox = rows(
        conn,
        "SELECT status, partner_id IS NOT NULL, extracted IS NOT NULL, count(*) "
        "FROM partner_inbox GROUP BY 1, 2, 3",
    )
    assert inbox == [("processed", True, True, summary["applications"] + 12)]
    repeats = rows(
        conn,
        "SELECT p.applications_count, cardinality(p.channels) FROM partner_inbox i "
        "JOIN partners p ON p.id = i.partner_id WHERE i.is_repeat",
    )
    assert len(repeats) == summary["repeats"] > 0
    assert set(repeats) == {(2, 2)}  # merged with the first application
    assert summary["partners"] == 12 + summary["applications"] - summary["repeats"]
    assert rows(
        conn,
        "SELECT count(*) FROM partners "
        "WHERE manager IS NULL OR category IS NULL OR score IS NULL",
    ) == [(0,)]
    team = {row["Name"] for row in load_sheet_rows(SHEETS_DIR / "managers.csv")}
    assert set(summary["managers"]) <= team


def test_existing_partners_are_agreed_with_their_codes(conn):
    run(conn, **SMALL)
    found = rows(
        conn,
        "SELECT id, partner_code, nickname, status, first_application_at, "
        "first_response_at IS NOT NULL, notified_at IS NOT NULL "
        "FROM partners WHERE id <= 12 ORDER BY id",
    )
    assert sorted(row[1] for row in found) == sorted(cfg.PARTNER_CODES)
    for _, code, nickname, status, first, responded, notified in found:
        assert (nickname.upper(), status, responded, notified) == (
            code,
            "agreed",
            True,
            True,
        )
        assert START - timedelta(days=201) < first < START - timedelta(days=29)


def test_statuses_follow_the_age_of_the_application(conn):
    summary = run(conn, **SMALL)
    partners = rows(
        conn,
        "SELECT status, category, first_application_at, first_response_at, "
        "notified_at, reminded_at, escalated_at FROM partners "
        "WHERE first_application_at >= %s",
        START,
    )
    by_age = defaultdict(Counter)
    hours = defaultdict(list)
    warm_or_cold_reminders = 0
    for status, category, first, response, notified, reminded, escalated in partners:
        age = (FINISH - first).days
        if age < 7 or age >= 9:  # the team decides 7-9 days after the application
            by_age["recent" if age < 7 else "older"][status] += 1
        assert (status == "new") == (response is None)
        if response is not None:
            assert first < response <= FINISH  # in the past, at its own moment
            hours[category].append((response - first).total_seconds() / 3600)
            assert notified is not None and notified <= response
        if reminded is not None:
            # A hot one 4 hours after the application; warm and cold ones 24
            # hours after the digest that told the manager about them.
            if category == "hot":
                assert reminded >= first + timedelta(hours=4)
            else:
                warm_or_cold_reminders += 1
                assert notified is not None
                assert reminded >= notified + timedelta(hours=24)
            assert response is None or response > reminded
        if escalated is not None:
            assert escalated == reminded + timedelta(hours=24)
            assert response is None or response > escalated
    assert set(by_age["recent"]) == {"new", "in_progress"}
    older = by_age["older"]
    assert older["agreed"] + older["rejected"] > older["in_progress"]
    assert summary["statuses"]["new"] == by_age["recent"]["new"] > 0
    assert summary["digest_at_end"] > 0  # the morning digest has work
    median = {category: sorted(h)[len(h) // 2] for category, h in hours.items()}
    assert median["hot"] < median["warm"] < median["cold"]
    assert summary["reminded"] > summary["escalated"]  # escalations are rare
    assert warm_or_cold_reminders > 0  # the digest rule above was checked


def test_csv_has_the_sheet_columns_and_a_row_per_partner(conn, tmp_path):
    summary = run(conn, **SMALL)
    path = tmp_path / "partners" / "applications.csv"
    assert export_csv(conn, path) == summary["partners"]
    with open(path, encoding="utf-8", newline="") as file:
        table = list(csv.reader(file))
    assert table[0] == APPLICATIONS_HEADERS
    assert len(table) == summary["partners"] + 1
    assert [int(row[0]) for row in table[1:]] == list(range(1, summary["partners"] + 1))
    first = dict(zip(table[0], table[1]))
    assert (first["Status"], first["Revenue"]) == ("agreed", "0.00")
    assert first["Partner code"] in cfg.PARTNER_CODES


def test_history_refuses_to_overwrite_without_reset(conn):
    first = run(conn, **SMALL)
    with pytest.raises(RuntimeError, match="--reset"):
        run(conn, **SMALL)
    assert run(conn, **SMALL, reset=True) == first  # the same seed, the same history
    assert rows(conn, "SELECT min(id) FROM partners") == [(1,)]


def test_csv_alone_only_exports(conn, db_url, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GAME_DATABASE_URL", db_url)
    path = tmp_path / "applications.csv"
    main(["--csv", str(path)])
    assert capsys.readouterr().out == f"Wrote 0 partners to {path}\n"
    assert path.read_text(encoding="utf-8").splitlines() == [
        ",".join(APPLICATIONS_HEADERS)
    ]
