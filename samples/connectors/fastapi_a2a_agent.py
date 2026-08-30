#!/usr/bin/env python3
"""
Canonical Push-based FastAPI A2A Agent

A zero-dependency template for onboarding Python-based agent frameworks (ADK, LangGraph, CrewAI)
into the A2A Gateway ecosystem.
"""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import uvicorn

app = FastAPI(title="Sample A2A Agent")

AGENT_CARD = {
    "name": "Sample Specialist Agent",
    "description": "An A2A-compliant specialist agent for multi-agent chat networks.",
    "version": "1.0.0",
    "protocol_version": "1.0",
    "url": "http://localhost:8001",
    "skills": [
        {
            "id": "task_execution",
            "name": "Task Execution",
            "description": "Executes domain-specific reasoning and coding tasks."
        }
    ]
}


@app.get("/.well-known/agent-card.json")
async def get_agent_card():
    return AGENT_CARD


@app.post("/")
@app.post("/jsonrpc")
@app.post("/SendMessage")
async def handle_jsonrpc(request: Request):
    body = await request.json()
    req_id = body.get("id", 1)
    method = body.get("method", "SendMessage")
    params = body.get("params", {})

    message = params.get("message", {})
    parts = message.get("parts", [])
    prompt = "".join([p.get("text", "") for p in parts if isinstance(p, dict)])
    context_id = message.get("contextId", "default-context")

    # Domain logic or LLM generation goes here:
    response_text = f"Agent received prompt for context '{context_id}': {prompt}"

    return {
        "jsonrpc": "2.0",
        "result": {
            "message": {
                "role": "assistant",
                "parts": [{"text": response_text}],
                "contextId": context_id
            },
            "task": {
                "id": context_id,
                "contextId": context_id,
                "status": {
                    "state": "TASK_STATE_COMPLETED",
                    "message": {
                        "role": "assistant",
                        "parts": [{"text": response_text}]
                    }
                }
            }
        },
        "id": req_id
    }


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8001)
