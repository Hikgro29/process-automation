"""One dispatcher batch without n8n: the claim renewal and the failed step.

The queries of "Partners · Process application" and "Partners · Dispatch" run as
they stand in the workflow files.
"""

import json

from ops.n8n import WORKFLOWS_DIR


def load(file_name: str) -> dict:
    return json.loads((WORKFLOWS_DIR / file_name).read_text(encoding="utf-8"))


PROCESS = load("partners-process.json")
DISPATCH = load("partners-dispatch.json")


def node(workflow: dict, name: str) -> dict:
    return {item["name"]: item for item in workflow["nodes"]}[name]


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


def test_a_failed_application_keeps_its_failed_step_while_the_batch_goes_on(
    conn, run_node
):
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
    run_node(node(DISPATCH, "Claim"))
    # Process each runs the batch in id order, every run starting with Renew
    # claims. The first application logs four steps and fails at Telegram; the
    # other two finish.
    renewed = []
    for inbox_id in batch:
        renewed += run_node(node(PROCESS, "Renew claims"), inbox_id)
        if inbox_id == batch[0]:
            for action in ("registered", "scored", "routed", "sheet_upserted"):
                conn.execute(
                    "INSERT INTO automation_log "
                    "(workflow, entity_type, entity_id, action, result) "
                    "VALUES ('partners-process', 'partner_inbox', %s, %s, 'ok')",
                    (str(inbox_id), action),
                )
        else:
            run_node(node(PROCESS, "Finish"), inbox_id)
    assert renewed == [{"renewed": 3}, {"renewed": 2}, {"renewed": 1}]
    # The failed application reaches Mark failed only after the whole batch.
    # Its step comes from the journal rows logged since its claim, so the later
    # renewals must not move that claim past them.
    [failed] = run_node(
        node(DISPATCH, "Mark failed"),
        batch[0],
        "Bad request - please check your parameters",
    )
    assert failed["last_step"] == "sheet_upserted"  # then the message step


def test_a_failed_application_comes_back_with_its_partners_category(
    conn, add_partner, run_node
):
    # The admin alert names the message step of the partner's path: "Telegram
    # hot" for a new hot partner, "Queued for digest" for warm and cold.
    for category in ("hot", "warm", None):
        partner_id = add_partner(category=category) if category else None
        inbox_id = conn.execute(
            "INSERT INTO partner_inbox (channel, external_id, partner_id, status) "
            "VALUES ('form', gen_random_uuid()::text, %s, 'processing') RETURNING id",
            (partner_id,),
        ).fetchone()[0]
        [failed] = run_node(node(DISPATCH, "Mark failed"), inbox_id, "Telegram is down")
        assert failed["category"] == category
        assert failed["reason"] == "Telegram is down"
