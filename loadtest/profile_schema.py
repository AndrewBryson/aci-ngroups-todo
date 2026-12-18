"""Load profile schema shared by the locustfile and the launcher (no Locust dependency)."""
import json
import os
from pathlib import Path

SCENARIO_NAMES = ("pageLoad", "listTodos", "crud")


def _number(value, minimum, strict=True):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and \
        (value > minimum if strict else value >= minimum)


def validate_profile(profile):
    if not isinstance(profile, dict):
        raise ValueError("profile must be a JSON object")
    stages = profile.get("stages")
    if not isinstance(stages, list) or not stages:
        raise ValueError("stages must be a non-empty list")
    for index, stage in enumerate(stages):
        if not isinstance(stage, dict):
            raise ValueError(f"stage {index}: must be an object")
        if not (isinstance(stage.get("durationSeconds"), int) and stage["durationSeconds"] > 0):
            raise ValueError(f"stage {index}: durationSeconds must be a positive integer")
        if not (isinstance(stage.get("users"), int) and not isinstance(stage["users"], bool) and stage["users"] >= 0):
            raise ValueError(f"stage {index}: users must be a non-negative integer")
        if not _number(stage.get("spawnRate"), 0):
            raise ValueError(f"stage {index}: spawnRate must be positive")
    if not _number(profile.get("iterationsPerUserPerSecond"), 0):
        raise ValueError("iterationsPerUserPerSecond must be positive")
    if not isinstance(profile.get("newConnectionPerIteration", True), bool):
        raise ValueError("newConnectionPerIteration must be a boolean")
    scenarios = profile.get("scenarios")
    if not isinstance(scenarios, dict) or not scenarios or set(scenarios) - set(SCENARIO_NAMES) or \
            not all(_number(w, 0, strict=False) for w in scenarios.values()) or \
            not any(w > 0 for w in scenarios.values()):
        raise ValueError(f"scenarios must map a subset of {list(SCENARIO_NAMES)} to non-negative weights, "
                         "at least one positive")
    return profile


def load_profile(env=os.environ, default=Path(__file__).resolve().parent / "profile.json"):
    text = env.get("LOADTEST_PROFILE") or Path(env.get("LOADTEST_PROFILE_FILE") or default).read_text()
    return validate_profile(json.loads(text))


def generator_share(profile, index, count):
    """Return the part of a total-load profile that generator ``index`` of ``count`` runs.

    Users are split as evenly as possible (earlier generators take any remainder) and
    spawn rates are divided, so the generators together offer the profile's total load.
    """
    if not (isinstance(count, int) and count >= 1 and isinstance(index, int) and 0 <= index < count):
        raise ValueError("generator index must be in [0, count)")
    stages = [{**stage,
               "users": stage["users"] // count + (1 if index < stage["users"] % count else 0),
               "spawnRate": stage["spawnRate"] / count}
              for stage in profile["stages"]]
    return {**profile, "stages": stages}
