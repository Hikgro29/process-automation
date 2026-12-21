"""n8n as code: setup, deploy, export and the Telegram chat id.

Usage:
    python -m ops.n8n setup              # n8n_app password, app_settings, credentials
    python -m ops.n8n deploy             # import workflows/*.json and publish them
    python -m ops.n8n export             # editor changes back into workflows/
    python -m ops.n8n telegram-chat-id   # chats that wrote to the studio bot
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import psycopg
from psycopg import errors, sql

from ops.env import ENV_PATH, ROOT, read_env

WORKFLOWS_DIR = ROOT / "workflows"
# n8n on this computer. N8N_URL points the commands at another copy of the stack.
N8N_URL = os.environ.get("N8N_URL", "http://localhost:5678")
# Files copied in with `docker compose cp` belong to your own user. In /home/node,
# unlike /tmp, the n8n user can still delete them.
CONTAINER_CREDENTIALS = "/home/node/ck-credentials.json"
CONTAINER_EXPORT = "/home/node/ck-export"
CONTAINER_IMPORT = "/home/node/ck-import"
# A Telegram trigger signs the bot's webhook with "<workflow id>_<node id>".
# Both ids are public in git, so inside n8n the trigger node gets a secret id.
TELEGRAM_TRIGGER = "n8n-nodes-base.telegramTrigger"
EXECUTE_WORKFLOW = "n8n-nodes-base.executeWorkflow"

# Workflow id -> file in workflows/. Fixed ids let deploy and export always match
# the same workflow. Like the ids n8n makes itself, they are 16 letters and digits.
WORKFLOW_FILES = {
    "ckPartnersIntkWh": "partners-intake-webhook.json",
    "ckPartnersIntkTg": "partners-intake-telegram.json",
    "ckPartnersDsptch": "partners-dispatch.json",
    "ckPartnersProcss": "partners-process.json",
    "ckPartnersDeadln": "partners-control.json",
    "ckPartnersDigest": "partners-digest.json",
    "ckPartnersResult": "partners-results.json",
    "ckPlayersNightly": "players-night.json",
    "ckPlayersPayChck": "players-payment-check.json",
    "ckPlayersVipLevl": "players-vip.json",
    "ckPlayersCampgns": "players-campaigns.json",
    "ckPlayersDailyRs": "players-daily.json",
    "ckSystemErrAlert": "system-error-alert.json",
}
# Top-level fields that n8n rewrites on every save, import or publish, or that
# describe this n8n instance (owner, project, trigger state), not the workflow.
# Pinned test data goes too: it may hold real Telegram messages.
VOLATILE_FIELDS = {
    "createdAt",
    "updatedAt",
    "versionId",
    "activeVersionId",
    "versionCounter",
    "versionMetadata",
    "active",
    "triggerCount",
    "shared",
    "staticData",
    "pinData",
}
# n8n refuses a workflow file without nodes or connections, even empty ones.
REQUIRED_FIELDS = {"id", "name", "nodes", "connections"}

SETTING_SQL = """
INSERT INTO app_settings (key, value) VALUES (%s, %s)
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
"""

TELEGRAM_WEBHOOK_IS_SET = """Telegram answered 409 Conflict: the bot has a webhook, and
while it is set Telegram does not hand out messages through getUpdates. The webhook
belongs to the published workflow "Partners · Intake (Telegram)". Unpublish it:
    docker compose exec n8n n8n unpublish:workflow --id=ckPartnersIntkTg
then run this command again, and make n8n-deploy to publish the workflow back."""

# A deploy only marks the workflows as published; n8n switches them on by itself.
# On 3.6.8 it took about 10 s, and about 30 s when Telegram refused the webhook.
WEBHOOK_CHECK_S = 60
NO_TUNNEL_ADDRESS = """Warning: N8N_WEBHOOK_URL is empty in .env, so the Telegram bot gets
no messages: Telegram delivers them only to a public https address. The other
workflows and the demos work. For the bot: make tunnel, then make n8n-deploy."""
NO_BOT_WEBHOOK = """Warning: the Telegram bot gets no messages: {problem}.
The other workflows and the demos work. The tunnel is probably down: make tunnel
(it starts a new tunnel if the old one has died), then make n8n-deploy."""


def run(*command: str, capture: bool = False) -> str:
    """Run a command in the project folder; stop with its output if it fails."""
    result = subprocess.run(command, cwd=ROOT, capture_output=capture, text=True)
    if result.returncode != 0:
        if capture:
            sys.stderr.write(result.stdout + result.stderr)
        raise SystemExit(f"Failed: {' '.join(command)}")
    return result.stdout if capture else ""


def compose(*args: str, capture: bool = False) -> str:
    return run("docker", "compose", *args, capture=capture)


def n8n_cli(*args: str) -> None:
    """Run an n8n CLI command in the container and show its messages."""
    output = compose("exec", "-T", "n8n", "n8n", *args, capture=True)
    for line in output.splitlines():
        if line.strip() and not line.startswith("[license SDK]"):
            print(f"  n8n: {line}")


def wait_for_n8n(timeout_s: int = 120) -> None:
    """Wait for /healthz/readiness: the database is connected and migrated.

    Plain /healthz answers a few seconds earlier, while webhooks still give 404.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with urllib.request.urlopen(f"{N8N_URL}/healthz/readiness", timeout=5):
                return
        except OSError:
            if time.monotonic() > deadline:
                raise SystemExit(
                    f"n8n is not ready after {timeout_s} s. See: docker compose logs n8n"
                ) from None
            time.sleep(2)


def require(env: dict[str, str], key: str) -> str:
    """A value that must be set in .env; placeholders from .env.example do not count."""
    value = env.get(key, "")
    if not value or value.startswith("replace-with"):
        raise SystemExit(f"Set {key} in .env first (see .env.example).")
    return value


def app_settings(env: dict[str, str]) -> dict[str, str]:
    """Rows of the app_settings table: what workflows need besides secrets."""
    return {
        "partners_sheet_id": env.get("PARTNERS_SHEET_ID", ""),
        "partners_applications_gid": env.get("PARTNERS_APPLICATIONS_GID", ""),
        "players_sheet_id": env.get("PLAYERS_SHEET_ID", ""),
        "players_vip_gid": env.get("PLAYERS_VIP_GID", ""),
        "telegram_team_chat_id": env.get("TELEGRAM_TEAM_CHAT_ID", ""),
        "telegram_admin_chat_id": env.get("TELEGRAM_ADMIN_CHAT_ID", ""),
        "ai_enabled": "true" if env.get("ANTHROPIC_API_KEY") else "false",
    }


def ai_status(env: dict[str, str]) -> str:
    """The line of `make n8n-setup` about AI extraction; it follows ai_enabled.

    The Claude credential is listed either way (it exists empty without a key),
    so only this line tells whether Claude reads free-text applications.
    """
    if app_settings(env)["ai_enabled"] == "true":
        return "AI extraction: on."
    return (
        "AI extraction: off (ANTHROPIC_API_KEY is empty in .env). "
        "Free-text applications get the rules' fields and the flag manual_review."
    )


def build_credentials(
    env: dict[str, str], google_key: dict | None = None
) -> list[dict]:
    """n8n credentials made from .env values, with fixed ids and names.

    The database and the two webhook tokens are always there, and so is the
    Claude key (see below); the bot and Google appear once their values exist.
    n8n encrypts the plain `data` objects on import.
    """
    credentials = [
        {
            "id": "ckPostgresGame01",
            "name": "Game database (n8n_app)",
            "type": "postgres",
            "data": {
                "host": "postgres",
                "port": 5432,
                "database": env.get("POSTGRES_DB") or "game",
                "user": "n8n_app",
                "password": env["N8N_DB_PASSWORD"],
                "ssl": "disable",
            },
        },
        {
            "id": "ckIntakeToken001",
            "name": "Partner intake token",
            "type": "httpHeaderAuth",
            "data": {"name": "X-Intake-Token", "value": env["PARTNER_INTAKE_TOKEN"]},
        },
        {
            "id": "ckGameWebhook001",
            "name": "Game webhook token",
            "type": "httpHeaderAuth",
            "data": {"name": "X-Game-Token", "value": env["GAME_WEBHOOK_TOKEN"]},
        },
    ]
    if env.get("TELEGRAM_BOT_TOKEN"):
        credentials.append(
            {
                "id": "ckTelegramBot001",
                "name": "Studio bot",
                "type": "telegramApi",
                "data": {
                    "accessToken": env["TELEGRAM_BOT_TOKEN"],
                    "baseUrl": "https://api.telegram.org",
                },
            }
        )
    if google_key:
        credentials.append(
            {
                "id": "ckGoogleSheets01",
                "name": "Google service account",
                "type": "googleApi",
                "data": {
                    "email": google_key["client_email"],
                    "privateKey": google_key["private_key"],
                },
            }
        )
    # Always there, empty without a key: n8n refuses to publish a workflow whose
    # credential does not exist, and Process references this one. Without a key
    # ai_enabled stays false, so the empty credential is never used.
    credentials.append(
        {
            "id": "ckAnthropicKey01",
            "name": "Claude API key",
            "type": "httpHeaderAuth",
            "data": {"name": "x-api-key", "value": env.get("ANTHROPIC_API_KEY", "")},
        }
    )
    return credentials


def read_google_key(env: dict[str, str]) -> dict | None:
    """The JSON key of the Google service account, if its file exists."""
    name = env.get("GOOGLE_SERVICE_ACCOUNT_FILE", "")
    path = ROOT / name
    if not name or not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def import_credentials(credentials: list[dict]) -> None:
    """Copy a credentials file into the n8n container, import it, delete both copies.

    The file holds the secrets in plain text, so the copy in the container is
    deleted whatever happens, also when the copy itself is interrupted.
    """
    with tempfile.TemporaryDirectory() as folder:
        local = Path(folder) / "credentials.json"
        local.write_text(json.dumps(credentials), encoding="utf-8")
        local.chmod(0o644)  # the n8n user in the container must be able to read it
        try:
            compose("cp", str(local), f"n8n:{CONTAINER_CREDENTIALS}", capture=True)
            n8n_cli("import:credentials", f"--input={CONTAINER_CREDENTIALS}")
        finally:
            compose("exec", "-T", "n8n", "rm", "-f", CONTAINER_CREDENTIALS)


def import_workflows(workflows: list[dict]) -> None:
    """Copy workflow files into the n8n container, import them, delete the copies."""
    compose("exec", "-T", "n8n", "rm", "-rf", CONTAINER_IMPORT)
    compose("exec", "-T", "n8n", "mkdir", CONTAINER_IMPORT)
    try:
        with tempfile.TemporaryDirectory() as folder:
            for workflow in workflows:
                local = Path(folder) / f"{workflow['id']}.json"
                local.write_text(json.dumps(workflow), encoding="utf-8")
                local.chmod(0o644)  # readable for the n8n user in the container
                target = f"n8n:{CONTAINER_IMPORT}/{local.name}"
                compose("cp", str(local), target, capture=True)
        n8n_cli("import:workflow", "--separate", f"--input={CONTAINER_IMPORT}")
    finally:
        compose("exec", "-T", "n8n", "rm", "-rf", CONTAINER_IMPORT)


def setup() -> None:
    env = read_env(ENV_PATH)
    password = require(env, "N8N_DB_PASSWORD")
    require(env, "PARTNER_INTAKE_TOKEN")
    require(env, "GAME_WEBHOOK_TOKEN")
    settings = app_settings(env)
    with psycopg.connect(require(env, "GAME_DATABASE_URL")) as conn:
        try:
            conn.execute(
                sql.SQL("ALTER ROLE n8n_app WITH PASSWORD {}").format(
                    sql.Literal(password)
                )
            )
        except errors.UndefinedObject:
            raise SystemExit(
                "The n8n_app role does not exist yet. Run: make migrate"
            ) from None
        for key, value in settings.items():
            conn.execute(SETTING_SQL, (key, value))
    empty = [key for key, value in settings.items() if not value]
    print("Database: n8n_app password set, app_settings written.")
    if empty:
        print(f"  empty settings: {', '.join(empty)}")
    credentials = build_credentials(env, read_google_key(env))
    import_credentials(credentials)
    print(f"Credentials: {', '.join(item['name'] for item in credentials)}.")
    print(ai_status(env))


def deploy() -> None:
    files = sorted(WORKFLOWS_DIR.glob("*.json"))
    if not files:
        raise SystemExit("No workflow files in workflows/.")
    env = read_env(ENV_PATH)
    key = require(env, "N8N_ENCRYPTION_KEY")
    workflows = []
    for path in files:
        workflow = json.loads(path.read_text(encoding="utf-8"))
        if WORKFLOW_FILES.get(workflow.get("id")) != path.name:
            raise SystemExit(
                f"{path.name}: its id must match WORKFLOW_FILES in ops/n8n.py."
            )
        workflows.append(workflow)
    # Import puts the files in as new drafts and unpublishes these workflows.
    # n8n gets copies, not the files in git: Telegram triggers need secret ids.
    import_workflows([with_secret_trigger_ids(item, key) for item in workflows])
    for workflow in publish_order(workflows):
        n8n_cli("publish:workflow", f"--id={workflow['id']}")
    print(
        f"Published {len(workflows)} workflows. n8n switches to them within about 15 s."
    )
    check_bot_webhook(env)


def check_bot_webhook(env: dict[str, str]) -> None:
    """After a deploy: does Telegram send the bot's messages to the tunnel?

    The deploy cannot see whether n8n managed to register the bot's webhook, and
    n8n only logs a failure. Telegram knows where it sends the messages.
    """
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    tunnel_url = env.get("N8N_WEBHOOK_URL", "")
    if not token:
        return
    if not tunnel_url:
        print(NO_TUNNEL_ADDRESS)
        return
    deadline = time.monotonic() + WEBHOOK_CHECK_S
    waiting = False
    while True:
        try:
            info = telegram_get(token, "getWebhookInfo")
        except (OSError, ValueError) as error:
            print(f"Warning: could not ask Telegram about the bot's webhook ({error}).")
            return
        problem = bot_webhook_problem(info, tunnel_url)
        if problem is None:
            print("Telegram bot: webhook at the tunnel address.")
            return
        if time.monotonic() > deadline:
            print(NO_BOT_WEBHOOK.format(problem=problem))
            return
        if not waiting:
            print(f"Waiting for the bot's webhook (up to {WEBHOOK_CHECK_S} s)...")
            waiting = True
        time.sleep(2)


def bot_webhook_problem(info: dict, tunnel_url: str) -> str | None:
    """Why the bot's messages do not go to the tunnel; None if they do.

    info is Telegram's getWebhookInfo result, tunnel_url is N8N_WEBHOOK_URL.
    """
    url = info.get("url", "")
    if tunnel_url and url.startswith(tunnel_url):
        return None
    if url:
        problem = "the bot's webhook points to another address"
    else:
        problem = "the bot has no webhook"
    if info.get("last_error_message"):
        problem += f" (Telegram: {info['last_error_message']})"
    return problem


def telegram_get(token: str, method: str) -> dict:
    """The result of a Telegram Bot API method that takes no parameters."""
    url = f"https://api.telegram.org/bot{token}/{method}"
    with urllib.request.urlopen(url, timeout=30) as response:
        return json.load(response)["result"]


def called_workflows(workflow: dict) -> set[str]:
    """Ids of the workflows this one calls or names as its error workflow."""
    ids = {workflow.get("settings", {}).get("errorWorkflow", "")}
    for node in workflow["nodes"]:
        if node.get("type") == EXECUTE_WORKFLOW:
            target = node.get("parameters", {}).get("workflowId", "")
            ids.add(target.get("value", "") if isinstance(target, dict) else target)
    return ids - {"", workflow["id"]}


def publish_order(workflows: list[dict]) -> list[dict]:
    """The workflows, each after the ones it calls.

    n8n publishes a workflow only when the workflows it calls are published,
    and the import in deploy() has just unpublished them all.
    """
    by_id = {workflow["id"]: workflow for workflow in workflows}
    done: list[str] = []
    path: list[str] = []

    def visit(workflow_id: str) -> None:
        if workflow_id in done:
            return
        if workflow_id in path:
            loop = " -> ".join([*path[path.index(workflow_id) :], workflow_id])
            raise SystemExit(f"Workflows call each other in a loop: {loop}")
        path.append(workflow_id)
        for callee in sorted(called_workflows(by_id[workflow_id]) & by_id.keys()):
            visit(callee)
        path.pop()
        done.append(workflow_id)

    for workflow in workflows:
        visit(workflow["id"])
    return [by_id[workflow_id] for workflow_id in done]


def normalize_workflow(workflow: dict) -> dict:
    """A workflow as it is kept in git: no volatile fields, no empty defaults."""
    clean = {
        key: value for key, value in workflow.items() if key not in VOLATILE_FIELDS
    }
    if isinstance(clean.get("meta"), dict):
        clean["meta"] = {k: v for k, v in clean["meta"].items() if k != "instanceId"}
    return {
        key: value
        for key, value in clean.items()
        if key in REQUIRED_FIELDS
        or (value not in (None, "", [], {}) and value is not False)
    }


def workflow_json(workflow: dict) -> str:
    """Stable text for git: sorted keys, two-space indent, newline at the end."""
    return json.dumps(workflow, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def secret_node_id(public_id: str, key: str) -> str:
    """The id a Telegram trigger node has inside n8n: only the key gives it."""
    message = f"telegram-trigger:{public_id}".encode()
    digest = hmac.new(key.encode(), message, hashlib.sha256).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def with_secret_trigger_ids(workflow: dict, key: str) -> dict:
    """The workflow as deploy hands it to n8n: Telegram triggers get secret ids."""
    nodes = [
        {**node, "id": secret_node_id(node["id"], key)}
        if node.get("type") == TELEGRAM_TRIGGER
        else node
        for node in workflow["nodes"]
    ]
    return {**workflow, "nodes": nodes}


def with_public_trigger_ids(workflow: dict, public: dict | None, key: str) -> dict:
    """The workflow as export writes it to git: secret trigger ids become public.

    `public` is the workflow file in git. A trigger that is not there yet keeps
    its id.
    """
    if public is None:
        return workflow
    public_ids = {
        secret_node_id(node["id"], key): node["id"]
        for node in public["nodes"]
        if node.get("type") == TELEGRAM_TRIGGER
    }
    nodes = [
        {**node, "id": public_ids.get(node["id"], node["id"])}
        for node in workflow["nodes"]
    ]
    return {**workflow, "nodes": nodes}


def export() -> None:
    key = require(read_env(ENV_PATH), "N8N_ENCRYPTION_KEY")
    compose("exec", "-T", "n8n", "rm", "-rf", CONTAINER_EXPORT)
    n8n_cli("export:workflow", "--backup", f"--output={CONTAINER_EXPORT}/")
    with tempfile.TemporaryDirectory() as folder:
        compose("cp", f"n8n:{CONTAINER_EXPORT}/.", folder, capture=True)
        compose("exec", "-T", "n8n", "rm", "-rf", CONTAINER_EXPORT)
        for path in sorted(Path(folder).glob("*.json")):
            workflow = json.loads(path.read_text(encoding="utf-8"))
            file_name = WORKFLOW_FILES.get(workflow["id"])
            if file_name is None:
                print(
                    f"Skipped {workflow['name']} ({workflow['id']}): not in WORKFLOW_FILES."
                )
                continue
            target = WORKFLOWS_DIR / file_name
            public = None
            if target.is_file():
                public = json.loads(target.read_text(encoding="utf-8"))
            workflow = with_public_trigger_ids(workflow, public, key)
            text = workflow_json(normalize_workflow(workflow))
            target.write_text(text, encoding="utf-8")
            print(f"Exported workflows/{file_name}")


def chats_from_updates(answer: dict) -> list[dict]:
    """Chats seen in a Telegram getUpdates answer, each once: id, type and name."""
    chats: dict[int, dict] = {}
    for update in answer.get("result", []):
        for kind in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat = update.get(kind, {}).get("chat")
            if not chat:
                continue
            person = " ".join(
                filter(None, (chat.get("first_name"), chat.get("last_name")))
            )
            name = chat.get("title") or person or chat.get("username", "")
            chats[chat["id"]] = {
                "id": chat["id"],
                "type": chat.get("type", ""),
                "name": name,
            }
    return list(chats.values())


def telegram_chat_id() -> None:
    token = require(read_env(ENV_PATH), "TELEGRAM_BOT_TOKEN")
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            answer = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 409:
            raise SystemExit(TELEGRAM_WEBHOOK_IS_SET) from None
        raise SystemExit(
            f"Telegram answered {error.code}: check TELEGRAM_BOT_TOKEN in .env."
        ) from None
    chats = chats_from_updates(answer)
    if not chats:
        print(
            "No messages from the last 24 hours. Send /start to the bot and run again."
        )
    for chat in chats:
        print(f"{chat['id']}\t{chat['type']}\t{chat['name']}")


COMMANDS = {
    "setup": setup,
    "deploy": deploy,
    "export": export,
    "telegram-chat-id": telegram_chat_id,
}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="n8n as code")
    parser.add_argument("command", choices=COMMANDS)
    COMMANDS[parser.parse_args(argv).command]()


if __name__ == "__main__":
    main()
