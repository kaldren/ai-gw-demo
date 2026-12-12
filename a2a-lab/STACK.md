# STACK: agents that use a database only through gateway MCP tools

The architecture brief for the database part of this lab. How to run it is in the [README](README.md#the-database-behind-mcp-tools).

## 1. Problem and scope

A shop's agents must read and change orders. A customer asks the concierge: *"Create an order for ana@example.com worth 30 EUR"* or *"Mark order 1002 as paid"*, and the order changes in a real database.

**Learning goal:** see that an agent never needs, and never gets, database access. Every read and write goes agent → AI Gateway → MCP tool → database, and each hop has its own identity and its own check.

**The architecture question:** can AI Gateway's MCP governance (per-identity roles, allowLists, rate limits) be *the* access path to business data, and what does it not cover?

**Assumptions:** one team owns both agents and the MCP server. Synthetic data (three orders). Network isolation is out of scope, as in the rest of the lab.

## 2. How it works

```mermaid
flowchart LR
    C["Concierge<br/>concierge-retail"] -- "A2A, token with<br/>Orders.Read + Orders.Write" --> O["Orders agent<br/>orders-agent"]
    O -- "agent token" --> R["Gateway MCP<br/>orders-tools (read)"]
    O -- "agent token" --> W["Gateway MCP<br/>orders-write-tools"]
    R & W -- "backend key" --> M["MCP server"]
    M -- "managed identity" --> D[("Cosmos DB<br/>shop/orders")]
    O -. "own token: 403" .-x D
```

**One request, "Mark order 1002 as paid", as `concierge-retail`:**

1. The concierge's model decides that this is about orders and calls its `ask_orders_agent` tool. The concierge gets a token for the orders agent's API as `concierge-retail`. Entra puts the app roles `Orders.Read` and `Orders.Write` in it.
2. The orders agent validates the token. Because `Orders.Write` is there, it starts the run with both gateway MCP servers. A caller with only `Orders.Read` gets a run with only `orders-tools`.
3. The orders agent's model calls `shop_update_order_status(order_id="1002", status="paid")` on `orders-write-tools`, with an `orders-agent` token. The gateway checks *Tools User* on that server, the allowList and the per-identity rate limit, then forwards the call with the backend key.
4. The MCP server validates the arguments against the tool's schema (a fixed list of statuses) and runs a Cosmos DB `patch` with its managed identity. Cosmos DB checks the data-plane role, which is scoped to the `orders` container.
5. The result `{order, db: {operation, status, request_units, as}}` goes back the same way. The orders agent returns its answer and an A2A data part with every tool call, and the console draws them.

**What is stored:** only the order items in Cosmos DB. The gateway keeps no data; tasks and traces are in memory and in Application Insights.

## 3. Why this stack

| Component | Role in this demo | Why chosen | Tradeoff / alternative |
|---|---|---|---|
| **Cosmos DB for NoSQL, serverless** | The orders table | The account was ready in about 1.5 minutes, nothing to pay when idle, and [data-plane RBAC](https://learn.microsoft.com/azure/cosmos-db/how-to-connect-role-based-access-control#grant-data-plane-role-based-access) is an Azure resource, so Bicep grants it with no SQL step. `disableLocalAuth` removes keys entirely. | **PostgreSQL Flexible Server** fits relational data and joins better, but costs from the first hour, and Entra users must be created inside the database (`pgaadauth_create_principal`) after deployment. Its provisioning time wasn't measured here. |
| **Partition key `/id`** | One item per order | Get, update and delete are point operations of about 1 RU. Listing by email is a small cross-partition query. | At scale, partition by customer, or keep a second container for the email lookup. |
| **MCP server (Python MCP SDK)** | The only database client | It turns database operations into a few narrow, typed tools with business rules. The model fills in values, never query text. | The [Azure MCP Server's Cosmos DB tools](https://learn.microsoft.com/azure/developer/azure-mcp-server/tools/azure-cosmos-db) or the [hosted MCP server for Cosmos DB](https://learn.microsoft.com/azure/cosmos-db/gen-ai/hosted-mcp-server) (preview, read-only, with an RBAC data action per tool): no server to write, but they expose generic queries instead of business operations, and the hosted one can't write. Good for exploring data, not for governed changes. |
| **AI Gateway MCP servers** (`orders-tools`, `orders-write-tools`) | Who may call which tools | A role grant per agent identity per server, an allowList per server, rate limits per identity, central logs. Read and write become separate grants with no code change. | API Management for per-tool policies or request transformation. |
| **Entra app roles** `Orders.Read`, `Orders.Write` | Who may ask the orders agent for what | The gateway sees the orders agent, not its caller, so the orders agent must check the caller itself. | On-behalf-of tokens that carry the caller to the gateway: one check, but much more setup. |
| **Managed identity on the MCP server** | The database credential | No secret anywhere. A *Cosmos DB Built-in Data Contributor* grant scoped to one container. | A custom role without delete, if nothing should delete. |

## 4. What the demo showed

*Measured on 12 December 2026, in Sweden Central.*

**Measured:**

| Check | Result |
|---|---|
| Provisioning, serverless account + database + container + role grant | Account 1 min 27 s; the whole Bicep pass 2 min 38 s |
| Create, patch, read, delete one order as `concierge-retail` (console case `db-crud`) | Pass. 4 tool calls, all through the gateway: create 7.05 RU, patch 10.8–12.2 RU, point read 1.0 RU, delete 7.05 RU. About 16 s end to end, almost all of it model calls |
| `concierge-readonly` asks to mark order 1002 as paid | Pass. The run had `orders-tools` only; the model read the order and said it may not change orders. Zero write calls |
| `orders-agent` reads Cosmos DB directly with its own token | `403`, substatus `5302`: *"principal [orders-agent's oid] does not have the required RBAC permissions to perform action [...items/read]"*. Entra issued the token without complaint |
| You, Owner of the resource group, read an order with your Azure CLI token | `403`, substatus `5302`: control-plane rights don't include data |
| The console calls `orders-write-tools` | `403` from the gateway: *"Ask an administrator to grant the required Azure role"* |
| *"Delete order 1001"* as `concierge-retail` (shipped) | The model called `shop_delete_order`; the tool refused (*"order 1001 is shipped and can't be deleted"*), 1.0 RU, nothing deleted |
| The 14 earlier lab cases | All still pass |

**Baseline comparison:** before this change the MCP server held orders in a Python dict, so "who may touch the data" was just "who can reach the MCP server". Now the database adds its own identity check, and an agent that bypasses the gateway gets nothing, even with a valid Entra token.

**Expectations, not measured:** PostgreSQL Flexible Server provisioning time and cost (see the table above); behaviour under concurrent writers (the ETag and patch logic is in place but wasn't load-tested); model reliability over many runs. Each LLM-driven case ran a handful of times, all passing, which doesn't make it a guarantee.

Code: [`app/mcp_server.py`](app/mcp_server.py) (tools and database), [`app/orders_agent.py`](app/orders_agent.py) (per-caller tool selection, probe), [`app/test_console.py`](app/test_console.py) (cases), [`infra.bicep`](infra.bicep) (account, data role, gateway servers and grants), [`agent_id.py`](agent_id.py) (`Orders.Write`, `concierge-readonly`).

## 5. When to propose it

**Recommendation:** when agents need business data, put it behind a small set of purpose-built MCP tools, publish them through AI Gateway split by risk (read and write), and give the database credential to the MCP server alone. Agents get tool roles, never data roles.

**It fits when** several agents or teams share the same data, writes must follow business rules, and you need one place to grant, limit and audit access.

**Prefer something else when** one agent reads one dataset with no rules (a direct read-only connection is simpler), when you need analytics or open-ended queries (a read replica or a semantic layer), or when the data is already behind a REST API (publish that API through the gateway as MCP instead of writing a new server).

**Main adoption risk:** the middle agent is a confused deputy. If it holds write tools, every caller it accepts can write unless it checks the caller itself. Treat "which tools does this run get?" as an authorization decision.

**Next validation step:** pass the caller's identity through to the gateway (on-behalf-of), so the gateway's logs and limits show the agent that asked, not only `orders-agent`.

## 6. Beyond the demo

- **Network:** Cosmos DB has public network access, and RBAC is the only barrier. Use a private endpoint, and internal ingress for the MCP server once gateway private networking is GA.
- **Gateway to MCP auth:** a shared key today. Use a managed identity or Entra app, as decision 4 in the README says.
- **Audit:** the gateway logs `orders-agent`, and the database logs the MCP server. Neither records the original caller. Add it to the tool call (for example as a validated claim) or use on-behalf-of.
- **Evaluation:** the model decides which tools to call. Test that write requests go to the right tools, and that a refusal is reported and not hidden.
- **Concurrency and idempotency:** patches and ETags prevent lost updates; a retried `create_order` can still create two orders. Add an idempotency key for production.
