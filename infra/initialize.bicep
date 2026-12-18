param location string = resourceGroup().location
param image string
param registryServer string
param identityId string
param subnetId string
param sqlServer string
param identityClientId string
param appClientId string
param command array = ['node', 'init-db.js']

resource initializer 'Microsoft.ContainerInstance/containerGroups@2023-05-01' = {
  name: 'aci-db-initialize'
  location: location
  tags: { project: 'aci-ngroups-todo', purpose: 'temporary-database-initializer' }
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identityId}': {} }
  }
  properties: {
    osType: 'Linux'
    restartPolicy: 'Never'
    subnetIds: [{ id: subnetId }]
    imageRegistryCredentials: [{ server: registryServer, identity: identityId }]
    containers: [
      {
        name: 'initialize'
        properties: {
          image: image
          command: command
          resources: { requests: { cpu: 1, memoryInGB: 1 } }
          environmentVariables: [
            { name: 'SQL_SERVER', value: sqlServer }
            { name: 'SQL_DATABASE', value: 'todos' }
            { name: 'AZURE_CLIENT_ID', value: identityClientId }
            { name: 'APP_CLIENT_ID', value: appClientId }
          ]
        }
      }
    ]
  }
}
