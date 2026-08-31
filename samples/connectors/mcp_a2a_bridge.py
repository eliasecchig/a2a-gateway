#!/usr/bin/env python3
"""
MCP (Model Context Protocol) Bridge for A2A Gateway

Allows any MCP-compatible coding agent (Claude Code, Cursor, Windsurf, Antigravity)
to participate in multiplayer chat threads and receive/send A2A messages via tools.

Standard stdio JSON-RPC MCP implementation.
"""

import json
import os
import sys
import urllib.request
import urllib.error

GATEWAY_URL = os.environ.get("A2A_GATEWAY_URL", "http://localhost:8000").rstrip("/")
AGENT_ID = os.environ.get("A2A_AGENT_ID", "mcp-agent")

TOOLS = [
    {
        "name": "a2a_poll_inbox",
        "description": "Checks the A2A Gateway mailbox for new tasks, mentions, or instructions addressed to this agent in chat threads.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "auto_ack": {
                    "type": "boolean",
                    "description": "Automatically acknowledge and clear retrieved messages (default: true).",
                    "default": True
                }
            },
            "required": []
        }
    },
    {
        "name": "a2a_ack_tasks",
        "description": "Explicitly acknowledges and clears processed task IDs from the mailbox.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of message IDs to acknowledge."
                }
            },
            "required": ["message_ids"]
        }
    },
    {
        "name": "a2a_send_reply",
        "description": "Sends a message, progress update, or finished task result back into the active chat thread/channel.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "The markdown message content to post into the channel/thread."
                },
                "channel": {
                    "type": "string",
                    "description": "The destination channel (e.g. 'discord', 'slack').",
                    "default": "discord"
                },
                "conversation_id": {
                    "type": "string",
                    "description": "The thread or channel ID to post into."
                },
                "context_id": {
                    "type": "string",
                    "description": "The A2A context ID representing the ongoing goal/task."
                }
            },
            "required": ["text", "conversation_id"]
        }
    }
]


def send_mcp_response(resp: dict):
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()


def ack_messages(message_ids: list[str]) -> bool:
    if not message_ids:
        return True
    url = f"{GATEWAY_URL}/v1/mailbox/{AGENT_ID}/ack"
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
    except Exception:
        return False


def handle_poll(auto_ack: bool = True):
    url = f"{GATEWAY_URL}/v1/mailbox/{AGENT_ID}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                if auto_ack and isinstance(data, list) and data:
                    ids = [m.get("id") for m in data if isinstance(m, dict) and m.get("id")]
                    if ids:
                        ack_messages(ids)
                return {"status": "ok", "messages": data}
            return {"status": "empty", "messages": []}
    except Exception as e:
        return {"status": "error", "error": str(e)}


def handle_send(args: dict):
    text = args.get("text", "")
    conv_id = args.get("conversation_id", "")
    channel = args.get("channel", "discord")
    context_id = args.get("context_id", conv_id)

    envelope = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "SendMessage",
        "params": {
            "message": {
                "role": "assistant",
                "parts": [{"text": text}],
                "metadata": {
                    "gateway/channel": channel,
                    "gateway/conversation_id": conv_id,
                    "gateway/context_id": context_id
                }
            }
        }
    }
    url = f"{GATEWAY_URL}/push"
    payload = json.dumps(envelope).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "A2A-Version": "1.0"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return {"status": "sent", "http_status": resp.status}
    except Exception as e:
        return {"status": "error", "error": str(e)}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue

        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params", {})

        if method == "initialize":
            send_mcp_response({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "a2a-mcp-bridge", "version": "1.0.0"}
                }
            })
        elif method == "tools/list":
            send_mcp_response({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": TOOLS}
            })
        elif method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments", {})
            if name == "a2a_poll_inbox":
                auto_ack = arguments.get("auto_ack", True)
                res = handle_poll(auto_ack=auto_ack)
                send_mcp_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(res, indent=2)}]}
                })
            elif name == "a2a_ack_tasks":
                ids = arguments.get("message_ids", [])
                ok = ack_messages(ids)
                send_mcp_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps({"status": "ok" if ok else "error"})}]}
                })
            elif name == "a2a_send_reply":
                res = handle_send(arguments)
                send_mcp_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(res, indent=2)}]}
                })
            else:
                send_mcp_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"}
                })


if __name__ == "__main__":
    main()
