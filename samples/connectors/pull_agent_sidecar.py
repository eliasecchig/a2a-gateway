#!/usr/bin/env python3
"""
Universal A2A Pull Sidecar for NAT/Firewalled Agents

Connects OUTBOUND to an a2a-gateway mailbox endpoint, retrieves incoming
turns/tasks for this agent, executes a local command/callback, and sends the
resulting A2A JSON-RPC reply back to the gateway.

Usage:
    python pull_agent_sidecar.py \
        --gateway-url http://localhost:8000 \
        --agent-id coder \
        --command "echo 'I analyzed the code!'"
"""

import argparse
import json
import logging
import os
import subprocess
import sys
import time
import urllib.request
import urllib.error

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s"
)
logger = logging.getLogger("a2a-pull-sidecar")


def parse_args():
    parser = argparse.ArgumentParser(description="Universal A2A Pull Sidecar")
    parser.add_argument(
        "--gateway-url",
        default=os.environ.get("A2A_GATEWAY_URL", "http://localhost:8000"),
        help="Base URL of the a2a-gateway instance"
    )
    parser.add_argument(
        "--agent-id",
        default=os.environ.get("A2A_AGENT_ID", "local-agent"),
        help="Identifier for this agent on the gateway"
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=float(os.environ.get("A2A_POLL_INTERVAL", "2.0")),
        help="Polling interval in seconds (default: 2.0)"
    )
    parser.add_argument(
        "--command",
        default=os.environ.get("A2A_EXEC_COMMAND", ""),
        help="Local shell command to execute per prompt. Prompt is passed via stdin."
    )
    return parser.parse_args()


def fetch_mailbox(gateway_url: str, agent_id: str) -> list[dict]:
    url = f"{gateway_url.rstrip('/')}/v1/mailbox/{agent_id}"
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, list):
                    return data
                elif isinstance(data, dict) and "messages" in data:
                    return data["messages"]
    except urllib.error.HTTPError as e:
        if e.code not in (404, 204):
            logger.warning("Mailbox fetch HTTP %s: %s", e.code, e.reason)
    except Exception as e:
        logger.debug("Mailbox fetch error: %s", e)
    return []


def ack_mailbox(gateway_url: str, agent_id: str, message_ids: list[str]) -> bool:
    if not message_ids:
        return True
    url = f"{gateway_url.rstrip('/')}/v1/mailbox/{agent_id}/ack"
    payload = json.dumps({"message_ids": message_ids}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status in (200, 204)
    except Exception as e:
        logger.warning("Mailbox ack failed: %s", e)
        return False


def send_push_reply(gateway_url: str, envelope: dict) -> bool:
    url = f"{gateway_url.rstrip('/')}/push"
    payload = json.dumps(envelope).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "A2A-Version": "1.0"
        },
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except Exception as e:
        logger.error("Push reply failed: %s", e)
        return False


def execute_agent_turn(prompt: str, context_id: str, custom_cmd: str | None) -> str:
    """Executes local agent turn via command or default echo."""
    if custom_cmd:
        try:
            proc = subprocess.run(
                custom_cmd,
                shell=True,
                input=prompt,
                capture_output=True,
                text=True,
                timeout=120
            )
            return proc.stdout.strip() or proc.stderr.strip()
        except Exception as e:
            return f"Error executing agent turn: {e}"
    return f"[Sidecar Response] Processed turn for context {context_id}: {prompt}"


def run_loop():
    args = parse_args()
    logger.info("Starting A2A Pull Sidecar for agent '%s' targeting %s", args.agent_id, args.gateway_url)

    while True:
        try:
            messages = fetch_mailbox(args.gateway_url, args.agent_id)
            if messages:
                logger.info("Retrieved %d pending message(s)", len(messages))
                ack_ids = []
                for entry in messages:
                    msg_id = str(entry.get("id", ""))
                    a2a_payload = entry.get("a2a_payload") or entry
                    params = a2a_payload.get("params", {})
                    msg = params.get("message", {})
                    meta = params.get("metadata", {}) or msg.get("metadata", {})

                    # Extract prompt text
                    parts = msg.get("parts", [])
                    prompt = "".join([p.get("text", "") for p in parts if isinstance(p, dict)])
                    context_id = msg.get("contextId") or meta.get("gateway/context_id", "")
                    channel = meta.get("gateway/channel", "discord")
                    thread_id = meta.get("gateway/thread_id")
                    conv_id = meta.get("gateway/conversation_id")
                    recip_id = meta.get("gateway/recipient_id")

                    logger.info("Executing turn (context=%s, prompt=%r)", context_id, prompt[:60])
                    reply_text = execute_agent_turn(prompt, context_id, args.command)

                    # Build push envelope
                    push_env = {
                        "jsonrpc": "2.0",
                        "id": f"resp-{int(time.time()*1000)}",
                        "method": "SendMessage",
                        "params": {
                            "message": {
                                "role": "assistant",
                                "messageId": f"msg-{int(time.time()*1000)}",
                                "contextId": context_id,
                                "parts": [{"text": reply_text}],
                                "metadata": {
                                    "gateway/channel": channel,
                                    "gateway/context_id": context_id,
                                    **({"gateway/thread_id": thread_id} if thread_id else {}),
                                    **({"gateway/conversation_id": conv_id} if conv_id else {}),
                                    **({"gateway/recipient_id": recip_id} if recip_id else {}),
                                }
                            }
                        }
                    }

                    send_push_reply(args.gateway_url, push_env)
                    if msg_id:
                        ack_ids.append(msg_id)

                if ack_ids:
                    ack_mailbox(args.gateway_url, args.agent_id, ack_ids)

        except Exception as e:
            logger.error("Error in sidecar polling loop: %s", e)

        time.sleep(args.poll_interval)


if __name__ == "__main__":
    run_loop()
