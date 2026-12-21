"""The Players workflows of n8n, checked without n8n.

"Players · VIP level" raises a player's VIP level after a payment. The game
reports the payment to its webhook, and the nightly "Players · Payment check"
hands it the payments whose report was lost. Each test reads the workflow
files, so it checks what ships: the settings, the retries, the Telegram
escaping, no ids or keys in the files, the JavaScript of the nodes under
Node.js (the run_js fixtures of tests/conftest.py) and the query of every
Postgres node on a test database, with the parameters the workflow gives it
(run_node and query_parameters).
"""

import json
import re

import pytest

from ops.n8n import WORKFLOWS_DIR, called_workflows


def load(file_name: str) -> dict:
    return json.loads((WORKFLOWS_DIR / file_name).read_text(encoding="utf-8"))


WORKFLOWS = {
    "players-vip.json": load("players-vip.json"),
    "players-payment-check.json": load("players-payment-check.json"),
}
VIP = WORKFLOWS["players-vip.json"]
CHECK = WORKFLOWS["players-payment-check.json"]
VIP_NODES = {node["name"]: node for node in VIP["nodes"]}
CHECK_NODES = {node["name"]: node for node in CHECK["nodes"]}

RETRIED = {
    "n8n-nodes-base.postgres",
    "n8n-nodes-base.googleSheets",
    "n8n-nodes-base.telegram",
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


# --- Both workflows ---------------------------------------------------------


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
def test_tabs_are_read_by_name_from_the_players_sheet(file_name):
    workflow = WORKFLOWS[file_name]
    for node in nodes_of(workflow, "n8n-nodes-base.googleSheets"):
        assert node["credentials"] == {
            "googleApi": {"id": "ckGoogleSheets01", "name": "Google service account"}
        }
        parameters = node["parameters"]
        assert parameters["authentication"] == "serviceAccount"
        assert "operation" not in parameters  # Get Row(s), the default
        assert parameters["documentId"] == {
            "__rl": True,
            "mode": "id",
            "value": "={{ $('Settings').first().json.s.players_sheet_id }}",
        }
        assert parameters["sheetName"]["mode"] == "name"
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


@pytest.mark.parametrize("nodes", [VIP_NODES, CHECK_NODES], ids=["vip", "check"])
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
