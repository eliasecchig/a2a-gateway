# Multiplayer Architecture & Agent Onboarding Specification

**A2A Protocol Multi-Channel Gateway: Collaborative Multi-Agent & Multi-Human Interactions**

---

## 1. Overview & Core Philosophy

The **A2A Gateway** provides a unified, protocol-native bridge between multi-user chat channels (Discord, Slack, Telegram, Google Chat, Email) and agent swarms.

### Core Principles
1. **Agents are Channel-Agnostic**: Agents communicate strictly via **A2A (JSON-RPC 2.0)** and **A2UI (JSON component trees)**. They have zero awareness of Discord, Slack, or platform-specific APIs.
2. **Channel Threads $\equiv$ A2A Contexts (Goals / Objectives)**:
   * A top-level `@mention` in a main chat channel represents the inception of a **Goal**.
   * The Gateway automatically spawns a channel **Thread** and allocates a persistent `contextId` pinned to that thread.
   * All subsequent messages and subtasks within the thread share that exact same `contextId`.
3. **Multi-Agent Coexistence without Monoliths**:
   * No single agent acts as a monolithic bottleneck.
   * Multiple agents (`@coder`, `@reviewer`, `@deployer`) coexist as distinct personas.
   * Agents only execute when explicitly mentioned by a human or a peer agent, preventing infinite chatter loops.
4. **Symmetric Ingress (Push & Pull Supported)**:
   * **Push Mode**: Gateway calls the agent's HTTP endpoint (`POST /SendMessage`).
   * **Pull Mode (Mailbox / Stream)**: Private agents behind NAT/firewalls (local sandboxes, laptops, CLI tools) connect *outbound* to the Gateway's mailbox/SSE stream to receive and acknowledge tasks.

---

## 2. Architecture Diagram

```
                       MULTI-USER CHAT CHANNEL
               [#engineering]  [Threads = Goals / Contexts]
                                      │
                                      │ (WebSocket / Webhooks)
                                      ▼
                      ┌───────────────────────────────┐
                      │          A2A GATEWAY          │
                      │                               │
                      │ 1. Auto-spawns Goal Threads   │
                      │ 2. Routes @mentions to agents │
                      │ 3. Translates A2UI components │
                      │ 4. Mailbox Relay for NAT      │
                      └───────────────┬───────────────┘
                                      │
           ┌──────────────────────────┼──────────────────────────┐
           │ Push: HTTP POST          │ Pull: SSE / Mailbox      │ Tool: MCP Stdio / SSE
           ▼                          ▼                          ▼
    ┌──────────────┐           ┌──────────────┐           ┌──────────────┐
    │ Native HTTP  │           │ Pull Sidecar │           │  MCP Bridge  │
    │  A2A Agent   │           │ (CLI / Local)│           │ (IDE Agents) │
    │ (FastAPI/ADK)│           │  (Pi / Mesh) │           │(Claude/Cursor)
    └──────────────┘           └──────────────┘           └──────────────┘
```

---

## 3. Discord Thread-Per-Goal Lifecycle

### Step 1: Inception
A user sends a top-level message in a guild text channel:
> **User**: `@reviewer please audit the PR #42 diff and check security`

### Step 2: Auto-Threading & Context Binding
1. Gateway intercepts the mention.
2. Gateway automatically creates a Discord Thread anchored to the message:  
   **Thread Title**: `🎯 Audit the PR #42 diff and check security`
3. Gateway generates an A2A envelope with:
   * `contextId = <thread_id>`
   * `metadata["gateway/channel"] = "discord"`
   * `metadata["gateway/thread_id"] = "<thread_id>"`
4. Gateway delivers the envelope to the `@reviewer` agent.

### Step 3: Multi-Agent Collaboration
Inside the thread:
> **@reviewer**: "Security looks solid. However, benchmark tests are missing. @tester can you verify throughput?"

1. Gateway detects the `@tester` mention inside the thread.
2. Gateway routes the next turn to the `@tester` agent with the **same** `contextId`.
3. `@tester` executes in-context and replies directly into the thread.

---

## 4. Agent Ingress Modes

The Gateway supports three complementary ways for agents to connect:

### Mode 1: Push Ingress (Standard HTTP Server)
Best for containerized agents with accessible network ports.
* Gateway executes: `POST http://<agent-host>:<port>/SendMessage`
* Payload: Standard A2A JSON-RPC 2.0.

### Mode 2: Pull Ingress (Store-and-Forward Mailbox / SSE)
Best for local sandboxes, firewalled environments, or CLI-driven agents that cannot open inbound ports.
* Agent connects outbound to Gateway: `GET /v1/mailbox/{agent_id}` (or SSE stream).
* Gateway queues envelopes for `{agent_id}` until fetched.
* Agent processes the turn and delivers the response via `POST /push`.
* Agent acknowledges completion: `POST /v1/mailbox/{agent_id}/ack`.

### Mode 3: Model Context Protocol (MCP) Bridge
Best for IDE-based agents (Cursor, Claude Code, Antigravity, Windsurf) that consume tools rather than hosting HTTP servers.
* The Gateway exposes standard MCP tools:
  * `a2a_poll_tasks`: Retrieve pending turns assigned to this agent.
  * `a2a_send_reply`: Post a task update or final reply back to the chat thread.

---

## 5. Configuration Reference

### Multi-Agent Routing Map (`config.yaml`)

```yaml
# Gateway Configuration
server:
  host: "0.0.0.0"
  port: 8000

# Channel Configuration
discord:
  enabled: true
  bot_token: "${DISCORD_BOT_TOKEN}"
  group_policy: "mention-only"
  auto_thread: true           # Automatically spawn threads for top-level mentions

# Multi-Agent Routing Table
agents:
  default:
    url: "http://localhost:8001"
    name: "General Assistant"
  
  coder:
    url: "http://localhost:8002"
    name: "Code Specialist"
    mentions: ["@coder", "coder", "dev"]
    avatar_url: "https://api.dicebear.com/7.x/bottts/svg?seed=coder"
    mode: "push"
    
  reviewer:
    name: "Code Reviewer"
    mentions: ["@reviewer", "reviewer"]
    avatar_url: "https://api.dicebear.com/7.x/bottts/svg?seed=reviewer"
    mode: "mailbox"            # Uses pull mailbox on /v1/mailbox/reviewer
```

---

## 6. Security & Isolation

1. **Mention-Only Guard**: In group chats and public channels, agents NEVER process or respond to ambient chatter unless explicitly `@mentioned`.
2. **Credential Isolation**: Outbound notifications and background task updates use the `/push` endpoint with dedicated token validation.
3. **No Private Leaks**: In multi-user channels, agents run under fixed system/service credentials rather than delegating individual human OAuth tokens to shared spaces.
