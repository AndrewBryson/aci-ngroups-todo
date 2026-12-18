import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import report


class ReportPrivacyTests(unittest.TestCase):
    def test_report_contains_metrics_but_not_private_instance_or_target_data(self):
        private_name = "private-instance-identifier"
        private_target = "private-deployment-identifier"
        stages = []
        for count in range(1, 6):
            stages.append({
                "runningInstances": count,
                "successfulRequests": 10,
                "completedCrudWorkflows": 2,
                "requestsPerSecond": 1.0,
                "workflowsPerSecond": 0.2,
                "latencyMs": {"p50": 10, "p95": 20, "p99": 30},
                "errors": {},
                "containerGroups": [f"{private_target}-{i}" for i in range(count)],
                "requestsByInstance": {f"{private_name}-{i}": 10 for i in range(count)},
                "ngroupDesiredCountAfterTest": count,
            })
        data = {"stages": stages, "durationSeconds": 60, "concurrency": 10,
                "finalRunningInstances": 1}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            private = root / "private"
            private.mkdir()
            (private / "loadtest.json").write_text(json.dumps(data))
            with patch.object(report, "ROOT", root), patch.object(report, "RESULTS", private), \
                 contextlib.redirect_stdout(io.StringIO()):
                report.main()
            contents = (root / "results/REPORT.md").read_text()
            self.assertIn("50 successful HTTP requests", contents)
            self.assertNotIn(private_name, contents)
            self.assertNotIn(private_target, contents)


if __name__ == "__main__":
    unittest.main()
