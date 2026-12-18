import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "loadtest"))

from profile_schema import generator_share, load_profile, validate_profile  # noqa: E402


def profile(**overrides):
    value = {"iterationsPerUserPerSecond": 1, "scenarios": {"pageLoad": 1},
             "stages": [{"durationSeconds": 60, "users": 10, "spawnRate": 5}]}
    value.update(overrides)
    return value


class ProfileSchemaTests(unittest.TestCase):
    def test_shipped_profile_is_valid(self):
        loaded = load_profile(env={})
        self.assertEqual(loaded, json.loads((ROOT / "loadtest" / "profile.json").read_text()))

    def test_environment_profile_overrides_file(self):
        self.assertEqual(load_profile(env={"LOADTEST_PROFILE": json.dumps(profile())})["stages"][0]["users"], 10)

    def test_rejects_invalid_profiles(self):
        invalid = [
            profile(stages=[]),
            profile(stages=[{"durationSeconds": 0, "users": 1, "spawnRate": 1}]),
            profile(stages=[{"durationSeconds": 10, "users": -1, "spawnRate": 1}]),
            profile(stages=[{"durationSeconds": 10, "users": 1, "spawnRate": 0}]),
            profile(iterationsPerUserPerSecond=0),
            profile(scenarios={"unknown": 1}),
            profile(scenarios={"pageLoad": 0}),
            profile(scenarios={"pageLoad": -1, "crud": 2}),
            profile(newConnectionPerIteration="yes"),
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_profile(value)

    def test_generator_shares_sum_to_total_load(self):
        total = profile(stages=[{"durationSeconds": 60, "users": 10, "spawnRate": 6},
                                {"durationSeconds": 30, "users": 2, "spawnRate": 3}])
        shares = [generator_share(total, index, 3) for index in range(3)]
        self.assertEqual([s["stages"][0]["users"] for s in shares], [4, 3, 3])
        self.assertEqual([s["stages"][1]["users"] for s in shares], [1, 1, 0])
        self.assertEqual({s["stages"][0]["spawnRate"] for s in shares}, {2})
        self.assertEqual(generator_share(total, 0, 1), total)
        with self.assertRaises(ValueError):
            generator_share(total, 3, 3)


if __name__ == "__main__":
    unittest.main()
