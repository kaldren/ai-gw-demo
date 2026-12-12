"""The shop's MCP server: the only component that talks to the database. Agents never call it directly:
they call AI Gateway, and the gateway calls this.

Two boundaries, one on each side:
  - in front: the gateway signs in with a shared key in the X-Api-Key header. Agents don't have that key, so a
    call that skips the gateway gets a 401. Run locally without MCP_BACKEND_KEY to turn the check off.
  - behind: the server reads and writes Cosmos DB with its own managed identity, which holds the Cosmos DB Built-in
    Data Contributor role on the orders container only. No agent holds a data-plane role, and the account has no keys.

The tools, not the model, enforce the business rules (allowed statuses, no deleting a shipped order), and every
result carries a "db" record, so the test console can show what happened in the database.
"""

import asyncio
import hmac
import logging
import os
import random
from typing import Annotated, Literal

from azure.core import MatchConditions
from azure.cosmos import exceptions
from azure.cosmos.aio import CosmosClient
from azure.identity.aio import DefaultAzureCredential
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

log = logging.getLogger("mcp_server")

COSMOS_ENDPOINT = os.getenv("COSMOS_ENDPOINT", "")
COSMOS_DATABASE = os.getenv("COSMOS_DATABASE", "shop")
COSMOS_CONTAINER = os.getenv("COSMOS_CONTAINER", "orders")

# Written once, when the container is empty. To start over, delete the container (control plane) and run the
# infra pass again: see the README.
SEED_ORDERS = [
    {"id": "1001", "status": "shipped", "carrier": "DHL", "eta": "tomorrow", "email": "ana@example.com", "total_eur": 49.90},
    {"id": "1002", "status": "waiting for payment", "carrier": None, "eta": None, "email": "ana@example.com", "total_eur": 120.00},
    {"id": "1003", "status": "delivered", "carrier": "UPS", "eta": None, "email": "ben@example.com", "total_eur": 15.50},
]

Status = Literal["waiting for payment", "paid", "shipped", "delivered"]
NOT_DELETABLE = {"shipped", "delivered"}  # a business rule the tool enforces, whatever the model asks

SHIPPING = {
    "DE": [{"option": "standard", "days": "2-3", "price_eur": 4.90}, {"option": "express", "days": "1", "price_eur": 9.90}],
    "BG": [{"option": "standard", "days": "4-6", "price_eur": 7.90}],
}

# ---------- The database: Cosmos DB, with this app's managed identity ----------

_container = None
_ready = asyncio.Lock()


async def orders():
    """The orders container. Signs in with the managed identity (AZURE_CLIENT_ID picks which one) and seeds it once."""
    global _container
    async with _ready:
        if _container is None:
            if not COSMOS_ENDPOINT:
                raise RuntimeError("COSMOS_ENDPOINT isn't set")
            client = CosmosClient(COSMOS_ENDPOINT, credential=DefaultAzureCredential())  # no key: Entra token + RBAC
            container = client.get_database_client(COSMOS_DATABASE).get_container_client(COSMOS_CONTAINER)
            empty = not [x async for x in container.query_items("SELECT VALUE COUNT(1) FROM c") if x]
            if empty:
                for order in SEED_ORDERS:
                    await container.upsert_item(order)
                log.info("seeded %d orders", len(SEED_ORDERS))
            _container = container
    return _container


def db(container, operation: str, **extra) -> dict:
    """What happened in the database, for the console: the operation, its cost in request units and who ran it."""
    charge = container.client_connection.last_response_headers.get("x-ms-request-charge")
    return {
        "operation": operation,
        "container": f"{COSMOS_DATABASE}/{COSMOS_CONTAINER}",
        "request_units": float(charge) if charge else None,
        "as": "the MCP server's managed identity",
        **extra,
    }


def public(order: dict) -> dict:
    """An order without Cosmos DB's system fields (_rid, _etag and so on)."""
    return {k: v for k, v in order.items() if not k.startswith("_")}


mcp = MCPServer(name="shop", instructions="Orders, shipping and returns for the demo online shop. Orders live in Cosmos DB.")
READ = ToolAnnotations(readOnlyHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False)
DELETE = ToolAnnotations(readOnlyHint=False, destructiveHint=True)

OrderId = Annotated[str, Field(pattern=r"^\d{4,5}$", description="The order number, such as 1001")]


# ---------- Read: published on the gateway's orders-tools ----------


@mcp.tool(annotations=READ)
async def get_order(order_id: OrderId) -> dict:
    """Get the status, carrier, delivery estimate and total of one order by its number."""
    container = await orders()
    try:
        order = await container.read_item(order_id, partition_key=order_id)  # a point read: about 1 RU
    except exceptions.CosmosResourceNotFoundError:
        return {"error": f"order {order_id} not found", "db": db(container, "read_item", status=404)}
    return {"order": public(order), "db": db(container, "read_item", status=200)}


@mcp.tool(annotations=READ)
async def list_customer_orders(email: Annotated[str, Field(pattern=r"^[^@\s]+@[^@\s]+$")]) -> dict:
    """List the order numbers, statuses and totals for a customer's email address."""
    container = await orders()
    query = "SELECT c.id AS order_id, c.status, c.total_eur FROM c WHERE c.email = @email"
    rows = [r async for r in container.query_items(query, parameters=[{"name": "@email", "value": email.lower()}])]
    return {"orders": rows, "db": db(container, "query", rows=len(rows))}  # parameterized: no injection from the model


# ---------- Create, update, delete: published on the gateway's orders-write-tools ----------


@mcp.tool(annotations=WRITE)
async def create_order(
    email: Annotated[str, Field(pattern=r"^[^@\s]+@[^@\s]+$", description="The customer's email address")],
    total_eur: Annotated[float, Field(gt=0, le=10_000, description="The order total in euros")],
) -> dict:
    """Create a new order for a customer. It starts as 'waiting for payment'. Returns the new order number."""
    container = await orders()
    for _ in range(5):  # a random number; on the rare clash, Cosmos DB returns 409 and we pick another
        order = {"id": str(random.randint(2000, 99999)), "status": "waiting for payment", "carrier": None, "eta": None,
                 "email": email.lower(), "total_eur": round(total_eur, 2)}
        try:
            created = await container.create_item(order)
        except exceptions.CosmosResourceExistsError:
            continue
        return {"order": public(created), "db": db(container, "create_item", status=201)}
    return {"error": "couldn't pick a free order number, try again"}


@mcp.tool(annotations=WRITE)
async def update_order_status(
    order_id: OrderId,
    status: Status,
    carrier: Annotated[str | None, Field(description="The carrier, when the status is shipped")] = None,
    eta: Annotated[str | None, Field(description="The delivery estimate, when the status is shipped")] = None,
) -> dict:
    """Change an order's status, and optionally its carrier and delivery estimate."""
    container = await orders()
    operations = [{"op": "set", "path": "/status", "value": status}]
    operations += [{"op": "set", "path": f"/{k}", "value": v} for k, v in (("carrier", carrier), ("eta", eta)) if v]
    try:
        # A partial update on the server: atomic, so two agents changing one order can't overwrite each other.
        updated = await container.patch_item(order_id, partition_key=order_id, patch_operations=operations)
    except exceptions.CosmosResourceNotFoundError:
        return {"error": f"order {order_id} not found", "db": db(container, "patch_item", status=404)}
    return {"order": public(updated), "db": db(container, "patch_item", status=200)}


@mcp.tool(annotations=DELETE)
async def delete_order(order_id: OrderId) -> dict:
    """Delete an order that hasn't shipped yet. Orders that are shipped or delivered can't be deleted."""
    container = await orders()
    try:
        order = await container.read_item(order_id, partition_key=order_id)
    except exceptions.CosmosResourceNotFoundError:
        return {"error": f"order {order_id} not found", "db": db(container, "read_item", status=404)}
    if order["status"] in NOT_DELETABLE:
        return {"error": f"order {order_id} is {order['status']} and can't be deleted",
                "db": db(container, "read_item", status=200, refused_by="the tool's business rule")}
    # The ETag makes the delete conditional: if someone changed the order since we read it, Cosmos DB returns 412.
    try:
        await container.delete_item(order_id, partition_key=order_id, etag=order["_etag"], match_condition=MatchConditions.IfNotModified)
    except exceptions.CosmosAccessConditionFailedError:
        return {"error": f"order {order_id} changed while deleting it, try again", "db": db(container, "delete_item", status=412)}
    return {"deleted": order_id, "db": db(container, "delete_item", status=204)}


# ---------- Shop policy: static, no database. Published on the gateway's policy-tools ----------


@mcp.tool(annotations=READ)
def get_shipping_options(country_code: str) -> list[dict]:
    """Get shipping options and prices for a two-letter country code, such as DE."""
    return SHIPPING.get(country_code.upper(), [])


@mcp.tool(annotations=READ)
def get_return_policy() -> str:
    """Get the shop's return policy."""
    return "Unused items can be returned within 30 days of delivery. Return shipping is free in the EU."


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


class RequireGatewayKey:
    """ASGI middleware: only the gateway knows the key. Pure ASGI, so MCP responses stream untouched."""

    def __init__(self, app, key: str):
        self.app = app
        self.key = key.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/healthz":
            sent = dict(scope["headers"]).get(b"x-api-key", b"")
            if not hmac.compare_digest(sent, self.key):
                response = JSONResponse({"error": "call this server through AI Gateway"}, status_code=401)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


# Stateless JSON responses: no session affinity, so the gateway can reach any replica.
app = mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")

if key := os.getenv("MCP_BACKEND_KEY"):
    app = RequireGatewayKey(app, key)
else:
    log.warning("MCP_BACKEND_KEY is not set: anyone who can reach this server can call its tools")
