"""Run the Locust load profile from one or more one-shot ACI load generators.

The generators are given only the public URL, credentials, the trusted certificate
and a load profile describing the total offered load; with ``--generators N`` each
runs an even share of the users. They neither scale nor inspect the web tier, so
whatever autoscaling is in place responds to the load on its own.
"""
import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from azure import (ROOT, RESULTS, RESOURCE_GROUP, SECRETS, az, cli_path, deployment, save_json,
                   validate_deployment_target)

LOADTEST = ROOT / "loadtest"
GENERATOR_PREFIX = "aci-loadtest-locust"
sys.path.insert(0, str(LOADTEST))
from profile_schema import validate_profile  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default=str(LOADTEST / "profile.json"), help="Load profile JSON")
    parser.add_argument("--cpu", type=int, default=4, choices=range(1, 5), help="vCPUs/processes per generator")
    parser.add_argument("--generators", type=int, default=1, choices=range(1, 11),
                        help="Independent generators sharing the profile's users")
    parser.add_argument("--tag", default="v1", help="Load generator image tag")
    parser.add_argument("--skip-build", action="store_true", help="Reuse an existing image tag")
    parser.add_argument("--no-wait", action="store_true", help="Start the run and return immediately")
    args = parser.parse_args()
    profile = validate_profile(json.loads(Path(args.profile).read_text()))

    saved = json.loads((RESULTS / "deployment.json").read_text())
    validate_deployment_target(saved)
    credentials = json.loads((SECRETS / "credentials.json").read_text())
    if not args.skip_build:
        print("Building the load generator image in Azure Container Registry", flush=True)
        az("acr", "build", "--resource-group", RESOURCE_GROUP, "--registry", saved["registryName"],
           "--image", f"loadtest:{args.tag}", "--file", cli_path(LOADTEST / "Dockerfile"),
           cli_path(LOADTEST), capture=False)
    previous = az("container", "list", "--resource-group", RESOURCE_GROUP, "--query",
                  f"[?starts_with(name, '{GENERATOR_PREFIX}')].name", "-o", "json") or []
    for name in previous:
        print(f"Deleting the previous load generator {name}", flush=True)
        az("container", "delete", "--resource-group", RESOURCE_GROUP, "--name", name, "--yes", "-o", "none")

    params = {"registryName": saved["registryName"]}
    deployment("loadtest", "loadtest.bicep", {**params, "deployContainer": False})
    full = {**params, "image": f'{saved["registryServer"]}/loadtest:{args.tag}', "targetUrl": saved["url"],
            "demoUser": credentials["demoUser"], "demoPassword": credentials["demoPassword"],
            "caCertificate": (SECRETS / "tls.crt").read_text(), "profile": profile, "cpu": args.cpu,
            "generators": args.generators, "logAnalyticsWorkspaceName": saved.get("autoscaler", {}).get("logAnalyticsWorkspace", "")}
    for attempt in range(1, 4):
        try:
            started = datetime.now(timezone.utc)
            print(f"Starting the load generator (attempt {attempt})", flush=True)
            outputs = deployment("loadtest", "loadtest.bicep", full)
            break
        except RuntimeError as error:
            # New AcrPull assignments can take minutes to reach the image pull path.
            if attempt == 3:
                raise
            print(f"Retrying after RBAC propagation delay: {str(error)[:300]}", flush=True)
            time.sleep(60)
    planned = sum(stage["durationSeconds"] for stage in profile["stages"])
    names = outputs["containerGroupNames"]
    run = {"startedAt": started.isoformat(), "plannedSeconds": planned, "profile": profile,
           "generators": names, "cpu": args.cpu}
    save_json(RESULTS / "loadtest-run.json", run, private=True)
    print(f"Load test started at {run['startedAt']}; planned duration {planned}s", flush=True)
    if args.no_wait:
        for name in names:
            print(f"Follow with: az container logs -g {RESOURCE_GROUP} -n {name}", flush=True)
        return

    deadline = time.monotonic() + planned + 900
    finished = {}
    while len(finished) < len(names):
        if time.monotonic() > deadline:
            raise TimeoutError("Load generators did not finish in time")
        time.sleep(60)
        for name in names:
            if name in finished:
                continue
            state = az("container", "show", "--resource-group", RESOURCE_GROUP, "--name", name,
                       "--query", "containers[0].instanceView.currentState", "-o", "json") or {}
            print(f"{name}: {state.get('state')} {state.get('detailStatus', '')}", flush=True)
            if state.get("state") == "Terminated":
                finished[name] = {"finishedAt": state.get("finishTime"), "exitCode": state.get("exitCode")}
    run["results"] = finished
    run["exitCode"] = max(result["exitCode"] or 0 for result in finished.values())
    save_json(RESULTS / "loadtest-run.json", run, private=True)
    for index, name in enumerate(names):
        logs = az("container", "logs", "--resource-group", RESOURCE_GROUP, "--name", name, raw=True)
        (RESULTS / f"locust-{index}.log").write_text(logs)
        print(f"===== {name} =====\n{logs[-4000:]}", flush=True)
    print(f"Locust exit code {run['exitCode']} (non-zero means request failures occurred). "
          "Full logs: .secrets/results/locust-<n>.log", flush=True)

if __name__ == "__main__":
    main()
