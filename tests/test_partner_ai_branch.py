"""The AI branch of "Partners · Process application" without n8n.

The paths between its nodes, the settings of the Claude request, and the SQL of
its Postgres nodes, run as they stand in the workflow file.
"""

import json
import re

import pytest
from psycopg.rows import dict_row

from ops.n8n import WORKFLOWS_DIR

TEXT = (WORKFLOWS_DIR / "partners-process.json").read_text(encoding="utf-8")
WORKFLOW = json.loads(TEXT)
NODES = {node["name"]: node for node in WORKFLOW["nodes"]}


def next_nodes(name: str) -> list[tuple[int, str]]:
    """The nodes a node hands its items to, as (output number, node name)."""
    outputs = WORKFLOW["connections"].get(name, {}).get("main", [])
    return [
        (number, link["node"])
        for number, output in enumerate(outputs)
        for link in output
    ]


def paths(start: str, end: str, walked: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    """Every way from one node to another, as the names of the nodes on the way."""
    if start in walked:
        return []
    walked += (start,)
    if start == end:
        return [walked]
    return [path for _, node in next_nodes(start) for path in paths(node, end, walked)]


def test_every_path_to_save_fields_carries_the_fields():
    # Save fields saves $json.f of its input: the rules' fields as Fields made
    # them, or the fields Merge made from the rules and the answer.
    assert {path[-2] for path in paths("Fields", "Save fields")} == {
        "AI needed?",
        "Merge",
    }
    assert next_nodes("AI needed?") == [(0, "Build Claude request"), (1, "Save fields")]
    assert (
        "JSON.stringify($json.f)"
        in (NODES["Save fields"]["parameters"]["options"]["queryReplacement"])
    )
    for name in ("Fields", "Merge"):
        assert NODES[name]["parameters"]["query"].endswith(" AS f"), name


def test_every_answer_is_validated_logged_and_merged():
    # An answer and a failed request take the same way: the journal gets one row
    # either way, and the fields are merged (without an answer: the rules').
    assert next_nodes("Claude: extract fields") == [
        (0, "Read answer"),
        (1, "AI failed"),
    ]
    found = paths("Build Claude request", "Save fields")
    assert {path[2] for path in found} == {"Read answer", "AI failed"}
    assert {path[3:] for path in found} == {
        ("Validate", "Log AI result", "Merge", "Save fields")
    }


def test_the_ai_runs_only_for_free_text_while_it_is_on():
    conditions = NODES["AI needed?"]["parameters"]["conditions"]
    assert conditions["combinator"] == "and"
    assert [
        (item["leftValue"], item["operator"]["operation"], item["rightValue"])
        for item in conditions["conditions"]
    ] == [
        ("={{ $('Start').first().json.channel }}", "notEquals", "form"),
        ("={{ $('Settings').first().json.s.ai_enabled }}", "equals", "true"),
    ]


def test_the_claude_request_follows_the_api_rules():
    node = NODES["Claude: extract fields"]
    parameters = node["parameters"]
    assert (parameters["method"], parameters["url"]) == (
        "POST",
        "https://api.anthropic.com/v1/messages",
    )
    # The key is only in the n8n credential: Header Auth with x-api-key.
    assert (parameters["authentication"], parameters["genericAuthType"]) == (
        "genericCredentialType",
        "httpHeaderAuth",
    )
    assert node["credentials"] == {
        "httpHeaderAuth": {"id": "ckAnthropicKey01", "name": "Claude API key"}
    }
    assert {
        header["name"]: header["value"]
        for header in parameters["headerParameters"]["parameters"]
    } == {
        "anthropic-version": "2026-10-21",
        "anthropic-beta": "server-side-fallback-2026-07-01",
        "content-type": "application/json",
    }
    assert parameters["jsonBody"] == "={{ JSON.stringify($json.body) }}"
    assert parameters["options"]["timeout"] == 60000
    assert (
        node["retryOnFail"],
        node["maxTries"],
        node["waitBetweenTries"],
        node["onError"],
    ) == (True, 3, 5000, "continueErrorOutput")
    for forbidden in ("sk-ant", "x-api-key", "temperature", "top_p", "top_k"):
        assert forbidden not in TEXT


def test_only_a_request_that_failed_brings_the_daily_alert():
    # AI failed means Claude could not be reached after 3 tries. A refusal or
    # an unusable answer comes through Read answer: it concerns one
    # application, which already gets manual_review.
    assert set(next_nodes("AI failed")) == {(0, "Validate"), (0, "Mark AI alerted")}
    assert paths("Claude: extract fields", "Mark AI alerted") == [
        ("Claude: extract fields", "AI failed", "Mark AI alerted")
    ]
    assert paths("Read answer", "Mark AI alerted") == []
    # The alert branch runs first: n8n (executionOrder v1) runs the branches of
    # one output from the top node down, each to its end. So a failure in the
    # alert fails the attempt before the application is saved and registered,
    # and Process still ends with Log finished.
    assert WORKFLOW["settings"]["executionOrder"] == "v1"
    alert, validate = NODES["Mark AI alerted"], NODES["Validate"]
    assert alert["position"][1] < validate["position"][1]
    # Mark first, then send; only the first failure in 24 hours goes on.
    assert next_nodes("Mark AI alerted") == [(0, "First today?")]
    [condition] = NODES["First today?"]["parameters"]["conditions"]["conditions"]
    assert (condition["leftValue"], condition["operator"]) == (
        "={{ $json.first }}",
        {"operation": "true", "singleValue": True, "type": "boolean"},
    )
    assert next_nodes("First today?") == [(0, "Compose AI alert")]
    assert next_nodes("Compose AI alert") == [(0, "Telegram AI alert")]
    # An alert Telegram did not take is logged, and the run goes on.
    assert next_nodes("Telegram AI alert") == [(1, "Log AI alert not sent")]
    assert next_nodes("Log AI alert not sent") == []


def test_the_claude_alert_goes_to_the_admin_like_the_error_alert():
    error_alert = json.loads(
        (WORKFLOWS_DIR / "system-error-alert.json").read_text(encoding="utf-8")
    )
    [admin] = [
        node for node in error_alert["nodes"] if node["name"] == "Telegram admin"
    ]
    node = NODES["Telegram AI alert"]
    assert node["parameters"] == admin["parameters"]
    assert node["parameters"]["chatId"] == (
        "={{ $('Settings').first().json.s.telegram_admin_chat_id }}"
    )
    assert node["credentials"] == NODES["Telegram hot"]["credentials"]
    settings = ("retryOnFail", "maxTries", "waitBetweenTries", "onError")
    assert [node[key] for key in settings] == [True, 3, 2000, "continueErrorOutput"]


def test_postgres_nodes_retry_three_times():
    for name, node in NODES.items():
        if node["type"] == "n8n-nodes-base.postgres":
            retries = (node["retryOnFail"], node["maxTries"], node["waitBetweenTries"])
            assert retries == (True, 3, 2000), name


def run_node(conn, name: str, *params) -> list[dict]:
    """Run the query of a Postgres node: $1, $2, ... are its Query Parameters."""
    query = re.sub(r"\$(\d+)", r"%(p\1)s", NODES[name]["parameters"]["query"])
    cursor = conn.cursor(row_factory=dict_row)
    cursor.execute(query, {f"p{i}": value for i, value in enumerate(params, 1)})
    return cursor.fetchall() if cursor.description else []


ANSWER = {
    "nickname": "IronWolf",
    "platform": "youtube",
    "channel_url": "https://www.youtube.com/@IronWolf",
    "contact": None,
    "audience_size": 120000,
    "audience_language": "ru",
    "audience_country": "MD",
    "offer": "Review of the new kingdom",
}
RULES = {
    "nickname": None,
    "platform": "youtube",
    "channel_url": None,
    "contact": "ironwolf@example.com",
    "audience_size": None,
    "audience_language": None,
    "audience_country": None,
    "offer": None,
    "message_language": "ru",
    "flag": "manual_review",
}


def test_validate_passes_a_usable_answer_on(conn):
    [row] = run_node(conn, "Validate", json.dumps(ANSWER), "end_turn")
    assert row["ai"] == ANSWER
    assert row["reason"] is None


@pytest.mark.parametrize(
    ("answer", "stop_reason", "reason"),
    [
        (None, "refusal", "refusal"),
        (None, "max_tokens", "max_tokens"),
        (None, "invalid_json", "invalid_json"),
        (None, "Bad request - please check your parameters", "Bad request - please check your parameters"),
        (None, None, "no answer"),
        (json.dumps([1, 2]), "end_turn", "no usable fields"),
        (json.dumps({key: None for key in ANSWER}), "end_turn", "no usable fields"),
    ],
)  # fmt: skip
def test_validate_says_why_an_answer_is_unusable(conn, answer, stop_reason, reason):
    assert run_node(conn, "Validate", answer, stop_reason) == [
        {"ai": None, "reason": reason}
    ]


def test_merge_takes_the_answer_and_drops_the_flag(conn):
    [row] = run_node(conn, "Merge", json.dumps(RULES), json.dumps(ANSWER))
    assert row["f"] == {**RULES, **ANSWER, "flag": None, "contact": RULES["contact"]}


def test_merge_without_an_answer_keeps_the_rules_and_their_flag(conn):
    # SQL NULL, not the JSON text "null": the node passes null for "no answer".
    assert run_node(conn, "Merge", json.dumps(RULES), None) == [{"f": RULES}]


@pytest.mark.parametrize(
    ("action", "result", "error"),
    [("ai_extracted", "ok", None), ("ai_failed", "error", "refusal")],
)
def test_log_ai_result_writes_one_journal_row(conn, action, result, error):
    params = ("partners-process", "partner_inbox", "712", action, result, error)
    assert run_node(conn, "Log AI result", *params) == []
    row = (
        conn.cursor(row_factory=dict_row)
        .execute(
            "SELECT workflow, entity_type, entity_id, action, result, error FROM automation_log"
        )
        .fetchone()
    )
    assert row == dict(
        zip(
            ("workflow", "entity_type", "entity_id", "action", "result", "error"),
            params,
        )
    )


def test_mark_ai_alerted_lets_one_alert_a_day_through(conn):
    assert run_node(conn, "Mark AI alerted", 812) == [{"first": True}]
    assert run_node(conn, "Mark AI alerted", 813) == [{"first": False}]


def test_log_ai_alert_not_sent_writes_one_journal_row(conn):
    params = (
        "partners-process",
        "partner_inbox",
        "812",
        "alert_failed",
        "error",
        "Telegram: Bad Request: chat not found",
    )
    assert run_node(conn, "Log AI alert not sent", *params) == []
    row = (
        conn.cursor(row_factory=dict_row)
        .execute(
            "SELECT workflow, entity_type, entity_id, action, result, error FROM automation_log"
        )
        .fetchone()
    )
    assert row == dict(
        zip(
            ("workflow", "entity_type", "entity_id", "action", "result", "error"),
            params,
        )
    )
