// One-shot Locust load generators. They run outside the VNet and reach the app
// through its public load balancer like any other client; they have no access to,
// or knowledge of, the NGroup or its replicas.
param location string = resourceGroup().location
param registryName string
param image string = ''
param targetUrl string = ''
@secure()
param demoUser string = ''
@secure()
param demoPassword string = ''
@secure()
@description('PEM certificate the generator trusts for the target (the demo uses a self-signed certificate).')
param caCertificate string = ''
param profile object = {}
@minValue(1)
@maxValue(4)
param cpu int = 4
@minValue(1)
@maxValue(10)
@description('Independent generators; each runs an even share of the profile users.')
param generators int = 1
@description('Optional existing Log Analytics workspace (in this resource group) for the generator logs. The ACI logs API returns only the tail of a long run.')
param logAnalyticsWorkspaceName string = ''
@description('Deploy the identity and RBAC only. Run once first so the AcrPull assignment propagates.')
param deployContainer bool = true

var tags = { project: 'aci-ngroups-todo', purpose: 'load-generator' }

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: registryName
}
resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = if (!empty(logAnalyticsWorkspaceName)) {
  name: empty(logAnalyticsWorkspaceName) ? 'unused' : logAnalyticsWorkspaceName
}
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-ngtodo-loadtest'
  location: location
  tags: tags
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
resource generator 'Microsoft.ContainerInstance/containerGroups@2023-05-01' = [for i in range(0, deployContainer ? generators : 0): {
  name: 'aci-loadtest-locust-${i}'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identity.id}': {} }
  }
  properties: {
    osType: 'Linux'
    sku: 'Standard'
    restartPolicy: 'Never'
    diagnostics: empty(logAnalyticsWorkspaceName) ? null : {
      logAnalytics: {
        workspaceId: workspace!.properties.customerId
        workspaceKey: workspace!.listKeys().primarySharedKey
        logType: 'ContainerInstanceLogs'
      }
    }
    imageRegistryCredentials: [{ server: registry.properties.loginServer, identity: identity.id }]
    volumes: [{ name: 'ca', secret: { 'target-ca.crt': base64(caCertificate) } }]
    containers: [
      {
        name: 'locust'
        properties: {
          image: image
          // One Locust worker process per vCPU (fork-based --processes works on Linux).
          command: ['locust', '--config', '/home/locust/locust.conf', '-f', '/home/locust/locustfile.py', '--processes', string(cpu)]
          resources: { requests: { cpu: cpu, memoryInGB: cpu * 2 } }
          volumeMounts: [{ name: 'ca', mountPath: '/mnt/ca', readOnly: true }]
          environmentVariables: [
            { name: 'LOCUST_HOST', value: targetUrl }
            { name: 'LOADTEST_USER', secureValue: demoUser }
            { name: 'LOADTEST_PASSWORD', secureValue: demoPassword }
            { name: 'LOADTEST_CA_FILE', value: '/mnt/ca/target-ca.crt' }
            { name: 'LOADTEST_PROFILE', value: string(profile) }
            { name: 'LOADTEST_GENERATOR_INDEX', value: string(i) }
            { name: 'LOADTEST_GENERATOR_COUNT', value: string(generators) }
          ]
        }
      }
    ]
  }
  dependsOn: [acrPull]
}]
output containerGroupNames array = [for i in range(0, deployContainer ? generators : 0): generator[i].name]
