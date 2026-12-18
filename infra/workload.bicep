param location string = resourceGroup().location
param image string
param registryServer string
param identityId string
param subnetId string
param backendPoolId string
param sqlServer string
param identityClientId string
@minValue(1)
@maxValue(5)
param count int = 1
@secure()
param demoPassword string
@secure()
param tlsCert string
@secure()
param tlsKey string

resource profile 'Microsoft.ContainerInstance/containerGroupProfiles@2024-11-01-preview' = {
  name: 'todo-web-profile'
  location: location
  tags: { project: 'aci-ngroups-todo', 'app-onboard-skill': 'true' }
  properties: {
    osType: 'Linux'
    sku: 'Standard'
    restartPolicy: 'Always'
    imageRegistryCredentials: [{ server: registryServer, identity: identityId }]
    ipAddress: {
      type: 'Private'
      ports: [{ port: 8443, protocol: 'TCP' }]
    }
    containers: [
      {
        name: 'web'
        properties: {
          image: image
          ports: [{ port: 8443, protocol: 'TCP' }]
          resources: { requests: { cpu: 1, memoryInGB: json('1.5') } }
          environmentVariables: [
            { name: 'SQL_SERVER', value: sqlServer }
            { name: 'SQL_DATABASE', value: 'todos' }
            { name: 'AZURE_CLIENT_ID', value: identityClientId }
            { name: 'DEMO_USER', value: 'demo' }
            { name: 'DEMO_PASSWORD', secureValue: demoPassword }
            { name: 'TLS_CERT', secureValue: tlsCert }
            { name: 'TLS_KEY', secureValue: tlsKey }
          ]
          livenessProbe: {
            httpGet: { path: '/healthz', port: 8443, scheme: 'https' }
            initialDelaySeconds: 30
            periodSeconds: 30
            failureThreshold: 5
            timeoutSeconds: 10
          }
          readinessProbe: {
            httpGet: { path: '/healthz', port: 8443, scheme: 'https' }
            initialDelaySeconds: 5
            periodSeconds: 5
            failureThreshold: 3
            timeoutSeconds: 5
          }
        }
      }
    ]
  }
}
resource ngroup 'Microsoft.ContainerInstance/nGroups@2024-11-01-preview' = {
  name: 'todo-web'
  location: location
  tags: { project: 'aci-ngroups-todo', 'app-onboard-skill': 'true' }
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identityId}': {} }
  }
  properties: {
    elasticProfile: {
      desiredCount: count
      maintainDesiredCount: true
      containerGroupNamingPolicy: { guidNamingPolicy: { prefix: 'todo-web-' } }
    }
    updateProfile: { updateMode: 'Manual' }
    containerGroupProfiles: [
      {
        resource: { id: profile.id }
        containerGroupProperties: { subnetIds: [{ id: subnetId }] }
        networkProfile: {
          // The live preview API expects ApiEntityRef, unlike its published string schema.
          loadBalancer: { backendAddressPools: [{ resource: any({ id: backendPoolId }) }] }
        }
      }
    ]
  }
}
output ngroupId string = ngroup.id
output profileId string = profile.id
