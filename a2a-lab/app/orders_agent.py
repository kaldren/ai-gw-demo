"""Orders agent: a specialist that other agents call over A2A (v1.0, JSON-RPC).

It has internal ingress, so only apps in the same Container Apps environment can reach it. That is a network
boundary, not authentication, so every A2A call must also carry an Entra token for this agent's API (its blueprint)
with the Orders.Read app role. The agent card stays public: it is how callers find out what to send.

It acts as its own agent identity, orders-agent, and reaches the orders database only through two gateway MCP servers:
orders-tools (read) and orders-write-tools (create, update, delete). It holds no role on the database itself.

The gateway sees orders-agent, not who asked it. So this agent decides per caller which tools a run gets: a caller
with only Orders.Read gets the read tools, a caller with Orders.Write also gets the write tools. Without that check,
any reader could make this agent write for it (the "confused deputy" problem).
"""

import asyncio
import os

import jwt

from a2a.helpers import get_message_text, new_data_part, new_task_from_user_message, new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.routes.common import DefaultServerCallContextBuilder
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
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart

from app.common import (
    COSMOS_ENDPOINT,
    GATEWAY_SCOPE,
    TENANT_ID,
    agent_identities,
    cosmos_scope,
    gateway_model,
    gateway_token,
    gateway_tools,
    read_order_directly,
    setup_telemetry,
    shown_claims,
)

setup_telemetry("orders-agent")

PUBLIC_URL = os.getenv("PUBLIC_URL", "http://127.0.0.1:8002")
API_AUDIENCE = os.getenv("ORDERS_API_AUDIENCE", "")  # the orders blueprint's app ID; empty on a laptop: no checks
REQUIRED_ROLE = "Orders.Read"
WRITE_ROLE = "Orders.Write"

identity = next(iter(agent_identities().values()), None)  # orders-agent in Azure, your sign-in on a laptop
token = identity.provider(GATEWAY_SCOPE) if identity else gateway_token

INSTRUCTIONS = (
    "You are the orders specialist of an online shop. The orders are in a database that you reach only through your "
    "tools. Your caller is another agent, not a customer: do what it asks, then reply with the facts, in at most "
    "three sentences, with the order numbers. If a tool returns an error, report it as it is. "
    "If you have no tool to change orders, say that the caller isn't allowed to change orders. "
    "Don't offer further help or ask questions."
)

# One agent per set of tools. A run gets the reader unless the caller holds Orders.Write.
READ_TOOLS = ["orders-tools"]
WRITE_TOOLS = ["orders-tools", "orders-write-tools"]
agents = {
    "read": Agent(gateway_model(token), instructions=INSTRUCTIONS, toolsets=[gateway_tools(s, token) for s in READ_TOOLS]),
    "write": Agent(gateway_model(token), instructions=INSTRUCTIONS, toolsets=[gateway_tools(s, token) for s in WRITE_TOOLS]),
}
WRITE_TOOL_NAMES = {"shop_create_order", "shop_update_order_status", "shop_delete_order"}


def tool_trace(run) -> list[dict]:
    """Each tool call of the run, with its arguments and result, so the caller can show what reached the database."""
    calls: dict[str, dict] = {}
    for message in run.new_messages():
        for part in message.parts:
            if isinstance(message, ModelResponse) and isinstance(part, ToolCallPart):
                server = "orders-write-tools" if part.tool_name in WRITE_TOOL_NAMES else "orders-tools"
                calls[part.tool_call_id] = {"tool": part.tool_name, "server": server, "args": part.args_as_dict()}
            elif isinstance(message, ModelRequest) and isinstance(part, ToolReturnPart | RetryPromptPart):
                if part.tool_call_id in calls:
                    result = part.content if isinstance(part, ToolReturnPart) else {"error": str(part.content)[:300]}
                    calls[part.tool_call_id]["result"] = result
    return list(calls.values())


class OrdersAgentExecutor(AgentExecutor):
    """Turns one A2A message into one agent run, and the answer into a task artifact."""

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue=event_queue, task_id=task.id, context_id=task.context_id)
        await updater.start_work()
        # The caller's claims, checked by check_caller below. On a laptop there's no check, and the caller may write.
        caller = context.call_context.state.get("caller")
        roles = caller.get("roles", []) if caller else [REQUIRED_ROLE, WRITE_ROLE]
        mode = "write" if WRITE_ROLE in roles else "read"
        report = {
            "caller": {"oid": caller.get("oid") if caller else None, "roles": roles},
            "acting_as": identity.name if identity else "developer",
            "tool_servers": WRITE_TOOLS if mode == "write" else READ_TOOLS,
        }
        try:
            run = await agents[mode].run(get_message_text(context.message))
        except Exception as error:  # a gateway 429 or 403 ends the task as failed, with the reason
            await updater.failed(new_text_message(f"{type(error).__name__}: {error}"))
            return
        report.update(tool_calls=tool_trace(run), model_calls=run.usage.requests, tokens=run.usage.total_tokens)
        # Two parts: the answer for the calling agent, and a data part with what this agent did, for the console.
        await updater.add_artifact(parts=[new_text_part(text=run.output, media_type="text/plain"),
                                          new_data_part(report, media_type="application/json")])
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("cancel is not supported")


card = AgentCard(
    name="Orders agent",
    description="Looks up, creates, updates and deletes orders of the demo online shop.",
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
                description=f"Microsoft Entra access token for api://{API_AUDIENCE} with the {REQUIRED_ROLE} app role. "
                f"Changing orders also needs {WRITE_ROLE}.",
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
        ),
        AgentSkill(
            id="order_changes",
            name="Order changes",
            description=f"Create an order, change its status, or delete one that hasn't shipped. Needs {WRITE_ROLE}.",
            tags=["orders"],
            examples=["Create an order for ana@example.com worth 30 EUR.", "Mark order 1002 as paid."],
        ),
    ],
)

class CallerContextBuilder(DefaultServerCallContextBuilder):
    """Hands the caller's checked claims (set by check_caller) to the executor."""

    def build(self, request):
        context = super().build(request)
        context.state["caller"] = getattr(request.state, "caller", None)
        return context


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
app.router.routes.extend(create_jsonrpc_routes(handler, "/", context_builder=CallerContextBuilder()))  # POST /, SendMessage


@app.get("/api/probe/direct-db")
async def direct_db():
    """For the lab: try to read order 1001 straight from Cosmos DB as orders-agent, skipping the gateway and MCP.

    orders-agent may call every order tool, and Entra issues it a token for Cosmos DB, but Cosmos DB refuses it:
    the agent identity holds no data-plane role. Internal ingress only, and it returns no order data on success.
    """
    if not (identity and COSMOS_ENDPOINT):
        return {"error": "needs an agent identity and COSMOS_ENDPOINT"}
    try:
        cosmos_token = await identity.token(cosmos_scope())
    except PermissionError as error:
        return {"acting_as": identity.name, "error": str(error)}
    result = await read_order_directly(cosmos_token)
    claims = shown_claims(cosmos_token)
    return {
        "acting_as": identity.name,
        "token": {k: claims.get(k) for k in ("aud", "oid", "idtyp")},
        "cosmos": result,
        "read_succeeded": result["status"] == 200,  # the order itself is never returned
    }


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}
