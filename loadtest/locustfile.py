"""Configuration-driven Locust load profile for the todo app.

The load generator knows only a target URL and a load profile: a sequence of
stages (users, spawn rate, duration), a per-user iteration rate and a weighted
mix of scenarios. It deliberately knows nothing about replicas or scaling, so
the system under test is free to scale however it likes during a run.

Settings (environment variables):
  LOCUST_HOST / --host       Target base URL, e.g. https://example.cloudapp.azure.com
  LOADTEST_PROFILE           Profile JSON text (overrides LOADTEST_PROFILE_FILE)
  LOADTEST_PROFILE_FILE      Profile JSON file (default: profile.json beside this file)
  LOADTEST_USER / _PASSWORD  Basic auth credentials
  LOADTEST_CA_FILE           Extra CA to trust (e.g. the deployment's self-signed
                             certificate); TLS verification is always on
  LOADTEST_SNAPSHOT_SECONDS  Interval for one-line JSON progress snapshots (default 30)
  LOADTEST_GENERATOR_INDEX / _COUNT
                             When several independent generators share one profile,
                             each runs its share of the users (default 0 / 1)
"""
import base64
import json
import os
import random
import time
import uuid

import gevent
import gevent.ssl
from locust import FastHttpUser, LoadTestShape, events, task
from locust.runners import WorkerRunner

from profile_schema import SCENARIO_NAMES, generator_share, load_profile


def page_load(user):
    for path in ("/", "/app.js", "/style.css"):
        user.client.get(path, name=path)


def list_todos(user):
    user.client.get("/api/todos", name="/api/todos")


def crud(user):
    title = f"locust-{uuid.uuid4().hex[:12]}"
    with user.client.post("/api/todos", json={"title": title, "completed": False},
                          name="/api/todos [create]", catch_response=True) as response:
        if response.status_code != 201:
            response.failure(f"create returned {response.status_code}")
            return
        todo = response.json()
    path = f"/api/todos/{todo['id']}"
    user.client.get(path, name="/api/todos/:id")
    user.client.put(path, json={"title": title, "completed": True}, name="/api/todos/:id [update]")
    # Mirror the browser client: the app's CSRF guard requires a JSON body on DELETE.
    user.client.delete(path, json={}, name="/api/todos/:id [delete]")


SCENARIOS = {"pageLoad": page_load, "listTodos": list_todos, "crud": crud}
assert set(SCENARIOS) == set(SCENARIO_NAMES)
GENERATOR_INDEX = int(os.environ.get("LOADTEST_GENERATOR_INDEX", "0"))
GENERATOR_COUNT = int(os.environ.get("LOADTEST_GENERATOR_COUNT", "1"))
PROFILE = generator_share(load_profile(), GENERATOR_INDEX, GENERATOR_COUNT)


def ssl_context_factory(cafile=None):
    # geventhttpclient passes cafile=None; trust system roots plus the configured CA.
    context = gevent.ssl.create_default_context()
    if os.environ.get("LOADTEST_CA_FILE"):
        context.load_verify_locations(cafile=os.environ["LOADTEST_CA_FILE"])
    return context


class TodoVisitor(FastHttpUser):
    insecure = False
    ssl_context_factory = staticmethod(ssl_context_factory)
    connection_timeout = 10.0
    network_timeout = 20.0

    # Pacing is done in iteration() so offered load = users x rate regardless of
    # how quickly (or on how many servers) the target responds.
    def wait_time(self):
        return 0

    def on_start(self):
        user, password = os.environ.get("LOADTEST_USER"), os.environ.get("LOADTEST_PASSWORD")
        if user and password:
            self.client.auth_header = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self._names = [name for name, weight in PROFILE["scenarios"].items() if weight > 0]
        self._weights = [PROFILE["scenarios"][name] for name in self._names]
        self._interval = 1.0 / PROFILE["iterationsPerUserPerSecond"]
        # Spread users across the interval so their iterations are not synchronised.
        self._next = time.monotonic() + random.uniform(0, self._interval)

    @task
    def iteration(self):
        delay = self._next - time.monotonic()
        if delay > 0:
            gevent.sleep(delay)
        # Fall at most one interval behind; a slow target does not trigger a catch-up burst.
        self._next = max(self._next + self._interval, time.monotonic() - self._interval)
        try:
            SCENARIOS[random.choices(self._names, self._weights)[0]](self)
        finally:
            if PROFILE.get("newConnectionPerIteration", True):
                # A fresh TCP/TLS connection per iteration, like a new visitor, lets the
                # layer-4 load balancer place each visit on any healthy backend.
                self.client.client.clientpool.close()


class ProfileShape(LoadTestShape):
    """Runs the profile's stages in order, then stops the test."""

    def tick(self):
        elapsed = self.get_run_time()
        for stage in PROFILE["stages"]:
            if elapsed < stage["durationSeconds"]:
                return stage["users"], stage["spawnRate"]
            elapsed -= stage["durationSeconds"]
        return None


@events.init.add_listener
def on_init(environment, **_):
    if isinstance(environment.runner, WorkerRunner):
        return
    period = float(os.environ.get("LOADTEST_SNAPSHOT_SECONDS", "30"))
    started = time.time()

    def snapshot():
        previous = None
        while True:
            gevent.sleep(period)
            runner, total = environment.runner, environment.stats.total
            current = (total.num_requests, total.num_failures, time.time())
            if previous and runner.state not in ("stopped", "quitting"):
                seconds = current[2] - previous[2]
                print(json.dumps({
                    "event": "loadtest_snapshot",
                    "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(current[2])),
                    "generator": GENERATOR_INDEX,
                    "elapsedSeconds": round(current[2] - started),
                    "users": runner.user_count,
                    "rps": round((current[0] - previous[0]) / seconds, 1),
                    "failuresPerSecond": round((current[1] - previous[1]) / seconds, 2),
                    "p50Ms": total.get_current_response_time_percentile(0.5),
                    "p95Ms": total.get_current_response_time_percentile(0.95),
                    "totalRequests": current[0],
                    "totalFailures": current[1],
                }), flush=True)
            previous = current

    gevent.spawn(snapshot)
