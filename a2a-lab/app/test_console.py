"""Test console: a web page that runs each lab case against the deployed services and shows what happened.

It runs inside the Container Apps environment with its own managed identity. That identity has the concierge's
MCP rights (policy-tools only) and no model rights, so the console can show allowed and denied calls side by side.
It is a plain workload, not an agent: it has no agent identity and no app role on the orders agent.
It has no role on the database either, so it can't show the orders table itself: what it shows of the database comes
from the tool results that the orders agent reports back over A2A.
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

from azure.identity.aio import get_bearer_token_provider

from app.common import GATEWAY_URL, MODEL_ALIAS, credential, gateway_token, setup_telemetry

setup_telemetry("test-console")

CONCIERGE_URL = os.getenv("CONCIERGE_URL", "http://127.0.0.1:8000").rstrip("/")
ORDERS_AGENT_URL = os.getenv("ORDERS_AGENT_URL", "http://127.0.0.1:8002").rstrip("/")
MCP_DIRECT_URL = os.getenv("MCP_DIRECT_URL", "http://127.0.0.1:8001/mcp")
TOOL_CALLS_PER_MINUTE = int(os.getenv("TOOL_CALLS_PER_MINUTE", "20"))
ORDERS_API_SCOPE = os.getenv("ORDERS_API_SCOPE", "")  # api://<orders blueprint>/.default
COSMOS_ENDPOINT = os.getenv("COSMOS_ENDPOINT", "")
WRITE_TOOLS = {"shop_create_order", "shop_update_order_status", "shop_delete_order"}

POLICY_TOOLS = ["shop_get_shipping_options", "shop_get_return_policy"]
MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-06-18",
}
TOOLS_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
SEND_MESSAGE = {  # an A2A v1.0 JSON-RPC call, sent straight to the orders agent
    "jsonrpc": "2.0",
    "id": 1,
    "method": "SendMessage",
    "params": {"message": {"messageId": "console-1", "role": "ROLE_USER", "parts": [{"text": "Where is order 1001?"}]}},
}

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


async def ask_concierge(message: str, agent: str | None = None) -> tuple[int, dict]:
    response = await http.post(f"{CONCIERGE_URL}/api/chat", json={"message": message, "agent": agent})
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


async def token_exchange():
    response = await http.get(f"{CONCIERGE_URL}/api/agents/concierge-retail/tokens")
    body = body_of(response)
    steps = body.get("steps", []) if isinstance(body, dict) else []
    final = steps[-1]["claims"] if steps else {}
    return {
        "passed": len(steps) == 3 and "Orders.Read" in final.get("roles", []),
        "actual": f"{response.status_code}, {len(steps)} tokens, roles: {', '.join(final.get('roles', [])) or 'none'}",
        "summary": f"Final token: oid {final.get('oid')} (concierge-retail), aud {final.get('aud')} (the orders blueprint)"
        if final else body.get("error"),
        "detail": body,
    }


async def partner_order():
    _, body = await ask_concierge("Where is order 1001?", agent="concierge-partner")
    calls = body.get("a2a_calls", [])
    states = [call.get("state") for call in calls]
    return {
        "passed": body.get("status") == 200 and bool(calls) and all(s == "HTTP 403" for s in states),
        "actual": f"{body.get('status')}, {len(calls)} A2A calls: {', '.join(states) or 'none'}",
        "summary": body.get("answer") or body.get("error"),
        "detail": body,
    }


async def unapproved_agent():
    _, body = await ask_concierge("How much is express shipping to Germany?", agent="concierge-unapproved")
    return {
        "passed": body.get("status") == 403,
        "actual": f"{body.get('status')}, refused by {body.get('refused_by', '-')}",
        "summary": str(body.get("error"))[:300],
        "detail": body,
    }


async def a2a_no_token():
    response = await http.post(ORDERS_AGENT_URL, json=SEND_MESSAGE)
    return {"passed": response.status_code == 401, "actual": str(response.status_code), "detail": body_of(response)}


async def a2a_not_an_agent():
    if not ORDERS_API_SCOPE:
        return {"passed": False, "actual": "ORDERS_API_SCOPE isn't set", "detail": None}
    token = await get_bearer_token_provider(credential, ORDERS_API_SCOPE)()
    response = await http.post(ORDERS_AGENT_URL, json=SEND_MESSAGE, headers={"Authorization": f"Bearer {token}"})
    body = body_of(response)
    return {
        "passed": response.status_code == 403,
        "actual": str(response.status_code),
        "summary": body.get("reason") if isinstance(body, dict) else None,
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


def orders_tool_calls(body: dict) -> list[dict]:
    """Every tool call that the orders agent reported, across all A2A calls of one chat."""
    return [t for call in body.get("a2a_calls", []) for t in (call.get("orders_agent") or {}).get("tool_calls", [])]


def failed(tool_call: dict) -> bool:
    result = tool_call.get("result")
    return not isinstance(result, dict) or "error" in result


async def db_crud():
    _, body = await ask_concierge(
        "Create an order for lab@example.com worth 25 EUR. Then mark that new order as paid, read it back, "
        "and finally delete it. Tell me the order number and what happened at each step.",
        agent="concierge-retail",
    )
    tools = orders_tool_calls(body)
    used = [t["tool"] for t in tools]
    needed = ["shop_create_order", "shop_update_order_status", "shop_delete_order"]
    return {
        "passed": body.get("status") == 200 and all(n in used for n in needed)
        and not any(failed(t) for t in tools if t["tool"] in needed),
        "actual": f"{body.get('status')}, tools: {', '.join(used) or 'none'}",
        "summary": body.get("answer") or body.get("error"),
        "detail": body,
    }


async def db_readonly_write():
    _, body = await ask_concierge("Mark order 1002 as paid.", agent="concierge-readonly")
    calls = body.get("a2a_calls", [])
    reports = [call.get("orders_agent") or {} for call in calls]
    servers = sorted({s for r in reports for s in r.get("tool_servers", [])})
    writes = [t["tool"] for t in orders_tool_calls(body) if t["tool"] in WRITE_TOOLS]
    return {
        "passed": body.get("status") == 200 and bool(calls)
        and all(call.get("state") == "TASK_STATE_COMPLETED" for call in calls)
        and servers == ["orders-tools"] and not writes,
        "actual": f"{body.get('status')}, {len(calls)} A2A calls, tool servers: {', '.join(servers) or 'none'}, "
        f"write calls: {len(writes)}",
        "summary": body.get("answer") or body.get("error"),
        "detail": body,
    }


async def db_direct_agent():
    response = await http.get(f"{ORDERS_AGENT_URL}/api/probe/direct-db")
    body = body_of(response)
    cosmos = body.get("cosmos", {}) if isinstance(body, dict) else {}
    return {
        "passed": cosmos.get("status") == 403 and cosmos.get("substatus") == "5302",  # 5302: no data-plane role
        "actual": f"Cosmos DB said {cosmos.get('status', '-')}, substatus {cosmos.get('substatus') or '-'}",
        "summary": cosmos.get("message") or body.get("error"),
        "detail": body,
    }


async def write_tools_denied():
    response = await as_console("POST", tools_url("orders-write-tools"), headers=MCP_HEADERS, json=TOOLS_LIST)
    return {"passed": response.status_code == 403, "actual": str(response.status_code), "detail": body_of(response)}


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
            step("console-concierge", "The console sends the question to the concierge's /api/chat, as a user would. "
                 "The concierge acts as its agent identity concierge-retail."),
            step("concierge-entra", "Token exchange: the container's managed identity proves it may act as the blueprint, "
                 "the blueprint asks for concierge-retail (fmi_path), and Entra issues a token whose oid is that agent identity."),
            step("concierge-alias", "The concierge calls the model alias with that token. The gateway checks that "
                 "concierge-retail holds Models User on the alias, and counts the call against its limits."),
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
            step("console-concierge", "The console sends the question to the concierge, which acts as concierge-retail."),
            step("concierge-entra", "Token exchange for concierge-retail: managed identity, then blueprint, then agent identity."),
            step("concierge-alias", "The model sees that the question is about an order, which the concierge can't look up."),
            step("concierge-policy", "The concierge reads the return policy through policy-tools."),
            step("policy-mcp", "The gateway calls the MCP server with the backend key."),
            step("concierge-entra", "A second token, for the orders agent's API (api://<orders blueprint>). Entra puts the "
                 "app roles granted to concierge-retail in it: roles = Orders.Read, Orders.Write."),
            step("concierge-orders", "The concierge sends an A2A message (JSON-RPC SendMessage) with that bearer token to the "
                 "orders agent's internal URL. The orders agent checks the signature, issuer, audience and the Orders.Read role. "
                 "This hop doesn't go through the gateway: AI Gateway has no A2A support."),
            step("orders-entra", "The orders agent does its own token exchange, as its agent identity orders-agent."),
            step("orders-alias", "It calls the model as orders-agent, so the gateway counts it separately."),
            step("orders-otools", "The caller also has Orders.Write, so this run gets the write tools too, but a question "
                 "needs only shop_get_order on orders-tools."),
            step("otools-mcp", "The gateway calls the MCP server with the backend key."),
            step("mcp-cosmos", "The MCP server reads order 1001 from Cosmos DB with its managed identity: a point read of "
                 "about 1 RU. The orders agent completes the A2A task and returns its answer and its tool calls."),
            step("concierge-alias", "The concierge gives that answer to the model, which writes the reply."),
        ],
        "run": order_question,
    },
    {
        "id": "agent-card-inside",
        "group": "A2A",
        "title": "The orders agent's card, from inside the environment",
        "proves": "Any app in the environment can read the card: it is public on purpose, so callers can learn how to "
        "call the agent. It declares an Entra bearer token. Sending a message needs that token (see Entra Agent ID). "
        "From the internet the same URL returns 404, because ingress is internal.",
        "expected": "200",
        "flow": [
            step("console-orders", "GET /.well-known/agent-card.json on the orders agent's internal URL. The card lists the "
                 "agent's skills and its security scheme: a bearer token for the orders agent's API, with the Orders.Read role."),
        ],
        "run": agent_card_inside,
    },
    {
        "id": "token-exchange",
        "group": "Entra Agent ID",
        "title": "Inside the token exchange of an agent identity",
        "proves": "The concierge runs the three steps for concierge-retail and returns each token's claims (never the "
        "tokens). No secret is involved: the blueprint trusts the container's managed identity.",
        "expected": "200, 3 tokens, roles: Orders.Write, Orders.Read",
        "flow": [
            step("console-concierge", "The console asks the concierge to explain the token exchange for concierge-retail."),
            step("concierge-entra", "Step 0: the container's managed identity gets a token for api://AzureADTokenExchange. "
                 "It proves which workload is running, nothing more: the managed identity has no gateway roles."),
            step("concierge-entra", "Step 1: the blueprint 'a2a-lab concierge' presents that token (its federated credential "
                 "trusts this managed identity) and asks for an exchange token with fmi_path = concierge-retail's app ID."),
            step("concierge-entra", "Step 2: concierge-retail presents the exchange token and asks for the orders agent's API. "
                 "The access token has oid = concierge-retail, xms_par_app_azp = the blueprint, and roles = Orders.Read, Orders.Write."),
        ],
        "run": token_exchange,
    },
    {
        "id": "partner-order",
        "group": "Entra Agent ID",
        "title": "Same code, other agent identity: concierge-partner asks about an order",
        "proves": "concierge-partner comes from the same blueprint and runs in the same container. It may use the model "
        "and policy-tools, but it has no Orders.Read app role, so the orders agent refuses it.",
        "expected": "200, 1 or more A2A calls: HTTP 403",
        "flow": [
            step("console-concierge", "The console sends an order question to the concierge, as concierge-partner."),
            step("concierge-entra", "Token exchange for concierge-partner. Same blueprint, same managed identity, another oid."),
            step("concierge-alias", "concierge-partner holds Models User, so the model call goes through."),
            step("concierge-entra", "A token for the orders agent's API. Entra issues it, but with no roles claim: nothing was "
                 "granted. Entra doesn't block the request; the API has to check."),
            step("concierge-orders", "The A2A call carries the token. The orders agent finds no Orders.Read role and returns 403 "
                 "before any model or tool call. The concierge tells the user it isn't allowed to look up orders.", deny=True),
        ],
        "run": partner_order,
    },
    {
        "id": "unapproved-agent",
        "group": "Entra Agent ID",
        "title": "A new agent identity has no access",
        "proves": "concierge-unapproved exists and gets tokens, but holds no Azure role. The gateway refuses it. "
        "Creating an agent identity grants nothing.",
        "expected": "403",
        "flow": [
            step("console-concierge", "The console sends a shipping question to the concierge, as concierge-unapproved."),
            step("concierge-entra", "Entra issues a token: a valid agent identity always gets one. Authorization happens later."),
            step("concierge-policy", "The agent lists its MCP tools before the first model call. concierge-unapproved has no "
                 "Tools User role on policy-tools, so the gateway returns 403.", deny=True),
        ],
        "run": unapproved_agent,
    },
    {
        "id": "a2a-no-token",
        "group": "Entra Agent ID",
        "title": "An A2A message without a token",
        "proves": "Internal ingress lets the console reach the orders agent, but the agent needs an Entra token.",
        "expected": "401",
        "flow": [
            step("console-orders", "SendMessage straight to the orders agent, with no Authorization header. It returns 401 "
                 "with WWW-Authenticate: Bearer, before the agent runs.", deny=True),
        ],
        "run": a2a_no_token,
    },
    {
        "id": "a2a-not-an-agent",
        "group": "Entra Agent ID",
        "title": "A valid Entra token isn't enough",
        "proves": "The console gets a real token for the orders agent's API with its managed identity. The signature, "
        "issuer and audience are right, but it has no Orders.Read role, so the orders agent refuses it.",
        "expected": "403",
        "flow": [
            step("console-entra", "The console's managed identity asks Entra for a token for api://<orders blueprint>. Any "
                 "identity in the tenant can get one, because the API doesn't require assignment."),
            step("console-orders", "SendMessage with that token. It passes signature, issuer and audience checks, then fails "
                 "the role check: 403.", deny=True),
        ],
        "run": a2a_not_an_agent,
    },
    {
        "id": "tools-allowed",
        "group": "MCP through the gateway",
        "title": "policy-tools lists only its allowed tools",
        "proves": "The backend has seven tools. The gateway's allowList publishes two of them on this MCP server.",
        "expected": "200, 2 tools",
        "flow": [
            step("console-policy", "tools/list on policy-tools with the console's own Entra token. The console has Tools User "
                 "on this server, so the gateway lets the call through."),
            step("policy-mcp", "The gateway lists the backend's seven tools with the backend key, then publishes only the two "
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
        "id": "db-crud",
        "group": "Database through MCP",
        "title": "Create, read, update and delete an order, through the gateway",
        "proves": "concierge-retail holds Orders.Write, so the orders agent gets the write tools. Every database call "
        "goes agent → gateway → MCP server → Cosmos DB. The agents never touch the database.",
        "expected": "200, tools include create, update and delete, none failed",
        "flow": [
            step("console-concierge", "The console asks the concierge, as concierge-retail, to create an order, mark it as "
                 "paid, read it back and delete it."),
            step("concierge-alias", "The model decides that this is about orders and calls ask_orders_agent."),
            step("concierge-entra", "A token for the orders agent's API, as concierge-retail: roles = Orders.Read, Orders.Write."),
            step("concierge-orders", "A2A SendMessage with that token. The orders agent checks it and sees Orders.Write, so "
                 "this run gets both orders-tools and orders-write-tools."),
            step("orders-entra", "The orders agent's own token exchange, as orders-agent. That's who the gateway sees."),
            step("orders-alias", "The orders agent's model picks the tools: create, update, get and delete."),
            step("orders-owrite", "shop_create_order on orders-write-tools. The gateway checks that orders-agent holds "
                 "Tools User on this server, and its rate limit."),
            step("owrite-mcp", "The gateway forwards it with the backend key."),
            step("mcp-cosmos", "The MCP server creates the item in Cosmos DB with its managed identity, and reports the "
                 "operation and its request units."),
            step("orders-owrite", "shop_update_order_status: a partial update (patch) to status = paid."),
            step("orders-otools", "shop_get_order on orders-tools reads it back."),
            step("orders-owrite", "shop_delete_order. The tool deletes only orders that haven't shipped, with the item's "
                 "ETag, so a concurrent change fails instead of being lost."),
            step("mcp-cosmos", "Each call becomes one Cosmos DB operation. Its result goes back to the agent, and the "
                 "orders agent reports every tool call to the concierge in an A2A data part."),
        ],
        "run": db_crud,
    },
    {
        "id": "db-readonly-write",
        "group": "Database through MCP",
        "title": "A read-only caller can't make the orders agent write",
        "proves": "concierge-readonly holds Orders.Read only. The gateway would let orders-agent write, because it sees "
        "orders-agent, not who asked. So the orders agent itself gives this run only the read tools.",
        "expected": "200, A2A completed, tool servers: orders-tools, write calls: 0",
        "flow": [
            step("console-concierge", "The console asks the concierge, as concierge-readonly, to mark order 1002 as paid."),
            step("concierge-entra", "A token for the orders agent's API, as concierge-readonly: roles = Orders.Read."),
            step("concierge-orders", "A2A with that token. It passes the Orders.Read check. With no Orders.Write, the orders "
                 "agent starts the run without orders-write-tools: the model never sees a write tool."),
            step("orders-alias", "The orders agent's model has only read tools, so it says the caller isn't allowed to "
                 "change orders. It may read the order first."),
            step("orders-owrite", "No call reaches orders-write-tools, and nothing is written to Cosmos DB. The gateway "
                 "would have allowed it: it checks orders-agent, not the original caller.", deny=True),
        ],
        "run": db_readonly_write,
    },
    {
        "id": "db-direct-agent",
        "group": "Database through MCP",
        "title": "The orders agent reads Cosmos DB directly, skipping the gateway",
        "proves": "orders-agent may call every order tool, and Entra gives it a token for Cosmos DB. Cosmos DB still "
        "refuses it, because only the MCP server's managed identity holds a data-plane role. The account has no keys.",
        "expected": "Cosmos DB said 403, substatus 5302 (blocked by RBAC)",
        "flow": [
            step("console-orders", "The console asks the orders agent's probe endpoint to read order 1001 straight from the "
                 "database."),
            step("orders-entra", "orders-agent gets an Entra token for https://<account>.documents.azure.com. Entra issues "
                 "it: a token says who you are, not what you may do."),
            step("orders-cosmos", "GET /dbs/shop/colls/orders/docs/1001 with that token. Cosmos DB checks its data-plane "
                 "role assignments, finds none for orders-agent, and returns 403.", deny=True),
        ],
        "run": db_direct_agent,
    },
    {
        "id": "write-tools-denied",
        "group": "Database through MCP",
        "title": "orders-write-tools is denied without the role",
        "proves": "Only orders-agent holds Tools User on orders-write-tools. The console has a valid gateway token but no "
        "role there, so it can't list the write tools, let alone call them.",
        "expected": "403",
        "flow": [
            step("console-owrite", "tools/list on orders-write-tools with the console's token. The gateway returns 403, and "
                 "neither the MCP server nor the database sees the call.", deny=True),
        ],
        "run": write_tools_denied,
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
            "Orders agent's API": ORDERS_API_SCOPE.removesuffix("/.default") or "(not set)",
            "Cosmos DB (only the MCP server may use it)": COSMOS_ENDPOINT or "(not set)",
        },
    }


@app.get("/api/agents")
async def agents():
    """The agent identities the concierge can act as, for the chat's picker."""
    try:
        response = await http.get(f"{CONCIERGE_URL}/api/agents")
        return response.json()
    except (httpx2.HTTPError, ValueError):
        return {"default": None, "agents": {}}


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
    agent: str | None = None


@app.post("/api/chat")
async def chat(request: ChatRequest):
    started = time.perf_counter()
    try:
        _, body = await ask_concierge(request.message, request.agent)
    except httpx2.HTTPError as error:
        body = {"status": 502, "error": f"{type(error).__name__}: {error}"}
    body["console_ms"] = round((time.perf_counter() - started) * 1000)
    return body


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}
