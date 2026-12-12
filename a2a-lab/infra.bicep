// Two agents, one MCP server and its Cosmos DB database on Azure Container Apps, wired to the AI Gateway that
// ../main.bicep deploys.
// Deploy it with deploy.sh: a first pass (deployApps=false) creates the registry and identities, agent_id.py
// creates the Entra agent identities, the image is built, then a second pass (deployApps=true) creates the apps,
// the gateway's MCP servers and the role grants.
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

@description('The Entra Agent ID objects that agent_id.py created: blueprint app IDs, agent identity app IDs and object IDs.')
param agentId object = {}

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

// ---------- One managed identity per app ----------
// The agents' managed identities have no gateway roles. They are only the credential of their Entra agent identity
// blueprint: the agents act as agent identities, and those hold the roles (see the end of this file).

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


// ---------- The shop's database: Cosmos DB for NoSQL, serverless ----------
// Only the MCP server's managed identity can read or write it. Agents reach the data through gateway MCP tools,
// never directly: they hold no data-plane role, and keys are switched off, so there is no secret to leak either.

resource cosmos 'Microsoft.DocumentDB/databaseAccounts@2026-03-15' = {
  name: 'cosmos-a2a-${suffix}'
  location: location
  kind: 'GlobalDocumentDB'
  properties: {
    databaseAccountOfferType: 'Standard'
    capabilities: [ { name: 'EnableServerless' } ] // pay per request, nothing when idle
    locations: [ { locationName: location, failoverPriority: 0 } ]
    consistencyPolicy: { defaultConsistencyLevel: 'Session' }
    disableLocalAuth: true // no account keys: Entra tokens and data-plane RBAC only
    minimalTlsVersion: 'Tls12'
    publicNetworkAccess: 'Enabled' // a demo shortcut, see the README. RBAC still refuses every caller but the MCP server.
  }
}

resource shopDb 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2026-03-15' = {
  parent: cosmos
  name: 'shop'
  properties: { resource: { id: 'shop' } }
}

resource ordersContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2026-03-15' = {
  parent: shopDb
  name: 'orders'
  properties: {
    resource: {
      id: 'orders'
      partitionKey: { paths: ['/id'], kind: 'Hash' } // point reads by order number; listing by email is a small cross-partition query
    }
  }
}

// Cosmos DB Built-in Data Contributor: read and write items. Scoped to the orders container, not the account,
// so the MCP server can't read other containers or change the database itself.
var cosmosDataContributorId = '00000000-0000-0000-0000-000000000002'

resource mcpCosmosGrant 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2026-03-15' = {
  parent: cosmos
  name: guid(cosmos.id, identities[2].id, cosmosDataContributorId)
  properties: {
    roleDefinitionId: '${cosmos.id}/sqlRoleDefinitions/${cosmosDataContributorId}'
    principalId: identities[2].properties.principalId
    scope: '${cosmos.id}/dbs/${shopDb.name}/colls/${ordersContainer.name}'
  }
}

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
            { name: 'AZURE_CLIENT_ID', value: identities[2].properties.clientId } // the identity with the Cosmos DB role
            { name: 'COSMOS_ENDPOINT', value: cosmos.properties.documentEndpoint }
            { name: 'COSMOS_DATABASE', value: shopDb.name }
            { name: 'COSMOS_CONTAINER', value: ordersContainer.name }
          ]
        }
      ]
      scale: cheapScale()
    }
  }
  dependsOn: [acrPull, mcpCosmosGrant]
}

var agentEnv = [
  { name: 'AI_GATEWAY_URL', value: gatewayUrl }
  { name: 'MODEL_ALIAS', value: modelAlias }
  { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', value: appInsights.properties.ConnectionString }
  { name: 'AZURE_TENANT_ID', value: tenant().tenantId }
]

var hasAgentId = !empty(agentId)
var ordersApiAppId = hasAgentId ? agentId.orders.blueprintAppId : ''
var ordersApiScope = hasAgentId ? 'api://${ordersApiAppId}/.default' : ''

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
            { name: 'AGENT_BLUEPRINT_ID', value: hasAgentId ? agentId.orders.blueprintAppId : '' }
            { name: 'AGENT_IDENTITIES', value: hasAgentId ? string(agentId.orders.agents) : '' }
            { name: 'ORDERS_API_AUDIENCE', value: ordersApiAppId } // inbound A2A calls need a token for this API
            // Only for the lab's probe, which shows that Cosmos DB refuses this agent. Its tools never use it.
            { name: 'COSMOS_ENDPOINT', value: cosmos.properties.documentEndpoint }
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
            { name: 'AGENT_BLUEPRINT_ID', value: hasAgentId ? agentId.concierge.blueprintAppId : '' }
            { name: 'AGENT_IDENTITIES', value: hasAgentId ? string(agentId.concierge.agents) : '' }
            { name: 'ORDERS_API_SCOPE', value: ordersApiScope }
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
            { name: 'ORDERS_API_SCOPE', value: ordersApiScope }
            { name: 'COSMOS_ENDPOINT', value: cosmos.properties.documentEndpoint } // shown as a target, never called
          ])
        }
      ]
      scale: cheapScale()
    }
  }
  dependsOn: [acrPull]
}

// ---------- The gateway: three MCP servers over one backend, and who may call what ----------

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

// All three MCP servers federate the same backend under the namespace "shop", so its tools are published as
// shop_<tool>. Each server publishes only the tools in its allowList. Reads and writes are separate servers, so
// "may change orders" is its own Azure role grant.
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
  {
    name: 'orders-write-tools'
    description: 'Create orders, change their status and delete orders that haven\'t shipped.'
    allowList: ['shop_create_order', 'shop_update_order_status', 'shop_delete_order']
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

// Least privilege, per agent identity. The same container runs four concierge identities with different rights:
//   concierge-retail      model, policy-tools (and Orders.Read + Orders.Write on the orders agent, Entra app roles: agent_id.py)
//   concierge-readonly    model, policy-tools (and Orders.Read only)
//   concierge-partner     model, policy-tools
//   concierge-unapproved  nothing: a new agent identity starts with no access
//   orders-agent          model, orders-tools, orders-write-tools
// No agent identity has a role on Cosmos DB: only the MCP server's managed identity does (mcpCosmosGrant).
var conciergeModelUsers = ['concierge-retail', 'concierge-readonly', 'concierge-partner']
var modelUsers = hasAgentId ? map(concat(conciergeModelUsers, ['orders-agent']), name => agentId.objectIds[name]) : []
var policyToolsUsers = hasAgentId ? map(conciergeModelUsers, name => agentId.objectIds[name]) : []
var ordersToolsUsers = hasAgentId ? [agentId.objectIds['orders-agent']] : []

resource agentModelGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principalId in modelUsers: {
  scope: alias
  name: guid(alias.id, principalId, gatewayModelsUserRoleId)
  properties: {
    principalId: principalId
    principalType: 'ServicePrincipal' // an agent identity is a service principal
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', gatewayModelsUserRoleId)
  }
}]

resource agentPolicyToolsGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principalId in policyToolsUsers: if (deployApps) {
  scope: toolServers[1] // policy-tools
  name: guid(toolServers[1].id, principalId, gatewayToolsUserRoleId)
  properties: {
    principalId: principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', gatewayToolsUserRoleId)
  }
}]

resource agentOrdersToolsGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principalId in ordersToolsUsers: if (deployApps) {
  scope: toolServers[0] // orders-tools
  name: guid(toolServers[0].id, principalId, gatewayToolsUserRoleId)
  properties: {
    principalId: principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', gatewayToolsUserRoleId)
  }
}]

resource agentOrdersWriteToolsGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principalId in ordersToolsUsers: if (deployApps) {
  scope: toolServers[2] // orders-write-tools
  name: guid(toolServers[2].id, principalId, gatewayToolsUserRoleId)
  properties: {
    principalId: principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', gatewayToolsUserRoleId)
  }
}]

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
output conciergePrincipalId string = identities[0].properties.principalId // agent_id.py trusts these two
output ordersPrincipalId string = identities[1].properties.principalId
output conciergeUrl string = deployApps ? 'https://${conciergeApp!.properties.configuration.ingress.fqdn}' : ''
output consoleUrl string = deployApps ? 'https://${consoleApp!.properties.configuration.ingress.fqdn}' : ''
output ordersInternalUrl string = ordersInternalUrl
output mcpDirectUrl string = deployApps ? 'https://${mcpApp!.properties.configuration.ingress.fqdn}/mcp' : ''
output ordersToolsEndpoint string = '${gatewayUrl}/default/toolservers/orders-tools/mcp'
output policyToolsEndpoint string = '${gatewayUrl}/default/toolservers/policy-tools/mcp'
output ordersWriteToolsEndpoint string = '${gatewayUrl}/default/toolservers/orders-write-tools/mcp'
output cosmosAccount string = cosmos.name
output cosmosEndpoint string = cosmos.properties.documentEndpoint
