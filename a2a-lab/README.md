# Lab: agents talking A2A and MCP, governed by Azure AI Gateway

Two agents and one MCP server on Azure Container Apps, using the gateway from the [main guide](../README.md). The lab answers one design question: **which agent traffic should go through AI Gateway?**

> A proof of concept, built cheaply on purpose. Each decision below names what to change for production. Network controls such as firewalls are out of scope.

## Architecture

```mermaid
flowchart LR
    user(["User"]) -- "HTTPS" --> concierge

    subgraph cae["Container Apps environment (Consumption)"]
        concierge["Concierge agent<br/>external ingress"]
        orders["Orders agent<br/>internal ingress"]
        mcp["Shop MCP server"]
        console["Test console<br/>external ingress"]
    end

    subgraph gw["Azure AI Gateway"]
        alias["Model alias<br/>gpt-5-mini"]
        policyTools["MCP: policy-tools"]
        ordersTools["MCP: orders-tools"]
    end

    concierge -- "A2A v1.0, JSON-RPC<br/>(not through the gateway)" --> orders
    concierge -- "Entra token" --> alias
    orders -- "Entra token" --> alias
    concierge -- "Entra token" --> policyTools
    orders -- "Entra token" --> ordersTools
    policyTools & ordersTools -- "backend key" --> mcp
    alias -- "managed identity" --> model[("Foundry<br/>gpt-5-mini")]
    tester(["You"]) -. "browser" .-> console
    console -. "runs each case" .-> concierge
```

**How a question flows:** a user asks the concierge *"Where is order 1001, and can I still return it?"* The concierge reads the return policy through `policy-tools`. It can't see orders, so it asks the orders agent over A2A. The orders agent calls `shop_get_order` through `orders-tools` and answers. Every model call and tool call passes the gateway, where it is authenticated, limited and logged. The agent-to-agent call doesn't.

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
- **A direct call still needs identity.** Internal ingress is a network boundary, not authentication. The test console shows that any app in the environment can call the orders agent.
- **Every gateway is a critical dependency.** If it's down, so is every agent behind it. Plan for that.

Sources: [AI Gateway and API Management](https://learn.microsoft.com/azure/ai-gateway/compare-api-management-service), [workload constraints when moving to AI Gateway](https://learn.microsoft.com/azure/ai-gateway/migrate-api-management#workload-specific-considerations), [A2A agent API in API Management](https://learn.microsoft.com/azure/api-management/agent-to-agent-api) and [incoming A2A on a Foundry agent](https://learn.microsoft.com/azure/foundry/agents/how-to/enable-agent-to-agent-endpoint).

## Decisions

| # | Decision | Why | For production |
|---|---|---|---|
| 1 | **Model calls go through AI Gateway**, with each agent's managed identity. Each agent has *AI Gateway Models User* on the alias only. | No keys in apps. The gateway sees who called and can limit each caller. | Same. Add per-agent token or cost budgets. |
| 2 | **MCP calls go through AI Gateway.** One backend is published as two gateway MCP servers, each with its own `allowList`. Each agent has *AI Gateway Tools User* on one server only. | Least privilege per tool, not per server, with no change to the MCP server. Per-identity rate limits and central logs come with it. | Same. Add tool threat protection and Agent 365 governance, both in preview. |
| 3 | **A2A doesn't go through AI Gateway.** The orders agent has internal ingress, and the concierge calls it directly. | AI Gateway governs models and MCP, not A2A. A2A governance exists only in API Management (*A2A agent API*). Inside one workload, a gateway hop adds latency and cost but little control. | Add Entra auth between agents (Container Apps built-in auth). Put agents behind API Management when other teams consume them. |
| 4 | **The gateway signs in to the MCP server with a shared key** in a header that agents don't have. Calling the MCP server directly returns `401`. `deploy.sh` keeps the key, and `ROTATE_MCP_KEY=1` replaces it. | It's GA and simple, and it makes the gateway the only caller. | Use a managed identity or on-behalf-of auth with an Entra app, and internal ingress once gateway private networking is GA. |
| 5 | **The MCP server has external ingress.** | The managed gateway runs outside the Container Apps environment. | Use private networking, in preview today. |
| 6 | **A2A uses protocol v1.0, JSON-RPC, without streaming**, through the official `a2a-sdk`. Tasks are kept in memory. | v1.0 is the GA spec, and JSON-RPC is what API Management and Foundry support. | Use a durable task store. Tasks are lost on restart today. |
| 7 | **The cheapest compute:** Consumption profile, 0.25 vCPU, scale to zero, one image with four entry points, ACR Basic. | It costs close to nothing when idle. | Separate images and pipelines, and `minReplicas: 1` to avoid cold starts. |
| 8 | **Both agents send OpenTelemetry to Application Insights**, including agent runs, model and MCP calls and A2A requests. The trace context crosses the A2A hop. | One trace per user question, across both agents. | Also connect the gateway's telemetry (see AI Gateway lab 13). |

**Stack:** Python 3.13, [Pydantic AI](https://ai.pydantic.dev) for the agents, [`a2a-sdk`](https://github.com/a2aproject/a2a-python) for A2A, the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) for the server. Infrastructure is in [infra.bicep](infra.bicep).

## Deploy

You need the gateway from the [main guide](../README.md#try-it), the Azure CLI, and the Owner role on the resource group.

```bash
./deploy.sh
```

The script raises the model limits to 30 requests a minute and 200,000 tokens a day, so that one multi-agent question fits. It builds the image in the registry and deploys everything. Role assignments can take a few minutes to apply.

## Try it

Open the **test console** at the URL in the `consoleUrl` output. Select a case to see its path on the architecture diagram, step by step, with each kind of traffic in its own color. Then run it, or select **Run all cases**. Each case calls the deployed services from inside the environment and shows the expected result, the actual result and the response:

| Case | Expected |
|---|---|
| Policy question: the concierge answers with its own tools | `200`, no A2A call |
| Order question: the concierge asks the orders agent over A2A | `200`, `TASK_STATE_COMPLETED` |
| The orders agent's card, from inside the environment | `200` |
| `policy-tools` lists its tools | only the 2 allowed tools |
| `orders-tools` without the role | `403` |
| 25 tool calls at once, limit 20 a minute | some `429` |
| The MCP server directly, without a key or with a wrong one | `401` |
| The model without *Models User* on the alias | `403` |

The console has its own managed identity, with the concierge's MCP rights (`policy-tools` only) and no model rights. That's how it shows both allowed and denied calls. It also has a box for asking the concierge anything. The diagram then shows the path that answer really took, built from the model calls, tool calls and A2A hops that the concierge reports.

The console can read the orders agent's card, and so could any app in the environment. **Internal ingress is a network boundary, not authentication:** decision 3 is why production needs Entra auth between agents. The console has no sign-in either, and anyone with its URL can spend model tokens, within the gateway's limits.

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
| List tools on each gateway MCP server (see below) | `orders-tools` shows only order tools, `policy-tools` only policy tools |

```bash
TOKEN=$(az account get-access-token --scope https://ai.gateway.azure.com/.default --query accessToken -o tsv)
curl -s "$(out ordersToolsEndpoint)" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" -H "MCP-Protocol-Version: 2025-06-18" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

To run an agent on your laptop, the deployment gives you *AI Gateway User*, so your Azure CLI sign-in works in place of a managed identity:

```bash
export AI_GATEWAY_URL=$(az deployment group show -g rg-ai-gw-demo -n main --query properties.outputs.gatewayUrl.value -o tsv)
uv run uvicorn app.concierge_agent:app --port 8000   # its A2A calls need a local orders agent on port 8002
```

## Cost and clean up

When idle, the apps scale to zero, and the monthly Container Apps free grant covers light use. What remains is ACR Basic (about $5 a month), Log Analytics ingestion (capped at 1 GB a day), model tokens and the gateway itself (see the [main guide](../README.md#before-you-commit)).

```bash
az group delete --name rg-ai-gw-demo
```
