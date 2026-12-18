import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "autoscaler"))
import autoscaler
import engine

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)  # A Wednesday.
POLICY_FILE = Path(__file__).resolve().parents[1] / "autoscaler" / "policy.json"


def series(value, minutes=10, end=NOW):
    return {end - timedelta(minutes=n): value for n in range(minutes)}


def metrics(cpu, memory, instances=1, minutes=10):
    return {"CpuPercentage": [series(cpu, minutes) for _ in range(instances)],
            "MemoryPercentage": [series(memory, minutes) for _ in range(instances)]}


def policy(**capacity):
    document = json.loads(POLICY_FILE.read_text())
    document["profiles"][0]["capacity"].update(capacity)
    return engine.validate_policy(document)


class EngineTests(unittest.TestCase):
    def test_any_scale_out_rule_triggers_scale_out(self):
        decision = engine.decide(policy(), NOW, 2, metrics(cpu=20, memory=85, instances=2))
        self.assertEqual((decision.desired, decision.scale), (3, True))
        self.assertIn("MemoryPercentage", decision.reason)

    def test_scale_in_requires_all_decrease_rules(self):
        self.assertEqual(engine.decide(policy(), NOW, 3, metrics(cpu=10, memory=65, instances=3)).desired, 3)
        self.assertEqual(engine.decide(policy(), NOW, 3, metrics(cpu=10, memory=20, instances=3)).desired, 2)

    def test_cooldown_applies_after_last_scale(self):
        recent, old = NOW - timedelta(minutes=2), NOW - timedelta(minutes=6)
        decision = engine.decide(policy(), NOW, 2, metrics(cpu=90, memory=20), last_scale_time=recent)
        self.assertEqual((decision.desired, decision.reason), (2, "Scale-out rule met but in cooldown"))
        self.assertEqual(engine.decide(policy(), NOW, 2, metrics(cpu=90, memory=20), old).desired, 3)
        blocked = engine.decide(policy(), NOW, 3, metrics(10, 10), scale_in_not_before=NOW + timedelta(minutes=1))
        self.assertEqual(blocked.desired, 3)

    def test_flapping_protection_reduces_or_skips_scale_in(self):
        document = json.loads(POLICY_FILE.read_text())
        rules = document["profiles"][0]["rules"]
        rules[0]["threshold"] = 40
        rules[2].update(type="ExactCount", value=1)
        rules[3].update(type="ExactCount", value=1)
        strict = engine.validate_policy(document)
        # 4 -> 1 would project 28% * 4 = 112%; 4 -> 3 projects 37.3% (< 40) and is allowed.
        decision = engine.decide(strict, NOW, 4, metrics(cpu=28, memory=10, instances=4))
        self.assertEqual((decision.desired, decision.reason), (3, "Scale-in reduced by flapping protection"))
        # 2 -> 1 would project 56% > 40%, so scale-in is skipped.
        skipped = engine.decide(strict, NOW, 2, metrics(cpu=28, memory=10, instances=2))
        self.assertEqual((skipped.desired, skipped.reason), (2, "Scale-in skipped by flapping protection"))

    def test_bounds_and_missing_data(self):
        self.assertEqual(engine.decide(policy(), NOW, 7, metrics(50, 50)).desired, 5)
        no_data = {"CpuPercentage": [], "MemoryPercentage": []}
        self.assertEqual(engine.decide(policy(minimum=1, default=2), NOW, 1, no_data).desired, 2)
        sparse = engine.decide(policy(), NOW, 1, metrics(cpu=95, memory=10, minutes=3))
        self.assertEqual((sparse.desired, sparse.reason), (1, "Insufficient metric data (need at least half of each rule window)"))

    def test_window_aggregates_across_instances_then_time(self):
        hot = {NOW - timedelta(minutes=n): 100 for n in range(3)}
        cold = {NOW - timedelta(minutes=n): 0 for n in range(3)}
        stale = {NOW - timedelta(minutes=30): 1000}
        self.assertEqual(engine.aggregate([hot, cold, stale], "Average", "Average", 10), (50, 3))
        self.assertEqual(engine.aggregate([hot, cold], "Maximum", "Minimum", 10), (100, 3))

    def test_recurrence_profile_takes_precedence_including_overnight(self):
        document = json.loads(POLICY_FILE.read_text())
        document["profiles"].append({"name": "nightly", "capacity": {"minimum": 3, "maximum": 5},
                                     "recurrence": {"days": ["Wednesday"], "start": "22:00", "end": "06:00"}})
        scheduled = engine.validate_policy(document)
        self.assertEqual(engine.active_profile(scheduled, NOW)["name"], "default")
        self.assertEqual(engine.active_profile(scheduled, NOW.replace(hour=23))["name"], "nightly")
        self.assertEqual(engine.active_profile(scheduled, NOW + timedelta(hours=15))["name"], "nightly")
        self.assertEqual(engine.active_profile(scheduled, NOW + timedelta(hours=19))["name"], "default")
        self.assertEqual(engine.decide(scheduled, NOW.replace(hour=23), 1, metrics(10, 10)).desired, 3)

    def test_policy_validation(self):
        document = json.loads(POLICY_FILE.read_text())
        with self.assertRaisesRegex(engine.PolicyError, "hard limit"):
            engine.validate_policy(document, hard_maximum=4)
        document["profiles"][0]["rules"][0]["metric"] = "Requests"
        with self.assertRaisesRegex(engine.PolicyError, "metric"):
            engine.validate_policy(document)


NGROUP = "/subscriptions/s/resourceGroups/g/providers/Microsoft.ContainerInstance/nGroups/todo-web"


def member(name, state="Succeeded", cpu=1, memory=1.5):
    return {"id": f"/subscriptions/s/resourceGroups/g/providers/Microsoft.ContainerInstance/containerGroups/{name}",
            "name": name, "properties": {
                "provisioningState": state, "orchestrationProfile": {"id": NGROUP},
                "instanceView": {"state": "Running"},
                "containers": [{"properties": {"resources": {"requests": {"cpu": cpu, "memoryInGB": memory}},
                                               "instanceView": {"currentState": {"state": "Running"}}}}]}}


def metric_response(cpu_millicores, memory_bytes):
    def points(value):
        return [{"timeStamp": (NOW - timedelta(minutes=n)).isoformat(), "average": value} for n in range(10)]
    # Two containers per series: values are summed per minute.
    return {"value": [
        {"name": {"value": "CpuUsage"}, "timeseries": [{"data": points(cpu_millicores / 2)}] * 2},
        {"name": {"value": "MemoryUsage"}, "timeseries": [{"data": points(memory_bytes / 2)}] * 2}]}


class FakeArm:
    def __init__(self, desired, groups, cpu_millicores, memory_bytes):
        self.desired, self.groups, self.patches = desired, groups, []
        self.metrics = metric_response(cpu_millicores, memory_bytes)

    def request(self, method, path, api_version=None, body=None, query=None):
        if method == "PATCH":
            self.patches.append(body)
            return {}
        if path == NGROUP:
            return {"properties": {"provisioningState": "Succeeded",
                                   "elasticProfile": {"desiredCount": self.desired}}}
        if path.endswith("/providers/Microsoft.Insights/metrics"):
            return self.metrics
        return next(g for g in self.groups if g["id"] == path)

    def list(self, path, api_version):
        return self.groups


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.environ = {"SUBSCRIPTION_ID": "s", "RESOURCE_GROUP": "g", "INTERVAL_SECONDS": "30",
                        "STATE_PATH": str(Path(self.directory.name) / "state.json"),
                        "HEARTBEAT_PATH": str(Path(self.directory.name) / "heartbeat"),
                        "AUTOSCALE_POLICY": POLICY_FILE.read_text()}

    def scaler(self, arm, **environ):
        config = autoscaler.Config({**self.environ, **environ})
        return autoscaler.Autoscaler(config, arm, clock=lambda: NOW)

    def test_scales_out_on_cpu_percent_of_allocated_cores(self):
        # 1700 millicores on a 2-vCPU group is 85%.
        arm = FakeArm(1, [member("a", cpu=2)], cpu_millicores=1700, memory_bytes=0.1 * 1024 ** 3)
        decision = self.scaler(arm).evaluate()
        self.assertEqual(decision.desired, 2)
        self.assertEqual(arm.patches, [{"properties": {"elasticProfile": {"desiredCount": 2}}}])
        state = json.loads(Path(self.environ["STATE_PATH"]).read_text())
        self.assertEqual((state["lastScaleTo"], state["lastScaleTime"]), (2, NOW.isoformat()))

    def test_dry_run_and_in_progress_do_not_patch(self):
        arm = FakeArm(1, [member("a")], cpu_millicores=900, memory_bytes=0)
        self.assertTrue(self.scaler(arm, DRY_RUN="true").evaluate().scale)
        self.assertEqual(arm.patches, [])
        arm = FakeArm(2, [member("a"), member("b", state="Creating")], cpu_millicores=900, memory_bytes=0)
        self.assertIsNone(self.scaler(arm).evaluate())
        self.assertEqual(arm.patches, [])

    def test_external_change_starts_cooldown(self):
        Path(self.environ["STATE_PATH"]).write_text(json.dumps({"ngroupId": NGROUP, "lastKnownCount": 1}))
        arm = FakeArm(2, [member("a"), member("b")], cpu_millicores=900, memory_bytes=0)
        decision = self.scaler(arm).evaluate()
        self.assertEqual((decision.desired, decision.reason), (2, "Scale-out rule met but in cooldown"))

    def test_healthcheck_uses_heartbeat_age(self):
        environ = {"HEARTBEAT_PATH": self.environ["HEARTBEAT_PATH"], "INTERVAL_SECONDS": "30"}
        self.assertEqual(autoscaler.healthcheck(environ), 1)
        Path(environ["HEARTBEAT_PATH"]).write_text(datetime.now(timezone.utc).isoformat())
        self.assertEqual(autoscaler.healthcheck(environ), 0)

    def test_interval_is_validated(self):
        with self.assertRaisesRegex(ValueError, "INTERVAL_SECONDS"):
            autoscaler.Config({**self.environ, "INTERVAL_SECONDS": "5"})


if __name__ == "__main__":
    unittest.main()
