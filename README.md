# ACI NGroups + Azure SQL Todo Lab

A small, authenticated HTTPS CRUD application for testing **Azure Container
Instances NGroups** with one through five web container groups. This is not
Azure Container Apps, Kubernetes, or a loop creating independent container groups:
the `Microsoft.ContainerInstance/nGroups` resource owns the replicas through a
`containerGroupProfiles` reference.

## Architecture

```text
Browser / load generator
           |
         HTTPS 443
           |
Standard public Load Balancer (HTTPS /healthz probe)
           |
  delegated ACI subnet, private addresses
           |
ACI NGroup "todo-web": desiredCount = 1 ... 5
  each group: one Node.js web container, 1 vCPU / 1.5 GiB
           |
   Entra managed identity + encrypted SQL connection
           |
Private DNS + Azure Private Link (separate endpoint subnet)
           |
Azure SQL Database "todos" (Basic, 5 DTU, 2 GiB)

ACI outbound traffic -> NAT Gateway -> Azure Container Registry / Entra
```

Choose your own subscription, new resource group, and Azure region. Verify that
the region permits SQL server creation and has sufficient ACI quota before
deploying. Azure resources incur charges.

## Application

- Add tasks, list tasks, mark complete, and delete tasks in the browser.
- REST API: `GET /api/todos`, `POST /api/todos`, and
  `GET|PUT|DELETE /api/todos/{uuid}`.
- POST/PUT JSON: `{"title":"Example","completed":false}`.
- `GET /healthz` executes a SQL query and returns 503 when SQL is unavailable.
- Every response includes `X-Instance-Id` to identify the serving container.
- SQL queries use typed parameters. List responses are limited to 100 tasks.
- State lives in SQL, not the container filesystem. The replicas are stateless.

Generated browser credentials are stored locally in
[.secrets/credentials.json](.secrets/credentials.json). Username: `demo`.
Do not publish that file. The HTTPS certificate is self-signed, so a browser
requires explicit trust or a certificate warning exception. The test client
trusts the generated certificate directly and validates its hostname; it does
**not** disable certificate verification.

## Source and deployment

- [infra/foundation.bicep](infra/foundation.bicep): network, NAT, load balancer,
  registry, identities, private SQL endpoint/DNS, Entra-only SQL, and database.
- [infra/initialize.bicep](infra/initialize.bicep): temporary private ACI for
  schema initialization.
- [infra/workload.bicep](infra/workload.bicep): group profile and NGroups.
- [scripts/deploy.py](scripts/deploy.py): validate, what-if, deploy, ACR build,
  initialize SQL, and create NGroups.
- [scripts/loadtest.py](scripts/loadtest.py): scale and verify actual replicas,
  run real CRUD, record results, return to one replica.

Requirements: Azure CLI logged into the subscription, Bicep, Python 3, OpenSSL,
and Node.js 22+ for local app development. Docker is not required locally;
the image is built by ACR Tasks. The deployment script translates Linux paths
when the Azure CLI is installed on Windows and invoked from WSL.

Create a private directory and `.secrets/target.json` locally with your target
subscription ID, a **new** resource group name and region:

```bash
mkdir -p .secrets
chmod 700 .secrets
```

```json
{
  "subscriptionId": "<subscription-id>",
  "resourceGroup": "<new-resource-group>",
  "region": "<azure-region>"
}
```

Keep `.secrets/` private and never force-add it to Git. The scripts explicitly
use this target rather than changing the CLI's default subscription. Existing
deployment metadata and credentials must match the configured target; do not
reuse another deployment's private files for a new target.
Restrict the target file's permissions with `chmod 600 .secrets/target.json`.

```bash
export AZURE_SUBSCRIPTION_ID="<subscription-id>"
az feature register --subscription "$AZURE_SUBSCRIPTION_ID" \
  --namespace Microsoft.ContainerInstance --name NGroupsPreview
az provider register --subscription "$AZURE_SUBSCRIPTION_ID" \
  --namespace Microsoft.ContainerInstance --wait
python3 scripts/deploy.py
python3 scripts/loadtest.py --duration 60 --concurrency 10
```

Manual scaling without a test run:

```bash
python3 scripts/azure.py 3
python3 scripts/azure.py 1
```

Credentials, target configuration, raw results, and ARM parameter files are
ignored by Git, excluded from the build context, and stored with restrictive
Linux permissions.

Run local application validation with Node.js 22+:

```bash
npm ci
npm run check
npm test
npm audit --omit=dev
```

The application has no SQL passwords. Subscription governance required
Entra-only SQL authentication and disabled SQL public networking. A separate bootstrap managed identity is the
SQL administrator and runs a one-off private initializer. The runtime identity
has only SELECT/INSERT/UPDATE/DELETE on `dbo.Todos` inside SQL. It uses
`azure-active-directory-default`, allowing the SQL driver to acquire fresh
managed-identity tokens for new connections.

The contained SQL user's `WITH SID, TYPE = E` mapping uses the managed identity's
**application/client ID**, not its Entra object ID. The initializer corrects an
existing mismatched mapping before granting table permissions.

### Rebuild application image

To rebuild, replace the placeholders with your own target:

```bash
az acr build --subscription "$AZURE_SUBSCRIPTION_ID" \
  --resource-group "$AZURE_RESOURCE_GROUP" \
  --registry "$AZURE_CONTAINER_REGISTRY" --image todo:v1 --file Dockerfile .
```

Run from the project root. This rebuilds/pushes the image; it does **not** replace
running containers. For code updates, use a new immutable image version, update
the group profile/NGroup revision and explicitly perform an NGroups rolling
update. No automated rollout or CI/CD is provided by this demo.

## Load-test method

The generator is a local Python, standard-library HTTPS client. For each of
1, 2, 3, 4, and 5:

1. PATCH the real NGroup's `elasticProfile.desiredCount`.
2. Poll Azure Resource Manager until **exactly N** owned groups have succeeded
   and their containers are running. Ownership is checked using the live API's
   `properties.orchestrationProfile.id`. Each member is fetched individually:
   LIST responses omit the runtime `instanceView`.
3. Send traffic through the public load balancer until **N distinct healthy
   instance IDs** have responded successfully with database health.
4. Run ten excluded warm-up CRUD workflows.
5. Run ten concurrent workers for 60 seconds. Each workflow is:
   **POST -> GET -> PUT -> GET -> DELETE**. Reads assert the created and updated
   values. Each workflow opens a new TLS connection so the layer-4 load balancer
   can distribute subsequent workflows across replicas.
6. Save request count, successful request rate, workflow rate, p50/p95/p99/max
   latency, HTTP statuses, errors, per-replica responses and actual group names.
7. Verify membership did not change during the measurement.

There are no automatic request retries hiding failed requests. Failed-workflow
cleanup is attempted and explicitly logged if unsuccessful. Latency is
client-observed per HTTP request, including connection establishment on the first
request of each workflow; it is not isolated server processing time. Throughput
uses actual elapsed time, including in-flight workflows finishing after the
60-second start window. Tests are sequential, not a statistically rigorous
capacity or SLA study.

Raw results are written incrementally to `.secrets/results/loadtest.json`.
Deployment identity and endpoint are in `.secrets/results/deployment.json`.
The generator reduces the NGroup back to **one** web replica after the full run.
The anonymized findings are in [results/REPORT.md](results/REPORT.md); any
captured Azure Monitor database metrics belong in `.secrets/results/sql-metrics.json`.
These private files contain identifiable resource details and must not be published.

Generate the human-readable report from saved results:

```bash
python3 scripts/report.py
```

## Gaps and limitations

| Area | Gap / consequence |
|---|---|
| Demand autoscaling | **No built-in demand-based autoscaler is configured.** NGroups supplies the desired-count control; it does not infer demand from this app's traffic. `maintainDesiredCount=true` replaces deleted members; that is not demand autoscaling. |
| Adding autoscaling | An external controller could read Azure Monitor/application metrics and PATCH desiredCount using managed identity. It would need min/max bounds, cooldown, hysteresis, startup/drain handling, retries, quotas and budget controls. It is not implemented here. |
| Scale-out latency | New ACI groups need allocation, image pull, managed identity initialization and DB pool warm-up. Scaling is not instantaneous. This benchmark waits for readiness and does not measure burst absorption. |
| Shared database | Basic SQL provides 5 DTU shared by every replica. More web instances do not add SQL capacity and can increase contention. Each replica's connection pool is capped at five; five replicas allow 25 pooled connections. |
| Preview | This subscription exposes NGroups through `2024-11-01-preview`. Its live LB reference expects `resource: {id: ...}`, while the published Bicep schema says string; the template documents that narrow schema workaround. Check region, feature registration, API versions and production support before relying on it. Newer Learn templates do not imply those versions are enabled for this subscription. |
| Availability | Single-region demo, no geo-failover or explicit zone spread. Final state of one replica is not highly available. Load-balancer health probes depend on SQL, so a SQL outage removes all backends. |
| TLS | Self-signed certificate expires after 30 days. No managed renewal, trusted custom domain, or TLS termination tier. |
| Identity | Basic authentication is a shared demo credential, not per-user identity or authorization. No Entra web sign-in, MFA, user isolation or audit history. |
| Azure permissions | The runtime/NGroup user-assigned identity has AcrPull on the registry and Network Contributor on this new RG for backend networking. Its **SQL** permission is restricted, but the Azure networking role is broader than a production app should hold. |
| Secrets | Demo password and TLS key are secure ACI environment values, not Key Vault-backed rotation. Local generated files and trusted-certificate distribution require careful handling. |
| Network | SQL public networking is disabled; a private endpoint and private DNS link provide connectivity. No allow-all-Azure-services firewall rule is used. NAT/LB/public IPs/private endpoint have standing costs. |
| Observability | Instance headers, health checks and saved load-test results are provided. No centralized application telemetry, dashboard, alert rules or autoscaling metric pipeline is deployed. |
| Preview diagnostics | During a startup failure in this run, the NGroups-owned container log API returned `{}`, while standalone initializer logs worked. ARM per-container state/events still exposed restarts. Centralized log collection should be validated before production. |
| Deployment lifecycle | Manual NGroup update mode; updating the profile or reusing an image tag does not roll existing groups automatically. No CI/CD, draining workflow or automated rollback. |
| Load test | One client location, fixed concurrency, a short closed-loop workload, one trial per count, and a small shared DB. Results include network/TLS overhead and are not proof of linear scalability. |
| UI/API | Shared task list, first 100 tasks only, no pagination or multi-user ownership. No production rate limits or application-layer WAF. |

NGroups scaling, maintenance, and any external autoscaler should be designed
separately from Azure SQL capacity planning. If native demand-driven autoscaling
were the primary goal rather than demonstrating ACI NGroups, Azure Container Apps
or AKS would be alternatives, but neither substitutes for the requested ACI test.

## Costs

Example public retail rates retrieved from the Azure Retail Prices API during
planning (USD; verify the rates for your selected region and agreement):

- ACI Standard: $0.0405/vCPU-hour + $0.00445/GiB-hour.
- At 1 vCPU / 1.5 GiB, approximately $0.047175 per replica-hour,
  or $34.44 per replica for a 730-hour month.
- ACR Basic: $0.1666/day, about $5/month.
- Standard IPv4 public address: $0.005/hour each; two addresses, about $7.30/month.

Those verified components alone total about **$46.83/month at one replica** or
**$184.58/month at five replicas**. They **exclude SQL, NAT Gateway, Load Balancer, private endpoint,
bandwidth, NAT/LB data processing and ACR builds**. The pricing API queries did
not return all those meters, so no exact total is claimed. A rough non-binding
planning envelope was $100-150/month for one replica or $240-300 for five.
Actual agreement prices, region rates and usage can differ.

Scaling back to one replica does **not** stop charges for the remaining app,
database, registry or networking. Delete the resource group when finished.

## Cleanup

Set these variables to your own target after verifying them. This deletes the
entire resource group and its SQL data:

```bash
export AZURE_SUBSCRIPTION_ID="<subscription-id>"
export AZURE_RESOURCE_GROUP="<resource-group>"
az group delete \
  --subscription "$AZURE_SUBSCRIPTION_ID" \
  --name "$AZURE_RESOURCE_GROUP" --yes --no-wait
```

NGroupsPreview registration is subscription-wide and is not reverted by deleting
the resource group.

## References

- [Microsoft Learn: Introduction to NGroups](https://learn.microsoft.com/azure/container-instances/container-instance-ngroups/container-instances-about-ngroups)
- [NGroups API template](https://learn.microsoft.com/azure/templates/microsoft.containerinstance/2024-11-01-preview/ngroups)
- [Container group profile API](https://learn.microsoft.com/azure/templates/microsoft.containerinstance/2024-11-01-preview/containergroupprofiles)
- [Azure SQL virtual network rules](https://learn.microsoft.com/azure/azure-sql/database/vnet-service-endpoint-rule-overview)
- [ACI managed identity](https://learn.microsoft.com/azure/container-instances/container-instances-managed-identity)
- [SQL CREATE USER: managed-identity SID uses client ID](https://learn.microsoft.com/sql/t-sql/statements/create-user-transact-sql)
- [Azure Retail Prices API](https://learn.microsoft.com/rest/api/cost-management/retail-prices/azure-retail-prices)
