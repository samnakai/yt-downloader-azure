// YT Downloader on the shared Hopehill foundation (Container Apps, Key Vault).
// Deploy with deploy.sh after the foundation is in place.

param location string = 'canadacentral'
param image string = 'hopehillapps.azurecr.io/yt-downloader:latest'
@description('Public address the app is reached at.')
param baseUrl string = 'https://videos.apptools.hopehill.ca'
// APP_BASE_URL is set from baseUrl so Entra auth redirects use the custom domain.
@description('Microsoft app registration (client) id; not a secret.')
param msClientId string

// subscription().tenantId is the Hopehill tenant — same value, surfaced explicitly for the app.
var tenantId = subscription().tenantId
var kvUri = 'https://hopehill-apps-kv${environment().suffixes.keyvaultDns}'

resource env 'Microsoft.App/managedEnvironments@2024-03-01' existing = { name: 'hopehill-apps-env' }
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = { name: 'hopehill-apps-id' }

var appName = 'yt-downloader'
var url = empty(baseUrl) ? 'https://${appName}.${env.properties.defaultDomain}' : baseUrl

resource app 'Microsoft.App/containerApps@2024-03-01' = {
  name: appName
  location: location
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identity.id}': {} }
  }
  properties: {
    environmentId: env.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 8080
        transport: 'auto'
        allowInsecure: false
        customDomains: [
          {
            name: 'videos.apptools.hopehill.ca'
            bindingType: 'SniEnabled'
            certificateId: '/subscriptions/5366f637-0159-4ff8-af8f-1bdc923c5a7d/resourceGroups/hh-apps-prod/providers/Microsoft.App/managedEnvironments/hopehill-apps-env/managedCertificates/videos.apptools.hopehill.ca-hopehill-261209005126'
          }
        ]
      }
      registries: [ { server: 'hopehillapps.azurecr.io', identity: identity.id } ]
      secrets: [
        { name: 'ms-client-secret', keyVaultUrl: '${kvUri}/secrets/ms-client-secret-ytdl', identity: identity.id }
        { name: 'flask-secret-key', keyVaultUrl: '${kvUri}/secrets/flask-secret-key-ytdl', identity: identity.id }
      ]
    }
    template: {
      containers: [
        {
          name: appName
          image: image
          // ffmpeg conversion is CPU-bound; 2 vCPU avoids timeouts on longer videos.
          resources: { cpu: json('2.0'), memory: '4Gi' }
          env: [
            { name: 'APP_BASE_URL', value: url }
            { name: 'MS_CLIENT_ID', value: msClientId }
            { name: 'MS_TENANT_ID', value: tenantId }
            { name: 'MS_CLIENT_SECRET', secretRef: 'ms-client-secret' }
            { name: 'SECRET_KEY', secretRef: 'flask-secret-key' }
            { name: 'WORK_DIR', value: '/tmp/ytdl' }
            { name: 'ONEDRIVE_FOLDER', value: 'Hopehill Videos' }
            { name: 'PORTAL_URL', value: 'https://apptools.hopehill.ca' }
          ]
          probes: [
            { type: 'Liveness', httpGet: { path: '/login', port: 8080 }, initialDelaySeconds: 20, periodSeconds: 30 }
            { type: 'Readiness', httpGet: { path: '/login', port: 8080 }, initialDelaySeconds: 10, periodSeconds: 10 }
          ]
        }
      ]
      scale: { minReplicas: 0, maxReplicas: 2 }   // scale to zero when idle to save cost
    }
  }
}

output url string = url
output fqdn string = app.properties.configuration.ingress.fqdn
