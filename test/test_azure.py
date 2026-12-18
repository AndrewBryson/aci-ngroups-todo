import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import azure


class TargetTests(unittest.TestCase):
    def test_load_target_requires_json_object(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "target.json"
            self.assertEqual(azure.load_target(path), {})
            path.write_text('["not", "an", "object"]')
            with self.assertRaisesRegex(ValueError, "JSON object"):
                azure.load_target(path)

    def test_missing_target_stops_azure_before_execution(self):
        with patch.object(azure, "SUBSCRIPTION", ""), patch.object(azure.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "Configure"):
                azure.az("group", "list")
            run.assert_not_called()

    def test_saved_deployment_must_match_explicit_target(self):
        target = {"subscriptionId": "sub-one", "resourceGroup": "group-one", "region": "region-one"}
        with patch.object(azure, "SUBSCRIPTION", "sub-one"), \
             patch.object(azure, "RESOURCE_GROUP", "group-one"), \
             patch.object(azure, "LOCATION", "region-one"):
            azure.validate_deployment_target(target)
            azure.validate_deployment_target({key: value.upper() for key, value in target.items()})
            with self.assertRaisesRegex(ValueError, "does not match"):
                azure.validate_deployment_target({**target, "resourceGroup": "different-group"})
            with self.assertRaisesRegex(ValueError, "does not match"):
                azure.validate_deployment_target({})


if __name__ == "__main__":
    unittest.main()
