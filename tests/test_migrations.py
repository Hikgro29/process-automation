import psycopg
import pytest

from simulator import db
from simulator.db import apply_functions, apply_migrations, apply_schema, connect
from simulator.migrate import main as migrate

ADD_PARTNER = (
    "INSERT INTO partners (nickname, first_application_at, last_application_at, {column}) "
    "VALUES ('IronWolf', now(), now(), %s)"
)


def versions(conn) -> list[str]:
    rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version")
    return [row[0] for row in rows]


def test_each_migration_is_applied_once_and_recorded(db_url):
    with connect(db_url) as conn:
        assert apply_schema(conn) == ["0001_partners"]
        assert apply_schema(conn) == []
        assert versions(conn) == ["0001_partners"]


def test_failed_migration_leaves_no_trace(db_url, tmp_path, monkeypatch):
    monkeypatch.setattr(db, "MIGRATIONS_DIR", tmp_path)
    (tmp_path / "0001_first.sql").write_text("CREATE TABLE first_table (id int);")
    broken = tmp_path / "0002_second.sql"
    broken.write_text("CREATE TABLE second_table (id int); SELECT 1 / 0;")
    with connect(db_url) as conn:
        with pytest.raises(psycopg.errors.DivisionByZero):
            apply_migrations(conn)
        assert versions(conn) == ["0001_first"]
        assert conn.execute("SELECT to_regclass('second_table')").fetchone()[0] is None
        broken.write_text("CREATE TABLE second_table (id int);")
        assert apply_migrations(conn) == ["0002_second"]


@pytest.mark.parametrize(
    "column, value",
    [
        ("platform", "myspace"),
        ("status", "done"),
        ("category", "lukewarm"),
        ("flag", "later"),
        ("audience_language", "fr"),
        ("audience_country", "Moldova"),
    ],
)
def test_partner_values_are_checked(conn, column, value):
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(ADD_PARTNER.format(column=column), (value,))


def test_channel_key_and_partner_code_are_unique(conn):
    insert = (
        "INSERT INTO partners (nickname, first_application_at, last_application_at, "
        "channel_key, partner_code) VALUES ('IronWolf', now(), now(), %s, %s)"
    )
    conn.execute(insert, ("youtube.com/@ironwolf", "IRONWOLF"))
    for channel_key, partner_code in [
        ("youtube.com/@ironwolf", None),
        (None, "IRONWOLF"),
    ]:
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            conn.execute(insert, (channel_key, partner_code))


def test_inbox_status_allows_processing(conn):
    insert = "INSERT INTO partner_inbox (channel, external_id, status) VALUES ('form', %s, %s)"
    conn.execute(insert, ("form-1", "processing"))
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(insert, ("form-2", "lost"))


def test_n8n_app_reads_everything_and_writes_only_module_tables(conn):
    def can(privilege: str, table: str) -> bool:
        query = "SELECT has_table_privilege('n8n_app', %s, %s)"
        return conn.execute(query, (table, privilege)).fetchone()[0]

    assert can("SELECT", "players") and can("SELECT", "app_settings")
    for table in ("partner_inbox", "partners", "automation_log"):
        assert can("INSERT", table) and can("UPDATE", table)
    assert not can("INSERT", "players")
    assert not can("UPDATE", "app_settings")
    assert not can("DELETE", "partners")
    conn.execute("CREATE TABLE later_table (id int)")
    assert can("SELECT", "later_table")
    # Identity columns need no rights on their sequences: the role gets none
    # and still inserts.
    usage = "SELECT has_sequence_privilege('n8n_app', 'players_id_seq', 'USAGE')"
    assert not conn.execute(usage).fetchone()[0]
    conn.execute("SET ROLE n8n_app")
    conn.execute(
        "INSERT INTO partner_inbox (channel, external_id) VALUES ('form', 'f-1')"
    )
    conn.execute("RESET ROLE")


def test_migrate_command_reports_what_it_applied(db_url, monkeypatch, capsys):
    monkeypatch.setenv("GAME_DATABASE_URL", db_url)
    migrate()
    assert capsys.readouterr().out == "Applied migrations: 0001_partners\n"
    migrate()
    assert capsys.readouterr().out == "Database is up to date\n"


def test_functions_are_replaced_on_every_run(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(db, "FUNCTIONS_DIR", tmp_path)
    apply_functions(conn)  # an empty folder is fine
    source = tmp_path / "answer.sql"
    source.write_text(
        "CREATE OR REPLACE FUNCTION answer() RETURNS integer LANGUAGE sql AS 'SELECT 41';"
    )
    apply_functions(conn)
    source.write_text(source.read_text().replace("41", "42"))
    apply_functions(conn)
    assert conn.execute("SELECT answer()").fetchone()[0] == 42
