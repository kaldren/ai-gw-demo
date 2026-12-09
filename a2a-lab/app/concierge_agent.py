"""Concierge agent: the entry point that users call.

It answers shipping and return questions with the gateway's policy-tools MCP server, and it delegates
order questions to the orders agent over A2A. It has no access to the order tools itself.
"""

import os
import time
from dataclasses import dataclass, field

import httpx2
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_message_text, get_stream_response_text, new_text_message
from a2a.types import Role, SendMessageRequest, TaskState
from fastapi import FastAPI
from pydantic import BaseModel
from pydantic_ai import Agent, RunContext
from pydantic_ai.exceptions import ModelHTTPError

from app.common import gateway_model, gateway_tools, setup_telemetry

setup_telemetry("concierge-agent")

ORDERS_AGENT_URL = os.getenv("ORDERS_AGENT_URL", "http://127.0.0.1:8002")


@dataclass
class Hops:
    """What the concierge did for one question, returned to the caller so the flow is visible."""

    a2a_calls: list[dict] = field(default_factory=list)


agent = Agent(
    gateway_model(),
    deps_type=Hops,
    instructions=(
        "You are the concierge of an online shop. Answer shipping and return questions with your tools. "
        "For anything about a specific order or a customer's orders, ask the orders agent. "
        "Answer in at most three sentences."
    ),
    toolsets=[gateway_tools("policy-tools")],
)

_orders_agent = None


async def orders_agent_client():
    """Reads the orders agent's card once, then reuses the A2A client."""
    global _orders_agent
    if _orders_agent is None:
        http = httpx2.AsyncClient(timeout=120)  # cold start plus a few model calls
        _orders_agent = await create_client(ORDERS_AGENT_URL, client_config=ClientConfig(streaming=False, httpx_client=http))
    return _orders_agent


@agent.tool
async def ask_orders_agent(ctx: RunContext[Hops], question: str) -> str:
    """Ask the orders agent about a specific order or about a customer's orders. Include the order number or email."""
    started = time.perf_counter()
    client = await orders_agent_client()
    answer, state = "", "unknown"
    async for response in client.send_message(SendMessageRequest(message=new_text_message(question, role=Role.ROLE_USER))):
        answer = get_stream_response_text(response) or answer
        if response.HasField("task"):
            state = TaskState.Name(response.task.status.state)
            if not answer and response.task.status.HasField("message"):
                answer = get_message_text(response.task.status.message)
    ctx.deps.a2a_calls.append(
        {
            "to": "orders-agent",
            "question": question,
            "answer": answer,
            "state": state,
            "ms": round((time.perf_counter() - started) * 1000),
        }
    )
    return answer or "The orders agent didn't answer."


app = FastAPI(title="Concierge agent")


class ChatRequest(BaseModel):
    message: str


@app.post("/api/chat")
async def chat(request: ChatRequest):
    started = time.perf_counter()
    hops = Hops()
    try:
        run = await agent.run(request.message, deps=hops)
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
    except ModelHTTPError as error:  # the gateway said no: show it, that's the point of the lab
        result = {"status": error.status_code, "error": error.body}
    result["a2a_calls"] = hops.a2a_calls
    result["ms"] = round((time.perf_counter() - started) * 1000)
    return result


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}
