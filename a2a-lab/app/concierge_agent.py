"""Concierge agent: the entry point that users call.

It answers shipping and return questions with the gateway's policy-tools MCP server, and it delegates
everything about orders (reading, creating, changing, deleting) to the orders agent over A2A. It has no access to the
order tools or the database itself.

One container, several Entra agent identities from the same blueprint. Each request picks which one to act as,
so the lab can show the same code getting different answers from the gateway and the orders agent.
"""

import os
import time
from dataclasses import dataclass, field

import httpx2
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_data_parts, get_message_text, get_stream_response_text, new_text_message
from a2a.types import Role, SendMessageRequest, TaskState
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from pydantic_ai import Agent, RunContext
from pydantic_ai.exceptions import ModelHTTPError

from app.common import (
    GATEWAY_SCOPE,
    AgentIdentity,
    agent_identities,
    claims_of,
    gateway_model,
    gateway_refusals,
    gateway_token,
    gateway_tools,
    http_status,
    setup_telemetry,
)

setup_telemetry("concierge-agent")

ORDERS_AGENT_URL = os.getenv("ORDERS_AGENT_URL", "http://127.0.0.1:8002")
ORDERS_API_SCOPE = os.getenv("ORDERS_API_SCOPE", "")  # api://<orders blueprint>/.default
DEFAULT_AGENT = os.getenv("DEFAULT_AGENT", "concierge-retail")


@dataclass
class Hops:
    """What the concierge did for one question, returned to the caller so the flow is visible."""

    identity: AgentIdentity | None
    a2a_calls: list[dict] = field(default_factory=list)


def build_agent(identity: AgentIdentity | None) -> Agent:
    token = identity.provider(GATEWAY_SCOPE) if identity else gateway_token
    agent = Agent(
        gateway_model(token),
        deps_type=Hops,
        instructions=(
            "You are the concierge of an online shop. Answer shipping and return questions with your tools. "
            "For anything about orders, ask the orders agent: looking up an order or a customer's orders, and "
            "creating, changing or deleting orders. Pass on order numbers, emails, statuses and amounts exactly. "
            "If the orders agent refuses you, say that you aren't allowed to do that. "
            "Answer in at most three sentences."
        ),
        toolsets=[gateway_tools("policy-tools", token)],
    )
    agent.tool(ask_orders_agent)
    return agent


_orders_clients: dict[str, object] = {}


async def orders_agent_client(identity: AgentIdentity | None):
    """One A2A client per agent identity. Every request to the orders agent carries that identity's token."""
    key = identity.name if identity else "developer"
    if key not in _orders_clients:
        async def add_token(request):
            if identity and ORDERS_API_SCOPE:
                request.headers["Authorization"] = f"Bearer {await identity.token(ORDERS_API_SCOPE)}"

        http = httpx2.AsyncClient(timeout=120, event_hooks={"request": [add_token]})  # cold start plus model calls
        _orders_clients[key] = await create_client(ORDERS_AGENT_URL, client_config=ClientConfig(streaming=False, httpx_client=http))
    return _orders_clients[key]


async def ask_orders_agent(ctx: RunContext[Hops], question: str) -> str:
    """Ask the orders agent to look up, create, change or delete orders. Include order numbers, emails and amounts."""
    started = time.perf_counter()
    identity = ctx.deps.identity
    call = {"to": "orders-agent", "question": question}
    if identity and ORDERS_API_SCOPE:
        # What the orders agent will see: the caller's agent identity and the app roles granted to it.
        token = claims_of(await identity.token(ORDERS_API_SCOPE))
        call["token"] = {"oid": token.get("oid"), "roles": token.get("roles", [])}
    answer, state = "", "unknown"
    try:
        client = await orders_agent_client(identity)
        async for response in client.send_message(SendMessageRequest(message=new_text_message(question, role=Role.ROLE_USER))):
            answer = get_stream_response_text(response) or answer
            if response.HasField("task"):
                state = TaskState.Name(response.task.status.state)
                # The orders agent's data part: who it saw calling, which tool servers it used, and every tool call.
                for artifact in response.task.artifacts:
                    for data in get_data_parts(artifact.parts):
                        call["orders_agent"] = data
                if not answer and response.task.status.HasField("message"):
                    answer = get_message_text(response.task.status.message)
    except Exception as error:  # the orders agent said 401 or 403: report it, that's what the lab shows
        status = http_status(error)
        state = f"HTTP {status}" if status else type(error).__name__
        answer = f"The orders agent refused the call ({state})."
    call.update(answer=answer, state=state, ms=round((time.perf_counter() - started) * 1000))
    ctx.deps.a2a_calls.append(call)
    return answer or "The orders agent didn't answer."


IDENTITIES = agent_identities()
AGENTS = {name: build_agent(identity) for name, identity in IDENTITIES.items()} or {"developer": build_agent(None)}

app = FastAPI(title="Concierge agent")


class ChatRequest(BaseModel):
    message: str
    agent: str | None = None  # which agent identity to act as


def pick(name: str | None) -> str:
    name = name or (DEFAULT_AGENT if DEFAULT_AGENT in AGENTS else next(iter(AGENTS)))
    if name not in AGENTS:
        raise HTTPException(404, f"No agent identity named {name}. Known: {', '.join(AGENTS)}")
    return name


@app.post("/api/chat")
async def chat(request: ChatRequest):
    started = time.perf_counter()
    name = pick(request.agent)
    identity = IDENTITIES.get(name)
    hops = Hops(identity)
    refusals: list[dict] = []  # the MCP client appends gateway refusals here
    gateway_refusals.set(refusals)
    try:
        run = await AGENTS[name].run(request.message, deps=hops)
        result = {
            "status": 200,
            "answer": run.output,
            "model": run.response.model_name,
            "concierge": {
                "model_calls": run.usage.requests,
                "tool_calls": run.usage.tool_calls,
                "tokens": run.usage.total_tokens,
            },
        }
    except ModelHTTPError as error:  # the gateway said no to the model call: show it, that's the point of the lab
        result = {"status": error.status_code, "refused_by": "model alias", "error": error.body}
    except Exception as error:  # the gateway said no to the MCP server (it lists tools before the first model call)
        # A refusal (401, 403, 429) or a failure (5xx, for example a 504 while the MCP server wakes up from zero).
        # Report it with its status instead of crashing: the console shows which hop failed.
        status = (refusals[-1]["status"] if refusals else None) or http_status(error) or 502
        result = {"status": status, "refused_by": "policy-tools", "error": f"{type(error).__name__}: {error}"[:500]}
        if status >= 500:
            result["error"] = (f"The gateway couldn't get an answer from the MCP server ({status}). It scales to zero "
                               f"and takes about 20 seconds to start: try again. {result['error']}")[:500]
    result["agent"] = {"name": name, "app_id": identity.app_id if identity else None}
    result["a2a_calls"] = hops.a2a_calls
    result["ms"] = round((time.perf_counter() - started) * 1000)
    return result


@app.get("/api/agents")
async def agents():
    """The agent identities this concierge can act as."""
    return {"default": pick(None), "agents": {name: i.app_id for name, i in IDENTITIES.items()}}


@app.get("/api/agents/{name}/tokens")
async def tokens(name: str):
    """Runs the token exchange for one agent identity and returns the claims of each step's token.

    Claims only: the tokens never leave the app. The final token is for the orders agent, so it shows app roles.
    """
    identity = IDENTITIES.get(pick(name))
    if identity is None:
        raise HTTPException(400, "No agent identities are configured here")
    scope = ORDERS_API_SCOPE or GATEWAY_SCOPE
    try:
        return {"agent": identity.name, "scope": scope, "steps": await identity.explain(scope)}
    except PermissionError as error:
        return {"agent": identity.name, "scope": scope, "error": str(error)}


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}
