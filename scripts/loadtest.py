import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import http.client
import json
import math
import socket
import ssl
import threading
import time
import uuid
from urllib.parse import urlparse

from azure import SECRETS, RESULTS, API, NGROUP, rest, save_json, scale, validate_deployment_target, wait_members


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)] if ordered else None


class Client:
    def __init__(self, deployment, credentials):
        self.host = urlparse(deployment["url"]).hostname
        self.ip = deployment["publicIp"]
        self.context = ssl.create_default_context(cafile=str(SECRETS / "tls.crt"))
        token = base64.b64encode(f'{credentials["demoUser"]}:{credentials["demoPassword"]}'.encode()).decode()
        self.headers = {"Authorization": "Basic " + token, "Content-Type": "application/json"}
        self.latencies = []
        self.errors = Counter()
        self.instances = Counter()
        self.successes = 0
        self.attempts = 0
        self.statuses = Counter()
        self.connections = 0
        self.connection = None

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    def request(self, method, path, body=None, expected=200):
        start = time.perf_counter()
        self.attempts += 1
        try:
            # One TLS connection per CRUD workflow; reconnect between workflows
            # so the layer-4 load balancer can select a different replica.
            if self.connection is None:
                self.connection = http.client.HTTPSConnection(self.host, timeout=20, context=self.context)
                raw = socket.create_connection((self.ip, 443), timeout=20)
                self.connection.sock = self.context.wrap_socket(raw, server_hostname=self.host)
                self.connections += 1
            self.connection.request(method, path, body=None if body is None else json.dumps(body), headers=self.headers)
            response = self.connection.getresponse()
            data = response.read()
            self.statuses[str(response.status)] += 1
            if response.status != expected:
                raise RuntimeError(f"HTTP {response.status}: {data[:150].decode(errors='replace')}")
            self.instances[response.getheader("X-Instance-Id", "missing")] += 1
            result = json.loads(data) if data else None
            self.successes += 1
            return result
        except (OSError, http.client.HTTPException, RuntimeError, ValueError) as error:
            self.errors[type(error).__name__ + ": " + str(error)[:160]] += 1
            self.close()
            raise
        finally:
            self.latencies.append((time.perf_counter() - start) * 1000)

    def workflow(self, label):
        todo = None
        try:
            todo = self.request("POST", "/api/todos", {"title": label, "completed": False}, 201)
            saved = self.request("GET", f'/api/todos/{todo["id"]}')
            if saved["title"] != label or saved["completed"] is not False:
                raise AssertionError("Created todo did not round-trip")
            updated = self.request("PUT", f'/api/todos/{todo["id"]}', {"title": label + "-updated", "completed": True})
            if updated["completed"] is not True:
                raise AssertionError("Todo completion update was not persisted")
            saved = self.request("GET", f'/api/todos/{todo["id"]}')
            if saved["title"] != label + "-updated" or saved["completed"] is not True:
                raise AssertionError("Updated todo did not round-trip")
            self.request("DELETE", f'/api/todos/{todo["id"]}', {}, 204)
            todo = None
        finally:
            self.close()
            if todo is not None:
                try:
                    self.request("DELETE", f'/api/todos/{todo["id"]}', {}, 204)
                except (OSError, http.client.HTTPException, RuntimeError, ValueError) as error:
                    print(f"Cleanup failed for {todo['id']}: {error}", flush=True)
                finally:
                    self.close()


def health_and_distribution(deployment, credentials, count):
    deadline = time.monotonic() + 300
    seen = set()
    errors = Counter()
    while time.monotonic() < deadline:
        client = Client(deployment, credentials)
        try:
            health = client.request("GET", "/healthz")
            if health.get("database") != "ok":
                raise RuntimeError("Database is not ready")
            seen.add(health["instance"])
            if len(seen) == count:
                return sorted(seen)
        except (OSError, http.client.HTTPException, RuntimeError, ValueError) as error:
            errors[str(error)] += 1
        finally:
            client.close()
        time.sleep(1)
    raise RuntimeError(f"Only {len(seen)}/{count} healthy backends reached; errors={dict(errors)}")


def measure(deployment, credentials, count, duration, concurrency):
    barrier = threading.Barrier(concurrency + 1)
    run_id = f"load-{count}-{uuid.uuid4().hex[:8]}"
    deadline = [None]

    def worker(number):
        client = Client(deployment, credentials)
        complete = 0
        semantic_errors = Counter()
        barrier.wait()
        while time.monotonic() < deadline[0]:
            try:
                client.workflow(f"{run_id}-{number}-{complete}")
                complete += 1
            except AssertionError as error:
                semantic_errors[str(error)] += 1
            except (OSError, http.client.HTTPException, RuntimeError, ValueError):
                # The request recorded the exception and failed workflow; do not hide it.
                pass
        return client, complete, semantic_errors

    started_utc = datetime.now(timezone.utc).isoformat()
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [executor.submit(worker, n) for n in range(concurrency)]
        start = time.monotonic()
        deadline[0] = start + duration
        barrier.wait()
        workers = [f.result() for f in futures]
    elapsed = time.monotonic() - start
    latencies, errors, instances, statuses = [], Counter(), Counter(), Counter()
    completed = successes = attempts = connections = 0
    for client, workflows, semantic in workers:
        latencies.extend(client.latencies)
        errors.update(client.errors)
        errors.update(semantic)
        instances.update(client.instances)
        statuses.update(client.statuses)
        completed += workflows
        successes += client.successes
        attempts += client.attempts
        connections += client.connections
    return {
        "runningInstances": count, "startedUtc": started_utc,
        "requestedDurationSeconds": duration, "elapsedSeconds": round(elapsed, 3),
        "concurrency": concurrency, "attemptedRequests": attempts,
        "successfulRequests": successes, "completedCrudWorkflows": completed,
        "requestsPerSecond": round(successes / elapsed, 3),
        "workflowsPerSecond": round(completed / elapsed, 3),
        "latencyMs": {
            "p50": round(percentile(latencies, .50), 2),
            "p95": round(percentile(latencies, .95), 2),
            "p99": round(percentile(latencies, .99), 2),
            "max": round(max(latencies), 2)
        },
        "errors": dict(errors), "httpStatuses": dict(statuses),
        "requestsByInstance": dict(instances), "tlsConnections": connections
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--duration", type=int, default=60)
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--counts", type=int, nargs="+", default=[1, 2, 3, 4, 5])
    args = parser.parse_args()
    if args.duration < 1 or args.concurrency < 1 or any(n not in range(1, 6) for n in args.counts):
        parser.error("Positive duration/concurrency and counts in 1..5 are required")
    deployment = json.loads((RESULTS / "deployment.json").read_text())
    validate_deployment_target(deployment)
    credentials = json.loads((SECRETS / "credentials.json").read_text())
    output = {"method": "POST, GET, PUT, GET, DELETE; new TLS connection per workflow; no retries",
              "durationSeconds": args.duration, "concurrency": args.concurrency, "stages": []}
    for count in args.counts:
        before_scale = time.monotonic()
        groups = scale(count)
        instances = health_and_distribution(deployment, credentials, count)
        warmup = Client(deployment, credentials)
        for n in range(10):
            warmup.workflow(f"warmup-{uuid.uuid4().hex[:8]}")
        result = measure(deployment, credentials, count, args.duration, args.concurrency)
        verified = wait_members(count)
        if sorted(g["id"] for g in groups) != sorted(g["id"] for g in verified):
            raise RuntimeError("NGroups membership changed during measurement")
        result["healthyInstanceIdsBeforeTest"] = instances
        result["containerGroups"] = [g["name"] for g in verified]
        result["scaleAndStageSeconds"] = round(time.monotonic() - before_scale, 2)
        result["ngroupDesiredCountAfterTest"] = rest("get", NGROUP, API)["properties"]["elasticProfile"]["desiredCount"]
        if len(result["requestsByInstance"]) != count:
            raise RuntimeError(f"Benchmark traffic did not reach all {count} instances: {result}")
        output["stages"].append(result)
        save_json(RESULTS / "loadtest.json", output, private=True)
        print(json.dumps(result, indent=2), flush=True)
    # Leave only one paid web instance after the experiment.
    scale(1)
    health_and_distribution(deployment, credentials, 1)
    output["finalRunningInstances"] = 1
    save_json(RESULTS / "loadtest.json", output, private=True)
    if any(stage["errors"] for stage in output["stages"]):
        raise SystemExit("Benchmark completed with errors; inspect .secrets/results/loadtest.json")


if __name__ == "__main__":
    main()
