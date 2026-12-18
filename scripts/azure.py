import json
import os
from pathlib import Path
import shutil
import subprocess
import time

# On Windows the CLI is az.cmd, which subprocess cannot launch by bare name.
AZ_CLI = shutil.which("az") or "az"

ROOT = Path(__file__).resolve().parents[1]
SECRETS = ROOT / ".secrets"
RESULTS = SECRETS / "results"


def load_target(path):
    if not path.exists():
        return {}
    with path.open() as stream:
        target = json.load(stream)
    if not isinstance(target, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return target


TARGET = load_target(SECRETS / "target.json")
SUBSCRIPTION = TARGET.get("subscriptionId", "")
RESOURCE_GROUP = TARGET.get("resourceGroup", "")
LOCATION = TARGET.get("region", "")
BASE = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/{RESOURCE_GROUP}"
NGROUP = BASE + "/providers/Microsoft.ContainerInstance/nGroups/todo-web"
API = "2024-11-01-preview"
AUTOSCALER = "aci-ngroup-autoscaler"
AUTOSCALER_API = "2023-05-01"


def require_target():
    if not all(isinstance(value, str) and value.strip()
               for value in (SUBSCRIPTION, RESOURCE_GROUP, LOCATION)):
        raise ValueError("Configure subscriptionId, resourceGroup and region in .secrets/target.json")


def validate_deployment_target(deployment):
    require_target()
    expected = (SUBSCRIPTION, RESOURCE_GROUP, LOCATION)
    actual = tuple(deployment.get(key) for key in ("subscriptionId", "resourceGroup", "region"))
    if any(not isinstance(value, str) for value in actual) or tuple(
            value.lower() for value in actual) != tuple(value.lower() for value in expected):
        raise ValueError("Saved deployment does not match .secrets/target.json; refusing to target Azure")


def az(*args, capture=True, timeout=1800, raw=False):
    require_target()
    command = [AZ_CLI, *map(str, args), "--subscription", SUBSCRIPTION]
    result = subprocess.run(command, capture_output=capture, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"Azure CLI {args[:3]} failed: {result.stderr if capture else 'see command output'}")
    if not capture:
        return None
    if raw:
        return result.stdout
    return json.loads(result.stdout) if result.stdout.strip() else None


def cli_path(path):
    if os.name != "nt" and str(subprocess.run(
        ["which", "az"], capture_output=True, text=True, check=True
    ).stdout).strip().startswith("/mnt/c/"):
        return subprocess.check_output(["wslpath", "-w", str(Path(path).resolve())], text=True).strip()
    return str(Path(path).resolve())


def save_json(path, value, private=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if private:
        path.parent.chmod(0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o644)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")


def rest(method, resource, version, body=None):
    args = ["rest", "--method", method, "--url",
            f"https://management.azure.com{resource}?api-version={version}", "-o", "json"]
    if body is not None:
        # A private parameter file avoids command-line secret exposure.
        path = SECRETS / "rest-body.json"
        save_json(path, body, private=True)
        args += ["--body", "@" + cli_path(path)]
    return az(*args)


def deployment(name, template, params, preview=False):
    path = SECRETS / f"{name}-parameters.json"
    save_json(path, {"parameters": {k: {"value": v} for k, v in params.items()}}, private=True)
    common = ["--resource-group", RESOURCE_GROUP, "--name", name,
              "--template-file", cli_path(ROOT / "infra" / template),
              "--parameters", "@" + cli_path(path)]
    az("deployment", "group", "validate", *common, "-o", "none")
    if preview:
        changes = az("deployment", "group", "what-if", *common, "--no-pretty-print", "-o", "json")
        print("ARM what-if: " + json.dumps([
            {"change": c["changeType"], "resource": c["resourceId"]}
            for c in changes.get("changes", [])
        ]), flush=True)
    result = az("deployment", "group", "create", *common, "-o", "json")
    return {k: v["value"] for k, v in (result["properties"].get("outputs") or {}).items()}


def members():
    response = rest("get", BASE + "/providers/Microsoft.ContainerInstance/containerGroups", API)
    if response.get("nextLink"):
        raise RuntimeError("Unexpected pagination: implement paging before testing this resource group")
    owned = [g for g in response["value"]
             if g.get("properties", {}).get("orchestrationProfile", {}).get("id", "").lower() == NGROUP.lower()]
    # LIST omits instanceView; GET each owned group before checking real runtime state.
    return [rest("get", g["id"], API) for g in owned]


def wait_members(count, timeout=1200):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        groups = members()
        running = [g for g in groups if g["properties"].get("provisioningState") == "Succeeded"
                   and g["properties"].get("instanceView", {}).get("state") == "Running"
                   and all(c["properties"].get("instanceView", {}).get("currentState", {}).get("state") == "Running"
                           for c in g["properties"].get("containers", []))]
        print(f"NGroups members: {len(running)} running / {len(groups)} total; target {count}", flush=True)
        if len(groups) == count and len(running) == count:
            return groups
        time.sleep(15)
    raise TimeoutError(f"NGroups did not reach exactly {count} running members")


def scale(count):
    if count not in range(1, 6):
        raise ValueError("This demo supports one through five web instances")
    rest("patch", NGROUP, API, {"properties": {"elasticProfile": {"desiredCount": count}}})
    return wait_members(count)


def autoscaler_running():
    """Return True when the autoscaler orchestrator ACI exists and is running."""
    groups = rest("get", BASE + "/providers/Microsoft.ContainerInstance/containerGroups", AUTOSCALER_API)
    if not any(g["name"] == AUTOSCALER for g in groups.get("value", [])):
        return False
    group = rest("get", f"{BASE}/providers/Microsoft.ContainerInstance/containerGroups/{AUTOSCALER}", AUTOSCALER_API)
    return group["properties"].get("instanceView", {}).get("state") == "Running"


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Manually scale this demo's ACI NGroup.")
    parser.add_argument("count", type=int, choices=range(1, 6))
    target = parser.parse_args().count
    if autoscaler_running():
        print(f"Warning: {AUTOSCALER} is running and will re-evaluate this manual change after its cooldown. "
              f"Stop it first to pin the count: az container stop -g {RESOURCE_GROUP} -n {AUTOSCALER}", flush=True)
    scale(target)
