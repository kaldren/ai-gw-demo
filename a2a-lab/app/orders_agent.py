"""Orders agent: a specialist that other agents call over A2A (v1.0, JSON-RPC).

It has internal ingress, so only apps in the same Container Apps environment can reach it.
It reads orders through the gateway's orders-tools MCP server.
"""

import os

from a2a.helpers import get_message_text, new_task_from_user_message, new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from fastapi import FastAPI
from pydantic_ai import Agent

from app.common import gateway_model, gateway_tools, setup_telemetry

setup_telemetry("orders-agent")

PUBLIC_URL = os.getenv("PUBLIC_URL", "http://127.0.0.1:8002")

agent = Agent(
    gateway_model(),
    instructions=(
        "You are the orders specialist of an online shop. Use your tools to look up orders. "
        "Your caller is another agent, not a customer: reply with the facts you found, in at most two sentences, "
        "with the order number. Don't offer further help or ask questions."
    ),
    toolsets=[gateway_tools("orders-tools")],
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


# FastAPI, not plain Starlette, because Azure Monitor instruments FastAPI: it reads the caller's traceparent,
# so one trace covers concierge -> A2A -> orders agent -> gateway.
app = FastAPI(title="Orders agent")
app.router.routes.extend(create_agent_card_routes(card))  # GET /.well-known/agent-card.json
app.router.routes.extend(create_jsonrpc_routes(handler, "/"))  # POST / with JSON-RPC SendMessage


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}
