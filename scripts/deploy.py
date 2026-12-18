import base64
import json
import secrets
import subprocess
import time

from azure import (ROOT, SECRETS, RESULTS, SUBSCRIPTION, RESOURCE_GROUP, LOCATION, BASE,
                   az, cli_path, deployment, require_target, rest, save_json,
                   validate_deployment_target, wait_members)


def main():
    require_target()
    credentials_path = SECRETS / "credentials.json"
    if credentials_path.exists():
        deployment_path = RESULTS / "deployment.json"
        credentials = json.loads(credentials_path.read_text())
        if "target" in credentials:
            validate_deployment_target(credentials["target"])
        elif deployment_path.exists():
            validate_deployment_target(json.loads(deployment_path.read_text()))
        else:
            raise RuntimeError("Existing credentials require matching saved deployment metadata")
    else:
        if az("group", "exists", "--name", RESOURCE_GROUP, "-o", "json"):
            raise RuntimeError("Refusing to adopt an existing resource group without this deployment's credentials")
        credentials = {
            "suffix": secrets.token_hex(4),
            "demoPassword": secrets.token_urlsafe(24),
            "demoUser": "demo",
            "target": {"subscriptionId": SUBSCRIPTION, "resourceGroup": RESOURCE_GROUP, "region": LOCATION}
        }
        save_json(credentials_path, credentials, private=True)
    suffix = credentials["suffix"] + "c"
    hostname = f"ngtodo-{suffix}.{LOCATION}.cloudapp.azure.com"
    cert, key = SECRETS / "tls.crt", SECRETS / "tls.key"
    if not cert.exists() or credentials.get("tlsHostname") != hostname:
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-keyout", str(key), "-out", str(cert), "-days", "30",
                        "-subj", f"/CN={hostname}",
                        "-addext", f"subjectAltName=DNS:{hostname}"], check=True, capture_output=True)
        key.chmod(0o600)
        credentials["tlsHostname"] = hostname
        save_json(credentials_path, credentials, private=True)
    print(f"Target subscription={SUBSCRIPTION}, RG={RESOURCE_GROUP}, region={LOCATION}", flush=True)
    az("group", "create", "--name", RESOURCE_GROUP, "--location", LOCATION,
       "--tags", "project=aci-ngroups-todo", "purpose=demo-and-load-test", "-o", "none")
    foundation = deployment("foundation", "foundation.bicep", {
        "suffix": suffix
    }, preview=True)
    save_json(RESULTS / "deployment.json", {
        "subscriptionId": SUBSCRIPTION, "resourceGroup": RESOURCE_GROUP, "region": LOCATION,
        "url": "https://" + foundation["hostname"], **foundation
    }, private=True)
    image = foundation["registryServer"] + "/todo:v1"
    print("Building the application image in Azure Container Registry", flush=True)
    az("acr", "build", "--resource-group", RESOURCE_GROUP, "--registry", foundation["registryName"],
       "--image", "todo:v1", "--file", "Dockerfile", cli_path(ROOT), capture=False)
    common = {k: foundation[k] for k in ["registryServer", "identityId", "subnetId", "sqlServer"]}
    common.update(image=image)
    print("Initializing database using a temporary, private ACI", flush=True)
    deployment("initialize", "initialize.bicep", {
        **common, "identityId": foundation["bootstrapIdentityId"],
        "identityClientId": foundation["bootstrapIdentityClientId"],
        "appClientId": foundation["identityClientId"]
    })
    initializer_id = BASE + "/providers/Microsoft.ContainerInstance/containerGroups/aci-db-initialize"
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        group = rest("get", initializer_id, "2023-05-01")
        state = group["properties"]["containers"][0]["properties"].get("instanceView", {}).get("currentState", {})
        if state.get("state") == "Terminated":
            az("container", "logs", "--resource-group", RESOURCE_GROUP,
               "--name", "aci-db-initialize", "--container-name", "initialize", capture=False)
            if state.get("exitCode") != 0:
                raise RuntimeError(f"Database initialization failed: {state}")
            break
        time.sleep(10)
    else:
        raise TimeoutError("Database initialization did not finish")
    az("container", "delete", "--resource-group", RESOURCE_GROUP, "--name", "aci-db-initialize",
       "--yes", "-o", "none")
    # Remove the temporary initializer deployment from history.
    az("deployment", "group", "delete", "--resource-group", RESOURCE_GROUP, "--name", "initialize")
    print("Deploying real ACI NGroups with one web container group", flush=True)
    workload = deployment("workload", "workload.bicep", {
        **common, "identityClientId": foundation["identityClientId"],
        "backendPoolId": foundation["backendPoolId"],
        "demoPassword": credentials["demoPassword"],
        "tlsCert": base64.b64encode(cert.read_bytes()).decode(),
        "tlsKey": base64.b64encode(key.read_bytes()).decode()
    }, preview=True)
    wait_members(1)
    path = RESULTS / "deployment.json"
    save_json(path, {**json.loads(path.read_text()), **workload, "image": image}, private=True)
    print("Deployment ready for live validation: https://" + foundation["hostname"], flush=True)
    print("Credentials are in .secrets/credentials.json (not printed).", flush=True)


if __name__ == "__main__":
    main()
