"""Orders agent: a specialist that other agents call over A2A (v1.0, JSON-RPC).

It has internal ingress, so only apps in the same Container Apps environment can reach it. That is a network
boundary, not authentication, so every A2A call must also carry an Entra token for this agent's API (its blueprint)
with the Orders.Read app role. The agent card stays public: it is how callers find out what to send.

It acts as its own agent identity, orders-agent, and reads orders through the gateway's orders-tools MCP server.
"""

import asyncio
import os

import jwt

from a2a.helpers import get_message_text, new_task_from_user_message, new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    HTTPAuthSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic_ai import Agent

from app.common import GATEWAY_SCOPE, TENANT_ID, agent_identities, gateway_model, gateway_token, gateway_tools, setup_telemetry

setup_telemetry("orders-agent")

PUBLIC_URL = os.getenv("PUBLIC_URL", "http://127.0.0.1:8002")
API_AUDIENCE = os.getenv("ORDERS_API_AUDIENCE", "")  # the orders blueprint's app ID; empty on a laptop: no checks
REQUIRED_ROLE = "Orders.Read"

identity = next(iter(agent_identities().values()), None)  # orders-agent in Azure, your sign-in on a laptop
token = identity.provider(GATEWAY_SCOPE) if identity else gateway_token

agent = Agent(
    gateway_model(token),
    instructions=(
        "You are the orders specialist of an online shop. Use your tools to look up orders. "
        "Your caller is another agent, not a customer: reply with the facts you found, in at most two sentences, "
        "with the order number. Don't offer further help or ask questions."
    ),
    toolsets=[gateway_tools("orders-tools", token)],
)


class OrdersAgentExecutor(AgentExecutor):
    """Turns one A2A message into one agent run, and the answer into a task artifact."""

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue=event_queue, task_id=task.id, context_id=task.context_id)
        await updater.start_work()
        try:
            run = await agent.run(get_message_text(context.message))
        except Exception as error:  # a gateway 429 or 403 ends the task as failed, with the reason
            await updater.failed(new_text_message(f"{type(error).__name__}: {error}"))
            return
        await updater.add_artifact(parts=[new_text_part(text=run.output, media_type="text/plain")])
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("cancel is not supported")


card = AgentCard(
    name="Orders agent",
    description="Looks up orders, their status and delivery estimates for the demo online shop.",
    version="0.1.0",
    default_input_modes=["text/plain"],
    default_output_modes=["text/plain"],
    capabilities=AgentCapabilities(streaming=False),
    supported_interfaces=[AgentInterface(protocol_binding="JSONRPC", url=PUBLIC_URL, protocol_version="1.0")],
    # Tells callers to send an Entra bearer token. The audience and role are in the description, because a card
    # has no standard field for an Entra app role.
    security_schemes={
        "entra": SecurityScheme(
            http_auth_security_scheme=HTTPAuthSecurityScheme(
                scheme="bearer",
                bearer_format="JWT",
                description=f"Microsoft Entra access token for api://{API_AUDIENCE} with the {REQUIRED_ROLE} app role.",
            )
        )
    },
    security_requirements=[SecurityRequirement(schemes={"entra": StringList(list=[])})],
    skills=[
        AgentSkill(
            id="order_status",
            name="Order status",
            description="Status, carrier and delivery estimate of an order, or all orders of a customer.",
            tags=["orders"],
            examples=["Where is order 1001?", "Which orders does ana@example.com have?"],
        )
    ],
)

handler = DefaultRequestHandler(agent_executor=OrdersAgentExecutor(), task_store=InMemoryTaskStore(), agent_card=card)


# ---------- Inbound auth: who may send A2A messages ----------

_jwks = jwt.PyJWKClient(f"https://login.microsoftonline.com/{TENANT_ID}/discovery/v2.0/keys", cache_keys=True)


def refuse(status: int, reason: str, claims: dict | None = None) -> JSONResponse:
    caller = {k: claims.get(k) for k in ("oid", "xms_par_app_azp", "roles")} if claims else None
    return JSONResponse({"error": "unauthorized" if status == 401 else "forbidden", "reason": reason, "caller": caller},
                        status_code=status, headers={"WWW-Authenticate": "Bearer"} if status == 401 else None)


async def check_caller(request: Request, call_next):
    """Every A2A call needs a valid Entra token for this API, with the Orders.Read app role.

    401 when the token is missing or invalid, 403 when it is valid but the caller lacks the role. The role is
    the only thing that authorizes: being an agent identity, or being inside the environment, isn't enough.
    """
    if not API_AUDIENCE or request.method != "POST":  # the card and the health probe stay open
        return await call_next(request)
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return refuse(401, "No bearer token. Send an Entra token for this agent's API.")
    raw = header[7:]
    try:
        key = await asyncio.to_thread(_jwks.get_signing_key_from_jwt, raw)  # Entra's public keys, cached
        claims = jwt.decode(
            raw,
            key.key,
            algorithms=["RS256"],
            audience=API_AUDIENCE,
            issuer=f"https://login.microsoftonline.com/{TENANT_ID}/v2.0",
        )
    except jwt.PyJWTError as error:
        return refuse(401, f"Invalid token: {error}")
    if REQUIRED_ROLE not in claims.get("roles", []):
        return refuse(403, f"The token is valid, but the caller has no {REQUIRED_ROLE} app role.", claims)
    request.state.caller = claims
    return await call_next(request)


# FastAPI, not plain Starlette, because Azure Monitor instruments FastAPI: it reads the caller's traceparent,
# so one trace covers concierge -> A2A -> orders agent -> gateway.
app = FastAPI(title="Orders agent")
app.middleware("http")(check_caller)
app.router.routes.extend(create_agent_card_routes(card))  # GET /.well-known/agent-card.json
app.router.routes.extend(create_jsonrpc_routes(handler, "/"))  # POST / with JSON-RPC SendMessage


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}
