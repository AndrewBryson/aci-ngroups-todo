# Autoscaling load-test results (Locust + NGroups autoscaler)

Anonymized results of one run of [loadtest/profile.json](../loadtest/profile.json)
against a fresh deployment in a single Azure region. Times are UTC clock
minutes from the run, with resource names removed.

## Setup

- **Web tier:** ACI NGroup, 1 vCPU / 1.5 GiB per replica, Node.js over HTTPS behind a
  Standard Load Balancer (probe `/healthz`, 5 s x 2). Graceful shutdown: drain 15 s,
  timeout 30 s.
- **Database:** Azure SQL Basic (5 DTU), private endpoint.
- **Autoscaler:** separate 0.25 vCPU ACI, `--interval 60`, the default
  [policy](../autoscaler/policy.json): min 1 / max 5 / default 1. Scale out +1 when
  average CPU is above 70% (or memory above 80%) over 10 minutes. Scale in -1 when
  CPU is below 30% **and** memory below 60% over 10 minutes. Cooldown is 5 minutes.
- **Load:** 5 independent Locust 2.48 generators (4 vCPU each) in the same region,
  outside the VNet. They know only the URL and the profile, not the replicas.
  - Each iteration opens a new TLS connection.
  - Mix: `pageLoad` 50 (3 requests), `listTodos` 2, `crud` 1 (POST/GET/PUT/DELETE).
  - Pacing: 1 iteration per user per second.

| Stage | Duration | Users (total) | Offered load |
|---|---:|---:|---:|
| warm-up | 3 min | 50 | ~50 iterations/s (~147 req/s) |
| peak | 30 min | 630 | ~630 iterations/s (~1,850 req/s) |
| low | 30 min | 50 | ~50 iterations/s (~147 req/s) |

### Calibration

The profile was sized from a 5-minute calibration run at 60 iterations/s:
- One replica used about 230 millicores, so roughly 3-4 millicores per iteration/s.
- The generator used about 20 millicores per iteration/s.

The peak was therefore sized to need about 2.4 vCPU of web capacity, and the low
stage about 0.2 vCPU.

## Scaling timeline

| Time | Event | Evidence |
|---|---|---|
| 15:55:30 | Peak stage starts (630 users) | Locust profile |
| ~15:58-16:12 | Replica 1 saturated at **~833 millicores (83%)**; p95 ~2.8 s; ~820 req/s served of ~1,850 offered | Azure Monitor `CpuUsage`, Locust |
| 16:06:29 | **Scale out 1 -> 2** (10-minute average CPU 71.4%) | autoscaler `scale` event |
| 16:07:14 | New member Succeeded (~45 s after the PATCH) | ARM member state |
| 16:07-16:10 | "Scale-out rule met but in cooldown" (average 78-83%) | autoscaler `evaluate` |
| 16:11:29 | **Scale out 2 -> 3** (average 79.1%) | autoscaler `scale` event |
| 16:12:14 | Third member Succeeded | ARM member state |
| 16:12-16:14 | Rule still met (average 72-77%) but in cooldown | autoscaler `evaluate` |
| 16:15-16:33 | Stable at 3 replicas; ~510-590 millicores each; 10-minute average fell to ~50%; no rule met | metrics, `evaluate` |
| 16:25:30 | Low stage starts (50 users) | Locust profile |
| 16:34:30 | **Scale in 3 -> 2** (average 25.9%) | autoscaler `scale` event |
| 16:35-16:38 | "Scale-in rules met but in cooldown" | autoscaler `evaluate` |
| 16:39:29 | **Scale in 2 -> 1** (average 9.35%) | autoscaler `scale` event |
| 16:40-16:56 | 1 replica; 10-minute average rose to ~22%; "already at minimum" | metrics, `evaluate` |

The peak settled at 3 replicas, not 4. Measured under saturation, cost was nearer
3 millicores per iteration/s, so 3 replicas at about 53% sat between the 30% and
70% thresholds. This is the intended steady state.

Memory stayed between 3.4% and 5.1% throughout. As expected for this app,
CPU drove every decision.

## Client results

| Metric | Value |
|---|---|
| Requests | ~2.19 million |
| Failures | 4,178 (0.19%) |
| Failures during the low stage and both scale-ins (16:31-16:56) | **0** |
| Low-stage latency (1-3 replicas) | p95 <= 60 ms at ~147 req/s |
| Whole-run p50 / p95 / p99 (per generator) | 21-34 ms / 3.0-3.1 s / 7.1-7.2 s (dominated by the saturated period) |
| SQL Basic DTU | peak 29% (no database bottleneck with this mix) |

### Failure breakdown

All failures occurred during the peak stage, before about 16:32. The cumulative
failure count in each generator's snapshots did not change from 16:31 to the end
of the run.

| Failure | Count |
|---|---:|
| `GET /` connect/read timeout | ~3,900 |
| `GET /api/todos` timeout | ~150 |
| `POST /api/todos` returned no response (status 0) | 74 |
| `GET /app.js` / `GET /style.css` timeout | ~35 |
| `GET /` connection refused | 5 |

Only 77 failures had occurred by 16:03 (10 minutes into the run).

The ACI logs API returned only the tail of each generator's log, so the
per-minute failure series before 16:31 was lost. The launcher now sends generator
logs to Log Analytics to prevent this. The failure types are timeouts on a
saturated single-threaded server, which fits the period from 15:58 until extra
capacity arrived (16:07-16:12). The run cannot rule out a smaller share during
the brief backend changes at scale-out, which is where the 5 refused connections
most plausibly came from.

## Graceful scale-in

- **Under load:** two scale-ins at about 147 req/s produced zero client errors.
  - Each load-balancer probe cycle is about 10 seconds.
  - An abruptly killed backend would keep receiving new connections for that
    long, so it would have produced timeouts or refusals.
- **Controlled test, no load:** a manual `desiredCount` 1 -> 2 was recorded as
  `external_change`. The autoscaler scaled back in after the 5-minute cooldown.
- **Logs not observable:** the removed member's ARM resource disappeared within
  about 4 s of the scale-in PATCH. Its `SIGTERM`/drain log lines therefore cannot
  be read via the ACI logs API.
- **Conclusion:** the zero-error result is strong indirect evidence, not a
  direct log proof. ACI's stop grace period is undocumented.

## Observations

- **Reaction time:** about 11 minutes from load step to first scale-out, and
  about 45 seconds for the new member to start. Then one step per 5-minute
  cooldown. Scale-in started about 9 minutes after load dropped. Full
  1 -> 3 -> 1 cycle: about 44 minutes. This matches Azure Monitor autoscale
  behaviour with the same window and cooldown.
- **Saturation ceiling:** single-threaded Node.js tops out at about 83% of 1 vCPU.
  Thresholds must stay below that, or the replica saturates without scaling.
- **Shorter windows** would cut the about 10-minute saturated period at the cost
  of more noise; schedule profiles suit known peaks.
- **Error budget:** 0.19% failed requests, all while capacity was catching up.
  Client retries for idempotent requests, or a higher `minimum` for known peaks,
  would remove most of them.

This is one run, not a statistical study. Generators were in the same region,
and results include TLS handshake cost per iteration.
