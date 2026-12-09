"""The shop's MCP server. Agents never call it directly: they call AI Gateway, and the gateway calls this.

The gateway signs in with a shared key in the X-Api-Key header. Agents don't have that key, so a call that
skips the gateway gets a 401. Run locally without MCP_BACKEND_KEY to turn the check off.
"""

import hmac
import logging
import os

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse

log = logging.getLogger("mcp_server")

ORDERS = {
    "1001": {"status": "shipped", "carrier": "DHL", "eta": "tomorrow", "email": "ana@example.com", "total_eur": 49.90},
    "1002": {"status": "waiting for payment", "carrier": None, "eta": None, "email": "ana@example.com", "total_eur": 120.00},
    "1003": {"status": "delivered", "carrier": "UPS", "eta": None, "email": "ben@example.com", "total_eur": 15.50},
}

SHIPPING = {
    "DE": [{"option": "standard", "days": "2-3", "price_eur": 4.90}, {"option": "express", "days": "1", "price_eur": 9.90}],
    "BG": [{"option": "standard", "days": "4-6", "price_eur": 7.90}],
}

mcp = MCPServer(name="shop", instructions="Order, shipping and return information for the demo online shop.")


@mcp.tool()
def get_order(order_id: str) -> dict:
    """Get the status, carrier and delivery estimate of one order by its number."""
    return ORDERS.get(order_id) or {"error": f"order {order_id} not found"}


@mcp.tool()
def list_customer_orders(email: str) -> list[dict]:
    """List the order numbers and statuses for a customer's email address."""
    return [{"order_id": oid, "status": o["status"]} for oid, o in ORDERS.items() if o["email"] == email.lower()]


@mcp.tool()
def get_shipping_options(country_code: str) -> list[dict]:
    """Get shipping options and prices for a two-letter country code, such as DE."""
    return SHIPPING.get(country_code.upper(), [])


@mcp.tool()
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
