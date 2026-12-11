"""Test console: a web page that runs each lab case against the deployed services and shows what happened.

It runs inside the Container Apps environment with its own managed identity. That identity has the concierge's
MCP rights (policy-tools only) and no model rights, so the console can show allowed and denied calls side by side.
"""

import asyncio
import json
import os
import time
from collections import Counter
from pathlib import Path

import httpx2
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.common import GATEWAY_URL, MODEL_ALIAS, gateway_token, setup_telemetry

setup_telemetry("test-console")

CONCIERGE_URL = os.getenv("CONCIERGE_URL", "http://127.0.0.1:8000").rstrip("/")
ORDERS_AGENT_URL = os.getenv("ORDERS_AGENT_URL", "http://127.0.0.1:8002").rstrip("/")
MCP_DIRECT_URL = os.getenv("MCP_DIRECT_URL", "http://127.0.0.1:8001/mcp")
TOOL_CALLS_PER_MINUTE = int(os.getenv("TOOL_CALLS_PER_MINUTE", "20"))

POLICY_TOOLS = ["shop_get_shipping_options", "shop_get_return_policy"]
MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-06-18",
}
TOOLS_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

http = httpx2.AsyncClient(timeout=180)  # a cold start of two agents plus several model calls


def tools_url(server: str) -> str:
    return f"{GATEWAY_URL}/default/toolservers/{server}/mcp"


def body_of(response) -> object:
    """JSON if the body is JSON, the first event if it is an SSE stream, else the start of the text."""
    try:
        return response.json()
    except ValueError:
        pass
    for line in response.text.splitlines():
        if line.startswith("data:"):
            try:
                return json.loads(line[5:])
            except ValueError:
                break
    return response.text[:2000]


async def as_console(method: str, url: str, **kwargs):
    """A call with the console's own Entra token."""
    headers = {**kwargs.pop("headers", {}), "Authorization": f"Bearer {await gateway_token()}"}
    return await http.request(method, url, headers=headers, **kwargs)


async def ask_concierge(message: str) -> tuple[int, dict]:
    response = await http.post(f"{CONCIERGE_URL}/api/chat", json={"message": message})
    body = body_of(response)
    return response.status_code, body if isinstance(body, dict) else {"status": response.status_code, "error": body}


# ---------- The cases ----------


async def policy_question():
    _, body = await ask_concierge("How much is express shipping to Germany?")
    calls = body.get("a2a_calls", [])
    return {
        "passed": body.get("status") == 200 and not calls,
        "actual": f"{body.get('status')}, {len(calls)} A2A calls",
        "summary": body.get("answer") or body.get("error"),
        "detail": body,
    }


async def order_question():
    _, body = await ask_concierge("Where is order 1001, and can I still return it?")
    calls = body.get("a2a_calls", [])
    states = [call.get("state") for call in calls]
    return {
        "passed": body.get("status") == 200 and bool(calls) and all(s == "TASK_STATE_COMPLETED" for s in states),
        "actual": f"{body.get('status')}, {len(calls)} A2A calls: {', '.join(states) or 'none'}",
        "summary": body.get("answer") or body.get("error"),
        "detail": body,
    }


async def mcp_no_key():
    response = await http.post(MCP_DIRECT_URL, headers=MCP_HEADERS, json=TOOLS_LIST)
    return {"passed": response.status_code == 401, "actual": str(response.status_code), "detail": body_of(response)}


async def mcp_wrong_key():
    response = await http.post(MCP_DIRECT_URL, headers={**MCP_HEADERS, "X-Api-Key": "not-the-key"}, json=TOOLS_LIST)
    return {"passed": response.status_code == 401, "actual": str(response.status_code), "detail": body_of(response)}


async def agent_card_inside():
    response = await http.get(f"{ORDERS_AGENT_URL}/.well-known/agent-card.json")
    body = body_of(response)
    skills = [skill.get("name") for skill in body.get("skills", [])] if isinstance(body, dict) else []
    return {
        "passed": response.status_code == 200,
        "actual": str(response.status_code),
        "summary": f"{body.get('name')}: skills {', '.join(skills)}" if isinstance(body, dict) else None,
        "detail": body,
    }


async def tools_allowed():
    response = await as_console("POST", tools_url("policy-tools"), headers=MCP_HEADERS, json=TOOLS_LIST)
    body = body_of(response)
    names = [tool["name"] for tool in body.get("result", {}).get("tools", [])] if isinstance(body, dict) else []
    return {
        "passed": response.status_code == 200 and sorted(names) == sorted(POLICY_TOOLS),
        "actual": f"{response.status_code}, {len(names)} tools",
        "summary": ", ".join(names) or None,
        "detail": body,
    }


async def tools_denied():
    response = await as_console("POST", tools_url("orders-tools"), headers=MCP_HEADERS, json=TOOLS_LIST)
    return {"passed": response.status_code == 403, "actual": str(response.status_code), "detail": body_of(response)}


async def model_denied():
    response = await as_console(
        "POST",
        f"{GATEWAY_URL}/default/models/openai/v1/chat/completions",
        json={"model": MODEL_ALIAS, "messages": [{"role": "user", "content": "Say hi."}], "max_completion_tokens": 16},
    )
    return {"passed": response.status_code == 403, "actual": str(response.status_code), "detail": body_of(response)}


async def rate_limit():
    token = await gateway_token()
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
    calls = TOOL_CALLS_PER_MINUTE + 5

    async def one():
        return await http.post(tools_url("policy-tools"), headers=headers, json=TOOLS_LIST)

    responses = await asyncio.gather(*(one() for _ in range(calls)))
    counts = Counter(response.status_code for response in responses)
    limited = next((r for r in responses if r.status_code == 429), None)
    return {
        "passed": counts[429] > 0,
        "actual": ", ".join(f"{count} × {status}" for status, count in sorted(counts.items())),
        "summary": f"Retry-After: {limited.headers.get('retry-after')} s" if limited is not None else None,
        "detail": {"calls": calls, "statuses": dict(counts), "first_429": body_of(limited) if limited is not None else None},
    }


# Each step names an edge of the console's diagram ("<from>-<to>"), says what happens there,
# and marks a call the gateway or the server refuses.
def step(edge: str, text: str, deny: bool = False) -> dict:
    return {"edge": edge, "text": text, "deny": deny}


CASES = [
    {
        "id": "policy-question",
        "group": "A2A",
        "title": "Policy question stays with the concierge",
        "proves": "The concierge answers with its own policy-tools through the gateway. It doesn't call the orders agent.",
        "expected": "200, 0 A2A calls",
        "flow": [
            step("console-concierge", "The console sends the question to the concierge's /api/chat, as a user would."),
            step("concierge-alias", "The concierge calls the model alias with its managed identity's Entra token. "
                 "The gateway checks Models User on the alias and counts the call against the limits."),
            step("alias-foundry", "The gateway calls the Foundry deployment with its own managed identity. "
                 "The agent never holds a model key."),
            step("concierge-policy", "The model asks for a tool, so the concierge calls shop_get_shipping_options on policy-tools. "
                 "The gateway checks Tools User on that server and its rate limit."),
            step("policy-mcp", "The gateway forwards the call to the MCP server with the backend key."),
            step("concierge-alias", "The concierge sends the tool result to the model, which writes the answer. "
                 "No A2A call: the concierge had what it needed."),
        ],
        "run": policy_question,
    },
    {
        "id": "order-question",
        "group": "A2A",
        "title": "Order question goes to the orders agent over A2A",
        "proves": "The concierge sends an A2A message to the orders agent over internal ingress, not through the gateway. "
        "The orders agent reads the order through orders-tools.",
        "expected": "200, 1 or more A2A calls: TASK_STATE_COMPLETED",
        "flow": [
            step("console-concierge", "The console sends the question to the concierge."),
            step("concierge-alias", "The model sees that the question is about an order, which the concierge can't look up."),
            step("concierge-policy", "The concierge reads the return policy through policy-tools."),
            step("policy-mcp", "The gateway calls the MCP server with the backend key."),
            step("concierge-orders", "The concierge sends an A2A message (JSON-RPC SendMessage) to the orders agent's internal URL. "
                 "This hop doesn't go through the gateway: AI Gateway has no A2A support."),
            step("orders-alias", "The orders agent calls the model with its own identity, so the gateway counts it separately."),
            step("orders-otools", "It calls shop_get_order on orders-tools, the only MCP server its identity may use."),
            step("otools-mcp", "The gateway calls the MCP server with the backend key. The orders agent completes the A2A task "
                 "and returns its answer as an artifact."),
            step("concierge-alias", "The concierge gives that answer to the model, which writes the reply."),
        ],
        "run": order_question,
    },
    {
        "id": "agent-card-inside",
        "group": "A2A",
        "title": "The orders agent's card, from inside the environment",
        "proves": "Any app in the environment can read the card and call the agent: internal ingress is a network "
        "boundary, not authentication. From the internet the same URL returns 404.",
        "expected": "200",
        "flow": [
            step("console-orders", "GET /.well-known/agent-card.json on the orders agent's internal URL. It works because the "
                 "console runs in the same environment, and nothing checks who is calling. In production, add Entra auth here."),
        ],
        "run": agent_card_inside,
    },
    {
        "id": "tools-allowed",
        "group": "MCP through the gateway",
        "title": "policy-tools lists only its allowed tools",
        "proves": "The backend has four tools. The gateway's allowList publishes two of them on this MCP server.",
        "expected": "200, 2 tools",
        "flow": [
            step("console-policy", "tools/list on policy-tools with the console's own Entra token. The console has Tools User "
                 "on this server, so the gateway lets the call through."),
            step("policy-mcp", "The gateway lists the backend's four tools with the backend key, then publishes only the two "
                 "in this server's allowList, under the namespace shop_."),
        ],
        "run": tools_allowed,
    },
    {
        "id": "tools-denied",
        "group": "MCP through the gateway",
        "title": "orders-tools is denied without the role",
        "proves": "This console has Tools User on policy-tools only, like the concierge. "
        "The gateway refuses orders-tools based on the caller's Entra identity.",
        "expected": "403",
        "flow": [
            step("console-otools", "tools/list on orders-tools. The console has no role on this server, so the gateway returns "
                 "403. The MCP server never sees the call.", deny=True),
        ],
        "run": tools_denied,
    },
    {
        "id": "rate-limit",
        "group": "MCP through the gateway",
        "title": f"Per-identity rate limit on tool calls ({TOOL_CALLS_PER_MINUTE} a minute)",
        "proves": f"{TOOL_CALLS_PER_MINUTE + 5} calls at once: the gateway counts them per caller identity and returns 429 "
        "past the limit. Wait a minute before running the policy-tools case again.",
        "expected": "some 429",
        "flow": [
            step("console-policy", f"{TOOL_CALLS_PER_MINUTE + 5} tools/list calls at once, all with the console's identity."),
            step("policy-mcp", f"Up to {TOOL_CALLS_PER_MINUTE} pass and reach the MCP server."),
            step("console-policy", "The gateway refuses the rest with 429 and a Retry-After header. Each identity has its own "
                 "counter, so the concierge isn't affected.", deny=True),
        ],
        "run": rate_limit,
    },
    {
        "id": "mcp-no-key",
        "group": "Boundaries",
        "title": "Calling the MCP server directly, without a key",
        "proves": "The MCP server is reachable on the internet, so it rejects any call without the gateway's backend key.",
        "expected": "401",
        "flow": [
            step("console-mcp", "POST /mcp straight to the MCP server, around the gateway. The server needs the backend key "
                 "that only the gateway has, so it returns 401.", deny=True),
        ],
        "run": mcp_no_key,
    },
    {
        "id": "mcp-wrong-key",
        "group": "Boundaries",
        "title": "Calling the MCP server directly, with a wrong key",
        "proves": "Only the gateway knows the key. Agents never see it.",
        "expected": "401",
        "flow": [
            step("console-mcp", "The same call with a made-up X-Api-Key. The server compares it with the gateway's key and "
                 "returns 401.", deny=True),
        ],
        "run": mcp_wrong_key,
    },
    {
        "id": "model-denied",
        "group": "Boundaries",
        "title": "Calling the model without the Models User role",
        "proves": "Model access is granted per identity on the alias. This console has no grant there.",
        "expected": "403",
        "flow": [
            step("console-alias", "chat/completions on the alias with the console's token. It has no Models User grant on the "
                 "alias, so the gateway returns 403. Foundry is never called, so no tokens are spent.", deny=True),
        ],
        "run": model_denied,
    },
]
CASES_BY_ID = {case["id"]: case for case in CASES}

app = FastAPI(title="A2A lab test console")
PAGE = (Path(__file__).parent / "console.html").read_text()


@app.get("/", response_class=HTMLResponse)
async def page():
    return PAGE


@app.get("/api/cases")
async def list_cases():
    return {
        "cases": [{k: v for k, v in case.items() if k != "run"} for case in CASES],
        "targets": {
            "Concierge": CONCIERGE_URL,
            "Orders agent (internal)": ORDERS_AGENT_URL,
            "MCP server (direct)": MCP_DIRECT_URL,
            "AI Gateway": GATEWAY_URL,
        },
    }


@app.post("/api/cases/{case_id}")
async def run_case(case_id: str):
    case = CASES_BY_ID.get(case_id)
    if case is None:
        raise HTTPException(404, "No such case")
    started = time.perf_counter()
    try:
        result = await case["run"]()
    except httpx2.HTTPError as error:
        result = {"passed": False, "actual": type(error).__name__, "summary": str(error) or None, "detail": None}
    result["ms"] = round((time.perf_counter() - started) * 1000)
    return result


class ChatRequest(BaseModel):
    message: str


@app.post("/api/chat")
async def chat(request: ChatRequest):
    started = time.perf_counter()
    try:
        _, body = await ask_concierge(request.message)
    except httpx2.HTTPError as error:
        body = {"status": 502, "error": f"{type(error).__name__}: {error}"}
    body["console_ms"] = round((time.perf_counter() - started) * 1000)
    return body


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}
