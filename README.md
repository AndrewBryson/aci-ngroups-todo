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

ACI "aci-ngroup-autoscaler" (0.25 vCPU / 0.5 GiB, same subnet, own identity)
  every N seconds: Azure Monitor CpuUsage/MemoryUsage per member
  -> autoscale rules -> PATCH NGroup elasticProfile.desiredCount
  stdout decision logs -> Log Analytics "log-ngtodo-autoscaler"

ACI "aci-loadtest-locust-<n>" (one-shot, outside the VNet, own pull identity)
  Locust: configured load profile -> public load balancer (knows nothing of replicas)
  logs -> Log Analytics (when the autoscaler workspace exists)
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
- Graceful shutdown (see [lifecycle.js](lifecycle.js)): on `SIGTERM`/`SIGINT` the
  server immediately fails `/healthz` with 503 so the load balancer probe (5 s x 2)
  takes it out of rotation, keeps serving for `SHUTDOWN_DRAIN_SECONDS` (default 15)
  while sending `Connection: close` so keep-alive clients reconnect to another
  replica, then stops accepting connections, lets in-flight requests finish, closes
  the SQL pool and exits 0. `SHUTDOWN_TIMEOUT_SECONDS` (default 30) forces exit if
  requests hang. Repeated signals are ignored. Keep drain + in-flight time below
  the platform's stop grace period, or the container is killed before it finishes.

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
- [loadtest/](loadtest): [Locust](https://locust.io) load test. The
  [locustfile](loadtest/locustfile.py) generates load from a
  [profile](loadtest/profile.json) and knows nothing about replicas.
  [scripts/run_loadtest.py](scripts/run_loadtest.py) runs it from a one-shot ACI
  ([infra/loadtest.bicep](infra/loadtest.bicep)). See [Load test](#load-test).
- [scripts/azure.py](scripts/azure.py): shared helpers and a manual-scale CLI.
- [autoscaler/](autoscaler): optional metric-driven autoscaler orchestrator,
  deployed by [scripts/deploy_autoscaler.py](scripts/deploy_autoscaler.py) with
  [infra/autoscaler.bicep](infra/autoscaler.bicep). See [Autoscaler](#autoscaler).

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
python3 scripts/deploy_autoscaler.py --interval 60
python3 scripts/run_loadtest.py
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

## Load test

The load test uses [Locust](https://locust.io) (open source, pinned in
[loadtest/requirements.txt](loadtest/requirements.txt)). It is purely
configuration driven: it knows the target URL, credentials, the certificate to
trust and a load profile. It does **not** scale, count or inspect replicas, so
whatever autoscaling is in place reacts to the load on its own.

[loadtest/profile.json](loadtest/profile.json) defines:

| Setting | Meaning |
| --- | --- |
| `stages[]` | Ordered `{durationSeconds, users, spawnRate}` steps, run by a Locust `LoadTestShape`; the test stops after the last stage. |
| `iterationsPerUserPerSecond` | Fixed pacing per user. Offered load is `users x rate` iterations per second, independent of how many servers answer. If an iteration takes longer than its interval (an overloaded target), that user falls behind by at most one interval rather than bursting to catch up, so offered load does dip under saturation. |
| `scenarios` | Weighted mix: `pageLoad` (`/`, `/app.js`, `/style.css`), `listTodos` (`GET /api/todos`) and `crud` (create, read, update, delete one todo). |
| `newConnectionPerIteration` | Default `true`: each iteration uses a new TCP/TLS connection, like a new visitor, so the layer-4 load balancer can place it on any healthy backend. |

Override the profile with `LOADTEST_PROFILE` (JSON) or `LOADTEST_PROFILE_FILE`.
Every 30 seconds (`LOADTEST_SNAPSHOT_SECONDS`) the master prints a one-line JSON
`loadtest_snapshot` with users, requests/s, failures/s and p50/p95 latency. The
final Locust summary follows at the end. Locust exits non-zero if any request
failed. TLS verification is always on (`LOADTEST_CA_FILE` adds the demo's
self-signed certificate to the trusted roots), and there are no automatic retries.

Run it in Azure (recommended; the generator is in-region and independent of the
workstation's network):

```bash
python3 scripts/run_loadtest.py                    # loadtest/profile.json, 1 x 4 vCPU
python3 scripts/run_loadtest.py --generators 4     # same total load, split over 4 generators
python3 scripts/run_loadtest.py --profile my.json --cpu 2 --no-wait
```

This builds `loadtest:<tag>` from the official `locustio/locust` image with ACR
Tasks and deletes any previous run. It then deploys `--generators` one-shot ACIs
`aci-loadtest-locust-<n>`, outside the VNet, each with one Locust worker process
per vCPU. The profile always describes the **total** offered load; generator `n`
of `N` runs its share of each stage's users (`LOADTEST_GENERATOR_INDEX` /
`LOADTEST_GENERATOR_COUNT`). Generators are independent (no Locust master/worker
networking), so their snapshots and summaries are per generator. The launcher waits
for all of them and saves each log to `.secrets/results/locust-<n>.log`, with run
metadata in `.secrets/results/loadtest-run.json`.

Size the generators from measurement: with a new TLS connection per iteration the
generator spends roughly five times more CPU per iteration than the app does
(about 20 vs 4 millicores per iteration/s in the reference run), so one 4 vCPU
generator offers at most about 150-200 iterations/s.

Run it locally against any HTTPS endpoint:

```bash
python3 -m venv .venv && .venv/bin/pip install -r loadtest/requirements.txt
cd loadtest
LOADTEST_USER=demo LOADTEST_PASSWORD=... LOADTEST_CA_FILE=../.secrets/tls.crt \
  ../.venv/bin/locust --host https://<hostname>
```

Locust's `--processes` is fork based and unavailable on Windows; use a single
process or `--master`/`--worker` there.

When the autoscaler (and so its Log Analytics workspace) is deployed, the
generators also send their logs to that workspace; the ACI logs API alone
returns only the tail of a long run. Correlate the load with scaling using the
autoscaler's decision logs in Log Analytics and the web containers' Azure
Monitor metrics. The anonymized findings
are in [results/REPORT.md](results/REPORT.md). Private files under
`.secrets/results/` contain identifiable resource details and must not be published.

## Autoscaler

NGroups has no demand-based autoscaler, so [autoscaler/](autoscaler) provides one.
It reproduces the **Azure Monitor autoscale** model used by App Service plans and
VM scale sets, and runs as a separate, always-on ACI container group named
`aci-ngroup-autoscaler`. ACI has no cron trigger, so the container runs a control
loop every `--interval` seconds (10-3600, default 60).

Deploy after `scripts/deploy.py` (reuses `.secrets/results/deployment.json`):

```bash
python3 scripts/deploy_autoscaler.py --interval 60            # live scaling
python3 scripts/deploy_autoscaler.py --interval 30 --dry-run  # log decisions only
az container logs -g "$AZURE_RESOURCE_GROUP" -n aci-ngroup-autoscaler --follow
az container stop  -g "$AZURE_RESOURCE_GROUP" -n aci-ngroup-autoscaler  # suspend
az container start -g "$AZURE_RESOURCE_GROUP" -n aci-ngroup-autoscaler  # resume
```

Each loop, the autoscaler:

1. Reads the NGroup's `desiredCount` and every owned member (GET per member for
   `instanceView`). If a scale operation is still in progress (NGroup or member
   provisioning not settled, or the member count differs from `desiredCount`), it
   skips the evaluation, as Azure autoscale does. After `SCALE_TIMEOUT_SECONDS`
   (default 900) of no progress, it evaluates anyway.
2. Reads `CpuUsage` (millicores) and `MemoryUsage` (bytes) from Azure Monitor at a
   1-minute grain for each running member. It sums them across containers and converts
   them to **`CpuPercentage`** and **`MemoryPercentage`** of the member's allocated
   vCPU/GiB (limits, otherwise requests). Members inside `instanceWarmupSeconds` are
   excluded.
3. Evaluates the active profile and PATCHes `elasticProfile.desiredCount`.

### Policy and Azure autoscale semantics

The policy is [autoscaler/policy.json](autoscaler/policy.json). Its shape mirrors
Azure autoscale settings, and its defaults copy the portal's (10-minute window,
5-minute cooldown, change by 1):

| Rule | Condition | Action |
|---|---|---|
| Scale out | avg CPU > 70% over 10 min | +1, cooldown 5 min |
| Scale out | avg memory > 80% over 10 min | +1, cooldown 5 min |
| Scale in | avg CPU < 30% over 10 min | -1, cooldown 5 min |
| Scale in | avg memory < 60% over 10 min | -1, cooldown 5 min |

Capacity: minimum 1, maximum 5, default 1. The deploy script enforces the demo's
five-replica limit.

Reproduced behaviour:

- **Profiles**: one default profile plus optional recurrence profiles
  (`{"days": [...], "start": "08:00", "end": "18:00", "timeZone": "Europe/London"}`),
  including overnight windows. A matching recurrence profile wins, and its
  `capacity` bounds are enforced immediately. Unlike Azure, a recurrence profile
  without `rules` inherits the default profile's rules.
- **Rules**: `metric`, `statistic` across instances (`Average|Maximum|Minimum`),
  `timeAggregation` over the window (`Average|Maximum|Minimum|Last`),
  `timeWindowMinutes`, `operator`, `threshold`, `direction`, `type`
  (`ChangeCount|PercentChangeCount|ExactCount`), `value` and `cooldownMinutes`.
  A rule needs data for at least half its window to act.
- **Scale out if ANY** increase rule is met (the largest result wins).
  **Scale in only if ALL** decrease rules are met and no increase rule is met (the
  most conservative result wins).
- **Cooldown** after any scale action. Changes made by someone else (manual
  `scripts/azure.py`, a redeployment) are detected and also start a cooldown.
- **Flapping protection**: before scaling in, the metric is projected onto the
  smaller count (`value * current / new`). If an increase rule would then fire,
  the scale-in is reduced or skipped.
- **Default capacity** is applied when no metric data is available.
- The metric window ends at the newest datapoint, to absorb Azure Monitor
  ingestion latency (typically 1-3 minutes).

### Orchestrator runtime

- Standard-library Python. The image is built by ACR Tasks from
  [autoscaler/Dockerfile](autoscaler/Dockerfile) and runs as a non-root user.
- A dedicated user-assigned identity with AcrPull and a **custom role scoped to
  this resource group**: NGroup read/write, container group and profile read,
  metrics read, plus the identity-assign, subnet-join and LB-pool-join actions
  that ARM linked-access checks may require when an NGroup is updated. No
  Contributor role is assigned.
- Structured JSON logs for every evaluation (rule values, met, cooldown, reason)
  and every scale action, visible with `az container logs`. ACI also ships them to
  the Log Analytics workspace `log-ngtodo-autoscaler` (PerGB2018, 30-day retention,
  `logRetentionDays`), table `ContainerInstanceLog_CL`, for example:

  ```kusto
  ContainerInstanceLog_CL
  | where ContainerGroup_s == "aci-ngroup-autoscaler"
  | extend e = parse_json(Message)
  | extend event = tostring(e.event)
  | where event in ("evaluate", "scale")
  | project TimeGenerated, event, e
  ```

  ACI's log integration only supports workspace-key ingestion, so the template
  reads the workspace's shared key at deployment time. Nothing else (alerts,
  workbooks) is configured on these logs yet.
- ARM retries with exponential backoff that honours `Retry-After` on
  429/5xx responses, and follows list pagination.
- Liveness: an exec probe fails when the loop has not completed for
  `max(180s, 3 x interval)`, and ACI restarts the container.
- State (last scale time and count) is kept on an `emptyDir` volume, which
  survives container crashes but not group re-creation. Without state, scale-in
  waits one cooldown after start-up. The preview NGroups API returns no
  `systemData`, so there is no ARM-side record of the last scale time.

Run one evaluation locally against a deployment, without scaling:

```bash
SUBSCRIPTION_ID=<id> RESOURCE_GROUP=<rg> AZURE_AUTH=azure-cli DRY_RUN=true \
AUTOSCALE_POLICY_FILE=autoscaler/policy.json STATE_PATH=/tmp/ngas/state.json \
python3 autoscaler/autoscaler.py --once
```

Unit tests: `python3 -m unittest discover -s test -p "test_*.py"`.

### Autoscaler considerations

- **CPU is the useful signal for this app; memory rarely is.** Node.js uses
  about 50 MB of the 1.5 GiB (about 3%), so the memory rules mostly act as a
  guard. Because scale-in needs ALL decrease rules, a memory scale-in threshold
  that is too low (or a leak) will block scale-in. The shared 5-DTU SQL database
  saturates first for CRUD-heavy traffic (the reference load test therefore uses a
  page-heavy mix and peaked at 29% DTU). Adding replicas cannot fix a SQL
  bottleneck, and a CPU-only autoscaler will not see it. Consider SQL DTU %,
  request latency, or load-balancer metrics as additional signals.
- **Single-threaded Node.js caps CPU below 100%.** A saturated 1 vCPU replica
  plateaued at about 830 millicores (83%) in the load test. A scale-out threshold
  above that would never fire; keep CPU thresholds well below the observed
  saturation point, or run one worker per vCPU if you give replicas more CPU.
- **Reaction time = metric window + ingestion lag + cooldown + ACI cold start.**
  Measured: about 11 minutes from the load step to the first scale-out (new
  member running about 45 seconds later), then one step per 5-minute cooldown;
  scale-in started about 9 minutes after load dropped.
  Shorten `timeWindowMinutes` for faster reaction (and more noise). Intervals
  below 60 seconds add ARM calls but no new information, because the metrics
  grain is 1 minute.
- **Scale-in relies on the app draining.** NGroups chooses which member to delete,
  and the layer-4 load balancer does not drain connections itself. The app
  therefore fails its health probe and drains on `SIGTERM` (see
  [Application](#application)). In the reference run, two scale-ins under load
  (about 150 requests/s) produced zero client errors. The member's ARM resource
  disappears within seconds of the scale-in request, so its shutdown logs cannot
  be read through the ACI logs API afterwards; the ACI grace period before
  `SIGKILL` is not documented. Keep client retries for idempotent requests.
- **Redeploying `workload.bicep` resets `desiredCount`** to its `count`
  parameter. The autoscaler treats this as an external change and re-evaluates
  after the cooldown.
- **Single orchestrator, no leader election.** Run exactly one instance. Each
  loop makes about `2 x members + 2` ARM reads, well within ARM limits.
- **The orchestrator is a single point of failure for scaling**, but not for
  serving: if it stops, the NGroup keeps its last count. Its logs are in Log
  Analytics, so an alert on missing `evaluate` events or `level=error` is a
  natural next step (not deployed).
- **Cost guardrails**: `maximum` is the spend cap, at about $34/month per extra
  replica plus about $9/month for the 0.25 vCPU orchestrator. Check ACI regional
  vCPU quota before raising `maximum`, and remember the template's 1-5 limit.
- **Preview dependency**: NGroups `2024-11-01-preview` behaviour (PATCH semantics,
  member ownership field) can change. The custom role's join/assign actions are a
  conservative superset and have not been minimised against the live API.

## Gaps and limitations

| Area | Gap / consequence |
|---|---|
| Demand autoscaling | NGroups has no built-in demand autoscaler. The optional [autoscaler](#autoscaler) adds CPU/memory-driven scaling from an external ACI orchestrator. `maintainDesiredCount=true` only replaces deleted members; that is not demand autoscaling. |
| Autoscaler limits | Platform metrics only (no SQL/latency signals), scale-in graceful only as far as the app drains within ACI's undocumented stop grace period, roughly 11 minutes to first react, a single orchestrator instance, and state lost if the orchestrator group is re-created. See [Autoscaler considerations](#autoscaler-considerations). |
| Scale-out latency | New ACI groups need allocation, image pull, managed identity initialization and DB pool warm-up. Scaling is not instantaneous: in the load test the single replica was saturated for about 11 minutes before the first new replica arrived, and almost all request failures (0.19% of the run) occurred in that window. Use `minimum`/schedule profiles for predictable peaks. |
| Shared database | Basic SQL provides 5 DTU shared by every replica. More web instances do not add SQL capacity and can increase contention. Each replica's connection pool is capped at five; five replicas allow 25 pooled connections. |
| Preview | This subscription exposes NGroups through `2024-11-01-preview`. Its live LB reference expects `resource: {id: ...}`, while the published Bicep schema says string; the template documents that narrow schema workaround. Check region, feature registration, API versions and production support before relying on it. Newer Learn templates do not imply those versions are enabled for this subscription. |
| Availability | Single-region demo, no geo-failover or explicit zone spread. Final state of one replica is not highly available. Load-balancer health probes depend on SQL, so a SQL outage removes all backends. |
| TLS | Self-signed certificate expires after 30 days. No managed renewal, trusted custom domain, or TLS termination tier. |
| Identity | Basic authentication is a shared demo credential, not per-user identity or authorization. No Entra web sign-in, MFA, user isolation or audit history. |
| Azure permissions | The runtime/NGroup user-assigned identity has AcrPull on the registry and Network Contributor on this new RG for backend networking. Its **SQL** permission is restricted, but the Azure networking role is broader than a production app should hold. |
| Secrets | Demo password and TLS key are secure ACI environment values, not Key Vault-backed rotation. Local generated files and trusted-certificate distribution require careful handling. |
| Network | SQL public networking is disabled; a private endpoint and private DNS link provide connectivity. No allow-all-Azure-services firewall rule is used. NAT/LB/public IPs/private endpoint have standing costs. |
| Observability | Instance headers, health checks, saved load-test results, and autoscaler plus load-generator logs in Log Analytics. Web replica logs are not centralized, and no application telemetry, dashboard or alert rules are deployed. |
| Preview diagnostics | During a startup failure in this run, the NGroups-owned container log API returned `{}`, while standalone initializer logs worked. ARM per-container state/events still exposed restarts. Centralized log collection should be validated before production. |
| Deployment lifecycle | Manual NGroup update mode; updating the profile or reusing an image tag does not roll existing groups automatically. Replicas drain on `SIGTERM`, but there is no CI/CD or automated rollback. |
| Load test | Locust generators in the same region, one run per profile, and a small shared DB. Pacing is fixed per user, so offered load dips when the target saturates. Generators are independent, so statistics are per generator. Results include network/TLS overhead and are not proof of linear scalability. |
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
