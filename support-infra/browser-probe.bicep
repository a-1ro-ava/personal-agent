targetScope = 'resourceGroup'

@description('Name of the existing Foundry account.')
param aiAccountName string

@description('Name of the existing Foundry project.')
param aiProjectName string

@description('Object ID of the Foundry project managed identity.')
param projectPrincipalId string

@description('Region for the Playwright workspace.')
param location string = 'japaneast'

param workspaceName string = 'pww-pa-${uniqueString(resourceGroup().id)}'
param connectionName string = 'public-browser-probe'

resource aiAccount 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: aiAccountName
}

resource aiProject 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' existing = {
  parent: aiAccount
  name: aiProjectName
}

resource workspace 'Microsoft.LoadTestService/playwrightWorkspaces@2025-09-01' = {
  name: workspaceName
  location: location
  properties: {
    localAuth: 'Disabled'
    regionalAffinity: 'Enabled'
  }
}

resource connection 'Microsoft.CognitiveServices/accounts/projects/connections@2025-04-01-preview' = {
  parent: aiProject
  name: connectionName
  properties: {
    category: 'PlaywrightWorkspace'
    target: '${replace(workspace.properties.dataplaneUri, '.api.playwright.microsoft.com', '.mcp.playwright.microsoft.com')}/mcp'
    authType: 'ProjectManagedIdentity'
    audience: 'https://mcp.playwright.microsoft.com'
    isSharedToAll: false
    credentials: null
    metadata: {
      resourceId: workspace.id
    }
  }
}

resource workspaceContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: workspace
  name: guid(workspace.id, projectPrincipalId, '78cf819f-0969-4ebe-8759-015c6efcd5bf')
  properties: {
    principalId: projectPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '78cf819f-0969-4ebe-8759-015c6efcd5bf')
  }
}

output workspaceId string = workspace.id
output connectionId string = connection.id
