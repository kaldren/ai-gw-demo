# ai-gw-demo

A demo repo for testing the new [Azure AI Gateway](https://techcommunity.microsoft.com/blog/integrationsonazureblog/azure-ai-gateway-is-now-generally-available-ship-faster-stay-in-control/4572644).

An AI gateway sits between your apps and your AI models. Apps call the gateway, never the model directly, so access, limits and routing are managed in one place.

> For experimentation only, not production use.

## How it works

```mermaid
flowchart LR
    app["Your app"]
    subgraph gw["Azure AI Gateway"]
        key["1. Check the API key"] --> limit["2. Check the daily limit"] --> route["3. Find the model behind the alias"]
    end
    model["gpt-5-mini in Microsoft Foundry"]

    app -- "gateway key + model alias" --> key
    route -- "managed identity" --> model
```

- **The app never holds a model key.** It has a gateway key, which you can revoke without touching the model. The gateway signs in to the model with its own managed identity.
- **The app asks for an alias, not a deployment.** You can point the alias at another model without changing the app.
- **Limits live in the gateway.** Over the limit, the app gets a `429` and the model isn't called.

## Cost

| What | Price |
|---|---|
| Gateway, up to 10,000 requests a month | Free |
| Gateway, above 10,000 requests a month | **$500 a month**, billed from January 1, 2027 |
| `gpt-5-mini` | $0.25 per 1M input tokens, $2 per 1M output tokens |

Prices as of December 2026. The template allows 300 requests a day (at most 9,300 a month) to stay in the free tier. Keep that in mind before raising `requestsPerDay` or adding more models, because the limit applies to this one model, not the whole gateway.

## Deploy

You need the Azure CLI and the Owner role on the subscription (the template creates a role assignment).

```bash
az provider register --namespace Microsoft.ApiManagement --wait
az group create --name rg-ai-gw-demo --location swedencentral
az deployment group create --resource-group rg-ai-gw-demo --name main --template-file main.bicep
```

## Try it

```bash
output() { az deployment group show -g rg-ai-gw-demo -n main --query "properties.outputs.$1.value" -o tsv; }

URL=$(output gatewayUrl)
KEY=$(az rest --method post --url "$(output apiKeyId)/listSecrets?api-version=2026-11-01" --query primaryKey -o tsv)

curl "$URL/default/models/openai/v1/chat/completions" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "gpt-5-mini", "messages": [{"role": "user", "content": "What does an AI gateway do?"}]}'
```

If you get a `401`, `403` or `404` right after deploying, wait a minute and try again.

To see the limit work, redeploy with `--parameters requestsPerDay=2` and call it three times.

## Clean up

```bash
az group delete --name rg-ai-gw-demo
```
