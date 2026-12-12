# Lab: agents talking A2A and MCP, governed by Azure AI Gateway

Two agents, one MCP server and a Cosmos DB database on Azure Container Apps, using the gateway from the [main guide](../README.md). The lab answers three design questions: **which agent traffic should go through AI Gateway**, **how do agents get their own identity and rights** with [Microsoft Entra Agent ID](#agent-identities-with-microsoft-entra-agent-id), and **how do agents use a database without touching it** ([database behind MCP tools](#the-database-behind-mcp-tools), with the reasoning in [STACK.md](STACK.md))?

> A proof of concept, built cheaply on purpose. Each decision below names what to change for production. Network controls such as firewalls are out of scope.

## Architecture

![An order question, animated: the concierge exchanges a token as concierge-retail, calls the model and policy-tools through the gateway, asks the orders agent over A2A; the orders agent exchanges a token as orders-agent and reads the order through orders-tools, and the MCP server reads Cosmos DB](docs/flow-order.gif)

Each agent works as a **Microsoft Entra Agent ID**, shown on the left: the concierge acts as one of four agent identities from the *concierge blueprint*, the orders agent as `orders-agent` from the *orders blueprint*. The pink arrow is the token exchange that gives the agent that identity. Every later call carries that identity's token, so the gateway, the orders agent and the logs all see the agent, not the container.

> **See it move, and pick the scenario:** open [`docs/flow.html`](docs/flow.html) in a browser (download it, or `open docs/flow.html` in a clone). It has five scenarios: the order question, create/update/read/delete, a read-only caller, agent IDs without rights, and a direct database read. The GIFs in this README are recorded from it. The [test console](#try-it) draws a similar diagram from each case's real calls, naming the agent ID used for each token exchange.

The full picture, with every connection:

```mermaid
flowchart LR
    user(["User"]) -- "HTTPS" --> concierge

    subgraph cae["Container Apps environment (Consumption)"]
        concierge["Concierge agent<br/>agent IDs: concierge-retail,<br/>-readonly, -partner, -unapproved"]
        orders["Orders agent<br/>agent ID: orders-agent<br/>internal ingress"]
        mcp["Shop MCP server<br/>managed identity, not an agent"]
        console["Test console<br/>external ingress"]
    end

    subgraph gw["Azure AI Gateway"]
        alias["Model alias<br/>gpt-5-mini"]
        policyTools["MCP: policy-tools"]
        ordersTools["MCP: orders-tools<br/>read"]
        writeTools["MCP: orders-write-tools<br/>create, update, delete"]
    end
    cosmos[("Cosmos DB<br/>serverless, no keys")]

    entra["Microsoft Entra ID<br/>blueprints and agent identities"]
    concierge -. "token exchange" .-> entra
    orders -. "token exchange" .-> entra

    concierge -- "A2A v1.0, JSON-RPC, agent token<br/>(not through the gateway)" --> orders
    concierge -- "agent token" --> alias
    orders -- "agent token" --> alias
    concierge -- "agent token" --> policyTools
    orders -- "agent token" --> ordersTools & writeTools
    policyTools & ordersTools & writeTools -- "backend key" --> mcp
    mcp -- "managed identity,<br/>Data Contributor on the container" --> cosmos
    orders -. "direct: 403" .-x cosmos
    alias -- "managed identity" --> model[("Foundry<br/>gpt-5-mini")]
    tester(["You"]) -. "browser" .-> console
    console -. "runs each case" .-> concierge
```

**How a question flows:** a user asks the concierge *"Where is order 1001, and can I still return it?"* The concierge reads the return policy through `policy-tools`. It can't see orders, so it asks the orders agent over A2A. The orders agent calls `shop_get_order` through `orders-tools` and answers. The order lives in Cosmos DB, and only the MCP server can read it. Every model call and tool call passes the gateway, where it is authenticated, limited and logged. The agent-to-agent call doesn't. Each call carries a token of the calling **agent identity**, not of the container. The gateway checks that identity's Azure roles, and the orders agent checks its `Orders.Read` app role.

## Agent identities with Microsoft Entra Agent ID

An agent is not a user and not quite an app. [Entra Agent ID](https://learn.microsoft.com/entra/agent-id/what-is-microsoft-entra-agent-id) gives each agent its own identity in the directory, with a human **sponsor** who answers for it. Agent ID is available to all Entra tenants. Conditional Access and ID Protection for agents need Microsoft Agent 365 or Microsoft 365 E7 licenses.

```mermaid
flowchart LR
    mi1["Managed identity<br/>of the concierge app"] -- "federated credential" --> bp1
    mi2["Managed identity<br/>of the orders app"] -- "federated credential" --> bp2
    subgraph entra["Microsoft Entra ID"]
        bp1["Blueprint<br/>a2a-lab concierge"] --> r["concierge-retail"] & ro["concierge-readonly"] & p["concierge-partner"] & u["concierge-unapproved"]
        bp2["Blueprint<br/>a2a-lab orders<br/>API with app roles<br/>Orders.Read, Orders.Write"] --> o["orders-agent"]
    end
    r -. "Orders.Read, Orders.Write" .-> bp2
    ro -. "Orders.Read" .-> bp2
```

The five agent identities, and what each may do:

| Agent ID | Blueprint | Used by | Rights |
|---|---|---|---|
| `concierge-retail` | a2a-lab concierge | Concierge agent | Model, `policy-tools`, `Orders.Read` and `Orders.Write` on the orders agent |
| `concierge-readonly` | a2a-lab concierge | Concierge agent | Model, `policy-tools`, `Orders.Read` only |
| `concierge-partner` | a2a-lab concierge | Concierge agent | Model and `policy-tools`, no app role on the orders agent |
| `concierge-unapproved` | a2a-lab concierge | Concierge agent | Nothing |
| `orders-agent` | a2a-lab orders | Orders agent | Model, `orders-tools`, `orders-write-tools`. No database role |

The concierge picks one per request (the console's *Run as* list), to show that one container can hold several agents with different rights. The MCP server is not an agent: it uses its container's managed identity, the only identity with a Cosmos DB data role.

![Agent IDs without rights, animated: concierge-partner gets a token with no roles claim and the orders agent refuses its A2A call with 403; concierge-unapproved gets a token and the gateway refuses its tool call with 403](docs/flow-agent-ids.gif)

| Object | What it is | In this lab |
|---|---|---|
| **Blueprint** | An application object for one *kind* of agent. It holds the credential. It needs a **blueprint principal** (a service principal) before it can create agent identities; that isn't created for you. | `a2a-lab concierge`, `a2a-lab orders`. The orders blueprint is also the orders agent's API: `api://<app id>` with the app roles `Orders.Read` and `Orders.Write`. |
| **Agent identity** | A service principal for one agent, created from a blueprint. It has **no credential of its own** and no application object. Roles are granted to it, never to the blueprint. | Four concierge identities in one container, and `orders-agent`. |
| **Credential** | A federated identity credential on the blueprint that trusts a managed identity. No secret exists. | Each container's managed identity. It has no gateway role any more: it only proves which workload is running. |
| **Sponsor** | The person responsible for the agent. Required. | You, as the user who ran `agent_id.py`. |

**How an agent gets a token.** Three requests, all to the normal Entra token endpoint ([`app/common.py`](app/common.py), class `AgentIdentity`):

1. The container's managed identity gets a token for `api://AzureADTokenExchange`.
2. The blueprint presents it as a client assertion and asks for an exchange token, with `fmi_path` set to the agent identity's app ID.
3. The agent identity presents the exchange token and asks for the resource, for example `https://ai.gateway.azure.com/.default`.

The claims that matter in the final token (run the console's token exchange case to see your own):

| Claim | Value | Meaning |
|---|---|---|
| `oid`, `sub`, `azp` | the agent identity | Who is calling. Role checks, rate limits and logs see the agent, not the container. |
| `xms_par_app_azp` | the blueprint's app ID | Which blueprint the agent comes from. It was in the gateway's token, but not in the token for the orders agent's own API. |
| `roles` | `Orders.Read`, `Orders.Write`, or absent | App roles granted to this agent identity on the API in `aud`. |
| `idtyp` | `app` | An app-only token: the agent acts as itself, not for a user. |

**Two layers of authorization, both per agent identity:**

| Agent identity | Model alias (Azure role) | `policy-tools` (Azure role) | `orders-tools` (Azure role) | `orders-write-tools` (Azure role) | Orders agent (Entra app role) | Cosmos DB (data-plane role) |
|---|---|---|---|---|---|---|
| `concierge-retail` | Models User | Tools User | | | `Orders.Read`, `Orders.Write` | |
| `concierge-readonly` | Models User | Tools User | | | `Orders.Read` | |
| `concierge-partner` | Models User | Tools User | | | | |
| `concierge-unapproved` | | | | | | |
| `orders-agent` | Models User | | Tools User | Tools User | | |
| *MCP server's managed identity* (not an agent) | | | | | | Data Contributor on `shop/orders` |

Azure roles are granted in [infra.bicep](infra.bicep), because they're on Azure resources. Blueprints, agent identities and app roles are directory objects, created by [agent_id.py](agent_id.py) with Microsoft Graph.

**What the lab showed** (December 2026):

- **Entra issues a token without the role.** `concierge-partner` gets a valid token for the orders agent's API, just with no `roles` claim. The API has to check the role. An agent's mere existence, or being in the same network, authorizes nothing.
- **A new agent identity starts with no access.** `concierge-unapproved` gets tokens, and the gateway refuses every call.
- **AI Gateway accepts agent identity tokens** like any service principal's: the Azure role decides.
- **The Azure CLI sign-in can create blueprints and agent identities** through Graph. Older docs say the CLI token is rejected; it wasn't here, with Global Administrator.
- **Grants take time.** An Azure role took about a minute to reach the gateway, and an app role took under a minute to appear in new tokens.
- **Graph's default response for an agent identity has no `appId`**: ask for it with `$select`.
- One blueprint can be single-instance or multi-instance. This lab uses multi-instance (the GA default), where each agent identity has its own client ID; single-instance mode is in preview.


## The database behind MCP tools

The orders are in Cosmos DB for NoSQL (serverless): database `shop`, container `orders`, partition key `/id`. The agents never connect to it. They call MCP tools through the gateway, and the MCP server is the only thing that talks to the database. Why Cosmos DB and not PostgreSQL, and when to propose this pattern: see [STACK.md](STACK.md).

![Create, update, read and delete, animated: concierge-retail's token carries Orders.Write, so the orders agent, as orders-agent, calls the write tools on orders-write-tools; the gateway forwards each call to the MCP server, which writes Cosmos DB with its managed identity](docs/flow-crud.gif)

```mermaid
sequenceDiagram
    participant C as Concierge<br/>(concierge-retail)
    participant O as Orders agent<br/>(orders-agent)
    participant G as AI Gateway<br/>orders-write-tools
    participant M as MCP server
    participant D as Cosmos DB
    C->>O: A2A "create an order…", token with Orders.Read + Orders.Write
    Note over O: caller has Orders.Write,<br/>so this run gets the write tools
    O->>G: tools/call shop_create_order, orders-agent's token
    Note over G: Tools User on this server?<br/>rate limit per identity
    G->>M: same call, X-Api-Key
    M->>D: create_item, managed identity token
    D-->>M: 201, 7.05 RU
    M-->>O: {order, db: {operation, status, request_units}}
    O-->>C: answer + A2A data part with every tool call
```

**Five checks decide whether a change reaches the database**, made by four components:

| Layer | Checked by | Question | Refusal |
|---|---|---|---|
| Entra app role `Orders.Read` / `Orders.Write` | Orders agent | May this caller ask the orders agent at all, and may it ask for changes? | `403` on the A2A call, or a run without write tools |
| Azure role *Tools User* on `orders-tools` or `orders-write-tools` | AI Gateway | May this agent identity call these tools? | `403` from the gateway |
| `allowList` on each gateway MCP server | AI Gateway | Is the tool published on this server? | The tool isn't listed |
| Rules inside the tool | MCP server | Is this change valid? Status from a fixed list, no deleting a shipped order, ETag on delete | An `error` in the tool result |
| Data-plane role on the container | Cosmos DB | May this identity read or write these items? | `403` from Cosmos DB |

![Refused writes, animated: concierge-readonly asks for a change, and the orders agent runs without the write tools; then orders-agent reads Cosmos DB directly and gets 403, substatus 5302](docs/flow-refused-writes.gif)

**The gateway can't see who asked the orders agent.** It sees `orders-agent`, which holds Tools User on both order servers. If the orders agent always offered every tool, any caller with `Orders.Read` could have it write on their behalf: the *confused deputy* problem. So the orders agent gives a run the write tools only when the caller's token has `Orders.Write` ([`app/orders_agent.py`](app/orders_agent.py), `OrdersAgentExecutor`). The model never sees a tool it may not use. The alternative is to send the caller's identity through to the gateway (on-behalf-of), which [Beyond the demo](STACK.md#beyond-the-demo) discusses.

**The tools enforce the business rules, not the model.** [`app/mcp_server.py`](app/mcp_server.py) takes statuses from a fixed list, uses a partial update (`patch`) so two writers can't overwrite each other, refuses to delete a shipped or delivered order, and deletes with the item's ETag. Queries are parameterized: the model supplies values, never query text. Each result carries a `db` record (operation, status, request units, identity used), which the orders agent passes back in an A2A data part, so the test console can show every database call.

**The sample data** (orders 1001–1003) is written when the MCP server starts and finds the container empty. To start again, delete the container with your control-plane rights, run the first Bicep pass again, and restart the MCP server (or wait until it scales to zero):

```bash
az cosmosdb sql container delete -g rg-ai-gw-demo -a "$(az cosmosdb list -g rg-ai-gw-demo --query '[0].name' -o tsv)" -d shop -n orders --yes
az deployment group create -g rg-ai-gw-demo -n a2a-lab --template-file infra.bicep -p deployApps=false -o none
MCP_APP=$(az containerapp list -g rg-ai-gw-demo --query "[?starts_with(name,'ca-mcp-')].name | [0]" -o tsv)
az containerapp revision restart -g rg-ai-gw-demo -n "$MCP_APP" --revision "$(az containerapp show -g rg-ai-gw-demo -n "$MCP_APP" --query properties.latestRevisionName -o tsv)"
```

This also shows the split between the two planes: as Owner you can delete the container, but you can't read an order in it, because you hold no data-plane role either.

### Experiments

Each one changes one thing. Redeploy with `./deploy.sh` after a code or Bicep change, then rerun the cases in the console.

1. **Remove the orders agent's caller check.**
   *Predict:* can `concierge-readonly` now change an order, and would the gateway notice?
   *Change:* in [`app/orders_agent.py`](app/orders_agent.py), set `mode = "write"` unconditionally.
   *Observe:* the case *A read-only caller can't make the orders agent write* fails, the write appears in the tool table, and the gateway logs show only `orders-agent`.
   *Explain:* the gateway authorizes the agent that calls it, not the one that asked. Any agent that holds write tools for others must check its caller, or pass the caller's identity on. The experiment can't show how on-behalf-of would fix it.

2. **Give the MCP server read-only data rights.**
   *Predict:* which tools still work, and what does the user hear about the rest?
   *Change:* in [`infra.bicep`](infra.bicep), set `cosmosDataContributorId` to `00000000-0000-0000-0000-000000000001` (Cosmos DB Built-in Data Reader) and redeploy.
   *Observe:* reads still work; create, update and delete fail inside the MCP server with a Cosmos DB `403`. Look at what the orders agent reports.
   *Explain:* the database's own role is the last line of defence, even if the gateway and the agents are misconfigured. It also shows that the tools need clearer error results for permission failures.

3. **Let an agent at the database directly.**
   *Predict:* what would you gain, and what would you lose?
   *Change:* grant `orders-agent` *Cosmos DB Built-in Data Reader*: `az cosmosdb sql role assignment create -g rg-ai-gw-demo -a <account> --role-definition-id 00000000-0000-0000-0000-000000000001 --principal-id <orders-agent object id> --scope /dbs/shop/colls/orders`. The object ID is in `.agent-id.json`.
   *Observe:* the case *The orders agent reads Cosmos DB directly* now gets `200` (it never returns the order itself).
   *Explain:* direct access works and is one hop shorter, but those reads skip the gateway's limits and logs, and the tools' rules. Remove the grant afterwards: `az cosmosdb sql role assignment delete`.

## AI Gateway, API Management or a direct call?

Choose by the kind of traffic, not by product. Most agent solutions use more than one.

| Traffic | Use | Because | Use something else when |
|---|---|---|---|
| App or agent to a model | **AI Gateway** | Aliases decouple apps from deployments. Each caller gets its own Entra role and token, cost and request limits. The gateway holds the provider credentials. | You need routes it doesn't publish (it serves chat completions, responses, embeddings and messages), translation between API formats, semantic caching or custom policy logic: use **API Management**. |
| Agent to MCP tools | **AI Gateway** | It publishes remote MCP servers, OpenAPI APIs and connectors as gateway MCP servers, each with its own allowList and role. | You need policies on single tools or request transformation: use **API Management**. |
| Agent to agent, inside one workload | **Direct call, with Entra auth** | AI Gateway has no A2A support yet. When one team owns both agents, a gateway hop adds latency but little control. | Other teams start calling the agent. |
| An agent offered to other teams or partners | **API Management**, as an *A2A agent API* | Subscriptions and products, policies, an agent card rewritten to the gateway's host, and traces with `gen_ai.agent.*` attributes. JSON-RPC only, and not in the Consumption tier. | AI Gateway adds A2A. Microsoft says agent APIs "stay on API Management for now". |
| An agent hosted in Foundry Agent Service | **Foundry's own A2A endpoint** | Foundry checks the caller's Entra role itself. A2A v1.0 is JSON-RPC only there. | You want the same products and policies as your other APIs: put API Management in front. |
| Business REST APIs | **API Management** | Full API lifecycle: products, developer portal, versions and transformation. | |

```mermaid
flowchart TD
    q{"What is the call?"}
    q -- "model inference" --> fit{"Built-in routes and<br/>policies enough?"}
    fit -- "yes" --> aigw["AI Gateway"]
    fit -- "no: format translation,<br/>caching, custom policies" --> apim["API Management"]
    q -- "MCP tools" --> aigw
    q -- "agent to agent" --> who{"Who calls the agent?"}
    who -- "the same team" --> direct["Direct call<br/>+ Entra auth"]
    who -- "other teams or partners" --> a2a["API Management<br/>A2A agent API"]
    q -- "business API" --> apim
```

**Rules of thumb:**

- **One app calling one model doesn't need a gateway yet.** A gateway pays off when several teams, models or agents share the same rules.
- **Use both products side by side.** AI traffic goes through AI Gateway, and APIs and published agents go through API Management. Microsoft positions them as complementary, and AI Gateway gets new AI features first.
- **A direct call still needs identity.** Internal ingress is a network boundary, not authentication. The orders agent checks each caller's Entra token and app role itself, and the test console shows a call without a token getting `401`.
- **Every gateway is a critical dependency.** If it's down, so is every agent behind it. Plan for that.

Sources: [AI Gateway and API Management](https://learn.microsoft.com/azure/ai-gateway/compare-api-management-service), [workload constraints when moving to AI Gateway](https://learn.microsoft.com/azure/ai-gateway/migrate-api-management#workload-specific-considerations), [A2A agent API in API Management](https://learn.microsoft.com/azure/api-management/agent-to-agent-api) and [incoming A2A on a Foundry agent](https://learn.microsoft.com/azure/foundry/agents/how-to/enable-agent-to-agent-endpoint).

## Decisions

| # | Decision | Why | For production |
|---|---|---|---|
| 1 | **Model calls go through AI Gateway**, with each agent identity's token. Each agent identity has *AI Gateway Models User* on the alias only. | No keys in apps. The gateway sees which agent called and can limit each one. | Same. Add per-agent token or cost budgets. |
| 2 | **MCP calls go through AI Gateway.** One backend is published as two gateway MCP servers, each with its own `allowList`. Each agent identity has *AI Gateway Tools User* on one server only. | Least privilege per tool, not per server, with no change to the MCP server. Per-identity rate limits and central logs come with it. | Same. Add tool threat protection and Agent 365 governance, both in preview. |
| 3 | **A2A doesn't go through AI Gateway.** The orders agent has internal ingress, and the concierge calls it directly. | AI Gateway governs models and MCP, not A2A. A2A governance exists only in API Management (*A2A agent API*). Inside one workload, a gateway hop adds latency and cost but little control. | Put agents behind API Management when other teams consume them. |
| 4 | **The gateway signs in to the MCP server with a shared key** in a header that agents don't have. Calling the MCP server directly returns `401`. `deploy.sh` keeps the key, and `ROTATE_MCP_KEY=1` replaces it. | It's GA and simple, and it makes the gateway the only caller. | Use a managed identity or on-behalf-of auth with an Entra app, and internal ingress once gateway private networking is GA. |
| 5 | **The MCP server has external ingress.** | The managed gateway runs outside the Container Apps environment. | Use private networking, in preview today. |
| 6 | **A2A uses protocol v1.0, JSON-RPC, without streaming**, through the official `a2a-sdk`. Tasks are kept in memory. | v1.0 is the GA spec, and JSON-RPC is what API Management and Foundry support. | Use a durable task store. Tasks are lost on restart today. |
| 7 | **The cheapest compute:** Consumption profile, 0.25 vCPU, scale to zero, one image with four entry points, ACR Basic. | It costs close to nothing when idle. | Separate images and pipelines, and `minReplicas: 1` to avoid cold starts. |
| 8 | **Both agents send OpenTelemetry to Application Insights**, including agent runs, model and MCP calls and A2A requests. The trace context crosses the A2A hop. | One trace per user question, across both agents. | Also connect the gateway's telemetry (see AI Gateway lab 13). |
| 9 | **Each agent acts as an Entra agent identity.** The managed identity is only the blueprint's credential and holds no gateway role. The orders agent requires a token for its API with the `Orders.Read` app role, and checks it in code with PyJWT. | Rights, limits and logs per agent, with a sponsor, instead of per container. One container can run several agents with different rights. | Validate tokens with a maintained library such as the [Entra SDK for Agent ID](https://learn.microsoft.com/entra/msidweb/agent-id-sdk/overview) sidecar. Set *assignment required* on the API so Entra refuses tokens to unassigned callers. Add Conditional Access for agents. |
| 10 | **Agents reach the database only through gateway MCP tools.** The MCP server's managed identity holds *Cosmos DB Built-in Data Contributor* on the `orders` container; no agent holds any data role. Local auth (keys) is off. | One choke point for every data access: the gateway authenticates, limits and logs each call, and the tools hold the rules. Agents can't run arbitrary queries. | Same. Add private endpoints and turn off public network access on Cosmos DB. Use a custom data role without delete if nobody needs it. |
| 11 | **Reads and writes are separate gateway MCP servers** (`orders-tools`, `orders-write-tools`), and the orders agent offers write tools only to callers with `Orders.Write`. | Changing data is its own grant at every layer: gateway role, app role, tool. | Pass the caller's identity through (on-behalf-of), so the gateway and the database log who really asked. |
| 12 | **Cosmos DB for NoSQL, serverless**, partition key `/id`. | Fastest to provision here (about 1.5 minutes for the account), nothing to pay when idle, and data-plane RBAC can be granted in Bicep. See [STACK.md](STACK.md). | Pick the partition key from the real access pattern, and provisioned or autoscale throughput for steady load. |

**Stack:** Python 3.13, [Pydantic AI](https://ai.pydantic.dev) for the agents, [`a2a-sdk`](https://github.com/a2aproject/a2a-python) for A2A, the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) for the server, [`azure-cosmos`](https://learn.microsoft.com/azure/cosmos-db/nosql/sdk-python) for the database. Infrastructure is in [infra.bicep](infra.bicep).

## Deploy

You need the gateway from the [main guide](../README.md#try-it), the Azure CLI, [uv](https://docs.astral.sh/uv/), the Owner role on the resource group, and one of the Entra roles Agent ID Developer, Application Administrator or Global Administrator.

```bash
./deploy.sh
```

The script raises the model limits to 30 requests a minute and 200,000 tokens a day, so that one multi-agent question fits. It creates the Agent ID objects (`agent_id.py`, safe to run again), builds the image in the registry and deploys everything. Role assignments can take a few minutes to apply.

**Two kinds of 403 from the gateway.** A missing Azure role returns *"Access denied… Ask an administrator to grant the required Azure role."* A bare `{"statusCode": 403, "message": "Forbidden"}` means something else refused the call, such as an IP filter policy on the gateway. The agents call from the Container Apps environment's outbound IP, not from your laptop, so a call that works from your machine can still fail from the apps.

**A `504` after an idle period.** The MCP server scales to zero, and waking it takes about 20 seconds (scheduling, image pull, startup). The gateway waits about 15 seconds for a backend, then returns `504`. The agents retry the calls that change nothing (`initialize`, `tools/list`) up to three times, 5 seconds apart, and never retry a tool call, so a create can't run twice ([`app/common.py`](app/common.py), `RetryWhileBackendWakes`). If it still fails, the concierge answers `504` with that explanation, not a `500`. For production, set `minReplicas: 1` on the MCP server: a gateway outside the environment shouldn't have to wait for a cold start.

## Try it

Open the **test console** at the URL in the `consoleUrl` output. Select a case to see its path on the architecture diagram, step by step, with each kind of traffic in its own color. Then run it, or select **Run all cases**. Each case calls the deployed services from inside the environment and shows the expected result, the actual result and the response:

| Case | Expected |
|---|---|
| Policy question: the concierge answers with its own tools | `200`, no A2A call |
| Order question: the concierge asks the orders agent over A2A | `200`, `TASK_STATE_COMPLETED` |
| The orders agent's card, from inside the environment | `200`, with an Entra bearer security scheme |
| Inside the token exchange of `concierge-retail` | 3 tokens, final `roles: Orders.Read` |
| `concierge-partner` asks about an order | `200`, the A2A call gets `403` |
| `concierge-unapproved` asks anything | `403` from the gateway |
| An A2A message without a token | `401` |
| An A2A message with the console's valid Entra token, but no role | `403` |
| `policy-tools` lists its tools | only the 2 allowed tools |
| `orders-tools` without the role | `403` |
| 25 tool calls at once, limit 20 a minute | some `429` |
| The MCP server directly, without a key or with a wrong one | `401` |
| The model without *Models User* on the alias | `403` |
| Create, update, read and delete an order as `concierge-retail` | `200`, create, update and delete tools called, none failed |
| `concierge-readonly` asks to change an order | A2A completes, the run had `orders-tools` only, no write calls |
| The orders agent reads Cosmos DB directly with its own token | `403` from Cosmos DB |
| `orders-write-tools` without the role | `403` |

The console has its own managed identity, with the concierge's MCP rights (`policy-tools` only) and no model rights. That's how it shows both allowed and denied calls. It is a plain workload, not an agent. It also has a box for asking the concierge anything, as any of its agent identities, with buttons for a read, a create, an update and a delete. The diagram then shows the path that answer really took, built from what the agents report: the concierge's model and tool calls, its A2A hops, and the orders agent's tool calls with the database operation, status and request units of each. A table under the answer lists the same tool calls. After a database case runs, the diagram replays its real path the same way.

The console has no sign-in, and anyone with its URL can spend model tokens, within the gateway's limits. The concierge's token exchange endpoint returns claims, never tokens, but it is public too.

To check the same cases from your laptop:

```bash
out() { az deployment group show -g rg-ai-gw-demo -n a2a-lab --query "properties.outputs.$1.value" -o tsv; }
CONCIERGE=$(out conciergeUrl)

# Policy question: the concierge uses its own MCP tools, no A2A call
curl -s "$CONCIERGE/api/chat" -H "Content-Type: application/json" -d '{"message": "How much is express shipping to Germany?"}'

# Order question: the concierge delegates to the orders agent over A2A (see a2a_calls in the response)
curl -s "$CONCIERGE/api/chat" -H "Content-Type: application/json" -d '{"message": "Where is order 1001, and can I still return it?"}'
```

The first call after an idle period is slow, because the apps scale up from zero.

**See the boundaries hold:**

| Try | Expected |
|---|---|
| Call the MCP server directly: `curl -i -X POST "$(out mcpDirectUrl)"` | `401`: only the gateway has the backend key |
| Call the orders agent from your laptop: `curl -i "$(out ordersInternalUrl)/.well-known/agent-card.json"` | `404`: the environment's edge doesn't route outside traffic to an internal app |
| List tools on each gateway MCP server (see below) | `orders-tools` shows only the read tools, `orders-write-tools` only the write tools, `policy-tools` only policy tools |
| Read an order in Cosmos DB with your own sign-in (below) | `403`: Owner on the resource group is a control-plane role, and data needs a data-plane role |

```bash
TOKEN=$(az account get-access-token --scope https://ai.gateway.azure.com/.default --query accessToken -o tsv)
curl -s "$(out ordersToolsEndpoint)" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" -H "MCP-Protocol-Version: 2025-06-18" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

```bash
# You own the account, but can't read its data: Cosmos DB checks data-plane roles, and keys are off.
COSMOS=$(out cosmosEndpoint)
TOKEN=$(az account get-access-token --resource "${COSMOS%:443/}" --query accessToken -o tsv)
curl -s "${COSMOS}dbs/shop/colls/orders/docs/1001" -H "Authorization: $(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote("type=aad&ver=1.0&sig="+sys.argv[1],safe=""))' "$TOKEN")" \
  -H "x-ms-version: 2018-12-31" -H "x-ms-date: $(LC_ALL=C date -u '+%a, %d %b %Y %H:%M:%S GMT')" -H 'x-ms-documentdb-partitionkey: ["1001"]'
```

To run an agent on your laptop, the deployment gives you *AI Gateway User*, so your Azure CLI sign-in works in place of an agent identity. Without `AGENT_IDENTITIES` the agents use it, and without `ORDERS_API_AUDIENCE` the orders agent doesn't check tokens:

```bash
export AI_GATEWAY_URL=$(az deployment group show -g rg-ai-gw-demo -n main --query properties.outputs.gatewayUrl.value -o tsv)
uv run uvicorn app.concierge_agent:app --port 8000   # its A2A calls need a local orders agent on port 8002
```

## Cost and clean up

When idle, the apps scale to zero, and the monthly Container Apps free grant covers light use. Cosmos DB serverless bills per request unit and per GB stored: the lab's few orders and a few hundred tool calls cost cents. What remains is ACR Basic (about $5 a month), Log Analytics ingestion (capped at 1 GB a day), model tokens and the gateway itself (see the [main guide](../README.md#before-you-commit)).

```bash
az group delete --name rg-ai-gw-demo
```

The Agent ID objects are in Entra, not in the resource group. Delete the agent identities first, then the blueprints:

```bash
for name in concierge-retail concierge-readonly concierge-partner concierge-unapproved orders-agent; do
  id=$(az rest --url "https://graph.microsoft.com/v1.0/servicePrincipals/microsoft.graph.agentIdentity?\$filter=displayName eq '$name'&\$select=id" --query "value[0].id" -o tsv)
  [ -n "$id" ] && az rest --method delete --url "https://graph.microsoft.com/v1.0/servicePrincipals/$id"
done
for name in "a2a-lab concierge" "a2a-lab orders"; do
  id=$(az rest --url "https://graph.microsoft.com/v1.0/applications?\$filter=displayName eq '$name'&\$select=id" --query "value[0].id" -o tsv)
  [ -n "$id" ] && az rest --method delete --url "https://graph.microsoft.com/v1.0/applications/$id"
done
```
