"""The ops commands without Docker or network: pure helpers, the rest against fakes."""

import json
import os
import re
import shutil
import stat
import subprocess
import urllib.error
import uuid

import pytest

from ops import n8n, tunnel
from ops.env import ROOT, read_env, set_env_value
from ops.n8n import (
    WORKFLOW_FILES,
    WORKFLOWS_DIR,
    ai_status,
    app_settings,
    bot_webhook_problem,
    build_credentials,
    chats_from_updates,
    check_bot_webhook,
    normalize_workflow,
    publish_order,
    with_public_trigger_ids,
    with_secret_trigger_ids,
    workflow_json,
)
from ops.tunnel import find_tunnel_url

ENV = {
    "POSTGRES_DB": "game",
    "N8N_DB_PASSWORD": "db-secret",
    "PARTNER_INTAKE_TOKEN": "intake-secret",
    "GAME_WEBHOOK_TOKEN": "game-secret",
}


def test_set_env_value_replaces_the_line_and_keeps_the_rest(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "# Tunnel\nN8N_WEBHOOK_URL=https://old-a-b.trycloudflare.com/\nPOSTGRES_DB=game\n"
    )
    assert set_env_value(env, "N8N_WEBHOOK_URL", "https://new-c-d.trycloudflare.com/")
    assert env.read_text() == (
        "# Tunnel\nN8N_WEBHOOK_URL=https://new-c-d.trycloudflare.com/\nPOSTGRES_DB=game\n"
    )


def test_set_env_value_appends_a_missing_key(tmp_path):
    env = tmp_path / ".env"
    env.write_text("POSTGRES_DB=game")  # no newline at the end
    assert set_env_value(env, "N8N_WEBHOOK_URL", "https://a-b.trycloudflare.com/")
    assert (
        env.read_text()
        == "POSTGRES_DB=game\nN8N_WEBHOOK_URL=https://a-b.trycloudflare.com/\n"
    )


def test_set_env_value_reports_no_change(tmp_path):
    env = tmp_path / ".env"
    env.write_text("N8N_WEBHOOK_URL=https://a-b.trycloudflare.com/\n")
    assert not set_env_value(env, "N8N_WEBHOOK_URL", "https://a-b.trycloudflare.com/")


def test_set_env_value_keeps_the_file_permissions(tmp_path):
    env = tmp_path / ".env"
    env.write_text("POSTGRES_DB=game\n")
    for mode in (0o600, 0o640):
        env.chmod(mode)
        assert set_env_value(
            env, "N8N_WEBHOOK_URL", f"https://mode-{mode:o}.trycloudflare.com/"
        )
        assert stat.S_IMODE(env.stat().st_mode) == mode
    # A new file holds secrets too: only its owner may read it.
    new = tmp_path / "new.env"
    assert set_env_value(new, "POSTGRES_DB", "game")
    assert stat.S_IMODE(new.stat().st_mode) == 0o600
    assert sorted(path.name for path in tmp_path.iterdir()) == [".env", "new.env"]


def test_set_env_value_replaces_the_file_in_one_step(tmp_path, monkeypatch):
    # The new text goes into a temporary file that then takes the place of
    # .env: a crash leaves the old file or the new one, never half of it.
    env = tmp_path / ".env"
    env.write_text(
        "POSTGRES_DB=game\nN8N_WEBHOOK_URL=https://old-a-b.trycloudflare.com/\n"
    )
    before = env.read_text()

    def crash(source, target):
        raise OSError("No space left on device")

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError, match="No space left"):
        set_env_value(env, "N8N_WEBHOOK_URL", "https://new-c-d.trycloudflare.com/")
    assert env.read_text() == before
    assert [path.name for path in tmp_path.iterdir()] == [".env"]  # nothing left over


@pytest.mark.skipif(
    shutil.which("git") is None or not (ROOT / ".git").exists(),
    reason="needs git and the repository",
)
def test_a_temporary_env_file_left_behind_is_ignored_by_git(tmp_path, monkeypatch):
    # A process killed between the write and the replace leaves the temporary
    # file next to .env, with the same secrets: git must ignore it like .env.
    names = []
    replace = os.replace

    def remember(source, target):
        names.append(os.path.basename(source))
        replace(source, target)

    monkeypatch.setattr(os, "replace", remember)
    set_env_value(tmp_path / ".env", "POSTGRES_DB", "game")
    [name] = names
    ignored = subprocess.run(
        ["git", "check-ignore", "--quiet", "--no-index", name],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ignored.returncode == 0, f"{name} is not ignored: {ignored.stderr}"


def test_read_env_gives_empty_strings_and_skips_comments(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# TELEGRAM_BOT_TOKEN=old\nTELEGRAM_BOT_TOKEN=\nPOSTGRES_DB=game\n")
    assert read_env(env) == {"TELEGRAM_BOT_TOKEN": "", "POSTGRES_DB": "game"}
    assert read_env(tmp_path / "missing.env") == {}


# Lines in the format of a cloudflared 2026.12.2 log, with made-up addresses:
# the container was started twice.
TUNNEL_LOG = """\
2026-12-19T12:02:21Z INF Requesting new quick Tunnel on trycloudflare.com...
2026-12-19T12:02:26Z INF |  https://amber-lantern-quietly-harbor.trycloudflare.com    |
2026-12-19T12:03:29Z INF Tunnel server stopped
2026-12-19T12:03:31Z INF Requesting new quick Tunnel on trycloudflare.com...
2026-12-19T12:03:36Z INF |  Your quick Tunnel has been created! Visit it at (it may take some time to be reachable):  |
2026-12-19T12:03:36Z INF |  https://copper-gears-winding-clockwork.trycloudflare.com  |
"""


def test_find_tunnel_url_takes_the_last_address():
    assert (
        find_tunnel_url(TUNNEL_LOG)
        == "https://copper-gears-winding-clockwork.trycloudflare.com"
    )


def test_find_tunnel_url_ignores_service_hosts():
    # What cloudflared 2026.12.2 printed in a container without network access.
    failed = (
        'failed to request quick Tunnel: Post "https://api.trycloudflare.com/tunnel": '
        "dial tcp: lookup api.trycloudflare.com on 192.168.65.7:53: "
        "dial udp 192.168.65.7:53: connect: network is unreachable\n"
    )
    assert find_tunnel_url(failed) is None
    assert find_tunnel_url("") is None


@pytest.mark.parametrize(("exit_code", "ready"), [(0, True), (1, False)])
def test_tunnel_ready_is_what_cloudflared_says(monkeypatch, exit_code, ready):
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, exit_code)

    monkeypatch.setattr(tunnel.subprocess, "run", run)
    assert tunnel.tunnel_ready() is ready
    # cloudflared's own check: exit code 0 only with a live connection to Cloudflare.
    assert commands[0][-5:] == [
        "cloudflared",
        "tunnel",
        "--metrics",
        tunnel.METRICS,
        "ready",
    ]


def fake_tunnel(monkeypatch, tmp_path, starts):
    """sync() against a fake cloudflared container, no Docker.

    starts: (address in the log, connected to Cloudflare) for the first start and
    for each restart after it.
    """
    state = {"start": 0, "calls": [], "env": tmp_path / ".env"}
    state["env"].write_text("N8N_WEBHOOK_URL=https://old-a-b.trycloudflare.com/\n")

    def compose(*args, capture=False):
        state["calls"].append(args)
        if "restart" in args:
            state["start"] += 1
        return ""

    monkeypatch.setattr(tunnel, "compose", compose)
    monkeypatch.setattr(
        tunnel, "tunnel_log", lambda: f"INF |  {starts[state['start']][0]}  |\n"
    )
    monkeypatch.setattr(tunnel, "tunnel_ready", lambda: starts[state["start"]][1])
    monkeypatch.setattr(tunnel, "wait_for_n8n", lambda: None)
    monkeypatch.setattr(tunnel, "ENV_PATH", state["env"])
    monkeypatch.setattr(tunnel, "READY_WAIT_S", 0)
    monkeypatch.setattr(tunnel.time, "sleep", lambda seconds: None)
    return state


def test_sync_keeps_a_connected_tunnel(monkeypatch, tmp_path, capsys):
    state = fake_tunnel(
        monkeypatch, tmp_path, [("https://old-a-b.trycloudflare.com", True)]
    )
    tunnel.sync()
    assert not [call for call in state["calls"] if "restart" in call]
    assert ("up", "-d", "n8n") not in state["calls"]
    assert state["env"].read_text() == (
        "N8N_WEBHOOK_URL=https://old-a-b.trycloudflare.com/\n"
    )
    assert "New tunnel address" not in capsys.readouterr().out


def test_sync_replaces_a_tunnel_that_cloudflare_dropped(monkeypatch, tmp_path, capsys):
    # After a long network break Cloudflare forgets a quick tunnel: the container
    # keeps running with the old address in its log ("Tunnel not found") and never
    # connects again. A restart gets a new tunnel with a new address.
    state = fake_tunnel(
        monkeypatch,
        tmp_path,
        [
            ("https://old-a-b.trycloudflare.com", False),
            ("https://new-c-d.trycloudflare.com", True),
        ],
    )
    tunnel.sync()
    assert ("--profile", "tunnel", "restart", "tunnel") in state["calls"]
    assert state["env"].read_text() == (
        "N8N_WEBHOOK_URL=https://new-c-d.trycloudflare.com/\n"
    )
    assert ("up", "-d", "n8n") in state["calls"]
    out = capsys.readouterr().out
    assert "no connection to Cloudflare" in out
    assert "make n8n-deploy" in out


def test_sync_stops_when_the_new_tunnel_does_not_connect(monkeypatch, tmp_path):
    fake_tunnel(
        monkeypatch,
        tmp_path,
        [
            ("https://old-a-b.trycloudflare.com", False),
            ("https://new-c-d.trycloudflare.com", False),
        ],
    )
    with pytest.raises(SystemExit) as stop:
        tunnel.sync()
    assert stop.value.code == tunnel.NO_TUNNEL


def test_credentials_without_optional_values():
    postgres, token, game, claude = build_credentials(ENV)
    assert (postgres["id"], postgres["name"], postgres["type"]) == (
        "ckPostgresGame01",
        "Game database (n8n_app)",
        "postgres",
    )
    assert postgres["data"] == {
        "host": "postgres",
        "port": 5432,
        "database": "game",
        "user": "n8n_app",
        "password": "db-secret",
        "ssl": "disable",
    }
    assert (token["id"], token["type"]) == ("ckIntakeToken001", "httpHeaderAuth")
    assert token["data"] == {"name": "X-Intake-Token", "value": "intake-secret"}
    # The game (make live) puts this secret into the X-Game-Token header.
    assert game == {
        "id": "ckGameWebhook001",
        "name": "Game webhook token",
        "type": "httpHeaderAuth",
        "data": {"name": "X-Game-Token", "value": "game-secret"},
    }
    # n8n refuses to publish a workflow whose credential does not exist, so the
    # Claude credential is always there; without a key it is empty and unused.
    assert claude == {
        "id": "ckAnthropicKey01",
        "name": "Claude API key",
        "type": "httpHeaderAuth",
        "data": {"name": "x-api-key", "value": ""},
    }


def test_credentials_appear_when_their_values_exist():
    env = {**ENV, "TELEGRAM_BOT_TOKEN": "123:abc", "ANTHROPIC_API_KEY": "sk-test"}
    key = {
        "client_email": "sheets-bot@example.com",
        "private_key": "-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----\n",
    }
    credentials = {item["id"]: item for item in build_credentials(env, key)}
    assert list(credentials) == [
        "ckPostgresGame01",
        "ckIntakeToken001",
        "ckGameWebhook001",
        "ckTelegramBot001",
        "ckGoogleSheets01",
        "ckAnthropicKey01",
    ]
    assert credentials["ckTelegramBot001"]["data"]["accessToken"] == "123:abc"
    assert credentials["ckGoogleSheets01"]["data"] == {
        "email": "sheets-bot@example.com",
        "privateKey": key["private_key"],
    }
    assert credentials["ckAnthropicKey01"]["data"] == {
        "name": "x-api-key",
        "value": "sk-test",
    }
    assert [
        item["id"] for item in build_credentials({**ENV, "TELEGRAM_BOT_TOKEN": ""})
    ] == [
        "ckPostgresGame01",
        "ckIntakeToken001",
        "ckGameWebhook001",
        "ckAnthropicKey01",
    ]


@pytest.mark.parametrize("stop_at", [None, "cp", "import:credentials"])
def test_the_credentials_file_leaves_the_container_whatever_happens(
    monkeypatch, stop_at
):
    # The file holds every secret in plain text. A copy that is interrupted
    # (the file may be in the container already) or an import that fails must
    # not leave it there.
    calls = []

    def compose(*args, capture=False):
        calls.append(args)
        if args[0] == stop_at:
            raise KeyboardInterrupt
        return ""

    def n8n_cli(*args):
        calls.append(("n8n", *args))
        if args[0] == stop_at:
            raise SystemExit(
                "Failed: docker compose exec -T n8n n8n import:credentials"
            )

    monkeypatch.setattr(n8n, "compose", compose)
    monkeypatch.setattr(n8n, "n8n_cli", n8n_cli)
    if stop_at is None:
        n8n.import_credentials(build_credentials(ENV))
    else:
        with pytest.raises((KeyboardInterrupt, SystemExit)):
            n8n.import_credentials(build_credentials(ENV))
    copy = calls[0]
    assert copy[0] == "cp" and copy[2] == f"n8n:{n8n.CONTAINER_CREDENTIALS}"
    assert calls[-1] == ("exec", "-T", "n8n", "rm", "-f", n8n.CONTAINER_CREDENTIALS)
    assert not os.path.exists(copy[1])  # the local copy is gone too


def test_app_settings_switch_ai_on_with_a_key():
    settings = app_settings({**ENV, "PARTNERS_SHEET_ID": "sheet-1"})
    assert settings == {
        "partners_sheet_id": "sheet-1",
        "partners_applications_gid": "",
        "players_sheet_id": "",
        "players_vip_gid": "",
        "telegram_team_chat_id": "",
        "telegram_admin_chat_id": "",
        "ai_enabled": "false",
    }
    assert app_settings({**ENV, "ANTHROPIC_API_KEY": "sk-test"})["ai_enabled"] == "true"


def test_app_settings_carry_the_players_sheet():
    env = {**ENV, "PLAYERS_SHEET_ID": "sheet-2", "PLAYERS_VIP_GID": "1234567"}
    settings = app_settings(env)
    assert (settings["players_sheet_id"], settings["players_vip_gid"]) == (
        "sheet-2",
        "1234567",
    )


@pytest.mark.parametrize("token", [None, "replace-with-a-random-string"])
def test_setup_needs_the_game_webhook_token(monkeypatch, token):
    # An .env from before the Players module has no GAME_WEBHOOK_TOKEN line.
    env = {**ENV, "GAME_DATABASE_URL": "postgresql://nobody@127.0.0.1:9/nowhere"}
    del env["GAME_WEBHOOK_TOKEN"]
    if token is not None:
        env["GAME_WEBHOOK_TOKEN"] = token
    monkeypatch.setattr(n8n, "read_env", lambda path: env)

    def connect(*args, **kwargs):
        raise AssertionError("setup() must stop before it changes the database")

    monkeypatch.setattr(n8n.psycopg, "connect", connect)
    with pytest.raises(SystemExit) as stop:
        n8n.setup()
    assert stop.value.code == "Set GAME_WEBHOOK_TOKEN in .env first (see .env.example)."


def test_setup_says_whether_ai_extraction_is_on():
    # The line follows ai_enabled, so the two always agree.
    with_key = {**ENV, "ANTHROPIC_API_KEY": "sk-test"}
    assert ai_status(with_key) == "AI extraction: on."
    assert app_settings(with_key)["ai_enabled"] == "true"
    for without_key in (ENV, {**ENV, "ANTHROPIC_API_KEY": ""}):
        assert ai_status(without_key) == (
            "AI extraction: off (ANTHROPIC_API_KEY is empty in .env). "
            "Free-text applications get the rules' fields and the flag manual_review."
        )
        assert app_settings(without_key)["ai_enabled"] == "false"


# An export of n8n 3.6.8, shortened.
EXPORTED = {
    "updatedAt": "2026-12-19T11:51:24.237Z",
    "createdAt": "2026-12-19T11:51:24.237Z",
    "id": "ckPartnersIntkWh",
    "name": "Partners · Intake (webhook)",
    "description": None,
    "active": True,
    "isArchived": False,
    "nodes": [{"name": "Webhook", "parameters": {"path": "partner-intake"}}],
    "connections": {},
    "settings": {"executionOrder": "v1"},
    "staticData": None,
    "meta": {"instanceId": "1a2b3c"},
    "nodeGroups": [],
    "pinData": {"Webhook": [{"json": {"body": {"raw_text": "hi"}}}]},
    "versionId": "17dc5bc8-8b70-4960-abe6-a66d026d4987",
    "activeVersionId": "17dc5bc8-8b70-4960-abe6-a66d026d4987",
    "versionCounter": 3,
    "triggerCount": 1,
    "sourceWorkflowId": None,
    "tags": [],
    "shared": [{"role": "workflow:owner", "projectId": "jFDBUIIWNN0scpGO"}],
    "versionMetadata": {"name": None, "description": None},
}


def test_normalize_workflow_keeps_only_the_workflow_itself():
    assert normalize_workflow(EXPORTED) == {
        "id": "ckPartnersIntkWh",
        "name": "Partners · Intake (webhook)",
        "nodes": [{"name": "Webhook", "parameters": {"path": "partner-intake"}}],
        "connections": {},
        "settings": {"executionOrder": "v1"},
    }
    assert normalize_workflow(normalize_workflow(EXPORTED)) == normalize_workflow(
        EXPORTED
    )


def test_workflow_json_is_sorted_and_ends_with_a_newline():
    text = workflow_json(
        {"name": "Partners · Intake (webhook)", "id": "ckPartnersIntkWh"}
    )
    assert (
        text
        == '{\n  "id": "ckPartnersIntkWh",\n  "name": "Partners · Intake (webhook)"\n}\n'
    )


def test_workflow_ids_are_fixed_and_files_match_them():
    assert all(re.fullmatch(r"[A-Za-z0-9]{16}", key) for key in WORKFLOW_FILES)
    assert len(set(WORKFLOW_FILES.values())) == len(WORKFLOW_FILES)
    for path in WORKFLOWS_DIR.glob("*.json"):
        text = path.read_text(encoding="utf-8")
        workflow = json.loads(text)
        assert WORKFLOW_FILES[workflow["id"]] == path.name
        assert text == workflow_json(normalize_workflow(workflow)), path.name


def test_players_workflows_have_their_fixed_ids():
    players = {
        workflow_id: name
        for workflow_id, name in WORKFLOW_FILES.items()
        if name.startswith("players-")
    }
    assert players == {
        "ckPlayersNightly": "players-night.json",
        "ckPlayersPayChck": "players-payment-check.json",
        "ckPlayersVipLevl": "players-vip.json",
        "ckPlayersCampgns": "players-campaigns.json",
        "ckPlayersDailyRs": "players-daily.json",
    }


def workflow(workflow_id: str, calls: tuple[str, ...] = (), error_workflow="") -> dict:
    """A workflow that calls others with Execute Workflow nodes."""
    nodes = [
        {
            "id": f"node-{callee}",
            "name": f"Call {callee}",
            "type": "n8n-nodes-base.executeWorkflow",
            "parameters": {"workflowId": {"__rl": True, "mode": "id", "value": callee}},
        }
        for callee in calls
    ]
    settings = {"errorWorkflow": error_workflow} if error_workflow else {}
    return {"id": workflow_id, "nodes": nodes, "connections": {}, "settings": settings}


def test_publish_order_puts_called_workflows_first():
    # n8n publishes a workflow only after the workflows it calls. The files
    # come in name order, where the dispatcher stands before the processor.
    files = [
        workflow("ckPartnersDsptch", ("ckPartnersProcss",), "ckSystemErrAlert"),
        workflow("ckPartnersIntkTg", ("ckPartnersDsptch",)),
        workflow("ckPartnersIntkWh", ("ckPartnersDsptch",)),
        workflow("ckPartnersProcss"),
        workflow("ckSystemErrAlert"),
    ]
    order = [item["id"] for item in publish_order(files)]
    assert sorted(order) == sorted(item["id"] for item in files)
    assert order.index("ckPartnersProcss") < order.index("ckPartnersDsptch")
    assert order.index("ckSystemErrAlert") < order.index("ckPartnersDsptch")
    assert order.index("ckPartnersDsptch") < order.index("ckPartnersIntkTg")
    assert order.index("ckPartnersDsptch") < order.index("ckPartnersIntkWh")


def test_publish_order_refuses_a_loop():
    loop = [workflow("ckWorkflowA00001", ("ckWorkflowB00001",))]
    loop.append(workflow("ckWorkflowB00001", ("ckWorkflowA00001",)))
    with pytest.raises(SystemExit, match="call each other in a loop"):
        publish_order(loop)


TELEGRAM_WORKFLOW = {
    "id": "ckPartnersIntkTg",
    "name": "Partners · Intake (Telegram)",
    "nodes": [
        {
            "id": "0c1d2e3f-0000-4000-8000-000000000001",
            "name": "Studio bot",
            "type": "n8n-nodes-base.telegramTrigger",
            "webhookId": "0c1d2e3f-0000-4000-8000-000000000002",
        },
        {
            "id": "0c1d2e3f-0000-4000-8000-000000000003",
            "name": "Save to inbox",
            "type": "n8n-nodes-base.postgres",
        },
    ],
    "connections": {},
}


def test_telegram_trigger_gets_a_secret_id_inside_n8n():
    # n8n signs the bot's webhook with "<workflow id>_<node id>". Inside n8n the
    # trigger gets an id that only the key gives; nothing else changes.
    inside = with_secret_trigger_ids(TELEGRAM_WORKFLOW, "key-a")
    (trigger, other), (public_trigger, public_other) = (
        inside["nodes"],
        TELEGRAM_WORKFLOW["nodes"],
    )
    assert trigger["id"] != public_trigger["id"]
    assert uuid.UUID(trigger["id"]).version == 4
    assert {**trigger, "id": public_trigger["id"]} == public_trigger
    assert other == public_other
    same_key = with_secret_trigger_ids(TELEGRAM_WORKFLOW, "key-a")["nodes"][0]["id"]
    other_key = with_secret_trigger_ids(TELEGRAM_WORKFLOW, "key-b")["nodes"][0]["id"]
    assert trigger["id"] == same_key != other_key
    assert public_trigger["id"] == "0c1d2e3f-0000-4000-8000-000000000001"


def test_export_puts_the_public_trigger_id_back():
    inside = with_secret_trigger_ids(TELEGRAM_WORKFLOW, "key-a")
    assert (
        with_public_trigger_ids(inside, TELEGRAM_WORKFLOW, "key-a") == TELEGRAM_WORKFLOW
    )
    # A trigger added in the editor has no public id yet: its own id stays.
    added = {
        "id": "0c1d2e3f-0000-4000-8000-000000000009",
        "name": "Second bot",
        "type": "n8n-nodes-base.telegramTrigger",
    }
    edited = {**inside, "nodes": [*inside["nodes"], added]}
    assert (
        with_public_trigger_ids(edited, TELEGRAM_WORKFLOW, "key-a")["nodes"][2] == added
    )
    # A workflow that is not in git yet comes back as it is.
    assert with_public_trigger_ids(inside, None, "key-a") == inside


UPDATES = {
    "ok": True,
    "result": [
        {
            "update_id": 1,
            "message": {
                "chat": {
                    "id": 111222333,
                    "first_name": "Alex",
                    "last_name": "Demo",
                    "type": "private",
                },
                "text": "/start",
            },
        },
        {
            "update_id": 2,
            "my_chat_member": {
                "chat": {
                    "id": -1001234567890,
                    "title": "Studio team",
                    "type": "supergroup",
                }
            },
        },
        {
            "update_id": 3,
            "message": {
                "chat": {
                    "id": 111222333,
                    "first_name": "Alex",
                    "last_name": "Demo",
                    "type": "private",
                },
                "text": "hello",
            },
        },
    ],
}


def test_chats_from_updates_lists_each_chat_once():
    assert chats_from_updates(UPDATES) == [
        {"id": 111222333, "type": "private", "name": "Alex Demo"},
        {"id": -1001234567890, "type": "supergroup", "name": "Studio team"},
    ]
    assert chats_from_updates({"ok": True, "result": []}) == []


TUNNEL = "https://new-c-d.trycloudflare.com/"
BOT_ENV = {"TELEGRAM_BOT_TOKEN": "123:secret-token", "N8N_WEBHOOK_URL": TUNNEL}


def test_bot_webhook_problem_wants_the_tunnel_address():
    at_tunnel = {"url": TUNNEL + "webhook/abc/webhook", "pending_update_count": 0}
    assert bot_webhook_problem(at_tunnel, TUNNEL) is None
    assert bot_webhook_problem({"url": ""}, TUNNEL) == "the bot has no webhook"
    old = {
        "url": "https://old-a-b.trycloudflare.com/webhook/abc/webhook",
        "last_error_message": "Failed to resolve host: Name or service not known",
    }
    assert bot_webhook_problem(old, TUNNEL) == (
        "the bot's webhook points to another address "
        "(Telegram: Failed to resolve host: Name or service not known)"
    )


def fake_telegram(monkeypatch, answers):
    """Telegram's getWebhookInfo answers, one per question; the last one repeats."""
    asked = []

    def telegram_get(token, method):
        asked.append(method)
        answer = answers[min(len(asked), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(n8n, "telegram_get", telegram_get)
    monkeypatch.setattr(n8n.time, "sleep", lambda seconds: None)
    return asked


def test_deploy_check_warns_at_once_without_a_tunnel(monkeypatch, capsys):
    asked = fake_telegram(monkeypatch, [{"url": ""}])
    check_bot_webhook({**BOT_ENV, "N8N_WEBHOOK_URL": ""})
    assert asked == []
    out = capsys.readouterr().out
    assert "Warning" in out
    assert "N8N_WEBHOOK_URL is empty" in out
    assert "make tunnel" in out


def test_deploy_check_waits_for_n8n_to_register_the_webhook(monkeypatch, capsys):
    # n8n switches the published workflows on a few seconds after the command.
    asked = fake_telegram(
        monkeypatch, [{"url": ""}, {"url": ""}, {"url": TUNNEL + "webhook/x/webhook"}]
    )
    check_bot_webhook(BOT_ENV)
    assert asked == ["getWebhookInfo"] * 3
    out = capsys.readouterr().out
    assert "Warning" not in out
    assert "Telegram bot: webhook at the tunnel address." in out


def test_deploy_check_warns_when_the_webhook_never_comes(monkeypatch, capsys):
    monkeypatch.setattr(n8n, "WEBHOOK_CHECK_S", 0)
    fake_telegram(monkeypatch, [{"url": ""}])
    check_bot_webhook(BOT_ENV)
    out = capsys.readouterr().out
    assert "Warning: the Telegram bot gets no messages: the bot has no webhook." in out
    assert "make tunnel" in out
    assert "123:secret-token" not in out


def test_deploy_check_survives_an_unreachable_telegram(monkeypatch, capsys):
    fake_telegram(monkeypatch, [urllib.error.URLError("no network")])
    check_bot_webhook(BOT_ENV)
    out = capsys.readouterr().out
    assert "could not ask Telegram" in out
    assert "123:secret-token" not in out


def test_deploy_check_skips_a_stack_without_a_bot(monkeypatch, capsys):
    asked = fake_telegram(monkeypatch, [{"url": ""}])
    check_bot_webhook({**BOT_ENV, "TELEGRAM_BOT_TOKEN": ""})
    assert asked == []
    assert capsys.readouterr().out == ""
