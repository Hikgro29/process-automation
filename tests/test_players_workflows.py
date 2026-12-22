"""The Players workflows of n8n, checked without n8n.

"Players · VIP level" raises a player's VIP level after a payment. The game
reports the payment to its webhook, and the nightly "Players · Payment check"
hands it the payments whose report was lost. "Players · Night" recalculates
the segments of the day, takes in the VIP manager's edits of the "VIP players"
tab and writes the tab anew from the database. "Players · Campaigns" plans,
every hour, the campaigns of the players whose campaign hour has come, and sends
the VIP manager a task about each whale at risk. "Players · Daily results", at
11:00, measures the campaign weeks whose 7 days are over, writes the "Campaign
results" tab anew, sends the studio head the summary of the day before and
reminds the VIP manager of new VIPs nobody has contacted. Each test reads the
workflow files, so it checks what ships: the settings, the retries, the
Telegram escaping, no ids or keys in the files, the JavaScript of the nodes
under Node.js (the run_js fixtures of tests/conftest.py) and the query of every
Postgres node on a test database, with the parameters the workflow gives it
(run_node and query_parameters).
"""

import csv
import json
import re
from datetime import date, datetime, timedelta, timezone

import pytest

from ops.n8n import WORKFLOWS_DIR, called_workflows


def load(file_name: str) -> dict:
    return json.loads((WORKFLOWS_DIR / file_name).read_text(encoding="utf-8"))


WORKFLOWS = {
    "players-vip.json": load("players-vip.json"),
    "players-payment-check.json": load("players-payment-check.json"),
    "players-night.json": load("players-night.json"),
    "players-campaigns.json": load("players-campaigns.json"),
    "players-daily.json": load("players-daily.json"),
}
VIP = WORKFLOWS["players-vip.json"]
CHECK = WORKFLOWS["players-payment-check.json"]
NIGHT = WORKFLOWS["players-night.json"]
CAMPAIGNS = WORKFLOWS["players-campaigns.json"]
DAILY = WORKFLOWS["players-daily.json"]
VIP_NODES = {node["name"]: node for node in VIP["nodes"]}
CHECK_NODES = {node["name"]: node for node in CHECK["nodes"]}
NIGHT_NODES = {node["name"]: node for node in NIGHT["nodes"]}
CAMPAIGN_NODES = {node["name"]: node for node in CAMPAIGNS["nodes"]}
DAILY_NODES = {node["name"]: node for node in DAILY["nodes"]}

SHEETS = "n8n-nodes-base.googleSheets"
RETRIED = {
    "n8n-nodes-base.postgres",
    SHEETS,
    "n8n-nodes-base.telegram",
}
# The steps that write to the sheet; every other Google Sheets node reads a tab.
SHEET_WRITERS = {
    "players-night.json": {"Clear VIP tab", "Write VIP tab"},
    "players-daily.json": {"Clear results tab", "Write results tab"},
}
ESCAPE = ".replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')"
IS_TRUE = {"operation": "true", "singleValue": True, "type": "boolean"}
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# What the game hears about its payment: never the text for the VIP manager,
# which links the sheet (the webhook is reachable from the internet).
ANSWER_KEYS = {
    "found",
    "changed",
    "player_id",
    "nickname",
    "level",
    "old_level",
    "new_level",
    "level_name",
    "reward",
    "total",
    "push",
    "new_vip",
}
JOURNAL = (
    "SELECT workflow, entity_type, entity_id, action, result, error "
    "FROM automation_log ORDER BY id"
)


def nodes_of(workflow: dict, node_type: str) -> list[dict]:
    return [node for node in workflow["nodes"] if node["type"] == node_type]


def edges(workflow: dict) -> set[tuple[str, int, str]]:
    """Every connection: (from node, its output, to node)."""
    return {
        (source, output, target["node"])
        for source, kinds in workflow["connections"].items()
        for output, targets in enumerate(kinds["main"])
        for target in targets
    }


def javascript(expression: str) -> str:
    """The JavaScript of an n8n expression "={{ ... }}"."""
    assert expression.startswith("={{ ") and expression.endswith(" }}"), expression
    return expression[4:-3]


def condition(node: dict) -> tuple[str, dict, str]:
    """The one condition of an If node: left value, operator, right value."""
    [only] = node["parameters"]["conditions"]["conditions"]
    return only["leftValue"], only["operator"], only["rightValue"]


# --- All Players workflows --------------------------------------------------


@pytest.mark.parametrize("file_name", sorted(WORKFLOWS))
def test_the_workflow_runs_in_studio_time_and_alerts_the_admin_on_failure(file_name):
    assert WORKFLOWS[file_name]["settings"] == {
        "errorWorkflow": "ckSystemErrAlert",
        "executionOrder": "v1",
        "timezone": "Europe/Chisinau",
    }


@pytest.mark.parametrize("file_name", sorted(WORKFLOWS))
def test_database_sheet_and_telegram_steps_are_tried_three_times(file_name):
    retried = [
        node for node in WORKFLOWS[file_name]["nodes"] if node["type"] in RETRIED
    ]
    assert retried
    for node in retried:
        tries = (node["retryOnFail"], node["maxTries"], node["waitBetweenTries"])
        assert tries == (True, 3, 2000), node["name"]


@pytest.mark.parametrize("file_name", sorted(WORKFLOWS))
def test_queries_get_their_values_as_parameters(file_name):
    for node in nodes_of(WORKFLOWS[file_name], "n8n-nodes-base.postgres"):
        assert node["credentials"] == {
            "postgres": {"id": "ckPostgresGame01", "name": "Game database (n8n_app)"}
        }
        parameters = node["parameters"]
        assert parameters["operation"] == "executeQuery"
        assert "{{" not in parameters["query"], node["name"]  # no value pasted in
        if "$1" in parameters["query"]:
            # A list: n8n would cut a text with commas into several values.
            values = parameters["options"]["queryReplacement"]
            assert values.startswith("={{ [") and values.endswith("] }}"), node["name"]


@pytest.mark.parametrize("file_name", sorted(WORKFLOWS))
def test_tabs_are_found_by_name_in_the_players_sheet(file_name):
    sheet_nodes = nodes_of(WORKFLOWS[file_name], SHEETS)
    assert sheet_nodes
    for node in sheet_nodes:
        assert node["credentials"] == {
            "googleApi": {"id": "ckGoogleSheets01", "name": "Google service account"}
        }
        parameters = node["parameters"]
        assert parameters["authentication"] == "serviceAccount"
        assert parameters["documentId"] == {
            "__rl": True,
            "mode": "id",
            "value": "={{ $('Settings').first().json.s.players_sheet_id }}",
        }
        assert parameters["sheetName"]["mode"] == "name"


@pytest.mark.parametrize("file_name", sorted(WORKFLOWS))
def test_only_the_named_steps_write_to_the_sheet(file_name):
    writers = {
        node["name"]
        for node in nodes_of(WORKFLOWS[file_name], SHEETS)
        if "operation" in node["parameters"]  # Get Row(s), the default, has none
    }
    assert writers == SHEET_WRITERS.get(file_name, set())


@pytest.mark.parametrize("file_name", sorted(WORKFLOWS))
def test_each_tab_read_goes_on_when_empty_and_is_collected_into_one_list(file_name):
    workflow = WORKFLOWS[file_name]
    reads = [
        node
        for node in nodes_of(workflow, SHEETS)
        if node["name"] not in SHEET_WRITERS.get(file_name, set())
    ]
    assert reads
    for node in reads:
        assert "operation" not in node["parameters"]  # Get Row(s), the default
        # An empty tab still goes on, and the database names the mistake.
        assert node["alwaysOutputData"] is True
        # The next node collects the rows into one list for the database.
        [(_, _, collect)] = [
            edge for edge in edges(workflow) if edge[0] == node["name"]
        ]
        aggregate = {node["name"]: node for node in workflow["nodes"]}[collect]
        assert aggregate["type"] == "n8n-nodes-base.aggregate"
        assert aggregate["parameters"]["aggregate"] == "aggregateAllItemData"


@pytest.mark.parametrize("file_name", sorted(WORKFLOWS))
def test_telegram_nodes_escape_the_text_the_database_wrote(file_name):
    for node in nodes_of(WORKFLOWS[file_name], "n8n-nodes-base.telegram"):
        parameters = node["parameters"]
        assert parameters["text"].endswith(f"{ESCAPE} }}}}"), node["name"]
        assert parameters["additionalFields"] == {
            "appendAttribution": False,
            "disable_web_page_preview": True,
            "parse_mode": "HTML",
        }
        assert node["credentials"] == {
            "telegramApi": {"id": "ckTelegramBot001", "name": "Studio bot"}
        }


@pytest.mark.parametrize("file_name", sorted(WORKFLOWS))
def test_no_sheet_id_chat_id_or_key_in_the_file(file_name):
    # Node ids are UUIDs: long runs of letters and digits, but no secret.
    text = UUID.sub("", (WORKFLOWS_DIR / file_name).read_text(encoding="utf-8"))
    # A sheet id (44 characters) or a token: a long run of letters, digits, - and _.
    assert re.findall(r"[\w-]{30,}", text) == []
    assert re.findall(r"\d{7,}", text) == []  # a chat id, a tab gid, a bot's number
    assert "docs.google.com" not in text
    assert "api.telegram.org" not in text


@pytest.mark.parametrize(
    "nodes",
    [VIP_NODES, CHECK_NODES, NIGHT_NODES, CAMPAIGN_NODES, DAILY_NODES],
    ids=["vip", "check", "night", "campaigns", "daily"],
)
def test_settings_come_from_app_settings(conn, run_node, nodes):
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES ('players_sheet_id', 'sheet-2')"
    )
    [row] = run_node(nodes["Settings"])
    assert row["s"]["players_sheet_id"] == "sheet-2"


# --- Players · VIP level: the way through -----------------------------------


def test_vip_level_answers_the_game_before_it_writes_to_the_vip_manager():
    assert edges(VIP) == {
        ("Payment webhook", 0, "Payment id"),
        ("From payment check", 0, "Payment id"),
        ("Payment id", 0, "Valid?"),
        ("Valid?", 0, "Settings"),
        # A bad id: 400 for the game; from the check the run fails and alerts.
        ("Valid?", 1, "Invalid via webhook?"),
        ("Invalid via webhook?", 0, "Bad request"),
        ("Invalid via webhook?", 1, "Stop: bad payment id"),
        ("Settings", 0, "Levels tab"),
        ("Levels tab", 0, "Collect levels"),
        ("Collect levels", 0, "Campaigns tab"),
        ("Campaigns tab", 0, "Collect campaigns"),
        ("Collect campaigns", 0, "Settings tab"),
        ("Settings tab", 0, "Collect settings"),
        ("Collect settings", 0, "Level"),
        ("Level", 0, "Found?"),
        ("Found?", 0, "Via webhook?"),
        ("Found?", 1, "Log unknown"),
        ("Log unknown", 0, "Unknown via webhook?"),
        ("Unknown via webhook?", 0, "Not found"),
        # The game gets its answer first; the check has nobody to answer.
        ("Via webhook?", 0, "Answer"),
        ("Via webhook?", 1, "Changed?"),
        ("Answer", 0, "Changed?"),
        ("Changed?", 0, "Log level_up"),
        ("Changed?", 1, "Log no change"),
        ("Log level_up", 0, "New VIP?"),
        ("New VIP?", 0, "Telegram new VIP"),
        ("Telegram new VIP", 0, "Log new VIP"),
    }
    named = {name for source, _, target in edges(VIP) for name in (source, target)}
    assert named == set(VIP_NODES)  # no node is left aside


def test_the_game_calls_with_its_token_and_the_check_with_a_payment_id():
    webhook = VIP_NODES["Payment webhook"]
    assert webhook["type"] == "n8n-nodes-base.webhook"
    assert webhook["parameters"] == {
        "authentication": "headerAuth",
        "httpMethod": "POST",
        "options": {},
        "path": "player-payment",
        "responseMode": "responseNode",
    }
    assert webhook["credentials"] == {
        "httpHeaderAuth": {"id": "ckGameWebhook001", "name": "Game webhook token"}
    }
    trigger = VIP_NODES["From payment check"]
    assert trigger["type"] == "n8n-nodes-base.executeWorkflowTrigger"
    assert trigger["parameters"] == {
        "inputSource": "workflowInputs",
        "workflowInputs": {"values": [{"name": "payment_id", "type": "number"}]},
    }


WEBHOOK_ITEM = {
    "headers": {"content-type": "application/json"},
    "params": {},
    "query": {},
    "body": {"payment_id": 2035},
    "webhookUrl": "http://localhost:5678/webhook/player-payment",
    "executionMode": "production",
}


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (WEBHOOK_ITEM, {"payment_id": 2035, "via": "webhook"}),
        # The id goes on as it came: "Valid?" turns these down.
        ({**WEBHOOK_ITEM, "body": {"payment_id": "abc"}}, {"payment_id": "abc", "via": "webhook"}),
        ({**WEBHOOK_ITEM, "body": {"payment_id": "2035"}}, {"payment_id": "2035", "via": "webhook"}),
        ({**WEBHOOK_ITEM, "body": {}}, {"payment_id": None, "via": "webhook"}),
        ({**WEBHOOK_ITEM, "body": [2035]}, {"payment_id": None, "via": "webhook"}),
        ({"payment_id": 2035}, {"payment_id": 2035, "via": "check"}),
    ],
)  # fmt: skip
def test_payment_id_takes_the_id_from_the_webhook_or_the_check(
    run_code, item, expected
):
    assert run_code(VIP_NODES["Payment id"], items=[item]) == expected


@pytest.mark.parametrize(
    ("payment_id", "valid"),
    [
        (1, True),
        (2035, True),
        (2**53 - 1, True),
        (0, False),
        (-5, False),
        (1.5, False),
        ("2035", False),
        ("abc", False),
        (None, False),
        (True, False),
        # JavaScript reads 2**53 + 1 as 2**53: the id would not be the one sent.
        (2**53 + 1, False),
    ],
)
def test_only_a_positive_whole_number_is_a_payment_id(run_js, payment_id, valid):
    left, operator, _ = condition(VIP_NODES["Valid?"])
    assert operator == IS_TRUE
    out = run_js(f"return ({javascript(left)});", items=[{"payment_id": payment_id}])
    assert out is valid


@pytest.mark.parametrize(
    ("name", "code", "body"),
    [
        ("Bad request", 400, {"error": "payment_id must be a positive whole number"}),
        ("Not found", 404, {"error": "no such payment"}),
    ],
)
def test_the_game_hears_why_its_payment_was_not_taken(run_js, name, code, body):
    node = VIP_NODES[name]
    assert node["type"] == "n8n-nodes-base.respondToWebhook"
    parameters = node["parameters"]
    assert (parameters["respondWith"], parameters["options"]) == (
        "json",
        {"responseCode": code},
    )
    assert run_js(f"return ({javascript(parameters['responseBody'])});") == body


def test_a_bad_payment_id_from_the_check_stops_the_run_with_its_reason(run_js):
    # The check has nobody to answer: the run fails, so the admin gets an alert.
    node = VIP_NODES["Stop: bad payment id"]
    assert node["type"] == "n8n-nodes-base.stopAndError"
    message = javascript(node["parameters"]["errorMessage"])
    for payment_id, shown in (("abc", '"abc"'), (None, "null"), (1.5, "1.5")):
        payment = {"payment_id": payment_id, "via": "check"}
        assert run_js(f"return ({message});", nodes={"Payment id": payment}) == (
            f"The payment check passed payment_id {shown}: not a positive whole number"
        )


@pytest.fixture
def answer(run_js):
    """The JSON the Answer node sends the game for a result of Level."""
    parameters = VIP_NODES["Answer"]["parameters"]
    assert (parameters["respondWith"], parameters["options"]) == (
        "json",
        {"responseCode": 200},
    )
    body = javascript(parameters["responseBody"])

    def run(r: dict) -> dict:
        return run_js(f"return ({body});", items=[{"r": r}])

    return run


def test_the_answer_keeps_only_the_level_and_never_the_managers_text(answer):
    everything = {key: 1 for key in ANSWER_KEYS | {"manager_text", "reason", "x"}}
    assert set(answer(everything)) == ANSWER_KEYS
    level_up = {
        "found": True,
        "changed": True,
        "player_id": 7,
        "nickname": "GoldenCog7",
        "old_level": 3,
        "new_level": 4,
        "level_name": "4 Platinum",
        "reward": 3000,
        "total": 529.88,
        "push": True,
        "new_vip": True,
        "manager_text": "👑 New VIP\nVIP players: https://docs.google.com/spreadsheets/d/x",
    }
    without_text = {
        key: value for key, value in level_up.items() if key != "manager_text"
    }
    assert answer(level_up) == without_text
    # Only the keys the result has.
    no_change = {"found": True, "changed": False, "player_id": 7, "level": 4}
    assert answer(no_change) == no_change
    failed = {**no_change, "reason": "the payment is failed"}
    assert answer(failed) == no_change


def test_the_branches_follow_the_result_of_the_level():
    assert condition(VIP_NODES["Found?"]) == ("={{ $json.r.found }}", IS_TRUE, "")
    assert condition(VIP_NODES["Changed?"]) == ("={{ $json.r.changed }}", IS_TRUE, "")
    new_vip = "={{ $('Level').first().json.r.new_vip }}"
    assert condition(VIP_NODES["New VIP?"]) == (new_vip, IS_TRUE, "")
    via = "={{ $('Payment id').first().json.via }}"
    equals = {"operation": "equals", "type": "string"}
    for name in ("Invalid via webhook?", "Via webhook?", "Unknown via webhook?"):
        assert condition(VIP_NODES[name]) == (via, equals, "webhook")


def test_the_new_vip_message_goes_to_the_team_chat(run_js):
    parameters = VIP_NODES["Telegram new VIP"]["parameters"]
    assert parameters["chatId"] == (
        "={{ $('Settings').first().json.s.telegram_team_chat_id }}"
    )
    text = javascript(parameters["text"])
    level = {"r": {"manager_text": "👑 New VIP · for Tom & <Jerry>\nVIP players: x"}}
    assert run_js(f"return ({text});", nodes={"Level": level}) == (
        "👑 New VIP · for Tom &amp; &lt;Jerry&gt;\nVIP players: x"
    )


# --- Players · VIP level: the queries ---------------------------------------


@pytest.fixture
def level(run_node, query_parameters, vip_level_rows, campaign_rows, player_settings):
    """What the Level node gives for a payment, with the tabs of the sheet."""

    def run(payment_id) -> dict:
        node = VIP_NODES["Level"]
        tabs = {
            "Collect levels": {"levels": vip_level_rows},
            "Collect campaigns": {"campaigns": campaign_rows},
            "Collect settings": {"settings": player_settings},
        }
        values = query_parameters(
            node,
            items=[tabs["Collect settings"]],
            nodes={"Payment id": {"payment_id": payment_id, "via": "webhook"}, **tabs},
        )
        assert values[0] == payment_id
        [row] = run_node(node, *values)
        return row["r"]

    return run


def test_each_tab_reaches_level_under_the_field_its_aggregate_fills(run_js):
    tabs = {
        "Levels tab": "VIP levels",
        "Campaigns tab": "Campaigns",
        "Settings tab": "Settings",
    }
    collected = {}
    for name, tab in tabs.items():
        assert VIP_NODES[name]["parameters"]["sheetName"]["value"] == tab
        [(_, _, collect)] = [edge for edge in edges(VIP) if edge[0] == name]
        field = VIP_NODES[collect]["parameters"]["destinationFieldName"]
        collected[collect] = {field: [{"tab": tab}]}
    expression = javascript(
        VIP_NODES["Level"]["parameters"]["options"]["queryReplacement"]
    )
    values = run_js(
        f"return ({expression});",
        items=[collected["Collect settings"]],
        nodes={"Payment id": {"payment_id": 7, "via": "webhook"}, **collected},
    )
    # vip_after_payment(payment, levels, campaigns, settings)
    assert values[0] == 7
    assert [json.loads(value) for value in values[1:]] == [
        [{"tab": "VIP levels"}],
        [{"tab": "Campaigns"}],
        [{"tab": "Settings"}],
    ]


def almost_platinum(add_player, add_payment) -> tuple[int, int]:
    """GoldenCog7: $479.89 paid, VIP 3 Gold, then crystals_huge for $49.99.

    Returns the player and that last payment.
    """
    player_id = add_player(
        nickname="GoldenCog7", language="en", country="US", vip_level=3
    )
    for day in range(1, 10):
        add_payment(player_id, f"2026-11-{day:02d} 18:00+00", "49.99", "crystals_huge")
    add_payment(player_id, "2026-11-20 18:00+00", "19.99", "crystals_large")
    add_payment(player_id, "2026-11-21 18:00+00", "9.99", "crystals_medium")
    payment_id = add_payment(player_id, "2026-12-21 08:55+00", "49.99", "crystals_huge")
    return player_id, payment_id


def test_level_does_not_find_an_unknown_payment(conn, level):
    conn.execute("SET ROLE n8n_app")  # as n8n connects
    assert level(424242) == {"found": False, "changed": False, "payment_id": 424242}


def test_level_raises_the_level_once(conn, add_player, add_payment, level, answer):
    player_id, payment_id = almost_platinum(add_player, add_payment)
    conn.execute("SET ROLE n8n_app")
    r = level(payment_id)
    assert (r["found"], r["changed"], r["player_id"]) == (True, True, player_id)
    assert (r["old_level"], r["new_level"], r["reward"]) == (3, 4, 3000)
    assert r["new_vip"] is True
    assert r["manager_text"].startswith("👑 New VIP · for Daria Ceban (VIP manager)\n")
    # The game hears everything but the text for the VIP manager.
    assert answer(r) == {
        key: value for key, value in r.items() if key != "manager_text"
    }
    # The same payment reported again changes nothing.
    assert level(payment_id) == {
        "found": True,
        "changed": False,
        "player_id": player_id,
        "nickname": "GoldenCog7",
        "level": 4,
        "total": 529.88,
    }


def test_each_outcome_goes_into_the_journal(conn, run_node, query_parameters):
    level_up = {
        "found": True,
        "changed": True,
        "player_id": 7,
        "old_level": 3,
        "new_level": 4,
        "new_vip": True,
        "manager_text": "👑 New VIP",
    }
    no_change = {"found": True, "changed": False, "player_id": 7, "level": 4}
    unknown = {"found": False, "changed": False, "payment_id": 424242}
    runs = [
        ("Log unknown", unknown, 424242),
        ("Log no change", no_change, 2036),
        ("Log level_up", level_up, 2035),
        ("Log new VIP", level_up, 2035),
    ]
    conn.execute("SET ROLE n8n_app")
    for name, r, payment_id in runs:
        node = VIP_NODES[name]
        nodes = {
            "Level": {"r": r},
            "Payment id": {"payment_id": payment_id, "via": "check"},
        }
        run_node(node, *query_parameters(node, items=[{"r": r}], nodes=nodes))
    assert conn.execute(JOURNAL).fetchall() == [
        ("players-vip", None, None, "unknown_payment", "skipped", "no such payment 424242"),
        ("players-vip", "player", "7", "no_level_change", "ok", None),
        ("players-vip", "player", "7", "level_up", "ok", None),
        ("players-vip", "player", "7", "new_vip_sent", "ok", None),
    ]  # fmt: skip


# --- Players · Payment check --------------------------------------------------


def test_the_payment_check_hands_each_missed_level_up_to_vip_level():
    assert edges(CHECK) == {
        ("Every night at 03:30", 0, "Settings"),
        ("Run now", 0, "Settings"),
        ("Settings", 0, "Levels tab"),
        ("Levels tab", 0, "Collect levels"),
        ("Collect levels", 0, "Missed"),
        ("Missed", 0, "Log missed"),
        ("Missed", 0, "Each payment"),
        ("Each payment", 0, "One at a time"),
        ("One at a time", 1, "Process"),
        ("Process", 0, "Pause"),
        ("Pause", 0, "One at a time"),
    }
    named = {name for source, _, target in edges(CHECK) for name in (source, target)}
    assert named == set(CHECK_NODES)
    # n8n runs the branches of a node from the top down: the journal row comes
    # before the payments.
    position = {name: node["position"] for name, node in CHECK_NODES.items()}
    assert position["Log missed"][1] < position["Each payment"][1]
    assert CHECK_NODES["Every night at 03:30"]["parameters"] == {
        "rule": {"interval": [{"expression": "30 3 * * *", "field": "cronExpression"}]}
    }
    assert CHECK_NODES["Run now"]["parameters"] == {"inputSource": "passthrough"}
    assert CHECK_NODES["Each payment"]["parameters"]["fieldToSplitOut"] == "rows"


def test_missed_payments_go_one_at_a_time_with_a_pause():
    # A run of VIP level reads three tabs, two Google Sheets requests each.
    # Google allows 60 reads a minute: 7 s apart, a backlog stays under it.
    batches = CHECK_NODES["One at a time"]
    assert (batches["type"], batches["typeVersion"]) == (
        "n8n-nodes-base.splitInBatches",
        3,
    )
    assert batches["parameters"] == {"batchSize": 1, "options": {}}
    pause = CHECK_NODES["Pause"]
    assert pause["type"] == "n8n-nodes-base.wait"
    assert pause["parameters"] == {
        "amount": 7,
        "resume": "timeInterval",
        "unit": "seconds",
    }
    # Output 0 ("done") leads nowhere: after the last payment the run ends.
    assert {edge for edge in edges(CHECK) if edge[0] == "One at a time"} == {
        ("One at a time", 1, "Process")
    }


def test_the_check_reads_the_levels_tab_under_the_field_missed_reads(run_js):
    assert CHECK_NODES["Levels tab"]["parameters"]["sheetName"]["value"] == "VIP levels"
    field = CHECK_NODES["Collect levels"]["parameters"]["destinationFieldName"]
    expression = javascript(
        CHECK_NODES["Missed"]["parameters"]["options"]["queryReplacement"]
    )
    [levels] = run_js(
        f"return ({expression});", items=[{field: [{"tab": "VIP levels"}]}]
    )
    assert json.loads(levels) == [{"tab": "VIP levels"}]


def test_each_payment_runs_vip_level_on_its_own_and_is_waited_for():
    parameters = CHECK_NODES["Process"]["parameters"]
    assert parameters["workflowId"] == {
        "__rl": True,
        "mode": "id",
        "value": "ckPlayersVipLevl",
    }
    assert parameters["mode"] == "each"
    assert parameters["options"] == {"waitForSubWorkflow": True}
    inputs = parameters["workflowInputs"]
    assert inputs["value"] == {"payment_id": "={{ $json.payment_id }}"}
    # The inputs that "From payment check" of VIP level declares.
    declared = VIP_NODES["From payment check"]["parameters"]["workflowInputs"]["values"]
    assert [(field["id"], field["type"]) for field in inputs["schema"]] == [
        (field["name"], field["type"]) for field in declared
    ]
    # make n8n-deploy publishes VIP level first: n8n wants the called workflow published.
    assert called_workflows(CHECK) == {"ckPlayersVipLevl", "ckSystemErrAlert"}


def test_missed_is_one_row_even_when_nothing_was_missed(
    conn, run_node, query_parameters, vip_level_rows
):
    node = CHECK_NODES["Missed"]
    conn.execute("SET ROLE n8n_app")
    values = query_parameters(node, items=[{"levels": vip_level_rows}])
    assert run_node(node, *values) == [{"rows": [], "n": 0}]


def test_a_missed_level_up_is_counted_and_handed_on(
    conn, add_player, add_payment, run_node, query_parameters, run_js, vip_level_rows
):
    behind = add_player(nickname="CopperKnight12")  # $24.98 paid, still level 0
    add_payment(behind, "2026-12-01 10:00+00", "4.99")
    latest = add_payment(behind, "2026-12-02 10:00+00", "19.99")
    conn.execute("SET ROLE n8n_app")
    node = CHECK_NODES["Missed"]
    [missed] = run_node(
        node, *query_parameters(node, items=[{"levels": vip_level_rows}])
    )
    assert missed == {
        "rows": [
            {"player_id": behind, "payment_id": latest, "level": 0, "due_level": 1}
        ],
        "n": 1,
    }
    log = CHECK_NODES["Log missed"]
    run_node(log, *query_parameters(log, items=[missed]))
    assert conn.execute(JOURNAL).fetchall() == [
        ("players-payment-check", None, "1", "missed_level_ups", "ok", None)
    ]
    # "Each payment" makes an item of each row; Process passes its payment_id.
    inputs = CHECK_NODES["Process"]["parameters"]["workflowInputs"]
    value = javascript(inputs["value"]["payment_id"])
    assert run_js(f"return ({value});", items=missed["rows"]) == latest


# --- Players · Night ----------------------------------------------------------


def template_header(file_name: str) -> list[str]:
    """The header row of a tab, as its template in sheets/players/ has it."""
    path = WORKFLOWS_DIR.parent / "sheets" / "players" / file_name
    with path.open(encoding="utf-8", newline="") as handle:
        return next(csv.reader(handle))


def add_vip(conn, player_id: int, **columns) -> None:
    """A row of the VIP manager's list."""
    row = {
        "player_id": player_id,
        "manager": "Daria Ceban",
        "assigned_at": "2026-12-01 10:00+00",
        **columns,
    }
    names = ", ".join(row)
    values = ", ".join(f"%({name})s" for name in row)
    conn.execute(f"INSERT INTO vip_players ({names}) VALUES ({values})", row)


def test_the_night_recalculates_then_takes_in_the_contacts_and_rewrites_the_tab():
    assert (NIGHT["id"], NIGHT["name"]) == ("ckPlayersNightly", "Players · Night")
    assert edges(NIGHT) == {
        ("Every night at 03:00", 0, "Settings"),
        ("Run now", 0, "Settings"),
        ("Settings", 0, "Fresh data?"),
        ("Fresh data?", 0, "Is fresh?"),
        # Old game data: the admin hears it and nothing is recalculated, but
        # the VIP list does not wait for game data: on to the tab.
        ("Is fresh?", 1, "Telegram stale"),
        ("Telegram stale", 0, "Log stale"),
        ("Log stale", 0, "VIP tab"),
        ("Is fresh?", 0, "Settings tab"),
        ("Settings tab", 0, "Collect settings"),
        ("Collect settings", 0, "Recalculate"),
        ("Recalculate", 0, "Log segments"),
        # The VIP manager's edits reach the database before the tab is rewritten.
        ("Log segments", 0, "VIP tab"),
        ("VIP tab", 0, "Collect VIP rows"),
        ("Collect VIP rows", 0, "Sync contacts"),
        ("Sync contacts", 0, "Log synced"),
        # The rows come first: if the database fails, the tab keeps its rows.
        ("Log synced", 0, "VIP rows"),
        ("VIP rows", 0, "Clear VIP tab"),
        ("Clear VIP tab", 0, "Any VIP players?"),
        ("Any VIP players?", 0, "Row fields"),
        ("Row fields", 0, "Write VIP tab"),
        ("Write VIP tab", 0, "Log tab written"),
        # Nobody on the list: nothing to write, and the journal says 0.
        ("Any VIP players?", 1, "Log tab written"),
    }
    named = {name for source, _, target in edges(NIGHT) for name in (source, target)}
    assert named == set(NIGHT_NODES)
    assert NIGHT_NODES["Every night at 03:00"]["parameters"] == {
        "rule": {"interval": [{"expression": "0 3 * * *", "field": "cronExpression"}]}
    }
    assert NIGHT_NODES["Run now"]["parameters"] == {"inputSource": "passthrough"}


def test_old_game_data_still_takes_in_the_contacts_and_rewrites_the_tab():
    # Old game data stops the segments and the campaigns, not the VIP list: the
    # VIP manager's contacts still reach the database, and a new VIP the tab.
    assert ("Log stale", 0, "VIP tab") in edges(NIGHT)
    assert ("Log segments", 0, "VIP tab") in edges(NIGHT)
    # On old data the fresh branch has not run, so the tab's steps read only
    # "Settings" (before the branch) and "VIP rows" (their own).
    vip_steps = (
        "VIP tab",
        "Collect VIP rows",
        "Sync contacts",
        "Log synced",
        "VIP rows",
        "Clear VIP tab",
        "Any VIP players?",
        "Row fields",
        "Write VIP tab",
        "Log tab written",
    )
    for name in vip_steps:
        text = json.dumps(NIGHT_NODES[name]["parameters"])
        read = set(re.findall(r"\$\('([^']+)'\)", text))
        assert read <= {"Settings", "VIP rows"}, name


def test_old_game_data_alerts_the_admin_instead(run_js):
    assert condition(NIGHT_NODES["Is fresh?"]) == ("={{ $json.f.fresh }}", IS_TRUE, "")
    parameters = NIGHT_NODES["Telegram stale"]["parameters"]
    assert parameters["chatId"] == (
        "={{ $('Settings').first().json.s.telegram_admin_chat_id }}"
    )
    text = javascript(parameters["text"])
    fresh = {"f": {"fresh": False, "alert": "Players · Night: <no> data & more"}}
    assert run_js(f"return ({text});", items=[fresh]) == (
        "Players · Night: &lt;no&gt; data &amp; more"
    )


def test_fresh_data_is_a_session_in_the_last_36_hours(
    conn, add_player, add_sessions, run_node, run_js
):
    node = NIGHT_NODES["Fresh data?"]
    conn.execute("SET ROLE n8n_app")
    [stale] = run_node(node)
    assert stale["f"]["fresh"] is False
    # What the admin reads, as "Telegram stale" sends it.
    text = javascript(NIGHT_NODES["Telegram stale"]["parameters"]["text"])
    assert run_js(f"return ({text});", items=[stale]) == (
        "🚨 Automation alert · for admin\n"
        "Players · Night: there is no game data. "
        "Segments were not recalculated, so the campaigns wait.\n"
        "Run make backfill or make live."
    )
    conn.execute("RESET ROLE")
    add_sessions(add_player(), datetime.now(timezone.utc) - timedelta(hours=1))
    conn.execute("SET ROLE n8n_app")
    [fresh] = run_node(node)
    assert (fresh["f"]["fresh"], fresh["f"]["alert"]) == (True, None)


def test_recalculate_gets_the_settings_tab_under_the_field_its_aggregate_fills(
    run_js,
):
    assert NIGHT_NODES["Settings tab"]["parameters"]["sheetName"]["value"] == "Settings"
    field = NIGHT_NODES["Collect settings"]["parameters"]["destinationFieldName"]
    expression = javascript(
        NIGHT_NODES["Recalculate"]["parameters"]["options"]["queryReplacement"]
    )
    [settings] = run_js(
        f"return ({expression});", items=[{field: [{"tab": "Settings"}]}]
    )
    assert json.loads(settings) == [{"tab": "Settings"}]


def test_recalculate_writes_the_segments_of_the_studio_day(
    conn, add_player, add_sessions, run_node, query_parameters, player_settings
):
    now = datetime.now(timezone.utc)
    newcomer = add_player(nickname="FreshGear1", registered_at=now - timedelta(days=2))
    add_sessions(newcomer, now - timedelta(hours=3))
    sleeper = add_player(nickname="SleepyCog2", registered_at=now - timedelta(days=60))
    add_sessions(sleeper, now - timedelta(days=20))
    gone = add_player(nickname="GoneWolf3", registered_at=now - timedelta(days=90))
    add_sessions(gone, now - timedelta(days=45))
    conn.execute("SET ROLE n8n_app")
    node = NIGHT_NODES["Recalculate"]
    values = query_parameters(node, items=[{"settings": player_settings}])
    [row] = run_node(node, *values)
    [today] = conn.execute("SELECT studio_date(now())").fetchone()
    assert (row["c"]["date"], row["c"]["players"]) == (today.isoformat(), 3)
    assert row["c"]["stage"] == {
        "new": 1,
        "active": 0,
        "at_risk": 0,
        "sleeping": 1,
        "churned": 1,
    }
    stages = conn.execute(
        "SELECT p.nickname, s.stage FROM player_segments AS s "
        "JOIN players AS p ON p.id = s.player_id "
        "WHERE s.segment_date = %s ORDER BY p.nickname",
        (today,),
    ).fetchall()
    assert stages == [
        ("FreshGear1", "new"),
        ("GoneWolf3", "churned"),
        ("SleepyCog2", "sleeping"),
    ]


def test_the_vip_tab_is_read_with_dates_as_day_numbers():
    parameters = NIGHT_NODES["VIP tab"]["parameters"]
    assert parameters["sheetName"]["value"] == "VIP players"
    # A date the VIP manager types becomes a date cell. As text it would come in
    # the sheet's locale ("21/12/2026" in en_GB, "12/21/2026" in en_US); as a
    # serial number it is the day itself. Numbers stay numbers, text stays text.
    assert parameters["options"] == {
        "outputFormatting": {
            "values": {"general": "UNFORMATTED_VALUE", "date": "SERIAL_NUMBER"}
        }
    }


def test_only_rows_with_a_player_id_go_to_the_sync(run_js):
    [(_, _, collect)] = [edge for edge in edges(NIGHT) if edge[0] == "VIP tab"]
    field = NIGHT_NODES[collect]["parameters"]["destinationFieldName"]
    expression = javascript(
        NIGHT_NODES["Sync contacts"]["parameters"]["options"]["queryReplacement"]
    )
    tab = [
        {"Player ID": 17, "Nickname": "GoldenCog7", "Last contact": 46377},
        {"Player ID": "", "Nickname": "", "Last contact": ""},  # an empty row
        {"Player ID": "  ", "Nickname": "BrassDuke"},  # a blank id
        {"Player ID": "18", "Nickname": "BrassDuke"},  # an id typed as text
        {},  # a tab with only its header gives one empty item
    ]
    [rows] = run_js(f"return ({expression});", items=[{field: tab}])
    # Blank rows are not counted as ignored: the journal shows real mistakes.
    assert json.loads(rows) == [tab[0], tab[3]]


def test_sync_contacts_takes_in_the_managers_edits(
    conn, add_player, run_node, query_parameters
):
    golden = add_player(nickname="GoldenCog7")
    brass = add_player(nickname="BrassDuke")
    for player_id in (golden, brass):
        add_vip(
            conn, player_id, last_contact=date(2026, 12, 19), notes="Prefers Telegram"
        )
    # The tab as "VIP tab" reads it: n8n adds the row's number.
    tab = [
        # Typed by the VIP manager: a date cell, its serial number, 2026-12-21.
        {
            "row_number": 2,
            "Player ID": golden,
            "Nickname": "GoldenCog7",
            "Last contact": 46377,
            "Notes": "Called, all good",
        },
        # A typo in the date: the date is ignored (the journal shows it), the
        # old one stays, and the note of the same row is still taken.
        {
            "row_number": 3,
            "Player ID": brass,
            "Nickname": "BrassDuke",
            "Last contact": "yesterday",
            "Notes": "Prefers Telegram, call after 18:00",
        },
        {"Player ID": "", "Nickname": "", "Last contact": "", "Notes": ""},
    ]
    node = NIGHT_NODES["Sync contacts"]
    field = NIGHT_NODES["Collect VIP rows"]["parameters"]["destinationFieldName"]
    values = query_parameters(node, items=[{field: tab}])
    conn.execute("SET ROLE n8n_app")
    [row] = run_node(node, *values)
    assert row["s"] == {"updated": 2, "ignored": 1}
    stored = conn.execute(
        "SELECT player_id, last_contact, notes FROM vip_players ORDER BY player_id"
    ).fetchall()
    assert stored == [
        (golden, date(2026, 12, 21), "Called, all good"),
        (brass, date(2026, 12, 19), "Prefers Telegram, call after 18:00"),
    ]


def test_vip_rows_give_the_tab_in_order_and_their_number(
    conn, add_player, add_payment, run_node
):
    node = NIGHT_NODES["VIP rows"]
    conn.execute("SET ROLE n8n_app")
    # One item even for an empty list: the journal still gets its 0.
    assert run_node(node) == [{"rows": [], "n": 0}]
    conn.execute("RESET ROLE")
    copper = add_player(nickname="CopperKnight12", vip_level=1)
    add_payment(copper, "2026-12-01 10:00+00", "19.99")
    golden = add_player(nickname="GoldenCog7", vip_level=4)
    add_payment(golden, "2026-12-02 10:00+00", "529.88")
    for player_id in (copper, golden):
        add_vip(conn, player_id)
    conn.execute("SET ROLE n8n_app")
    [row] = run_node(node)
    assert row["n"] == 2
    assert [tab_row["Nickname"] for tab_row in row["rows"]] == [
        "GoldenCog7",
        "CopperKnight12",
    ]
    # Each row is keyed by the tab's header, in its order: the write puts each
    # field in the column of its name.
    header = template_header("vip_players.csv")
    assert [list(tab_row) for tab_row in row["rows"]] == [header, header]


def test_each_row_becomes_an_item_and_no_rows_skip_the_write(run_js):
    rows = [
        {"Player ID": 7, "Nickname": "GoldenCog7", "Last contact": "2026-12-21"},
        {"Player ID": 12, "Nickname": "CopperKnight12", "Last contact": ""},
    ]
    vip_rows = {"rows": rows, "n": 2}
    code = NIGHT_NODES["Row fields"]["parameters"]["jsCode"]
    out = run_js(code, items=[vip_rows], nodes={"VIP rows": vip_rows})
    assert out == [{"json": row} for row in rows]
    left, operator, _ = condition(NIGHT_NODES["Any VIP players?"])
    assert operator == IS_TRUE
    for n, any_rows in ((0, False), (1, True), (2, True)):
        vip_rows = {"rows": rows[:n], "n": n}
        assert (
            run_js(
                f"return ({javascript(left)});",
                items=[vip_rows],
                nodes={"VIP rows": vip_rows},
            )
            is any_rows
        )


def test_the_tab_is_cleared_below_its_header_then_written_from_the_database():
    for name in ("VIP tab", "Clear VIP tab", "Write VIP tab"):
        assert NIGHT_NODES[name]["parameters"]["sheetName"]["value"] == "VIP players"
    clear = NIGHT_NODES["Clear VIP tab"]["parameters"]
    assert (clear["operation"], clear["clear"], clear["keepFirstRow"]) == (
        "clear",
        "wholeSheet",
        True,
    )
    write = NIGHT_NODES["Write VIP tab"]["parameters"]
    assert write["operation"] == "append"
    assert write["columns"]["mappingMode"] == "autoMapInputData"
    # The cells get exactly what the database has: a nickname is never taken
    # for a formula or a number, and the next night reads back what was written.
    assert write["options"] == {"cellFormat": "RAW"}


def test_each_step_of_the_night_goes_into_the_journal(conn, run_node, query_parameters):
    written = {"success": True}
    runs = [
        ("Log stale", [{"ok": True}], {}),
        ("Log segments", [{"c": {"date": "2026-12-22", "players": 13628}}], {}),
        ("Log synced", [{"s": {"updated": 3, "ignored": 1}}], {}),
        ("Log tab written", [written, written], {"VIP rows": {"rows": [], "n": 21}}),
        ("Log tab written", [written], {"VIP rows": {"rows": [], "n": 0}}),
    ]
    conn.execute("SET ROLE n8n_app")
    for name, items, nodes in runs:
        node = NIGHT_NODES[name]
        run_node(node, *query_parameters(node, items=items, nodes=nodes))
    assert conn.execute(JOURNAL).fetchall() == [
        ("players-night", None, None, "stale_data", "skipped", None),
        ("players-night", "segments", "2026-12-22", "segments_recalculated", "ok", None),
        ("players-night", None, "3 updated, 1 ignored", "vip_contacts_synced", "ok", None),
        ("players-night", None, "21", "vip_tab_written", "ok", None),
        ("players-night", None, "0", "vip_tab_written", "ok", None),
    ]  # fmt: skip
    # "Write VIP tab" passes each row on: the journal row is written once.
    assert NIGHT_NODES["Log tab written"]["executeOnce"] is True


# --- Players · Campaigns ------------------------------------------------------

NO_CAMPAIGNS = {
    "comeback_gift": {"push": 0, "control": 0},
    "favourite_pack": {"push": 0, "control": 0},
    "whale_at_risk": {"tasks": 0},
}
COMEBACK_GIFT_RO = "Ne e dor de tine! Intră în joc: te așteaptă 200 de cristale."


def setting(rows: list[dict], name: str) -> dict:
    """A row of the "Settings" tab, to change it in the test's copy."""
    return next(row for row in rows if row["Setting"] == name)


def run_now_of(entry: str) -> bool:
    """The run_now that an entry of the workflow sets: "Hourly" or "Now"."""
    [assignment] = CAMPAIGN_NODES[entry]["parameters"]["assignments"]["assignments"]
    return assignment["value"]


def written(conn) -> list[tuple]:
    """The campaign messages in the database: player, campaign, channel, text."""
    return conn.execute(
        "SELECT player_id, campaign, channel, body FROM player_messages ORDER BY id"
    ).fetchall()


@pytest.fixture
def plan(run_node, query_parameters, player_settings, campaign_rows):
    """What Plan gives in a run that came in through "Hourly" or "Now".

    The query takes now(), the moment of the test's transaction. A test may
    change its copy of the tabs before the call.
    """

    def run(entry: str) -> dict:
        node = CAMPAIGN_NODES["Plan"]
        tabs = {
            "Collect settings": {"settings": player_settings},
            "Collect campaigns": {"campaigns": campaign_rows},
        }
        nodes = {entry: {"run_now": run_now_of(entry)}, **tabs}
        values = query_parameters(node, items=[tabs["Collect campaigns"]], nodes=nodes)
        assert values[0] is run_now_of(entry)
        [row] = run_node(node, *values)
        return row["p"]

    return run


def test_campaigns_are_planned_every_hour_and_each_whale_task_is_sent():
    assert (CAMPAIGNS["id"], CAMPAIGNS["name"]) == (
        "ckPlayersCampgns",
        "Players · Campaigns",
    )
    assert edges(CAMPAIGNS) == {
        ("Every hour", 0, "Hourly"),
        ("Run now", 0, "Now"),
        ("Hourly", 0, "Settings"),
        ("Now", 0, "Settings"),
        ("Settings", 0, "Settings tab"),
        ("Settings tab", 0, "Collect settings"),
        ("Collect settings", 0, "Campaigns tab"),
        ("Campaigns tab", 0, "Collect campaigns"),
        ("Collect campaigns", 0, "Plan"),
        ("Plan", 0, "Ready?"),
        # No segments of the studio day yet: the run waits and writes nothing.
        ("Ready?", 1, "Log waiting"),
        ("Ready?", 0, "Log planned"),
        # Each new whale task goes to the team chat, one at a time.
        ("Ready?", 0, "Whale tasks"),
        ("Whale tasks", 0, "One at a time"),
        ("One at a time", 1, "Telegram task"),
        ("Telegram task", 0, "Log task sent"),
        # Telegram refused the task even after 3 tries: the journal says so.
        ("Telegram task", 1, "Log task failed"),
        ("Log task sent", 0, "Pause"),
        ("Log task failed", 0, "Pause"),
        ("Pause", 0, "One at a time"),
        # All tasks done: the run fails if Telegram refused any of them.
        ("One at a time", 0, "Stop if any failed"),
    }
    named = {
        name for source, _, target in edges(CAMPAIGNS) for name in (source, target)
    }
    assert named == set(CAMPAIGN_NODES)
    # n8n runs the branches of a node from the top down: the journal row
    # comes before the tasks.
    position = {name: node["position"] for name, node in CAMPAIGN_NODES.items()}
    assert position["Log planned"][1] < position["Whale tasks"][1]
    assert CAMPAIGN_NODES["Every hour"]["parameters"] == {
        "rule": {"interval": [{"expression": "0 * * * *", "field": "cronExpression"}]}
    }
    assert CAMPAIGN_NODES["Run now"]["parameters"] == {"inputSource": "passthrough"}
    assert CAMPAIGN_NODES["Whale tasks"]["parameters"] == {
        "fieldToSplitOut": "p.whale_tasks",
        "options": {},
    }


@pytest.mark.parametrize(("entry", "run_now"), [("Hourly", False), ("Now", True)])
def test_each_entry_says_whether_the_run_is_a_run_now(entry, run_now):
    node = CAMPAIGN_NODES[entry]
    assert (node["type"], node["typeVersion"]) == ("n8n-nodes-base.set", 3.5)
    [assignment] = node["parameters"]["assignments"]["assignments"]
    assert (assignment["name"], assignment["type"]) == ("run_now", "boolean")
    assert assignment["value"] is run_now
    # Only the flag goes on: "Include Other Input Fields" is off.
    assert node["parameters"].get("includeOtherFields", False) is False


def test_plan_takes_run_now_from_the_entry_that_ran_and_each_tab_from_its_field(
    run_js,
):
    parameters = CAMPAIGN_NODES["Plan"]["parameters"]
    assert parameters["query"] == (
        "SELECT plan_campaigns(now(), $1, $2::jsonb, $3::jsonb) AS p"
    )
    collected = {}
    for name, tab in (("Settings tab", "Settings"), ("Campaigns tab", "Campaigns")):
        assert CAMPAIGN_NODES[name]["parameters"]["sheetName"]["value"] == tab
        [(_, _, collect)] = [edge for edge in edges(CAMPAIGNS) if edge[0] == name]
        field = CAMPAIGN_NODES[collect]["parameters"]["destinationFieldName"]
        collected[collect] = {field: [{"tab": tab}]}
    expression = javascript(parameters["options"]["queryReplacement"])
    # A run comes in through one entry; the other one does not run.
    for entry, run_now in (("Hourly", False), ("Now", True)):
        values = run_js(
            f"return ({expression});",
            items=[collected["Collect campaigns"]],
            nodes={entry: {"run_now": run_now}, **collected},
        )
        # plan_campaigns(at, run_now, settings, campaigns)
        assert values[0] is run_now
        assert [json.loads(value) for value in values[1:]] == [
            [{"tab": "Settings"}],
            [{"tab": "Campaigns"}],
        ]


def test_plan_waits_for_the_segments_of_the_day_and_writes_nothing(
    conn, add_player, add_sessions, add_segment, plan
):
    [today] = conn.execute("SELECT studio_date(now())").fetchone()
    sleeping = add_player(nickname="SleepyCog2", timezone="Europe/Chisinau")
    add_sessions(sleeping, datetime.now(timezone.utc) - timedelta(days=20))
    add_segment(sleeping, today - timedelta(days=1), stage="sleeping")  # yesterday's
    conn.execute("SET ROLE n8n_app")
    # Even "Run now" waits: before the Night, nobody has a segment of the day.
    assert plan("Now") == {
        "ready": False,
        "day": today.isoformat(),
        "due": 0,
        "pushes": 0,
        "control": 0,
        "tasks": 0,
        "by_campaign": NO_CAMPAIGNS,
        "whale_tasks": [],
    }
    assert written(conn) == []


def test_hourly_takes_the_hour_that_began_and_run_now_everyone_due_today(
    conn, add_player, add_sessions, add_segment, plan, player_settings
):
    # The campaign hour is the studio's hour now. now() is the moment of the
    # test's transaction: Plan's now() is the same moment.
    hour, utc_offset, today = conn.execute(
        "SELECT extract(hour FROM now() AT TIME ZONE 'Europe/Chisinau')::int, "
        "extract(epoch FROM (now() AT TIME ZONE 'Europe/Chisinau') "
        "- (now() AT TIME ZONE 'UTC'))::int / 3600, studio_date(now())"
    ).fetchone()
    setting(player_settings, "campaign_local_hour")["Value"] = str(hour)
    setting(player_settings, "control_share_pct")["Value"] = "0"  # pushes only

    def sleeper(nickname: str, hours_ahead: int) -> int:
        # A fixed offset from UTC, so summer time never moves their clock
        # against the studio's ("Etc/GMT-2" is UTC+2: POSIX turns the sign).
        zone = f"Etc/GMT-{utc_offset + hours_ahead}"
        player_id = add_player(nickname=nickname, timezone=zone)
        add_sessions(player_id, datetime.now(timezone.utc) - timedelta(days=20))
        add_segment(player_id, today, stage="sleeping")
        return player_id

    on_time = sleeper("ClockCog1", 0)  # the studio's clock: the hour has just begun
    early = sleeper("EarlyBird2", 3)  # 3 hours ahead: their hour came 3 hours ago
    conn.execute("SET ROLE n8n_app")
    hourly = plan("Hourly")
    assert (hourly["ready"], hourly["due"], hourly["pushes"]) == (True, 1, 1)
    assert written(conn) == [(on_time, "comeback_gift", "push", COMEBACK_GIFT_RO)]
    # "Run now" takes everyone whose hour has come today: on_time has had theirs.
    everyone = plan("Now")
    assert (everyone["due"], everyone["pushes"]) == (2, 1)
    assert [row[0] for row in written(conn)] == [on_time, early]
    # A second run adds nothing.
    again = plan("Now")
    assert (again["due"], again["pushes"], again["control"], again["tasks"]) == (
        2,
        0,
        0,
        0,
    )
    assert len(written(conn)) == 2


def test_a_whale_task_goes_to_the_team_chat_as_the_database_wrote_it(
    conn,
    add_player,
    add_sessions,
    add_payment,
    add_segment,
    plan,
    player_settings,
    run_js,
):
    # Midnight in the studio's zone: by now everyone's campaign hour has come.
    setting(player_settings, "campaign_local_hour")["Value"] = "0"
    now = datetime.now(timezone.utc)
    [today] = conn.execute("SELECT studio_date(now())").fetchone()
    brass = add_player(nickname="BrassDuke", vip_level=4, timezone="Europe/Chisinau")
    add_sessions(brass, now - timedelta(days=6, hours=1))
    add_payment(brass, now - timedelta(days=10), "149.99", "crystals_huge")
    add_segment(brass, today, stage="at_risk", value_tier="whale", churn_risk="high")
    conn.execute("SET ROLE n8n_app")
    p = plan("Now")
    task = (
        "🐋 Whale at risk · for Daria Ceban (VIP manager)\n"
        "BrassDuke · ro · RO · VIP level 4\n"
        "Paid $149.99 in 30 days, $149.99 in all\n"
        "Last login 6 days ago. Churn risk: high\n"
        "No push was sent: please reach out in person."
    )
    assert (p["tasks"], p["pushes"], p["control"]) == (1, 0, 0)
    assert p["whale_tasks"] == [
        {"player_id": brass, "nickname": "BrassDuke", "text": task}
    ]
    # "Whale tasks" makes an item of each task; Telegram sends its text.
    text = javascript(CAMPAIGN_NODES["Telegram task"]["parameters"]["text"])
    assert run_js(f"return ({text});", items=p["whale_tasks"]) == task


def test_a_run_goes_on_with_the_segments_and_tasks_go_to_the_team_chat(run_js):
    assert condition(CAMPAIGN_NODES["Ready?"]) == ("={{ $json.p.ready }}", IS_TRUE, "")
    parameters = CAMPAIGN_NODES["Telegram task"]["parameters"]
    assert parameters["chatId"] == (
        "={{ $('Settings').first().json.s.telegram_team_chat_id }}"
    )
    text = javascript(parameters["text"])
    task = {"player_id": 17, "nickname": "Tom", "text": "🐋 for Tom & <Jerry>\nx"}
    assert run_js(f"return ({text});", items=[task]) == (
        "🐋 for Tom &amp; &lt;Jerry&gt;\nx"
    )


def test_whale_tasks_go_one_at_a_time_with_a_pause():
    batches = CAMPAIGN_NODES["One at a time"]
    assert (batches["type"], batches["typeVersion"]) == (
        "n8n-nodes-base.splitInBatches",
        3,
    )
    assert batches["parameters"] == {"batchSize": 1, "options": {}}
    # Telegram takes at most 20 messages a minute in a group: 60 / 20 = 3 s,
    # and 0.1 s to spare, as the reminders of the Partners module wait.
    pause = CAMPAIGN_NODES["Pause"]
    assert pause["type"] == "n8n-nodes-base.wait"
    assert pause["parameters"] == {
        "amount": 3.1,
        "resume": "timeInterval",
        "unit": "seconds",
    }
    # Output 1 sends the next task; output 0 ("done") comes after the last one.
    assert {edge for edge in edges(CAMPAIGNS) if edge[0] == "One at a time"} == {
        ("One at a time", 0, "Stop if any failed"),
        ("One at a time", 1, "Telegram task"),
    }


def test_a_task_telegram_refuses_is_logged_and_the_next_task_goes_on():
    # After its 3 tries the task leaves through the error output instead of
    # stopping the run, so the tasks after it are still sent.
    assert CAMPAIGN_NODES["Telegram task"]["onError"] == "continueErrorOutput"
    assert {edge for edge in edges(CAMPAIGNS) if edge[0] == "Telegram task"} == {
        ("Telegram task", 0, "Log task sent"),
        ("Telegram task", 1, "Log task failed"),
    }
    for name in ("Log task sent", "Log task failed"):
        assert {edge for edge in edges(CAMPAIGNS) if edge[0] == name} == {
            (name, 0, "Pause")
        }
    assert {edge for edge in edges(CAMPAIGNS) if edge[0] == "Pause"} == {
        ("Pause", 0, "One at a time")
    }


def test_each_outcome_of_a_campaign_run_goes_into_the_journal(
    conn, run_node, query_parameters
):
    day = "2026-12-22"
    waiting = {"p": {"ready": False, "day": day, "whale_tasks": []}}
    planned = {"p": {"ready": True, "day": day, "whale_tasks": []}}
    task = {"player_id": 17, "nickname": "BrassDuke", "text": "🐋 Whale at risk"}
    answer = {"ok": True, "result": {"message_id": 64}}  # what Telegram gives back
    runs = [
        ("Log waiting", [waiting], {}),
        ("Log planned", [planned], {}),
        ("Log task sent", [answer], {"One at a time": task}),
    ]
    conn.execute("SET ROLE n8n_app")
    returned = {}
    for name, items, nodes in runs:
        node = CAMPAIGN_NODES[name]
        values = query_parameters(node, items=items, nodes=nodes)
        returned[name] = run_node(node, *values)
    assert conn.execute(JOURNAL).fetchall() == [
        ("players-campaigns", None, day, "campaigns_waiting", "skipped", None),
        ("players-campaigns", None, day, "campaigns_planned", "ok", None),
        ("players-campaigns", "player", "17", "whale_task_sent", "ok", None),
    ]
    # The action goes back to "One at a time": "Stop if any failed" counts them.
    assert returned["Log task sent"] == [{"action": "whale_task_sent"}]


def test_a_task_telegram_refused_is_logged_without_the_bot_token(
    conn, run_node, query_parameters
):
    node = CAMPAIGN_NODES["Log task failed"]
    task = {"player_id": 17, "nickname": "BrassDuke", "text": "🐋 Whale at risk"}
    # The error output of "Telegram task" gives the task with Telegram's error.
    refused = {
        **task,
        "error": "Request to https://api.telegram.org/bot123456:ABC-def_g/sendMessage "
        "failed: Bad Request: chat not found",
    }
    conn.execute("SET ROLE n8n_app")
    values = query_parameters(node, items=[refused], nodes={"One at a time": task})
    assert run_node(node, *values) == [{"action": "whale_task_failed"}]
    assert conn.execute(JOURNAL).fetchall() == [
        (
            "players-campaigns",
            "player",
            "17",
            "whale_task_failed",
            "error",
            "Request to https://api.telegram.org/bot<token>/sendMessage "
            "failed: Bad Request: chat not found",
        )
    ]
    # An error without a text is still logged.
    [*_, error] = query_parameters(node, items=[task], nodes={"One at a time": task})
    assert error == "unknown error"


@pytest.fixture
def stop_if_any_failed(run_js):
    """What "Stop if any failed" of a workflow (its nodes by name) does with the
    actions its loop brought back: its output, or {"thrown": the message} when
    it stops the run."""

    def run(nodes: dict, *actions: str):
        node = nodes["Stop if any failed"]
        assert node["type"] == "n8n-nodes-base.code"
        code = node["parameters"]["jsCode"]
        caught = (
            f"try {{\n{code}\n}} catch (error) {{\n"
            "  return { thrown: error.message };\n}"
        )
        return run_js(caught, items=[{"action": action} for action in actions])

    return run


def test_the_run_ends_in_an_error_if_telegram_refused_a_task(stop_if_any_failed):
    actions = ("whale_task_sent", "whale_task_failed")
    assert stop_if_any_failed(CAMPAIGN_NODES, *actions) == {
        "thrown": "1 of 2 whale tasks could not be sent to Telegram after 3 tries. "
        "The tasks are saved and are not sent again: the VIP players tab shows "
        'them as "Open task" after the next Night. Tell the VIP manager by hand; '
        "the reasons are in automation_log."
    }
    # All sent: the run ends quietly.
    actions = ("whale_task_sent", "whale_task_sent")
    assert stop_if_any_failed(CAMPAIGN_NODES, *actions) == [{"json": {"sent": 2}}]


# --- Players · Daily results --------------------------------------------------

GOLDEN_REMINDER = (
    "⏰ VIP reminder · for Daria Ceban (VIP manager)\n"
    "GoldenCog7 (VIP level 4) has had no contact for 3 days."
)


def add_message(conn, player_id: int, campaign: str, created_at, **columns) -> None:
    """A campaign message as plan_campaigns writes it: a push, unless columns say."""
    row = {
        "player_id": player_id,
        "campaign": campaign,
        "cycle_key": created_at.isoformat(),
        "channel": "push",
        "language": "ro",
        "body": COMEBACK_GIFT_RO,
        "created_at": created_at,
        **columns,
    }
    names = ", ".join(row)
    values = ", ".join(f"%({name})s" for name in row)
    conn.execute(f"INSERT INTO player_messages ({names}) VALUES ({values})", row)


def add_result(conn, campaign: str, week_start: date, *counts: int) -> None:
    """A measured week, judged at 11:00 on Dec 21; counts: sent, control,
    sent_reached, control_reached."""
    conn.execute(
        "INSERT INTO campaign_results VALUES "
        "(%s, %s, campaign_goal(%s), %s, %s, %s, %s, '2026-12-21 09:00+00')",
        (campaign, week_start, campaign, *counts),
    )


def test_daily_results_judge_the_weeks_rewrite_the_tab_then_send_the_messages():
    assert (DAILY["id"], DAILY["name"]) == (
        "ckPlayersDailyRs",
        "Players · Daily results",
    )
    assert edges(DAILY) == {
        ("Every day at 11:00", 0, "Settings"),
        ("Run now", 0, "Settings"),
        ("Settings", 0, "Settings tab"),
        ("Settings tab", 0, "Collect settings"),
        ("Collect settings", 0, "Evaluate"),
        ("Evaluate", 0, "Log evaluated"),
        # The rows come first: if the database fails, the tab keeps its rows.
        ("Log evaluated", 0, "Results rows"),
        ("Results rows", 0, "Clear results tab"),
        ("Clear results tab", 0, "Any results?"),
        ("Any results?", 0, "Row fields"),
        ("Row fields", 0, "Write results tab"),
        ("Write results tab", 0, "Log results"),
        # No week measured yet: the tab keeps its header, and the journal says 0.
        ("Any results?", 1, "Log results"),
        # The summary comes after the evaluation: it tells the last measured week.
        ("Log results", 0, "Summary"),
        ("Summary", 0, "Telegram summary"),
        ("Telegram summary", 0, "Log summary"),
        ("Log summary", 0, "Reminders"),
        # Each reminder goes to the team chat, one at a time; none due: the end.
        ("Reminders", 0, "One at a time"),
        ("One at a time", 1, "Telegram reminder"),
        # Sent: the player is marked, so the reminder never comes again.
        ("Telegram reminder", 0, "Mark reminded"),
        ("Mark reminded", 0, "Log reminder"),
        # Telegram refused it even after 3 tries: logged and not marked.
        ("Telegram reminder", 1, "Log reminder failed"),
        ("Log reminder", 0, "Pause"),
        ("Log reminder failed", 0, "Pause"),
        ("Pause", 0, "One at a time"),
        # All reminders done: the run fails if Telegram refused any of them.
        ("One at a time", 0, "Stop if any failed"),
    }
    named = {name for source, _, target in edges(DAILY) for name in (source, target)}
    assert named == set(DAILY_NODES)
    assert DAILY_NODES["Every day at 11:00"]["parameters"] == {
        "rule": {"interval": [{"expression": "0 11 * * *", "field": "cronExpression"}]}
    }
    assert DAILY_NODES["Run now"]["parameters"] == {"inputSource": "passthrough"}


def test_summary_and_reminders_get_the_settings_tab_under_the_field_it_fills(run_js):
    assert DAILY_NODES["Settings tab"]["parameters"]["sheetName"]["value"] == "Settings"
    field = DAILY_NODES["Collect settings"]["parameters"]["destinationFieldName"]
    collected = {"Collect settings": {field: [{"tab": "Settings"}]}}
    for name in ("Summary", "Reminders"):
        values = DAILY_NODES[name]["parameters"]["options"]["queryReplacement"]
        # The item before each of them is a journal row's: the tab is read
        # from the node that collected it.
        [settings] = run_js(
            f"return ({javascript(values)});",
            items=[{"success": True}],
            nodes=collected,
        )
        assert json.loads(settings) == [{"tab": "Settings"}], name


def test_evaluate_judges_each_week_once_its_seven_days_are_over(
    conn, add_player, add_sessions, run_node, query_parameters
):
    # now() is the moment of the test's transaction: Evaluate's now() is the same.
    [now] = conn.execute("SELECT now()").fetchone()
    back = add_player(nickname="SleepyCog2")
    # Three weeks ago: the 7 days after the end of its week are over.
    sent = now - timedelta(days=21)
    add_message(conn, back, "comeback_gift", sent)
    add_sessions(back, sent + timedelta(days=1))  # he came back the next day
    late = add_player(nickname="RustyRaven")
    add_message(conn, late, "comeback_gift", now - timedelta(days=3))  # not yet
    add_sessions(late, now - timedelta(hours=1))  # the game data reaches the moment
    [week] = conn.execute(
        "SELECT date_trunc('week', %s AT TIME ZONE 'Europe/Chisinau')::date", (sent,)
    ).fetchone()
    conn.execute("SET ROLE n8n_app")
    node = DAILY_NODES["Evaluate"]
    # At the moment of the run, as the history's 11:00 judges the weeks.
    assert node["parameters"]["query"] == "SELECT evaluate_campaigns(now()) AS e"
    log = DAILY_NODES["Log evaluated"]
    [first] = run_node(node)
    assert first == {"e": {"evaluated": 1, "weeks": [week.isoformat()]}}
    measured = "SELECT campaign, week_start, sent, sent_reached FROM campaign_results"
    assert conn.execute(measured).fetchall() == [("comeback_gift", week, 1, 1)]
    run_node(log, *query_parameters(log, items=[first]))
    # The next run judges nothing twice.
    [second] = run_node(node)
    assert second == {"e": {"evaluated": 0, "weeks": []}}
    run_node(log, *query_parameters(log, items=[second]))
    assert conn.execute(JOURNAL).fetchall() == [
        ("players-daily", None, "1", "weeks_evaluated", "ok", None),
        ("players-daily", None, "0", "weeks_evaluated", "ok", None),
    ]


def test_results_rows_give_the_tab_in_order_and_their_number(conn, run_node):
    node = DAILY_NODES["Results rows"]
    conn.execute("SET ROLE n8n_app")
    # One item even with no week measured: the tab is still cleared, and the
    # journal gets its 0.
    assert run_node(node) == [{"rows": [], "n": 0}]
    conn.execute("RESET ROLE")
    add_result(conn, "favourite_pack", date(2026, 12, 7), 18, 1, 2, 0)
    add_result(conn, "comeback_gift", date(2026, 12, 7), 635, 76, 79, 4)
    add_result(conn, "comeback_gift", date(2026, 11, 30), 600, 77, 24, 4)
    conn.execute("SET ROLE n8n_app")
    [row] = run_node(node)
    assert row["n"] == 3
    # Week by week, as campaign_results_rows() gives them.
    assert [(tab_row["Week"], tab_row["Campaign"]) for tab_row in row["rows"]] == [
        ("2026-11-30", "Comeback gift"),
        ("2026-12-07", "Comeback gift"),
        ("2026-12-07", "Favourite pack"),
    ]
    # Each row is keyed by the tab's header, in its order: the write puts each
    # field in the column of its name.
    header = template_header("campaign_results.csv")
    assert [list(tab_row) for tab_row in row["rows"]] == [header] * 3
    assert row["rows"][1] == {
        "Campaign": "Comeback gift",
        "Week": "2026-12-07",
        "Goal": "came back",
        "Sent": 635,
        "Control": 76,
        "Reached goal with push, %": 12.4,
        "Reached goal in control, %": 5.3,
        "Effect, pp": 7.1,
        "Evaluated": "2026-12-21 11:00",
    }


def test_each_result_becomes_an_item_and_no_results_skip_the_write(run_js):
    rows = [
        {"Campaign": "Comeback gift", "Week": "2026-12-07", "Effect, pp": 7.1},
        {"Campaign": "Favourite pack", "Week": "2026-12-07", "Effect, pp": "too few"},
    ]
    results = {"rows": rows, "n": 2}
    code = DAILY_NODES["Row fields"]["parameters"]["jsCode"]
    out = run_js(code, items=[results], nodes={"Results rows": results})
    assert out == [{"json": row} for row in rows]
    left, operator, _ = condition(DAILY_NODES["Any results?"])
    assert operator == IS_TRUE
    for n, any_rows in ((0, False), (1, True), (2, True)):
        results = {"rows": rows[:n], "n": n}
        answer = run_js(
            f"return ({javascript(left)});",
            items=[results],
            nodes={"Results rows": results},
        )
        assert answer is any_rows


def test_the_results_tab_is_cleared_below_its_header_then_written_from_the_database():
    for name in ("Clear results tab", "Write results tab"):
        tab = DAILY_NODES[name]["parameters"]["sheetName"]["value"]
        assert tab == "Campaign results"
    clear = DAILY_NODES["Clear results tab"]["parameters"]
    assert (clear["operation"], clear["clear"], clear["keepFirstRow"]) == (
        "clear",
        "wholeSheet",
        True,
    )
    write = DAILY_NODES["Write results tab"]["parameters"]
    assert write["operation"] == "append"
    assert write["columns"]["mappingMode"] == "autoMapInputData"
    # The cells get exactly what the database has: a week stays the text
    # "2026-12-07", and a share stays the number the database computed.
    assert write["options"] == {"cellFormat": "RAW"}


def test_summary_tells_the_studio_head_about_yesterday(
    conn, add_player, run_node, query_parameters, player_settings, run_js
):
    # The studio's yesterday: its date, as the summary names it, and its noon.
    yesterday, shown, noon = conn.execute(
        "SELECT studio_date(now()) - 1, to_char(studio_date(now()) - 1, 'Mon FMDD'), "
        "(studio_date(now()) - 1 + time '12:00') AT TIME ZONE 'Europe/Chisinau'"
    ).fetchone()
    add_message(conn, add_player(), "comeback_gift", noon)
    add_message(
        conn, add_player(), "comeback_gift", noon, channel="none", is_control=True
    )
    add_message(
        conn, add_player(), "whale_at_risk", noon, channel="telegram_demo", body="🐋"
    )
    conn.execute("SET ROLE n8n_app")
    node = DAILY_NODES["Summary"]
    # At the moment of the run: "yesterday" is the studio day before it.
    assert node["parameters"]["query"] == (
        "SELECT campaign_day_summary(now(), $1::jsonb) AS s"
    )
    tabs = {"Collect settings": {"settings": player_settings}}
    values = query_parameters(node, items=[{"success": True}], nodes=tabs)
    [row] = run_node(node, *values)
    text = (
        "📣 Player campaigns · for Mihai Rotaru (studio head)\n"
        f"Yesterday, {shown}:\n"
        "• Comeback gift: 1 push, 1 in the control group\n"
        "• Whale at risk: 1 task for the VIP manager\n"
        "No week has been measured yet: a week is measured 7 days after it ends.\n"
        f"Example push (ro): {COMEBACK_GIFT_RO}"
    )
    assert row["s"] == {
        "text": text,
        "day": yesterday.isoformat(),
        "pushes": 1,
        "control": 1,
        "tasks": 1,
    }
    # "Telegram summary" sends the text the database wrote.
    send = javascript(DAILY_NODES["Telegram summary"]["parameters"]["text"])
    assert run_js(f"return ({send});", items=[row]) == text


def test_the_summary_goes_to_the_team_chat_and_a_refusal_fails_the_run(run_js):
    node = DAILY_NODES["Telegram summary"]
    parameters = node["parameters"]
    assert parameters["chatId"] == (
        "={{ $('Settings').first().json.s.telegram_team_chat_id }}"
    )
    # One message: if Telegram refuses it after 3 tries, the run fails and the
    # admin gets the alert of "System · Error alert". No error output.
    assert "onError" not in node
    text = javascript(parameters["text"])
    summary = {"s": {"text": "📣 for Tom & <Jerry>\nx", "day": "2026-12-21"}}
    assert run_js(f"return ({text});", items=[summary]) == (
        "📣 for Tom &amp; &lt;Jerry&gt;\nx"
    )


def test_reminders_come_once_for_new_vips_nobody_has_contacted(
    conn, add_player, run_node, query_parameters, player_settings, run_js
):
    [now] = conn.execute("SELECT now()").fetchone()
    golden = add_player(nickname="GoldenCog7", vip_level=4)
    add_vip(conn, golden, assigned_at=now - timedelta(days=3, hours=1))
    called = add_player(nickname="BrassDuke", vip_level=4)
    add_vip(
        conn,
        called,
        assigned_at=now - timedelta(days=5),
        last_contact=(now - timedelta(days=4)).date(),
    )
    new = add_player(nickname="IronWolf3", vip_level=4)
    add_vip(conn, new, assigned_at=now - timedelta(days=1))  # 2 days not yet over
    conn.execute("SET ROLE n8n_app")
    node = DAILY_NODES["Reminders"]
    # At the moment of the run: the 2 days are counted up to it.
    assert node["parameters"]["query"] == (
        "SELECT * FROM vip_reminders_due(now(), $1::jsonb)"
    )
    tabs = {"Collect settings": {"settings": player_settings}}
    values = query_parameters(node, items=[{"success": True}], nodes=tabs)
    [reminder] = run_node(node, *values)
    assert reminder == {
        "player_id": golden,
        "manager": "Daria Ceban",
        "text": GOLDEN_REMINDER,
    }
    # "One at a time" passes each row on; Telegram sends its text.
    send = javascript(DAILY_NODES["Telegram reminder"]["parameters"]["text"])
    assert run_js(f"return ({send});", items=[reminder]) == GOLDEN_REMINDER
    # Sent: "Mark reminded" marks the player of the item, not of Telegram's answer.
    mark = DAILY_NODES["Mark reminded"]
    answer = {"ok": True, "result": {"message_id": 64}}  # what Telegram gives back
    marked = query_parameters(mark, items=[answer], nodes={"One at a time": reminder})
    assert marked == [golden]
    assert run_node(mark, *marked) == [{"marked": 1}]
    assert conn.execute(
        "SELECT player_id FROM vip_players WHERE reminded_at = now()"
    ).fetchall() == [(golden,)]
    # The next run: no second reminder.
    assert run_node(node, *values) == []


def test_reminders_go_one_at_a_time_with_a_pause():
    # No reminder due: "Reminders" gives no item, so the loop does not start.
    assert "alwaysOutputData" not in DAILY_NODES["Reminders"]
    batches = DAILY_NODES["One at a time"]
    assert (batches["type"], batches["typeVersion"]) == (
        "n8n-nodes-base.splitInBatches",
        3,
    )
    assert batches["parameters"] == {"batchSize": 1, "options": {}}
    # Telegram takes at most 20 messages a minute in a group: 60 / 20 = 3 s,
    # and 0.1 s to spare, as the reminders of the Partners module wait.
    pause = DAILY_NODES["Pause"]
    assert pause["type"] == "n8n-nodes-base.wait"
    assert pause["parameters"] == {
        "amount": 3.1,
        "resume": "timeInterval",
        "unit": "seconds",
    }
    # Output 1 sends the next reminder; output 0 ("done") comes after the last.
    assert {edge for edge in edges(DAILY) if edge[0] == "One at a time"} == {
        ("One at a time", 0, "Stop if any failed"),
        ("One at a time", 1, "Telegram reminder"),
    }


def test_a_reminder_telegram_refuses_is_logged_unmarked_and_the_next_goes_on():
    node = DAILY_NODES["Telegram reminder"]
    assert node["parameters"]["chatId"] == (
        "={{ $('Settings').first().json.s.telegram_team_chat_id }}"
    )
    # After its 3 tries the reminder leaves through the error output instead of
    # stopping the run, so the reminders after it are still sent.
    assert node["onError"] == "continueErrorOutput"
    assert {edge for edge in edges(DAILY) if edge[0] == "Telegram reminder"} == {
        ("Telegram reminder", 0, "Mark reminded"),
        ("Telegram reminder", 1, "Log reminder failed"),
    }
    # A refused reminder is not marked: tomorrow's run sends it again.
    assert {edge for edge in edges(DAILY) if edge[0] == "Log reminder failed"} == {
        ("Log reminder failed", 0, "Pause")
    }
    assert {edge for edge in edges(DAILY) if edge[0] == "Log reminder"} == {
        ("Log reminder", 0, "Pause")
    }


def test_each_step_of_the_daily_results_goes_into_the_journal(
    conn, run_node, query_parameters
):
    row = {"Campaign": "Comeback gift", "Week": "2026-12-07"}
    reminder = {"player_id": 17, "manager": "Daria Ceban", "text": GOLDEN_REMINDER}
    runs = [
        ("Log evaluated", [{"e": {"evaluated": 2, "weeks": ["2026-12-07"]}}], {}),
        # "Write results tab" passes on each row it wrote.
        ("Log results", [row, row], {"Results rows": {"rows": [], "n": 6}}),
        ("Log results", [{"rows": [], "n": 0}], {"Results rows": {"rows": [], "n": 0}}),
        ("Log summary", [{"ok": True, "result": {"message_id": 64}}], {}),
        ("Log reminder", [{"marked": 1}], {"One at a time": reminder}),
    ]
    conn.execute("SET ROLE n8n_app")
    returned = {}
    for name, items, nodes in runs:
        node = DAILY_NODES[name]
        values = query_parameters(node, items=items, nodes=nodes)
        returned[name] = run_node(node, *values)
    assert conn.execute(JOURNAL).fetchall() == [
        ("players-daily", None, "2", "weeks_evaluated", "ok", None),
        ("players-daily", None, "6", "results_tab_written", "ok", None),
        ("players-daily", None, "0", "results_tab_written", "ok", None),
        ("players-daily", None, None, "summary_sent", "ok", None),
        ("players-daily", "player", "17", "vip_reminder_sent", "ok", None),
    ]
    # The journal row of the tab is written once, not once per row.
    assert DAILY_NODES["Log results"]["executeOnce"] is True
    # The action goes back to "One at a time": "Stop if any failed" counts them.
    assert returned["Log reminder"] == [{"action": "vip_reminder_sent"}]


def test_a_reminder_telegram_refused_is_logged_without_the_bot_token(
    conn, run_node, query_parameters
):
    node = DAILY_NODES["Log reminder failed"]
    reminder = {"player_id": 17, "manager": "Daria Ceban", "text": GOLDEN_REMINDER}
    # The error output of "Telegram reminder" gives the item with Telegram's error.
    refused = {
        **reminder,
        "error": "Request to https://api.telegram.org/bot123456:ABC-def_g/sendMessage "
        "failed: Bad Request: chat not found",
    }
    conn.execute("SET ROLE n8n_app")
    values = query_parameters(node, items=[refused], nodes={"One at a time": reminder})
    assert run_node(node, *values) == [{"action": "vip_reminder_failed"}]
    assert conn.execute(JOURNAL).fetchall() == [
        (
            "players-daily",
            "player",
            "17",
            "vip_reminder_failed",
            "error",
            "Request to https://api.telegram.org/bot<token>/sendMessage "
            "failed: Bad Request: chat not found",
        )
    ]
    # An error without a text is still logged.
    [*_, error] = query_parameters(
        node, items=[reminder], nodes={"One at a time": reminder}
    )
    assert error == "unknown error"


def test_the_run_ends_in_an_error_if_telegram_refused_a_reminder(stop_if_any_failed):
    actions = ("vip_reminder_sent", "vip_reminder_failed")
    assert stop_if_any_failed(DAILY_NODES, *actions) == {
        "thrown": "1 of 2 VIP reminders could not be sent to Telegram after 3 tries. "
        "They stay unmarked and go out with tomorrow's 11:00 run. "
        'The reasons are in automation_log (action "vip_reminder_failed").'
    }
    # All sent: the run ends quietly.
    actions = ("vip_reminder_sent", "vip_reminder_sent")
    assert stop_if_any_failed(DAILY_NODES, *actions) == [{"json": {"sent": 2}}]
