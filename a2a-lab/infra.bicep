// Two agents and one MCP server on Azure Container Apps, wired to the AI Gateway that ../main.bicep deploys.
// Deploy it with deploy.sh: a first pass (deployApps=false) creates the registry and identities, the image is
// built, then a second pass (deployApps=true) creates the apps, the gateway's MCP servers and the role grants.
//
// BCP081 is disabled on the gateway resources because Bicep has no types for them yet.

param location string = resourceGroup().location

@description('The gateway from ../main.bicep. Its name uses the same suffix.')
param gatewayName string = 'aigw-${take(uniqueString(resourceGroup().id), 6)}'

@description('The model alias that the agents call.')
param modelAlias string = 'gpt-5-mini'

@description('False on the first pass, before the image exists.')
param deployApps bool = false

param imageTag string = 'latest'

@description('Optional: your Entra object ID, to run the agents on your laptop with your Azure CLI sign-in.')
param developerPrincipalId string = ''

@description('Shared key that only the gateway sends to the MCP server. deploy.sh keeps the current one; a new one is generated if it is not passed.')
@secure()
param mcpBackendKey string = newGuid()

@description('MCP tool calls per minute for each caller identity.')
param toolCallsPerMinute int = 20

var suffix = take(uniqueString(resourceGroup().id), 6)
var acrPullRoleId = '7f951dda-4ed3-4680-a7ca-43fe172d538d'
var gatewayModelsUserRoleId = 'a6b68e3d-a1f0-4c60-8678-237c050cf4ea'
var gatewayToolsUserRoleId = 'dce03f8d-857f-4e40-a90d-67770fa6ecd2'
var gatewayUserRoleId = 'caad7a21-134e-43f4-a550-c5ffc17e051c'

// ---------- Shared platform: logs, traces, registry, environment ----------

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'log-a2a-${suffix}'
  location: location
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
    workspaceCapping: { dailyQuotaGb: 1 } // a cost guard for a demo
  }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: 'appi-a2a-${suffix}'
  location: location
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logs.id
  }
}

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: 'acra2a${suffix}'
  location: location
  sku: { name: 'Basic' } // the cheapest tier, about $5 a month
  properties: { adminUserEnabled: false }
}

resource environment 'Microsoft.App/managedEnvironments@2025-07-01' = {
  name: 'cae-a2a-${suffix}'
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
    // Consumption only: no fixed cost, billed per second of use, and the monthly free grant covers a demo.
    workloadProfiles: [
      { name: 'Consumption', workloadProfileType: 'Consumption' }
    ]
  }
}

// ---------- One identity per app ----------

// Index 0 is the concierge, 1 the orders agent, 2 the MCP server, 3 the test console.
var apps = ['concierge', 'orders', 'mcp', 'console']

resource identities 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = [for app in apps: {
  name: 'id-${app}-${suffix}'
  location: location
}]

resource acrPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (app, i) in apps: {
  scope: registry
  name: guid(registry.id, identities[i].id, acrPullRoleId)
  properties: {
    principalId: identities[i].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', acrPullRoleId)
  }
}]


// ---------- The container apps ----------

var image = '${registry.properties.loginServer}/a2a-lab:${imageTag}'
var gatewayUrl = 'https://${gateway.properties.frontend.defaultHostname}'
var ordersAppName = 'ca-orders-${suffix}'
// Internal ingress: reachable only from apps in the same environment.
var ordersInternalUrl = 'https://${ordersAppName}.internal.${environment.properties.defaultDomain}'

func appConfig(identityId string, registryServer string, external bool, secrets array) object => {
  activeRevisionsMode: 'Single'
  ingress: { external: external, targetPort: 8000, transport: 'auto' }
  registries: [ { server: registryServer, identity: identityId } ]
  secrets: secrets
}

func cheapScale() object => { minReplicas: 0, maxReplicas: 1 } // scale to zero when idle

func smallSize() object => { cpu: json('0.25'), memory: '0.5Gi' }

resource mcpApp 'Microsoft.App/containerApps@2025-07-01' = if (deployApps) {
  name: 'ca-mcp-${suffix}'
  location: location
  identity: { type: 'UserAssigned', userAssignedIdentities: { '${identities[2].id}': {} } }
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    // External, because the gateway is outside the environment. Only the gateway has the key.
    configuration: appConfig(identities[2].id, registry.properties.loginServer, true, [
      { name: 'mcp-backend-key', value: mcpBackendKey }
    ])
    template: {
      containers: [
        {
          name: 'mcp-server'
          image: image
          resources: smallSize()
          env: [
            { name: 'APP_MODULE', value: 'mcp_server' }
            { name: 'MCP_BACKEND_KEY', secretRef: 'mcp-backend-key' }
          ]
        }
      ]
      scale: cheapScale()
    }
  }
  dependsOn: [acrPull]
}

var agentEnv = [
  { name: 'AI_GATEWAY_URL', value: gatewayUrl }
  { name: 'MODEL_ALIAS', value: modelAlias }
  { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', value: appInsights.properties.ConnectionString }
]

resource ordersApp 'Microsoft.App/containerApps@2025-07-01' = if (deployApps) {
  name: ordersAppName
  location: location
  identity: { type: 'UserAssigned', userAssignedIdentities: { '${identities[1].id}': {} } }
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: appConfig(identities[1].id, registry.properties.loginServer, false, [])
    template: {
      containers: [
        {
          name: 'orders-agent'
          image: image
          resources: smallSize()
          env: concat(agentEnv, [
            { name: 'APP_MODULE', value: 'orders_agent' }
            { name: 'AZURE_CLIENT_ID', value: identities[1].properties.clientId }
            { name: 'PUBLIC_URL', value: ordersInternalUrl } // the URL in its agent card
          ])
        }
      ]
      scale: cheapScale()
    }
  }
  dependsOn: [acrPull]
}

resource conciergeApp 'Microsoft.App/containerApps@2025-07-01' = if (deployApps) {
  name: 'ca-concierge-${suffix}'
  location: location
  identity: { type: 'UserAssigned', userAssignedIdentities: { '${identities[0].id}': {} } }
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: appConfig(identities[0].id, registry.properties.loginServer, true, [])
    template: {
      containers: [
        {
          name: 'concierge-agent'
          image: image
          resources: smallSize()
          env: concat(agentEnv, [
            { name: 'APP_MODULE', value: 'concierge_agent' }
            { name: 'AZURE_CLIENT_ID', value: identities[0].properties.clientId }
            { name: 'ORDERS_AGENT_URL', value: ordersInternalUrl }
          ])
        }
      ]
      scale: cheapScale()
    }
  }
  dependsOn: [acrPull, ordersApp]
}

// A web page that runs each lab case from inside the environment. It calls the services as a fifth party:
// its own identity has the concierge's MCP rights (policy-tools) and no model rights.
resource consoleApp 'Microsoft.App/containerApps@2025-07-01' = if (deployApps) {
  name: 'ca-console-${suffix}'
  location: location
  identity: { type: 'UserAssigned', userAssignedIdentities: { '${identities[3].id}': {} } }
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: appConfig(identities[3].id, registry.properties.loginServer, true, [])
    template: {
      containers: [
        {
          name: 'test-console'
          image: image
          resources: smallSize()
          env: concat(agentEnv, [
            { name: 'APP_MODULE', value: 'test_console' }
            { name: 'AZURE_CLIENT_ID', value: identities[3].properties.clientId }
            { name: 'CONCIERGE_URL', value: 'https://${conciergeApp!.properties.configuration.ingress.fqdn}' }
            { name: 'ORDERS_AGENT_URL', value: ordersInternalUrl }
            { name: 'MCP_DIRECT_URL', value: 'https://${mcpApp!.properties.configuration.ingress.fqdn}/mcp' }
            { name: 'TOOL_CALLS_PER_MINUTE', value: string(toolCallsPerMinute) }
          ])
        }
      ]
      scale: cheapScale()
    }
  }
  dependsOn: [acrPull]
}

// ---------- The gateway: two MCP servers over one backend, and who may call what ----------

#disable-next-line BCP081
resource gateway 'Microsoft.ApiManagement/aigateways@2026-11-01' existing = {
  name: gatewayName
}

#disable-next-line BCP081
resource workspace 'Microsoft.ApiManagement/aigateways/workspaces@2026-11-01' existing = {
  parent: gateway
  name: 'default'
}

#disable-next-line BCP081
resource alias 'Microsoft.ApiManagement/aigateways/workspaces/aliases@2026-11-01' existing = {
  parent: workspace
  name: modelAlias
}

// Both MCP servers federate the same backend under the namespace "shop", so its tools are published as shop_<tool>.
// Each server publishes only the tools in its allowList, and each agent may call only one server.
var mcpServers = [
  {
    name: 'orders-tools'
    description: 'Look up orders and a customer\'s orders.'
    allowList: ['shop_get_order', 'shop_list_customer_orders']
  }
  {
    name: 'policy-tools'
    description: 'Shipping options and the return policy.'
    allowList: ['shop_get_shipping_options', 'shop_get_return_policy']
  }
]

#disable-next-line BCP081
resource toolServers 'Microsoft.ApiManagement/aigateways/workspaces/toolServers@2026-11-01' = [for server in mcpServers: if (deployApps) {
  parent: workspace
  name: server.name
  properties: {
    displayName: server.name
    description: server.description
    toolServerType: 'mcp'
    accessState: 'active'
    allowList: server.allowList
    endpoints: [
      {
        namespace: 'shop'
        kind: 'mcp'
        mode: 'failClosed'
        mcp: {
          endpoint: { url: 'https://${mcpApp!.properties.configuration.ingress.fqdn}/mcp' }
          transport: 'streamableHttp'
        }
        // How the gateway signs in to the backend. Agents never see this key.
        authentication: {
          headers: [ { name: 'X-Api-Key', value: mcpBackendKey } ]
        }
      }
    ]
    policies: [
      {
        type: 'requestRateLimit'
        count: toolCallsPerMinute
        period: 'PT60S'
        counterKey: ['identity'] // each agent identity gets its own counter
      }
    ]
  }
}]

// Least privilege: both agents may call the model alias (identities 0 and 1); each may call one MCP server.
resource aliasGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for i in range(0, 2): {
  scope: alias
  name: guid(alias.id, identities[i].id, gatewayModelsUserRoleId)
  properties: {
    principalId: identities[i].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', gatewayModelsUserRoleId)
  }
}]

resource ordersToolsGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployApps) {
  scope: toolServers[0] // orders-tools
  name: guid(toolServers[0].id, identities[1].id, gatewayToolsUserRoleId)
  properties: {
    principalId: identities[1].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', gatewayToolsUserRoleId)
  }
}

resource policyToolsGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployApps) {
  scope: toolServers[1] // policy-tools
  name: guid(toolServers[1].id, identities[0].id, gatewayToolsUserRoleId)
  properties: {
    principalId: identities[0].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', gatewayToolsUserRoleId)
  }
}

// The test console gets the concierge's MCP rights, so it can show policy-tools allowed and orders-tools denied.
resource consoleToolsGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployApps) {
  scope: toolServers[1] // policy-tools
  name: guid(toolServers[1].id, identities[3].id, gatewayToolsUserRoleId)
  properties: {
    principalId: identities[3].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', gatewayToolsUserRoleId)
  }
}

// Optional: lets you run the agents locally with your own sign-in (models and all MCP servers).
resource developerGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(developerPrincipalId)) {
  scope: workspace
  name: guid(workspace.id, developerPrincipalId, gatewayUserRoleId)
  properties: {
    principalId: developerPrincipalId
    principalType: 'User'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', gatewayUserRoleId)
  }
}

output registryName string = registry.name
output conciergeUrl string = deployApps ? 'https://${conciergeApp!.properties.configuration.ingress.fqdn}' : ''
output consoleUrl string = deployApps ? 'https://${consoleApp!.properties.configuration.ingress.fqdn}' : ''
output ordersInternalUrl string = ordersInternalUrl
output mcpDirectUrl string = deployApps ? 'https://${mcpApp!.properties.configuration.ingress.fqdn}/mcp' : ''
output ordersToolsEndpoint string = '${gatewayUrl}/default/toolservers/orders-tools/mcp'
output policyToolsEndpoint string = '${gatewayUrl}/default/toolservers/policy-tools/mcp'
