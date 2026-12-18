// Autoscaler orchestrator for the todo-web NGroup: a separate, always-on ACI
// running an evaluation loop every intervalSeconds.
param location string = resourceGroup().location
param registryName string
param subnetId string
param ngroupName string = 'todo-web'
param image string = ''
@minValue(10)
@maxValue(3600)
param intervalSeconds int = 60
param dryRun bool = false
param policy object
@description('Deploy identity and RBAC only. Run once first so role assignments propagate before image pull.')
param deployContainer bool = true
@minValue(30)
@maxValue(730)
param logRetentionDays int = 30

var tags = { project: 'aci-ngroups-todo', purpose: 'ngroup-autoscaler' }

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: registryName
}
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-ngtodo-autoscaler'
  location: location
  tags: tags
}
// ACI streams container stdout/stderr (the autoscaler's JSON decision events) to
// the ContainerInstanceLog_CL table. ACI only supports workspace-key ingestion.
resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'log-ngtodo-autoscaler'
  location: location
  tags: tags
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: logRetentionDays
  }
}
// Least privilege: read members/metrics and update the NGroup. The join/assign actions
// cover ARM linked-access checks for the NGroup's subnet, load balancer and identity on PATCH.
resource scalerRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(resourceGroup().id, 'ngroup-autoscaler-role')
  properties: {
    roleName: 'NGroup Autoscaler (${resourceGroup().name})'
    description: 'Reads ACI NGroup members and metrics and updates NGroup desiredCount.'
    type: 'CustomRole'
    assignableScopes: [resourceGroup().id]
    permissions: [
      {
        actions: [
          'Microsoft.ContainerInstance/nGroups/read'
          'Microsoft.ContainerInstance/nGroups/write'
          'Microsoft.ContainerInstance/containerGroups/read'
          'Microsoft.ContainerInstance/containerGroupProfiles/read'
          'Microsoft.Insights/metrics/read'
          'Microsoft.Insights/metricDefinitions/read'
          'Microsoft.ManagedIdentity/userAssignedIdentities/assign/action'
          'Microsoft.Network/virtualNetworks/subnets/join/action'
          'Microsoft.Network/loadBalancers/backendAddressPools/join/action'
        ]
        notActions: []
      }
    ]
  }
}
resource scalerAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(resourceGroup().id, identity.id, 'ngroup-autoscaler')
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: scalerRole.id
  }
}
resource acrPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(registry.id, identity.id, 'acrpull')
  scope: registry
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7f951dda-4ed3-4680-a7ca-43fe172d538d')
  }
}
resource autoscaler 'Microsoft.ContainerInstance/containerGroups@2023-05-01' = if (deployContainer) {
  name: 'aci-ngroup-autoscaler'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identity.id}': {} }
  }
  properties: {
    osType: 'Linux'
    sku: 'Standard'
    restartPolicy: 'Always'
    subnetIds: [{ id: subnetId }]
    imageRegistryCredentials: [{ server: registry.properties.loginServer, identity: identity.id }]
    volumes: [{ name: 'state', emptyDir: {} }]
    diagnostics: {
      logAnalytics: {
        workspaceId: logs.properties.customerId
        workspaceKey: logs.listKeys().primarySharedKey
        logType: 'ContainerInstanceLogs'
      }
    }
    containers: [
      {
        name: 'autoscaler'
        properties: {
          image: image
          resources: { requests: { cpu: json('0.25'), memoryInGB: json('0.5') } }
          volumeMounts: [{ name: 'state', mountPath: '/state' }]
          environmentVariables: [
            { name: 'SUBSCRIPTION_ID', value: subscription().subscriptionId }
            { name: 'RESOURCE_GROUP', value: resourceGroup().name }
            { name: 'NGROUP_NAME', value: ngroupName }
            { name: 'AZURE_CLIENT_ID', value: identity.properties.clientId }
            { name: 'INTERVAL_SECONDS', value: string(intervalSeconds) }
            { name: 'DRY_RUN', value: string(dryRun) }
            { name: 'STATE_PATH', value: '/state/state.json' }
            { name: 'AUTOSCALE_POLICY', value: string(policy) }
          ]
          livenessProbe: {
            exec: { command: ['python', '/app/autoscaler.py', '--healthcheck'] }
            initialDelaySeconds: max(180, 3 * intervalSeconds)
            periodSeconds: 60
            failureThreshold: 3
            timeoutSeconds: 10
          }
        }
      }
    ]
  }
  dependsOn: [scalerAssignment, acrPull]
}
output identityPrincipalId string = identity.properties.principalId
output containerGroupName string = deployContainer ? autoscaler.name : ''
output logAnalyticsWorkspaceName string = logs.name
output logAnalyticsWorkspaceId string = logs.id
output logAnalyticsCustomerId string = logs.properties.customerId
