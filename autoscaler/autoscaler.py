"""ACI NGroups autoscaler orchestrator.

Every INTERVAL_SECONDS it reads CPU and memory metrics for every container
group owned by the NGroup, evaluates the autoscale policy (see engine.py) and
PATCHes ``elasticProfile.desiredCount``. Standard library only.
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import random
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from engine import PolicyError, decide, validate_policy

ARM = "https://management.azure.com"
ACI_API = "2024-11-01-preview"
METRICS_API = "2021-05-01"
RETRYABLE = {408, 429, 500, 502, 503, 504}
SETTLED = {"Succeeded", "Failed", "Canceled"}
HARD_MAXIMUM = 100
GIB = 1024 ** 3
DEFAULT_HEARTBEAT = "/tmp/autoscaler-heartbeat"


def log(event, level="info", **fields):
    record = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "level": level, "event": event, **fields}
    print(json.dumps(record, default=str), flush=True)


def env_bool(environ, name):
    return str(environ.get(name, "false")).strip().lower() in ("1", "true", "yes", "on")


class Config:
    def __init__(self, environ=os.environ):
        missing = [k for k in ("SUBSCRIPTION_ID", "RESOURCE_GROUP") if not environ.get(k)]
        if missing:
            raise ValueError("Missing required environment variables: " + ", ".join(missing))
        self.subscription = environ["SUBSCRIPTION_ID"]
        self.resource_group = environ["RESOURCE_GROUP"]
        self.ngroup_name = environ.get("NGROUP_NAME", "todo-web")
        self.interval = int(environ.get("INTERVAL_SECONDS", "60"))
        if not 10 <= self.interval <= 3600:
            raise ValueError("INTERVAL_SECONDS must be between 10 and 3600")
        self.dry_run = env_bool(environ, "DRY_RUN")
        self.auth = environ.get("AZURE_AUTH", "managed-identity")
        self.client_id = environ.get("AZURE_CLIENT_ID", "")
        self.state_path = Path(environ.get("STATE_PATH", "/state/state.json"))
        self.heartbeat_path = Path(environ.get("HEARTBEAT_PATH", DEFAULT_HEARTBEAT))
        self.scale_timeout = int(environ.get("SCALE_TIMEOUT_SECONDS", "900"))
        policy_text = environ.get("AUTOSCALE_POLICY")
        if not policy_text and environ.get("AUTOSCALE_POLICY_FILE"):
            policy_text = Path(environ["AUTOSCALE_POLICY_FILE"]).read_text()
        if not policy_text:
            raise ValueError("Set AUTOSCALE_POLICY (JSON) or AUTOSCALE_POLICY_FILE")
        self.policy = validate_policy(json.loads(policy_text), HARD_MAXIMUM)
        self.base = f"/subscriptions/{self.subscription}/resourceGroups/{self.resource_group}"
        self.ngroup_id = f"{self.base}/providers/Microsoft.ContainerInstance/nGroups/{self.ngroup_name}"


class TokenProvider:
    def __init__(self, mode, client_id=""):
        self.mode, self.client_id = mode, client_id
        self.token, self.expires = None, 0.0

    def get(self):
        if self.token is None or time.time() > self.expires - 300:
            self.token, self.expires = self._acquire()
        return self.token

    def _acquire(self):
        resource = ARM + "/"
        if self.mode == "azure-cli":
            az = shutil.which("az")
            if not az:
                raise RuntimeError("Azure CLI not found for AZURE_AUTH=azure-cli")
            out = subprocess.run([az, "account", "get-access-token", "--resource", resource, "-o", "json"],
                                 capture_output=True, text=True, check=True, timeout=60).stdout
            data = json.loads(out)
            return data["accessToken"], float(data.get("expires_on") or time.time() + 600)
        query = {"resource": resource}
        if self.client_id:
            query["client_id"] = self.client_id
        if os.environ.get("IDENTITY_ENDPOINT") and os.environ.get("IDENTITY_HEADER"):
            url = os.environ["IDENTITY_ENDPOINT"] + "?" + urllib.parse.urlencode({**query, "api-version": "2019-08-01"})
            headers = {"X-IDENTITY-HEADER": os.environ["IDENTITY_HEADER"]}
        else:
            url = ("http://169.254.169.254/metadata/identity/oauth2/token?"
                   + urllib.parse.urlencode({**query, "api-version": "2018-02-01"}))
            headers = {"Metadata": "true"}
        last_error = None
        for attempt in range(5):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15) as response:
                    data = json.loads(response.read())
                return data["access_token"], float(data["expires_on"])
            except (urllib.error.URLError, OSError, KeyError, ValueError) as error:
                last_error = error
                time.sleep(2 ** attempt)
        raise RuntimeError(f"Managed identity token request failed: {last_error}")


class Arm:
    def __init__(self, tokens, attempts=5):
        self.tokens, self.attempts = tokens, attempts

    def request(self, method, path_or_url, api_version=None, body=None, query=None):
        url = path_or_url if path_or_url.startswith("https://") else ARM + path_or_url
        params = dict(query or {})
        if api_version:
            params["api-version"] = api_version
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        data = None if body is None else json.dumps(body).encode()
        for attempt in range(1, self.attempts + 1):
            request = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": "Bearer " + self.tokens.get(), "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    payload = response.read()
                    return json.loads(payload) if payload else {}
            except urllib.error.HTTPError as error:
                detail = error.read()[:500].decode(errors="replace")
                if error.code not in RETRYABLE or attempt == self.attempts:
                    raise RuntimeError(f"ARM {method} {url.split('?')[0]} failed: HTTP {error.code} {detail}") from None
                delay = _retry_after(error.headers.get("Retry-After"), attempt)
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                if attempt == self.attempts:
                    raise RuntimeError(f"ARM {method} {url.split('?')[0]} failed: {error}") from None
                delay = _retry_after(None, attempt)
            log("arm_retry", "warning", method=method, attempt=attempt, delaySeconds=round(delay, 1))
            time.sleep(delay)

    def list(self, path, api_version):
        page = self.request("GET", path, api_version)
        items = list(page.get("value", []))
        while page.get("nextLink"):
            page = self.request("GET", page["nextLink"])
            items.extend(page.get("value", []))
        return items


def _retry_after(header, attempt):
    try:
        return min(120.0, float(header))
    except (TypeError, ValueError):
        return min(60.0, 2 ** attempt + random.random())


def parse_time(value):
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def allocated(group):
    """Return (vCPU, GiB) allocated to a container group, preferring limits."""
    cpu = memory = 0.0
    for container in group.get("properties", {}).get("containers", []):
        resources = container.get("properties", {}).get("resources", {})
        spec = resources.get("limits") or resources.get("requests") or {}
        cpu += float(spec.get("cpu", 0) or 0)
        memory += float(spec.get("memoryInGB", 0) or 0)
    return cpu, memory


def started_at(group):
    times = [parse_time(c.get("properties", {}).get("instanceView", {}).get("currentState", {}).get("startTime"))
             for c in group.get("properties", {}).get("containers", [])]
    times = [t for t in times if t]
    return max(times) if times else None


def is_running(group):
    properties = group.get("properties", {})
    containers = properties.get("containers", [])
    return (properties.get("provisioningState") == "Succeeded"
            and properties.get("instanceView", {}).get("state") == "Running"
            and bool(containers)
            and all(c.get("properties", {}).get("instanceView", {}).get("currentState", {}).get("state") == "Running"
                    for c in containers))


def to_percent_series(response, capacity, scale):
    """Sum each metric across containers per minute and convert to a percentage."""
    totals = {}
    for metric in response.get("value", []):
        for series in metric.get("timeseries", []):
            for point in series.get("data", []):
                if point.get("average") is None:
                    continue
                minute = parse_time(point["timeStamp"]).replace(second=0, microsecond=0)
                totals[minute] = totals.get(minute, 0.0) + point["average"]
    if capacity <= 0:
        return {}
    return {minute: value / (capacity * scale) * 100 for minute, value in totals.items()}


class Autoscaler:
    def __init__(self, config, arm, clock=lambda: datetime.now(timezone.utc)):
        self.config, self.arm, self.clock = config, arm, clock
        self.started = clock()
        self.unsettled_since = None
        self.state_warning_logged = False
        self.state = self._load_state()

    def _load_state(self):
        try:
            state = json.loads(self.config.state_path.read_text())
            if state.get("ngroupId", "").lower() == self.config.ngroup_id.lower():
                return state
        except (OSError, ValueError):
            pass
        return {"ngroupId": self.config.ngroup_id}

    def _save_state(self):
        path = self.config.state_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.state, indent=2))
            temporary.replace(path)
        except OSError as error:
            # In-memory state still works; only restart recovery degrades.
            if not self.state_warning_logged:
                log("state_not_persisted", "warning", path=str(path), error=str(error))
                self.state_warning_logged = True

    def heartbeat(self):
        path = self.config.heartbeat_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.clock().isoformat())

    def members(self):
        groups = self.arm.list(self.config.base + "/providers/Microsoft.ContainerInstance/containerGroups", ACI_API)
        owned = [g for g in groups if g.get("properties", {}).get("orchestrationProfile", {})
                 .get("id", "").lower() == self.config.ngroup_id.lower()]
        # LIST omits instanceView; GET each member for runtime state.
        return [self.arm.request("GET", g["id"], ACI_API) for g in owned]

    def metrics(self, groups, now):
        warmup = timedelta(seconds=self.config.policy["instanceWarmupSeconds"])
        window = max((r["timeWindowMinutes"] for p in self.config.policy["profiles"] for r in p["rules"]), default=10)
        # Extra minutes absorb Azure Monitor ingestion latency.
        start = (now - timedelta(minutes=window + 5)).replace(second=0, microsecond=0)
        timespan = f"{start.strftime('%Y-%m-%dT%H:%M:%SZ')}/{now.strftime('%Y-%m-%dT%H:%M:%SZ')}"
        cpu, memory, sampled, skipped = [], [], [], []
        for group in groups:
            began = started_at(group)
            if not is_running(group) or (warmup and began and now - began < warmup):
                skipped.append(group["name"])
                continue
            cores, gib = allocated(group)
            response = self.arm.request("GET", group["id"] + "/providers/Microsoft.Insights/metrics", METRICS_API,
                                        query={"metricnames": "CpuUsage,MemoryUsage", "aggregation": "Average",
                                               "interval": "PT1M", "timespan": timespan,
                                               "$filter": "containerName eq '*'"})
            by_name = {m["name"]["value"]: m for m in response.get("value", [])}
            cpu.append(to_percent_series({"value": [by_name.get("CpuUsage", {})]}, cores, 1000))
            memory.append(to_percent_series({"value": [by_name.get("MemoryUsage", {})]}, gib, GIB))
            sampled.append(group["name"])
        return {"CpuPercentage": cpu, "MemoryPercentage": memory}, sampled, skipped

    def evaluate(self):
        now = self.clock()
        ngroup = self.arm.request("GET", self.config.ngroup_id, ACI_API)
        properties = ngroup.get("properties", {})
        current = int(properties.get("elasticProfile", {}).get("desiredCount", 0))
        groups = self.members()
        provisioning = properties.get("provisioningState")
        unsettled = (provisioning not in SETTLED or len(groups) != current
                     or any(g.get("properties", {}).get("provisioningState") not in SETTLED for g in groups))
        if unsettled:
            self.unsettled_since = self.unsettled_since or now
            waited = (now - self.unsettled_since).total_seconds()
            if waited < self.config.scale_timeout:
                log("skip", reason="Scale operation in progress", desiredCount=current, members=len(groups),
                    ngroupProvisioningState=provisioning, waitedSeconds=int(waited))
                return None
            log("scale_timeout", "warning", desiredCount=current, members=len(groups), waitedSeconds=int(waited))
        else:
            self.unsettled_since = None

        # Detect manual or deployment changes and treat them as scale events (cooldown applies).
        if self.state.get("lastKnownCount") not in (None, current):
            log("external_change", "warning", previous=self.state["lastKnownCount"], current=current)
            self.state["lastScaleTime"] = now.isoformat()
        self.state["lastKnownCount"] = current

        metrics, sampled, skipped = self.metrics(groups, now)
        last_scale = parse_time(self.state.get("lastScaleTime"))
        scale_in_not_before = None
        if last_scale is None:
            # No saved history (first run or lost state): use the NGroup's last ARM
            # modification if exposed, otherwise wait one cooldown before scaling in.
            last_scale = parse_time((ngroup.get("systemData") or {}).get("lastModifiedAt"))
        if last_scale is None:
            longest = max((r["cooldownMinutes"] for p in self.config.policy["profiles"] for r in p["rules"]),
                          default=0)
            scale_in_not_before = self.started + timedelta(minutes=longest)
        decision = decide(self.config.policy, now, current, metrics, last_scale, scale_in_not_before)
        log("evaluate", **decision.as_dict(), sampledInstances=sampled, skippedInstances=skipped,
            dryRun=self.config.dry_run)
        if decision.scale:
            if self.config.dry_run:
                log("scale_dry_run", current=current, desired=decision.desired, reason=decision.reason)
            else:
                self.arm.request("PATCH", self.config.ngroup_id, ACI_API,
                                 {"properties": {"elasticProfile": {"desiredCount": decision.desired}}})
                log("scale", current=current, desired=decision.desired, reason=decision.reason,
                    profile=decision.profile)
                self.state.update(lastScaleTime=now.isoformat(), lastKnownCount=decision.desired,
                                  lastScaleFrom=current, lastScaleTo=decision.desired,
                                  lastScaleReason=decision.reason)
                self.unsettled_since = now
        self._save_state()
        return decision

    def run(self, once=False):
        stopping = []
        signal.signal(signal.SIGTERM, lambda *_: stopping.append(True))
        log("start", ngroup=self.config.ngroup_id, intervalSeconds=self.config.interval,
            dryRun=self.config.dry_run, profiles=[p["name"] for p in self.config.policy["profiles"]])
        while not stopping:
            began = time.monotonic()
            try:
                self.evaluate()
            except Exception as error:  # noqa: BLE001 - keep the control loop alive and visible.
                log("error", "error", error=f"{type(error).__name__}: {error}")
            self.heartbeat()
            if once:
                return
            delay = max(0.0, self.config.interval - (time.monotonic() - began))
            while delay > 0 and not stopping:
                time.sleep(min(delay, 1.0))
                delay -= 1.0
        log("stop")


def healthcheck(environ=os.environ):
    """Liveness probe: fail when the loop has not completed for three intervals."""
    interval = int(environ.get("INTERVAL_SECONDS", "60"))
    path = Path(environ.get("HEARTBEAT_PATH", DEFAULT_HEARTBEAT))
    try:
        beat = parse_time(path.read_text().strip())
    except (OSError, ValueError):
        return 1
    return 0 if datetime.now(timezone.utc) - beat < timedelta(seconds=max(180, 3 * interval)) else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Evaluate a single time and exit")
    parser.add_argument("--healthcheck", action="store_true", help="Liveness probe for the container")
    args = parser.parse_args(argv)
    if args.healthcheck:
        return healthcheck()
    try:
        config = Config()
    except (ValueError, PolicyError) as error:
        log("config_error", "error", error=str(error))
        return 2
    Autoscaler(config, Arm(TokenProvider(config.auth, config.client_id))).run(once=args.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())
