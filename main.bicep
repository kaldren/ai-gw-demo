// Azure AI Gateway in front of one Microsoft Foundry model, at the lowest cost.
// Based on Microsoft's quickstart: https://github.com/Azure/aigateway/tree/main/labs/quickstart
//
// BCP081 is disabled on the gateway resources because Bicep has no types for them yet.

@description('Must support both AI Gateway and the model.')
param location string = 'swedencentral'

param modelName string = 'gpt-5-mini'
param modelVersion string = '2025-08-07'

@description('Model capacity, in thousands of tokens per minute. This is a limit, not a reserved cost.')
param modelCapacity int = 10

@description('Requests per minute, shared by all callers. Low on purpose, so the limit is easy to see.')
@minValue(1)
param requestsPerMinute int = 5

@description('Tokens per day, shared by all callers. Keeps model cost and monthly requests low.')
@minValue(1)
param tokensPerDay int = 20000

var suffix = take(uniqueString(resourceGroup().id), 6)
var foundryName = 'aigwdemo${suffix}'
var foundryUserRoleId = '53ca6127-db72-4b80-b1b0-d745d6d5456d'

// ---------- The model ----------

resource foundry 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: foundryName
  location: location
  kind: 'AIServices'
  sku: { name: 'S0' } // pay per token, no fixed fee
  properties: {
    customSubDomainName: foundryName
    disableLocalAuth: true // no API keys: callers need an Entra identity
    publicNetworkAccess: 'Enabled'
  }
}

resource deployment 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: foundry
  name: modelName
  sku: {
    name: 'GlobalStandard'
    capacity: modelCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: modelName
      version: modelVersion
    }
  }
}

// ---------- The gateway ----------

#disable-next-line BCP081
resource gateway 'Microsoft.ApiManagement/aigateways@2026-11-01' = {
  name: 'aigw-${suffix}'
  location: location
  sku: { name: 'Standard' }
  identity: { type: 'SystemAssigned' }
  properties: {}
}

// Azure creates the default workspace together with the gateway.
#disable-next-line BCP081
resource workspace 'Microsoft.ApiManagement/aigateways/workspaces@2026-11-01' existing = {
  parent: gateway
  name: 'default'
}

// Lets the gateway call the model with its own identity (Foundry User role).
resource gatewayCanCallFoundry 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: foundry
  name: guid(foundry.id, gateway.id, foundryUserRoleId)
  properties: {
    principalId: gateway.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', foundryUserRoleId)
  }
}

// Provider: where the models live, and how the gateway signs in.
#disable-next-line BCP081
resource provider 'Microsoft.ApiManagement/aigateways/workspaces/modelProviders@2026-11-01' = {
  parent: workspace
  name: 'foundry'
  properties: {
    modelProviderType: 'Foundry'
    displayName: 'Foundry'
    foundry: {
      endpoint: { url: 'https://${foundryName}.cognitiveservices.azure.com/' }
      resourceIds: [foundry.id]
    }
    authentication: {
      managedIdentity: { resource: 'https://cognitiveservices.azure.com/' }
    }
  }
  dependsOn: [gatewayCanCallFoundry]
}

// Model: one deployment at that provider, plus the rules for using it.
#disable-next-line BCP081
resource model 'Microsoft.ApiManagement/aigateways/workspaces/modelProviders/models@2026-11-01' = {
  parent: provider
  name: modelName
  properties: {
    displayName: modelName
    supportedEndpoints: [
      '/openai/v1/chat/completions'
      '/openai/v1/responses'
    ]
    deployment: {
      resourceId: deployment.id
      modelName: modelName
      modelVersion: modelVersion
    }
    // An empty counterKey means one counter shared by all callers.
    policies: [
      {
        type: 'requestRateLimit' // the period can be 5 minutes at most
        scope: 'resource'
        count: requestsPerMinute
        period: 'minute'
        counterKey: []
      }
      {
        type: 'tokenLimit'
        scope: 'resource'
        count: tokensPerDay
        period: 'day'
        counterKey: []
      }
    ]
  }
}

// Alias: the name apps send in the "model" field.
#disable-next-line BCP081
resource alias 'Microsoft.ApiManagement/aigateways/workspaces/aliases@2026-11-01' = {
  parent: workspace
  name: modelName
  properties: {
    aliasName: modelName
    backendModels: [
      { resourceId: model.id }
    ]
  }
}

// Key for the demo app. Its value is never an output; the README shows how to read it.
#disable-next-line BCP081
resource apiKey 'Microsoft.ApiManagement/aigateways/apiKeys@2026-11-01' = {
  parent: gateway
  name: 'demo-app'
  properties: {
    displayName: 'demo-app'
  }
}

output gatewayUrl string = 'https://${gateway.properties.frontend.defaultHostname}'
output modelAlias string = alias.name
output apiKeyId string = apiKey.id
