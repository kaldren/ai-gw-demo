# Azure AI Gateway: a short guide for solution architects

Learn what Azure AI Gateway does, when to use it and what it costs. Then deploy a small one with a single [Bicep file](main.bicep) and try it yourself.

> This is a learning demo, not a production template. Facts and prices were checked in December 2026.

## The problem it solves

Without a gateway, every app connects to every model on its own. Keys get copied around, nobody knows who spent the tokens, and changing a model means changing code.

Azure AI Gateway puts one managed endpoint in front of your models and your agents' tools (MCP servers). It decides who gets in, how much they can use, and which model answers. It became generally available in November 2026 as its own product, separate from API Management.

## How it works

```mermaid
flowchart LR
    app["Your app or agent"]
    subgraph gw["Azure AI Gateway"]
        auth["1. Who is calling?"] --> policy["2. Is it allowed?"] --> route["3. Which model answers?"]
    end
    model["gpt-5-mini in Microsoft Foundry"]

    app -- "gateway key + alias" --> auth
    route -- "managed identity" --> model
```

1. **Who is calling?** The app sends a gateway key or a Microsoft Entra token. If it's invalid, the app gets a `401`.
2. **Is it allowed?** Policies check limits, budgets and content. A blocked request never reaches the model, so it uses no model tokens.
3. **Which model answers?** The app asks for an alias, such as `gpt-5-mini`, and the gateway picks the real model behind it.

Two design ideas matter most:

- **Two separate identities.** The app signs in to the gateway, and the gateway signs in to the model. The app never holds a model key.
- **Aliases separate apps from models.** You can move an alias to a newer or cheaper model, or add a fallback, without changing the app.

## The building blocks

Each one is a resource in [main.bicep](main.bicep), except policies, which are set on the model.

| Block | What it is | In this demo |
|---|---|---|
| Gateway | The endpoint your apps call | One gateway with a managed identity |
| Model provider | Where models live, and how the gateway signs in | Microsoft Foundry |
| Model | One deployment at that provider | `gpt-5-mini` |
| Alias | The name apps use | `gpt-5-mini` |
| Policy | A rule that can block a request | 5 requests a minute, 20,000 tokens a day |
| API key | Identifies the calling app | `demo-app` |

Providers can also be OpenAI, Anthropic, Amazon Bedrock, Google Vertex AI or any OpenAI-compatible endpoint.

## What you can control

| Policy | Use it to | When it blocks |
|---|---|---|
| Token limit | Stop one app from using all the model's capacity | `429`, or `403` for a daily limit |
| Request limit | Stop bursts of calls (the period is 5 minutes at most) | `429` |
| Cost limit | Enforce a budget in dollars, based on estimated spend | `403` |
| Content safety | Screen for harmful content | `400` |
| IP filter | Allow or deny networks | `403` |

You can set a policy for the whole gateway or for a single model, alias or MCP server. Calls can also be traced with OpenTelemetry, for example to Application Insights.

## AI Gateway or API Management?

| Choose | When |
|---|---|
| **AI Gateway** | You only need to govern models and MCP tools, and built-in policies are enough |
| **API Management** | You need custom policy logic, request transformation, semantic caching or full API lifecycle management |
| **Both** | Business APIs stay in API Management, and AI traffic goes through AI Gateway |
| **API Management for A2A** | You publish agents to other teams. AI Gateway has no A2A support yet, so A2A agent APIs stay in API Management. |

For agent solutions, the [lab's guide](a2a-lab/README.md#ai-gateway-api-management-or-a-direct-call) compares the options for each kind of traffic: models, MCP tools and agent-to-agent calls.

If one app calls one model, you may not need a gateway yet. It pays off when several teams, models or agents share the same rules.

## Before you commit

- **The price jumps.** The first 10,000 requests a month are free. Above that, a gateway costs **$500 a month**, which includes 10 million requests. Each extra million costs $20. Paid billing starts on January 1, 2027.
- **Model usage is billed separately.** `gpt-5-mini` costs $0.25 per 1M input tokens and $2 per 1M output tokens.
- **Private networking is in preview.** This covers Private Link for incoming calls and virtual network access to private models.
- **It doesn't translate between API formats.** An app using the OpenAI format needs a model that supports it.
- **It's another critical dependency.** If the gateway is down, so is every app behind it. Plan for that, and check region support early.

## Try it

You need the Azure CLI, and permission to create resources and role assignments (for example, Owner).

**1. Deploy**

```bash
az provider register --namespace Microsoft.ApiManagement --wait
az group create --name rg-ai-gw-demo --location swedencentral
az deployment group create --resource-group rg-ai-gw-demo --name main --template-file main.bicep
```

**2. Call the model through the gateway**

```bash
output() { az deployment group show -g rg-ai-gw-demo -n main --query "properties.outputs.$1.value" -o tsv; }

URL=$(output gatewayUrl)
KEY=$(az rest --method post --url "$(output apiKeyId)/listSecrets?api-version=2026-11-01" --query primaryKey -o tsv)

curl -i "$URL/default/models/openai/v1/chat/completions" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "gpt-5-mini", "messages": [{"role": "user", "content": "What does an AI gateway do? Answer in one sentence."}]}'
```

If this fails right after deploying, wait a minute for the permissions to take effect and try again.

**3. See the gateway at work**

- **Access:** replace `$KEY` with `wrong` in the call above. You get a `401`.
- **Limits:** make 10 quick calls. After the first few, `200` turns into `429`. The cut-off isn't exact, so a few more than 5 may get through.

```bash
for i in {1..10}; do
  curl -s -o /dev/null -w "%{http_code}\n" "$URL/default/models/openai/v1/chat/completions" \
    -H "Authorization: Bearer $KEY" \
    -H "Content-Type: application/json" \
    -d '{"model": "gpt-5-mini", "messages": [{"role": "user", "content": "Say hi"}]}'
done
```

**4. Clean up**

```bash
az group delete --name rg-ai-gw-demo
```

The daily token limit keeps model cost to a few cents a day and makes it unlikely that you pass the 10,000 free requests. It isn't a hard cap on requests, and it covers only this one model, so delete the demo when you're done.

## Next: agents, A2A and MCP

[a2a-lab](a2a-lab/README.md) adds two agents, an MCP server and a Cosmos DB database on Container Apps. It shows which agent traffic goes through the gateway and which doesn't, and how agents change data only through gateway MCP tools.

## Learn more

- [Azure AI Gateway overview](https://learn.microsoft.com/en-us/azure/api-management/ai-gateway-overview) (Microsoft Learn)
- [Launch post with pricing and regions](https://techcommunity.microsoft.com/blog/integrationsonazureblog/azure-ai-gateway-is-now-generally-available-ship-faster-stay-in-control/4572644)
- [Hands-on labs](https://azure.github.io/aigateway/labs/00-how-ai-gateway-works/), from failover to MCP tools. This demo's template is based on the quickstart.
