"""The checks and messages of the partner workflows, run outside n8n.

The intake check, the Telegram messages, the sheet cells and the failure alert
are Code nodes; the journal line of the status sync is a Postgres node with an
n8n expression. Each test takes the code from its workflow file, so it tests
what ships. The JavaScript runs under Node.js (the run_js fixtures of
tests/conftest.py), the SQL on a test database (run_node). The tests that need
Node.js are skipped without it; the others still run.
"""

import json
import random
from datetime import datetime, timezone

import psycopg
import pytest

from ops.n8n import WORKFLOWS_DIR
from simulator.applications import (
    CHANNELS,
    build_intake_payload,
    make_creator,
    render_application,
)
from simulator.demo import EXAMPLES


def load_nodes(file_name: str) -> dict[str, dict]:
    workflow = json.loads((WORKFLOWS_DIR / file_name).read_text(encoding="utf-8"))
    return {node["name"]: node for node in workflow["nodes"]}


INTAKE = load_nodes("partners-intake-webhook.json")
PROCESS = load_nodes("partners-process.json")
DISPATCH = load_nodes("partners-dispatch.json")
CONTROL = load_nodes("partners-control.json")


# --- Check application ------------------------------------------------------

VALID = {
    "channel": "form",
    "external_id": "form-20261220183000-1",
    "raw_text": "Hello! I make strategy videos and want to review the game.",
    "form_fields": {"nickname": "QuillAndCog", "audience_size": 64000},
    "received_at": "2026-12-20T18:30:00Z",
}
ISO_TIME_ERROR = (
    "received_at must be an ISO 8601 time with a zone, like 2026-12-20T18:30:00Z"
)


@pytest.fixture
def check(run_code):
    """What "Check application" makes of VALID with some fields changed."""

    def run(**changes) -> dict:
        body = {**VALID, **changes}
        return run_code(INTAKE["Check application"], items=[{"body": body}])

    return run


@pytest.fixture
def errors(check):
    """The reasons "Check application" gives for VALID with some fields changed."""

    def find(**changes) -> list[str]:
        out = check(**changes)
        assert out["valid"] is (out["error"] == "")
        return out["error"].split("; ") if out["error"] else []

    return find


def test_a_valid_body_goes_on_as_it_came(check):
    assert check() == {"valid": True, "error": "", **VALID}
    # form_fields and received_at may be left out
    out = check(form_fields=None, received_at=None)
    assert (out["valid"], out["form_fields"], out["received_at"]) == (True, {}, None)


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"channel": "telegram"}, "channel must be form, discord or email"),
        ({"channel": None}, "channel must be form, discord or email"),
        ({"external_id": ""}, "external_id must be a non-empty string"),
        ({"external_id": 42}, "external_id must be a non-empty string"),
        ({"raw_text": "  \n "}, "raw_text must be a non-empty string"),
        ({"raw_text": None}, "raw_text must be a non-empty string"),
        ({"form_fields": ["nickname", "Alex"]}, "form_fields must be an object"),
        ({"form_fields": "nickname=Alex"}, "form_fields must be an object"),
    ],
)
def test_each_rejection_says_why(errors, changes, error):
    assert errors(**changes) == [error]


def test_an_empty_body_names_every_missing_field(run_code):
    out = run_code(INTAKE["Check application"], items=[{"body": {}}])
    assert (out["valid"], out["error"]) == (
        False,
        "channel must be form, discord or email; "
        "external_id must be a non-empty string; raw_text must be a non-empty string",
    )


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"raw_text": "x" * 10001}, "raw_text is longer than 10000 characters"),
        ({"external_id": "x" * 201}, "external_id is longer than 200 characters"),
        ({"form_fields": {"offer": "x" * 1001}},
         "form_fields.offer is longer than 1000 characters"),
        # characters, not UTF-16 units: one emoji counts once
        ({"raw_text": "😀" * 10001}, "raw_text is longer than 10000 characters"),
    ],
)  # fmt: skip
def test_oversized_fields_are_rejected(errors, changes, error):
    assert errors(**changes) == [error]


def test_fields_at_their_limits_pass(errors):
    assert errors(raw_text="😀" * 10000) == []  # 20,000 UTF-16 units
    assert errors(external_id="x" * 200, form_fields={"offer": "x" * 1000}) == []
    # Only texts have a limit: numbers and booleans pass as they are.
    assert errors(form_fields={"audience_size": 10**30, "agreed": True}) == []


def test_every_oversized_field_is_named(errors):
    long_fields = {
        "nickname": "n" * 1001,
        "offer": "o" * 2000,
        "email": "a@example.com",
    }
    assert errors(raw_text="x" * 20000, form_fields=long_fields) == [
        "raw_text is longer than 10000 characters",
        "form_fields.nickname is longer than 1000 characters",
        "form_fields.offer is longer than 1000 characters",
    ]


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"raw_text": "Hi!\u0000"}, "raw_text must not contain a NUL character"),
        ({"external_id": "form-\u00001"}, "external_id must not contain a NUL character"),
        ({"form_fields": {"offer": "a\u0000b"}},
         "form_fields.offer must not contain a NUL character"),
        # jsonb refuses a NUL anywhere: in a nested value or in a key too
        ({"form_fields": {"links": ["a", {"b": "c\u0000"}]}},
         "form_fields.links must not contain a NUL character"),
        ({"form_fields": {"links": [{"b\u0000": "c"}]}},
         "form_fields.links must not contain a NUL character"),
        ({"form_fields": {"off\u0000er": "a"}},
         "form_fields.off\u0000er must not contain a NUL character"),
    ],
)  # fmt: skip
def test_a_nul_character_is_rejected(errors, changes, error):
    assert errors(**changes) == [error]


def test_a_nul_character_and_a_size_limit_are_both_named(errors):
    assert errors(raw_text="x" * 10001 + "\u0000") == [
        "raw_text is longer than 10000 characters",
        "raw_text must not contain a NUL character",
    ]
    # The six characters \u0000 written out are no NUL character.
    assert errors(raw_text="a \\u0000 b", form_fields={"offer": "\\u0000"}) == []


def test_postgresql_stores_no_nul_character(conn):
    # Why the check: the inbox row's text or jsonb would refuse it, and the
    # sender would get 500 instead of 400.
    with pytest.raises(psycopg.errors.CharacterNotInRepertoire):
        with conn.transaction():
            conn.execute("SELECT convert_from('\\x610062'::bytea, 'UTF8')")
    for fields in ('{"offer": "a\\u0000b"}', '{"links": [{"b": "c\\u0000"}]}'):
        with pytest.raises(psycopg.errors.UntranslatableCharacter):
            with conn.transaction():
                conn.execute("SELECT %s::jsonb", (fields,))


GOOD_TIMES = [
    "2026-12-20T18:30:00Z",
    "2026-12-20T18:30Z",
    "2026-12-20T20:30:00+02:00",
    "2026-12-20T18:30:00.123456+00:00",
    "2026-12-20T13:30:00-05:00",
    "2028-02-29T10:00:00Z",  # a leap day
    "2026-12-20T10:00:00+15:59",  # the widest zone offsets PostgreSQL takes
    "2026-12-20T10:00:00-15:59",
]
BAD_TIMES = [
    "2026",
    "1",
    "2026-12-20",
    "2026-12-20T18:30:00",  # no zone: whose 18:30?
    "2026-12-20 18:30:00Z",
    "2026-13-01T10:00:00Z",  # the right shape, but no such month
    "2026-02-30T10:00:00Z",  # no such day: Date.parse would make it March 2
    "0000-01-01T00:00:00Z",  # no year 0
    "2026-12-20T10:00:00-23:59",  # a zone offset beyond ±15:59
    "next Friday",
    "",
    1797791400,
]


@pytest.mark.parametrize("received_at", BAD_TIMES)
def test_received_at_must_be_an_iso_time_with_a_zone(errors, received_at):
    assert errors(received_at=received_at) == [ISO_TIME_ERROR]


@pytest.mark.parametrize("received_at", [*GOOD_TIMES, None])
def test_received_at_may_be_any_iso_time_with_a_zone_or_none(check, received_at):
    out = check(received_at=received_at)
    assert (out["valid"], out["received_at"]) == (True, received_at)


def test_postgresql_takes_the_good_times_as_the_same_moments(conn):
    # The webhook saves received_at with $5::timestamptz: a time the check lets
    # through and PostgreSQL refuses would end in 500 instead of 400.
    for received_at in GOOD_TIMES:
        moment = conn.execute("SELECT %s::timestamptz", (received_at,)).fetchone()[0]
        assert moment == datetime.fromisoformat(received_at), received_at


# Times of the right shape that may not exist; PostgreSQL decides.
EDGE_TIMES = [
    "2026-02-29T10:00:00Z",
    "2028-02-29T10:00:00Z",
    "2026-04-31T10:00:00Z",
    "0000-01-01T00:00:00Z",
    "0001-01-01T00:00:00Z",
    "9999-12-31T23:59:59Z",
    "2026-12-20T24:00:00Z",
    "2026-12-20T10:00:00+15:59",
    "2026-12-20T10:00:00+16:00",
    "2026-12-20T10:00:00-23:59",
    "2026-12-20T10:00:00+05:75",
]


def test_the_check_lets_through_exactly_the_times_postgresql_takes(conn, errors):
    # So a time that passes the check is saved, and any other gets 400, not 500.
    for received_at in EDGE_TIMES:
        try:
            with conn.transaction():
                conn.execute("SELECT %s::timestamptz", (received_at,))
            taken = True
        except psycopg.errors.DataError:
            taken = False
        assert (errors(received_at=received_at) == []) == taken, received_at


def test_what_the_simulator_and_the_demos_send_passes(run_code):
    # partner-send sends the examples without a time; the other demos and the
    # history give the time of the application, in UTC.
    payloads = [
        build_intake_payload(channel, "id-1", ex["raw_text"], ex["form_fields"])
        for channel, ex in EXAMPLES.items()
    ]
    rng = random.Random(3)
    for seq in range(30):
        received_at = datetime.now(timezone.utc).replace(microsecond=seq % 2 * 123456)
        creator = make_creator(rng)
        channel = CHANNELS[seq % len(CHANNELS)]
        application = render_application(rng, creator, channel, received_at, seq)
        payloads.append(application.to_payload())
    for payload in payloads:
        out = run_code(INTAKE["Check application"], items=[{"body": payload}])
        assert (out["valid"], out["error"]) == (True, ""), payload


# --- Compose hot and Compose repeat ---------------------------------------

SETTINGS = {"s": {"partners_sheet_id": "sheet-1", "partners_applications_gid": "0"}}
STEAM_WARDEN = {
    "Partner ID": 614,
    "Nickname": "SteamWarden",
    "Platform": "youtube",
    "Channel": "https://www.youtube.com/@SteamWarden",
    "Audience": 120000,
    "Audience language": "ru",
    "Country": "MD",
    "Offer": "sponsored integration",
    "Channels": "form, discord",
    "Applications": 2,
    "Score": 60,
    "Score breakdown": "Big audience +30; Game language +20; Video platform +10",
    "Category": "hot",
    "Manager": "Irina Volkova",
}
# The row's link as Telegram gets it: the whole text is HTML, so & is &amp;.
ROW_LINK = "https://docs.google.com/spreadsheets/d/sheet-1/edit#gid=0&amp;range=A614"


@pytest.fixture
def compose(run_code):
    """The text a Compose node gives Telegram for the partner's CRM row."""

    def run(name: str, **partner) -> str:
        out = run_code(
            PROCESS[name],
            items=[{"p": {**STEAM_WARDEN, **partner}}],
            nodes={
                "Settings": SETTINGS,
                "Find row": {"row_number": 614},
                "Start": {"id": 812, "channel": "discord"},
            },
        )
        assert list(out) == ["text"]
        return out["text"]

    return run


def visible_length(text: str) -> int:
    """The length Telegram counts: after the HTML entities, in UTF-16 units."""
    for entity, character in (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&")):
        text = text.replace(entity, character)
    return len(text.encode("utf-16-le")) // 2


def test_the_hot_alert_lists_the_partner(compose):
    assert compose("Compose hot") == "\n".join(
        [
            "🔥 Hot application · for Irina Volkova",
            "SteamWarden · YouTube · https://www.youtube.com/@SteamWarden",
            "Audience: 120,000 · ru · MD",
            "Offer: sponsored integration",
            "Score 60: Big audience +30; Game language +20; Video platform +10",
            f"Open row: {ROW_LINK}",
        ]
    )


def test_long_values_are_cut_in_the_hot_alert(compose):
    text = compose(
        "Compose hot",
        Nickname="N" * 5000,
        Channel="https://www.youtube.com/@" + "c" * 60000,
        Offer="o" * 60000,
        **{"Score breakdown": "b" * 5000},
    )
    channel = ("https://www.youtube.com/@" + "c" * 200)[:200]
    assert text.split("\n")[1:5] == [
        f"{'N' * 60}… · YouTube · {channel}…",
        "Audience: 120,000 · ru · MD",
        f"Offer: {'o' * 300}…",
        f"Score 60: {'b' * 500}…",
    ]
    assert visible_length(text) < 1300


def test_the_hot_alert_stays_short_whatever_the_fields_hold(compose):
    # Emoji take two UTF-16 units each and are never cut in half; HTML is
    # escaped after the cut, so no entity is cut either.
    text = compose(
        "Compose hot",
        Nickname="😀" * 5000,
        Channel="&" * 5000,
        Offer="<b>" * 5000,
        **{"Score breakdown": "😀&" * 5000},
    )
    lines = text.split("\n")
    assert lines[1] == f"{'😀' * 60}… · YouTube · {'&amp;' * 200}…"
    assert lines[3] == f"Offer: {'&lt;b&gt;' * 100}…"
    assert lines[4] == f"Score 60: {'😀&amp;' * 250}…"
    assert visible_length(text) < 2000


def test_a_long_nickname_is_cut_in_the_repeat_note(compose):
    assert compose("Compose repeat", Nickname="😀" * 5000) == "\n".join(
        [
            f"↩️ {'😀' * 60}… wrote again (discord) · for Irina Volkova",
            "Applications: 2 · channels: form, discord",
            f"Open row: {ROW_LINK}",
        ]
    )


def test_html_in_the_fields_is_escaped(compose):
    # Telegram reads the messages as HTML: a creator's text cannot add markup.
    hot = compose("Compose hot", Nickname="Tom & <Jerry>", Offer="<b>free</b> & more")
    assert hot.split("\n")[1].startswith("Tom &amp; &lt;Jerry&gt; · YouTube")
    assert hot.split("\n")[3] == "Offer: &lt;b&gt;free&lt;/b&gt; &amp; more"
    repeat = compose("Compose repeat", Nickname="Tom & <Jerry>")
    assert repeat.startswith("↩️ Tom &amp; &lt;Jerry&gt; wrote again (discord)")


# --- Row fields -------------------------------------------------------------


@pytest.fixture
def row_fields(run_code):
    """The row "Upsert row" gets from "Row fields"."""

    def run(row: dict) -> dict:
        return run_code(PROCESS["Row fields"], items=[{"row": row}])

    return run


@pytest.mark.parametrize(
    "text",
    [
        '=HYPERLINK("https://evil.example.com", "Open")',
        "+373 69 000 000",
        "-1 subscriber",
        "@everyone",
        "\tTabbed",
        "\rReturned",
    ],
)
def test_text_sheets_would_take_for_a_formula_gets_an_apostrophe(row_fields, text):
    # Sheets shows such text as written and hides the apostrophe.
    assert row_fields({"Offer": text}) == {"Offer": f"'{text}"}


def test_other_text_and_numbers_stay_as_they_are(row_fields):
    row = {
        "Partner ID": 12,
        "Nickname": "Iron=Wolf",
        "Channel": "https://www.youtube.com/@IronWolf",
        "Audience": 120000,
        "Score": -10,  # a number, not text: it stays a number
        "Offer": "review = 1 video, + a giveaway",
        "Flag": "",
        "Revenue": 14.98,
        "Original text": "[form · 2026-12-19 10:00] Hi!",
    }
    out = row_fields(row)
    assert out == row
    assert list(out) == list(row)  # the columns keep their order


# --- Compose alert (Partners · Dispatch) ------------------------------------

REASON = "Bad request - please check your parameters"


@pytest.fixture
def failure_alert(run_code):
    """The lines of the admin alert about a failed application."""

    def run(last_step: str | None, is_repeat: bool, category: str | None) -> list[str]:
        failure = {"id": 727, "reason": REASON, "is_repeat": is_repeat}
        out = run_code(
            DISPATCH["Compose alert"],
            nodes={
                "Mark failed": {
                    **failure,
                    "last_step": last_step,
                    "category": category,
                },
                "Process each": {},
            },
        )
        return out["text"].split("\n")

    return run


@pytest.mark.parametrize(
    ("last_step", "is_repeat", "category", "step"),
    [
        (None, False, None, "Register"),
        ("registered", False, None, "Score"),
        ("scored", False, "hot", "Route"),
        ("scored", True, "hot", "Upsert row"),
        ("routed", False, "hot", "Upsert row"),
        # After the sheet row, the step most likely to fail on the partner's
        # path: the message of a hot partner (make demo-partner-outage) or of a
        # repeat; on the way to the digest, the Google Sheets lookup.
        ("sheet_upserted", False, "hot", "Telegram hot"),
        ("sheet_upserted", True, "hot", "Telegram repeat"),
        ("sheet_upserted", True, "cold", "Telegram repeat"),
        ("sheet_upserted", False, "warm", "Find row"),
        ("sheet_upserted", False, "cold", "Find row"),
        ("notified_hot", False, "hot", "Finish"),
        ("notified_repeat", True, "hot", "Finish"),
        ("queued_for_digest", False, "warm", "Finish"),
    ],
)
def test_the_failure_alert_names_a_node_of_the_process_workflow(
    failure_alert, last_step, is_repeat, category, step
):
    # The step after the last action in the journal, by its name in the editor.
    assert step in PROCESS
    assert failure_alert(last_step, is_repeat, category) == [
        "🚨 Automation alert · for admin",
        f'Partners · Process application failed at "{step}": {REASON}',
        "Application #727 stays in the inbox and will be retried.",
    ]


# --- Log synced (Partners · Deadlines) --------------------------------------


def test_the_journal_says_how_many_sheet_rows_the_sync_ignored(
    conn, add_partner, run_node, query_parameters
):
    partner_id = add_partner()
    row = {"Partner ID": partner_id, "Manager": "", "Partner code": ""}
    rows = [
        {**row, "Status": "in progress"},
        {**row, "Status": "in progres"},  # a typo
        {**row, "Partner ID": 999999, "Status": "new"},  # nobody has this id
    ]
    for synced in (rows, rows[:1]):
        [result] = run_node(CONTROL["Sync"], json.dumps(synced))
        log = CONTROL["Log synced"]
        run_node(log, *query_parameters(log, items=[result]))
    journal = conn.execute(
        "SELECT workflow, entity_type, entity_id, action, result, error "
        "FROM automation_log ORDER BY id"
    ).fetchall()
    assert journal == [
        (
            "partners-control",
            "partners",
            "1",
            "synced",
            "ok",
            "rows ignored: 2 (unknown Partner ID or Status, "
            "or a Partner code of another partner)",
        ),
        ("partners-control", "partners", "0", "synced", "ok", None),
    ]
