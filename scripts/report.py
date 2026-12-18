import json

from azure import ROOT, RESULTS


def main():
    run = json.loads((RESULTS / "loadtest.json").read_text())
    stages = run["stages"]
    if [stage["runningInstances"] for stage in stages] != [1, 2, 3, 4, 5]:
        raise RuntimeError("The report requires completed stages for all counts 1 through 5")
    table = [
        "| Running web instances | Successful requests | CRUD workflows | Requests/s | Workflows/s | p50 ms | p95 ms | p99 ms | Errors |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for stage in stages:
        latency = stage["latencyMs"]
        table.append(
            f'| {stage["runningInstances"]} | {stage["successfulRequests"]} | '
            f'{stage["completedCrudWorkflows"]} | {stage["requestsPerSecond"]:.2f} | '
            f'{stage["workflowsPerSecond"]:.2f} | {latency["p50"]:.2f} | '
            f'{latency["p95"]:.2f} | {latency["p99"]:.2f} | {sum(stage["errors"].values())} |'
        )
    baseline = stages[0]["requestsPerSecond"]
    ratio = stages[-1]["requestsPerSecond"] / baseline if baseline else 0
    counts_verified = all(
        len(stage["containerGroups"]) == stage["runningInstances"]
        and len(stage["requestsByInstance"]) == stage["runningInstances"]
        and stage["ngroupDesiredCountAfterTest"] == stage["runningInstances"]
        for stage in stages
    )
    total = sum(stage["successfulRequests"] for stage in stages)
    errors = sum(sum(stage["errors"].values()) for stage in stages)
    lines = [
        "# Deployed ACI NGroups CRUD load-test results",
        "",
        '- **Database:** Azure SQL Basic, 5 DTU, 2 GiB; Entra-only auth; private endpoint.',
        '- **Web replica:** one ACI container group, one web container, 1 vCPU / 1.5 GiB.',
        "",
        "## Measured results",
        "",
        *table,
        "",
        f'**Total:** {total:,} successful HTTP requests; {errors} recorded errors.',
        f'**1-to-5 request-rate ratio:** {ratio:.2f}x.',
        "",
        f'Actual running member count and traffic-to-every-replica checks: **{"PASS" if counts_verified else "FAIL"}**.',
        f'Final running web instances: **{run.get("finalRunningInstances", "not verified")}**.',
        "",
        "## Method and interpretation",
        "",
        f'{run["concurrency"]} concurrent workers per stage, '
        f'{run["durationSeconds"]} seconds per stage, counts 1, 2, 3, 4, 5 in order.',
        "Each workflow performs POST, GET, PUT, GET, DELETE against the deployed "
        "application and asserts the created and updated values. Ten warm-up workflows "
        "per stage are excluded. Rows are deleted at workflow completion.",
        "",
        "The local load generator uses a fresh TLS connection per CRUD workflow. "
        "The Standard Load Balancer chooses backends per connection, so a workflow "
        "is normally sticky but subsequent workflows can reach other replicas. "
        "The generated certificate is trusted explicitly and its hostname verified.",
        "",
        "Per-request latency includes client/network/TLS overhead. The first request "
        "in a workflow includes TCP/TLS setup; later requests reuse that connection. "
        "Throughput uses actual elapsed time, including in-flight completion after "
        "the start window closes. No automatic retries mask failed requests.",
        "",
        "NGroups members were filtered by ARM `properties.orchestrationProfile.id`, "
        "individually fetched because LIST omits runtime instanceView, and checked for "
        "Succeeded/Running, and compared before and after the test. Live `/healthz` "
        "responses verified SQL readiness and all expected backend identities. "
        "The raw JSON includes member resource names, per-instance request counts, "
        "HTTP status distributions and failures.",
        "",
        "This is a simple fixed-concurrency smoke benchmark, not maximum sustainable "
        "capacity, an SLA, or a statistical scaling study. Web CPUs, SQL capacity, "
        "network latency, client concurrency and TLS overhead can each limit gains. "
        "The small shared SQL database is a potential bottleneck, not an automatically "
        "proven cause of any plateau without supporting telemetry.",
        "",
        "## Per-instance traffic evidence",
        "",
    ]
    for stage in stages:
        lines += [f'### {stage["runningInstances"]} running instances', ""]
        lines += [f'- Instance {index}: {count} successful requests'
                  for index, count in enumerate(sorted(stage["requestsByInstance"].values()), 1)]
        lines += [""]
    metrics_path = RESULTS / "sql-metrics.json"
    if metrics_path.exists():
        metrics = json.loads(metrics_path.read_text())
        lines += [
            "## SQL platform telemetry",
            "",
            "Azure Monitor one-minute metrics sampled across the test window:",
            "",
            "| Metric | Observed maximum % | Samples |",
            "|---|---:|---:|",
        ]
        dtu_peak = None
        for metric in metrics.get("value", []):
            samples = [point for series in metric.get("timeseries", [])
                       for point in series.get("data", []) if point.get("maximum") is not None]
            if samples:
                if metric["name"]["value"] == "dtu_consumption_percent":
                    dtu_peak = max(point["maximum"] for point in samples)
                lines.append(
                    f'| {metric["name"]["value"]} | '
                    f'{max(point["maximum"] for point in samples):.1f} | {len(samples)} |'
                )
        lines += [
            "",
            f"Observed DTU peak: {dtu_peak if dtu_peak is not None else 'unavailable'}%. "
            "Interpret throughput together with this utilization evidence instead of "
            "assuming database saturation. A fixed number of closed-loop workers "
            "limits offered load when client-observed round-trip/TLS latency dominates. "
            "A higher-concurrency, region-local generator and more trials would be "
            "needed to characterize maximum scaling. Metrics are coarse one-minute "
            "aggregates and may not expose shorter spikes.",
            "",
            "Raw SQL metrics are stored locally under `.secrets/results/`.",
            "",
        ]
    lines += [
        "## Autoscaling and operational gaps",
        "",
        "**No demand-driven autoscaler is deployed.** The test explicitly PATCHes "
        "NGroups `elasticProfile.desiredCount`. `maintainDesiredCount=true` maintains "
        "the requested population; it is not CPU-, request-, or queue-driven scaling. "
        "An external controller would need demand metrics, managed-identity control-plane "
        "access, thresholds, min/max replicas, hysteresis, cooldown, startup/drain "
        "handling, retries and cost/quota safeguards.",
        "",
        "Other demo gaps: preview API, one region, no explicit zone spread, shared "
        "5-DTU database, one replica left running, self-signed 30-day TLS, shared "
        "Basic-auth credential, no app-level multi-user isolation, no production "
        "telemetry or CI/CD, and manual profile update/rollout lifecycle. "
        "The NGroup/runtime identity's Network Contributor role is scoped to the "
        "new RG but is broader than ideal for a production application.",
        "",
        "See [the full guide](../README.md) for security details, costs, deployment "
        "commands, limitations and cleanup. Raw results and deployment metadata "
        "are stored locally under `.secrets/results/` and must not be published.",
        "",
        "## Cleanup",
        "",
        "Paid resources remain even with only one web replica. Delete the demo "
        "and its SQL data when no longer needed:",
        "",
        "```bash",
        'az group delete --subscription "$AZURE_SUBSCRIPTION_ID" \\',
        '  --name "$AZURE_RESOURCE_GROUP" --yes --no-wait',
        "```",
        "",
    ]
    path = ROOT / "results/REPORT.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines))
    print("\n".join(table))
    print(f"\nReport saved: {path}")


if __name__ == "__main__":
    main()
