"""Open the Cloudflare quick tunnel and point the n8n webhooks at it.

Usage: python -m ops.tunnel sync   (`make tunnel`)

The proxy and the tunnel are in the Compose profile `tunnel`, so `make up` starts
only PostgreSQL and n8n. A quick tunnel gets a new random
https://<words>.trycloudflare.com address each time cloudflared starts. This
command starts both services, reads the address from the tunnel log, writes it
into .env as N8N_WEBHOOK_URL and recreates n8n when it has changed.

It also checks that the running tunnel is still connected to Cloudflare. After a
long network break Cloudflare may forget a quick tunnel: the container keeps
running, its log repeats "Tunnel not found", and the address leads nowhere. Such
a tunnel is restarted, and it comes back with a new address.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import time

from ops.env import ENV_PATH, ROOT, set_env_value
from ops.n8n import compose, run, wait_for_n8n

PROFILE = ("--profile", "tunnel")
# Quick-tunnel hosts are dash-joined words. The pattern leaves out
# api.trycloudflare.com, which shows up in the log when cloudflared gets no tunnel.
TUNNEL_URL = re.compile(r"https://[a-z0-9]+(?:-[a-z0-9]+)+\.trycloudflare\.com")
WAIT_S = 60
# cloudflared's metrics server, inside the tunnel container only (the --metrics
# flag in docker-compose.yml). Its readiness check tells whether the tunnel is up.
METRICS = "127.0.0.1:20241"
# How long a tunnel may take to connect, or to reconnect after a short break.
READY_WAIT_S = 30
NO_TUNNEL = """The tunnel did not start (no internet?).
PostgreSQL and n8n keep running; only webhooks from the internet are down.
Run make tunnel again later. See: docker compose --profile tunnel logs tunnel"""


def find_tunnel_url(log: str) -> str | None:
    """The last quick-tunnel address in a cloudflared log, or None."""
    found = TUNNEL_URL.findall(log)
    return found[-1] if found else None


def tunnel_log() -> str | None:
    """The tunnel log since the container last started; None if it is not running.

    A container that was stopped and started again keeps its old log, with the
    addresses of earlier runs.
    """
    container = compose(*PROFILE, "ps", "-q", "tunnel", capture=True).strip()
    if not container:
        return None
    started_at = run(
        "docker", "inspect", "-f", "{{.State.StartedAt}}", container, capture=True
    ).strip()
    return compose(
        *PROFILE,
        "logs",
        "--no-log-prefix",
        "--since",
        started_at,
        "tunnel",
        capture=True,
    )


def tunnel_ready() -> bool:
    """Whether cloudflared has a live connection to Cloudflare.

    `cloudflared tunnel ready` asks the tunnel's own readiness check, which
    answers 200 only while at least one connection to Cloudflare is up.
    """
    result = subprocess.run(
        [
            "docker",
            "compose",
            *PROFILE,
            "exec",
            "-T",
            "tunnel",
            "cloudflared",
            "tunnel",
            "--metrics",
            METRICS,
            "ready",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def wait_for_address() -> str:
    """The address of the running quick tunnel, from its log."""
    deadline = time.monotonic() + WAIT_S
    while True:
        log = tunnel_log()
        url = find_tunnel_url(log or "")
        if url:
            return url
        if log is None or time.monotonic() > deadline:
            raise SystemExit(NO_TUNNEL)
        time.sleep(1)


def wait_for_connection() -> bool:
    """True once the tunnel is connected to Cloudflare; False after READY_WAIT_S."""
    deadline = time.monotonic() + READY_WAIT_S
    while not tunnel_ready():
        if time.monotonic() > deadline:
            return False
        time.sleep(1)
    return True


def sync() -> None:
    compose(*PROFILE, "up", "-d", "webhook-proxy", "tunnel", capture=True)
    url = wait_for_address()
    if not wait_for_connection():
        print("The tunnel has no connection to Cloudflare: starting a new one.")
        compose(*PROFILE, "restart", "tunnel", capture=True)
        url = wait_for_address()
        if not wait_for_connection():
            raise SystemExit(NO_TUNNEL)
    if set_env_value(ENV_PATH, "N8N_WEBHOOK_URL", f"{url}/"):
        print(f"New tunnel address {url}: restarting n8n.")
        wait_for_n8n()  # on the very first start, let n8n finish its migrations
        compose("up", "-d", "n8n", capture=True)  # recreated with the new value
        # n8n keeps the bot's webhook it has registered; the deploy moves it.
        print("The bot's webhook moves to the new address with make n8n-deploy.")
    wait_for_n8n()
    print(f"Webhooks from the internet: {url}/webhook/...")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Cloudflare quick tunnel for n8n webhooks"
    )
    parser.add_argument("command", choices=["sync"])
    parser.parse_args(argv)
    sync()


if __name__ == "__main__":
    main()
