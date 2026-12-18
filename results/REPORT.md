# Deployed ACI NGroups CRUD load-test results

- **Database:** Azure SQL Basic, 5 DTU, 2 GiB; Entra-only auth; private endpoint.
- **Web replica:** one ACI container group, one web container, 1 vCPU / 1.5 GiB.

## Measured results

| Running web instances | Successful requests | CRUD workflows | Requests/s | Workflows/s | p50 ms | p95 ms | p99 ms | Errors |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 2275 | 455 | 37.21 | 7.44 | 281.84 | 501.59 | 568.10 | 0 |
| 2 | 2300 | 460 | 37.24 | 7.45 | 280.71 | 493.56 | 535.75 | 0 |
| 3 | 2305 | 461 | 37.69 | 7.54 | 279.96 | 497.24 | 531.31 | 0 |
| 4 | 2285 | 457 | 37.31 | 7.46 | 281.18 | 500.30 | 549.21 | 0 |
| 5 | 2290 | 458 | 37.10 | 7.42 | 279.95 | 498.11 | 535.09 | 0 |

**Total:** 11,455 successful HTTP requests; 0 recorded errors.
**1-to-5 request-rate ratio:** 1.00x.

Actual running member count and traffic-to-every-replica checks: **PASS**.
Final running web instances: **1**.

## Method and interpretation

10 concurrent workers per stage, 60 seconds per stage, counts 1, 2, 3, 4, 5 in order.
Each workflow performs POST, GET, PUT, GET, DELETE against the deployed application and asserts the created and updated values. Ten warm-up workflows per stage are excluded. Rows are deleted at workflow completion.

The local load generator uses a fresh TLS connection per CRUD workflow. The Standard Load Balancer chooses backends per connection, so a workflow is normally sticky but subsequent workflows can reach other replicas. The generated certificate is trusted explicitly and its hostname verified.

Per-request latency includes client/network/TLS overhead. The first request in a workflow includes TCP/TLS setup; later requests reuse that connection. Throughput uses actual elapsed time, including in-flight completion after the start window closes. No automatic retries mask failed requests.

NGroups members were filtered by ARM `properties.orchestrationProfile.id`, individually fetched because LIST omits runtime instanceView, and checked for Succeeded/Running, and compared before and after the test. Live `/healthz` responses verified SQL readiness and all expected backend identities. The raw JSON includes member resource names, per-instance request counts, HTTP status distributions and failures.

This is a simple fixed-concurrency smoke benchmark, not maximum sustainable capacity, an SLA, or a statistical scaling study. Web CPUs, SQL capacity, network latency, client concurrency and TLS overhead can each limit gains. The small shared SQL database is a potential bottleneck, not an automatically proven cause of any plateau without supporting telemetry.

## Per-instance traffic evidence

### 1 running instances

- Instance 1: 2275 successful requests

### 2 running instances

- Instance 1: 1065 successful requests
- Instance 2: 1235 successful requests

### 3 running instances

- Instance 1: 760 successful requests
- Instance 2: 770 successful requests
- Instance 3: 775 successful requests

### 4 running instances

- Instance 1: 550 successful requests
- Instance 2: 555 successful requests
- Instance 3: 590 successful requests
- Instance 4: 590 successful requests

### 5 running instances

- Instance 1: 445 successful requests
- Instance 2: 450 successful requests
- Instance 3: 460 successful requests
- Instance 4: 465 successful requests
- Instance 5: 470 successful requests

## SQL platform telemetry

Azure Monitor one-minute metrics sampled across the test window:

| Metric | Observed maximum % | Samples |
|---|---:|---:|
| dtu_consumption_percent | 22.0 | 12 |
| cpu_percent | 22.0 | 12 |
| physical_data_read_percent | 0.0 | 12 |
| log_write_percent | 16.0 | 12 |

Observed DTU peak: 22.0%. Interpret throughput together with this utilization evidence instead of assuming database saturation. A fixed number of closed-loop workers limits offered load when client-observed round-trip/TLS latency dominates. A higher-concurrency, region-local generator and more trials would be needed to characterize maximum scaling. Metrics are coarse one-minute aggregates and may not expose shorter spikes.

Raw SQL metrics are stored locally under `.secrets/results/`.

## Autoscaling and operational gaps

**No demand-driven autoscaler is deployed.** The test explicitly PATCHes NGroups `elasticProfile.desiredCount`. `maintainDesiredCount=true` maintains the requested population; it is not CPU-, request-, or queue-driven scaling. An external controller would need demand metrics, managed-identity control-plane access, thresholds, min/max replicas, hysteresis, cooldown, startup/drain handling, retries and cost/quota safeguards.

Other demo gaps: preview API, one region, no explicit zone spread, shared 5-DTU database, one replica left running, self-signed 30-day TLS, shared Basic-auth credential, no app-level multi-user isolation, no production telemetry or CI/CD, and manual profile update/rollout lifecycle. The NGroup/runtime identity's Network Contributor role is scoped to the new RG but is broader than ideal for a production application.

See [the full guide](../README.md) for security details, costs, deployment commands, limitations and cleanup. Raw results and deployment metadata are stored locally under `.secrets/results/` and must not be published.

## Cleanup

Paid resources remain even with only one web replica. Delete the demo and its SQL data when no longer needed:

```bash
az group delete --subscription "$AZURE_SUBSCRIPTION_ID" \
  --name "$AZURE_RESOURCE_GROUP" --yes --no-wait
```
