"""One dispatcher batch without n8n: the claim renewal and the failed step.

The queries of "Partners · Process application" and "Partners · Dispatch" run as
they stand in the workflow files.
"""

import json
import re

from psycopg.rows import dict_row

from ops.n8n import WORKFLOWS_DIR


def load(file_name: str) -> dict:
    return json.loads((WORKFLOWS_DIR / file_name).read_text(encoding="utf-8"))


PROCESS = load("partners-process.json")
DISPATCH = load("partners-dispatch.json")


def node(workflow: dict, name: str) -> dict:
    return {item["name"]: item for item in workflow["nodes"]}[name]


def run_query(conn, workflow: dict, name: str, *params) -> list[dict]:
    """Run the query of a Postgres node: $1, $2, ... are its Query Parameters."""
    query = node(workflow, name)["parameters"]["query"]
    cursor = conn.cursor(row_factory=dict_row)
    cursor.execute(
        re.sub(r"\$(\d+)", r"%(p\1)s", query),
        {f"p{i}": value for i, value in enumerate(params, 1)},
    )
    return cursor.fetchall() if cursor.description else []


def test_process_renews_the_claims_before_anything_else():
    connections = PROCESS["connections"]
    assert connections["Start"]["main"] == [
        [{"index": 0, "node": "Renew claims", "type": "main"}]
    ]
    assert connections["Renew claims"]["main"] == [
        [{"index": 0, "node": "Settings", "type": "main"}]
    ]
    parameters = node(PROCESS, "Renew claims")["parameters"]
    assert parameters["query"] == "SELECT renew_inbox_claims($1) AS renewed"
    assert (
        parameters["options"]["queryReplacement"]
        == "={{ [$('Start').first().json.id] }}"
    )


def test_a_failed_application_keeps_its_failed_step_while_the_batch_goes_on(conn):
    # n8n runs each query in a transaction of its own, so the clock moves
    # between them, and now() with it.
    conn.autocommit = True
    batch = [
        conn.execute(
            "INSERT INTO partner_inbox (channel, external_id) "
            "VALUES ('form', gen_random_uuid()::text) RETURNING id"
        ).fetchone()[0]
        for _ in range(3)
    ]
    run_query(conn, DISPATCH, "Claim")
    # Process each runs the batch in id order, every run starting with Renew
    # claims. The first application logs four steps and fails at Notify; the
    # other two finish.
    renewed = []
    for inbox_id in batch:
        renewed += run_query(conn, PROCESS, "Renew claims", inbox_id)
        if inbox_id == batch[0]:
            for action in ("registered", "scored", "routed", "sheet_upserted"):
                conn.execute(
                    "INSERT INTO automation_log "
                    "(workflow, entity_type, entity_id, action, result) "
                    "VALUES ('partners-process', 'partner_inbox', %s, %s, 'ok')",
                    (str(inbox_id), action),
                )
        else:
            run_query(conn, PROCESS, "Finish", inbox_id)
    assert renewed == [{"renewed": 3}, {"renewed": 2}, {"renewed": 1}]
    # The failed application reaches Mark failed only after the whole batch.
    # Its step comes from the journal rows logged since its claim, so the later
    # renewals must not move that claim past them.
    [failed] = run_query(
        conn,
        DISPATCH,
        "Mark failed",
        batch[0],
        "Bad request - please check your parameters",
    )
    assert failed["last_step"] == "sheet_upserted"  # the alert names "Notify"
