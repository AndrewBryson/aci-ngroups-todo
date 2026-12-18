"""Build and deploy the NGroup autoscaler orchestrator as a separate ACI."""
import argparse
import json
import time
from pathlib import Path

from azure import (ROOT, RESULTS, RESOURCE_GROUP, az, cli_path, deployment, save_json,
                   validate_deployment_target)

AUTOSCALER = ROOT / "autoscaler"


def load_policy(path):
    import sys
    sys.path.insert(0, str(AUTOSCALER))
    from engine import validate_policy
    policy = json.loads(Path(path).read_text())
    validate_policy(policy, hard_maximum=5)
    return policy


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=int, default=60,
                        help="Evaluation interval in seconds (10-3600, default 60)")
    parser.add_argument("--policy", default=str(AUTOSCALER / "policy.json"), help="Autoscale policy JSON")
    parser.add_argument("--tag", default="v1", help="Autoscaler image tag")
    parser.add_argument("--dry-run", action="store_true", help="Log decisions without scaling")
    parser.add_argument("--skip-build", action="store_true", help="Reuse an existing image tag")
    args = parser.parse_args()
    if not 10 <= args.interval <= 3600:
        parser.error("--interval must be between 10 and 3600 seconds")
    # The web workload template and scripts limit this demo to five replicas.
    policy = load_policy(args.policy)

    path = RESULTS / "deployment.json"
    saved = json.loads(path.read_text())
    validate_deployment_target(saved)
    image = f'{saved["registryServer"]}/autoscaler:{args.tag}'
    if not args.skip_build:
        print("Building the autoscaler image in Azure Container Registry", flush=True)
        az("acr", "build", "--resource-group", RESOURCE_GROUP, "--registry", saved["registryName"],
           "--image", f"autoscaler:{args.tag}", "--file", cli_path(AUTOSCALER / "Dockerfile"),
           cli_path(AUTOSCALER), capture=False)

    params = {"registryName": saved["registryName"], "subnetId": saved["subnetId"],
              "intervalSeconds": args.interval, "dryRun": args.dry_run, "policy": policy}
    print("Deploying autoscaler identity and RBAC", flush=True)
    deployment("autoscaler", "autoscaler.bicep", {**params, "deployContainer": False})
    for attempt in range(1, 4):
        try:
            print(f"Deploying autoscaler container (attempt {attempt})", flush=True)
            outputs = deployment("autoscaler", "autoscaler.bicep", {**params, "image": image}, preview=True)
            break
        except RuntimeError as error:
            # New role assignments can take minutes to propagate to ACR image pulls.
            if attempt == 3:
                raise
            print(f"Retrying after RBAC propagation delay: {str(error)[:300]}", flush=True)
            time.sleep(60)
    save_json(path, {**json.loads(path.read_text()), "autoscaler": {
        "containerGroup": outputs["containerGroupName"], "image": image,
        "intervalSeconds": args.interval, "dryRun": args.dry_run,
        "logAnalyticsWorkspace": outputs["logAnalyticsWorkspaceName"],
        "logAnalyticsCustomerId": outputs["logAnalyticsCustomerId"]}}, private=True)
    print("Autoscaler deployed. Follow decisions with:", flush=True)
    print(f"  az container logs -g {RESOURCE_GROUP} -n {outputs['containerGroupName']} --follow", flush=True)
    print(f"Logs also flow to Log Analytics workspace {outputs['logAnalyticsWorkspaceName']} "
          "(table ContainerInstanceLog_CL; first ingestion can take several minutes).", flush=True)


if __name__ == "__main__":
    main()
