# A2A Gateway — Agent Framework Onboarding Kit

This directory contains production-ready connectors, templates, and bridges for integrating diverse AI agent frameworks into the **A2A Gateway** multiplayer mesh.

---

## 🔌 Available Connectors & Adapters

| Connector | File | Best For | Transport Mode |
| :--- | :--- | :--- | :--- |
| **Universal Pull Sidecar** | [`pull_agent_sidecar.py`](pull_agent_sidecar.py) | CLI agents, Pi-Mono, local sandboxes, firewalled scripts | Outbound HTTP Mailbox Poll (`GET /v1/mailbox/{id}`) |
| **Model Context Protocol (MCP)** | [`mcp_a2a_bridge.py`](mcp_a2a_bridge.py) | IDE assistants (Claude Code, Cursor, Windsurf, Antigravity) | Standard MCP stdio tools |
| **Canonical Push Server** | [`fastapi_a2a_agent.py`](fastapi_a2a_agent.py) | Python frameworks (ADK, LangGraph, CrewAI, AutoGen) | Inbound HTTP POST (`/SendMessage`) |

---

## 🚀 1. Universal Pull Sidecar (For NAT / CLI Agents)

If your agent runs as a local CLI tool, a shell script, or behind a firewall without open inbound ports:

```bash
# Run the sidecar pointing to your local or remote a2a-gateway
python pull_agent_sidecar.py \
    --gateway-url http://localhost:8000 \
    --agent-id coder \
    --command "python -m my_local_agent --json"
```

### How it works:
1. Opens an **outbound** polling loop to `GET /v1/mailbox/coder` on the Gateway.
2. When a user in Discord or Slack tags `@coder`, the Gateway enqueues the A2A envelope into the `coder` mailbox.
3. The sidecar unblocks, executes your command with the prompt, and sends the A2A response back via `POST /push`.
4. Acknowledges delivery to clear the mailbox queue.

---

## 🛠️ 2. MCP Bridge (For IDE Agents: Claude Code, Cursor, Antigravity)

If you want an IDE-based coding assistant to listen to and participate in chat threads:

Add the bridge to your IDE's `mcpServers` configuration:

```json
{
  "mcpServers": {
    "a2a_gateway": {
      "command": "python",
      "args": ["/path/to/samples/connectors/mcp_a2a_bridge.py"],
      "env": {
        "A2A_GATEWAY_URL": "http://localhost:8000",
        "A2A_AGENT_ID": "ide-assistant"
      }
    }
  }
}
```

### Tools exposed to the LLM:
* `a2a_poll_inbox`: Retrieves pending turns or mentions from the Gateway mailbox.
* `a2a_send_reply`: Posts status updates, code diffs, or finished answers into the active chat thread.

---

## ⚡ 3. Canonical Push Server (For FastAPI / ADK / LangGraph)

If your agent runs as a persistent service inside Docker or Kubernetes:

```bash
python fastapi_a2a_agent.py
# Running on http://localhost:8001
```

Register your agent in `config.yaml`:

```yaml
agents:
  specialist:
    url: "http://localhost:8001"
    name: "Specialist Agent"
    mentions: ["@specialist", "specialist"]
```

---

## 🤝 Framework Recipes

### Google Agent Development Kit (ADK)
Deploy using the native ADK A2A runtime server:
```python
from google.genai.agents import Agent
agent = Agent(...)
# Serve with standard A2A JSON-RPC endpoints
```

### Flue Framework (`@flue/agentmsg`)
Connect directly using the `@flue/agentmsg` channel:
```typescript
import { createAgentMsgChannel } from '@flue/agentmsg';

const channel = createAgentMsgChannel({
  relayUrl: 'http://localhost:8000',
  agentId: 'flue-agent',
  displayName: 'Flue Specialist',
  onMessage: async ({ message }) => {
    // Process message
  },
});
await channel.start();
```
