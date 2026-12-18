"""Pure autoscale decision engine modelled on Azure Monitor autoscale settings.

Semantics reproduced from Azure Monitor autoscale (App Service plans, VMSS):

* A setting has profiles. The first profile without a recurrence is the default;
  a recurrence profile whose window contains "now" takes precedence.
* Each profile has minimum / maximum / default capacity and metric rules.
* A rule aggregates a per-instance, per-minute metric across instances
  (``statistic``) and then over a trailing ``timeWindowMinutes`` window
  (``timeAggregation``), and compares it with ``threshold`` using ``operator``.
* Scale-out happens if ANY increase rule is met; the largest result wins.
* Scale-in happens only if ALL decrease rules are met and no increase rule is
  met; the most conservative (largest) result wins.
* Cooldown: a rule cannot act until ``cooldownMinutes`` after the last scale.
* Flapping protection: before scaling in, the metric is projected onto the new
  instance count (value * current / new). If any increase rule would then be met,
  the scale-in is reduced or skipped.
* Capacity outside the active profile's bounds is corrected immediately.
* If no metric data is available, capacity below "default" is raised to default.
"""
from dataclasses import dataclass, field
from datetime import time, timedelta, timezone
import math

METRICS = ("CpuPercentage", "MemoryPercentage")
STATISTICS = ("Average", "Maximum", "Minimum")
TIME_AGGREGATIONS = ("Average", "Maximum", "Minimum", "Last")
OPERATORS = {
    "GreaterThan": lambda a, b: a > b,
    "GreaterThanOrEqual": lambda a, b: a >= b,
    "LessThan": lambda a, b: a < b,
    "LessThanOrEqual": lambda a, b: a <= b,
}
DIRECTIONS = ("Increase", "Decrease")
ACTION_TYPES = ("ChangeCount", "PercentChangeCount", "ExactCount")
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
COMBINE = {"Average": lambda v: sum(v) / len(v), "Maximum": max, "Minimum": min}

RULE_DEFAULTS = {
    "statistic": "Average",
    "timeAggregation": "Average",
    "timeWindowMinutes": 10,
    "type": "ChangeCount",
    "value": 1,
    "cooldownMinutes": 5,
}


class PolicyError(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise PolicyError(message)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_clock(value, label):
    try:
        hours, minutes = (int(part) for part in str(value).split(":"))
        return time(hours, minutes)
    except (TypeError, ValueError) as error:
        raise PolicyError(f"{label} must be HH:MM") from error


def _timezone(name):
    if name in ("UTC", "Etc/UTC"):
        return timezone.utc
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise PolicyError(f"Unknown recurrence timeZone {name!r}") from error


def validate_rule(rule, label):
    _require(isinstance(rule, dict), f"{label} must be an object")
    merged = {**RULE_DEFAULTS, **rule}
    _require(merged.get("metric") in METRICS, f"{label}.metric must be one of {METRICS}")
    _require(merged["statistic"] in STATISTICS, f"{label}.statistic must be one of {STATISTICS}")
    _require(merged["timeAggregation"] in TIME_AGGREGATIONS,
             f"{label}.timeAggregation must be one of {TIME_AGGREGATIONS}")
    _require(merged.get("operator") in OPERATORS, f"{label}.operator must be one of {tuple(OPERATORS)}")
    _require(isinstance(merged.get("threshold"), (int, float)) and not isinstance(merged["threshold"], bool),
             f"{label}.threshold must be a number")
    _require(merged.get("direction") in DIRECTIONS, f"{label}.direction must be one of {DIRECTIONS}")
    _require(merged["type"] in ACTION_TYPES, f"{label}.type must be one of {ACTION_TYPES}")
    for key, minimum in (("timeWindowMinutes", 1), ("cooldownMinutes", 0), ("value", 1)):
        _require(_is_int(merged[key]) and merged[key] >= minimum,
                 f"{label}.{key} must be an integer >= {minimum}")
    return merged


def validate_policy(policy, hard_maximum=None):
    """Validate a policy document and return a normalised copy."""
    _require(isinstance(policy, dict), "Policy must be a JSON object")
    profiles = policy.get("profiles")
    _require(isinstance(profiles, list) and profiles, "Policy requires a non-empty 'profiles' list")
    warmup = policy.get("instanceWarmupSeconds", 0)
    _require(_is_int(warmup) and warmup >= 0, "instanceWarmupSeconds must be an integer >= 0")
    defaults = [p for p in profiles if isinstance(p, dict) and p.get("recurrence") is None]
    _require(len(defaults) == 1, "Policy requires exactly one default profile without a recurrence")
    normalised = []
    for index, profile in enumerate(profiles):
        label = f"profiles[{index}]"
        _require(isinstance(profile, dict), f"{label} must be an object")
        capacity = profile.get("capacity")
        _require(isinstance(capacity, dict), f"{label}.capacity must be an object")
        minimum, maximum = capacity.get("minimum"), capacity.get("maximum")
        default = capacity.get("default", minimum)
        for key, value in (("minimum", minimum), ("maximum", maximum), ("default", default)):
            _require(_is_int(value), f"{label}.capacity.{key} must be an integer")
        _require(1 <= minimum <= default <= maximum,
                 f"{label}.capacity requires 1 <= minimum <= default <= maximum")
        if hard_maximum is not None:
            _require(maximum <= hard_maximum, f"{label}.capacity.maximum exceeds the hard limit {hard_maximum}")
        recurrence = profile.get("recurrence")
        if recurrence is not None:
            _require(isinstance(recurrence, dict), f"{label}.recurrence must be an object")
            days = recurrence.get("days", list(DAYS))
            _require(isinstance(days, list) and days and all(day in DAYS for day in days),
                     f"{label}.recurrence.days must list days from {DAYS}")
            start = _parse_clock(recurrence.get("start"), f"{label}.recurrence.start")
            end = _parse_clock(recurrence.get("end"), f"{label}.recurrence.end")
            _require(start != end, f"{label}.recurrence start and end must differ")
            recurrence = {"days": days, "start": start, "end": end,
                          "timeZone": _timezone(recurrence.get("timeZone", "UTC"))}
        # Schedule profiles inherit the default profile's rules unless they define their own.
        rules = profile.get("rules", defaults[0].get("rules") if recurrence is not None else None)
        _require(isinstance(rules, list), f"{label}.rules must be a list")
        rules = [validate_rule(rule, f"{label}.rules[{n}]") for n, rule in enumerate(rules)]
        normalised.append({"name": str(profile.get("name", f"profile-{index}")),
                           "minimum": minimum, "maximum": maximum, "default": default,
                           "rules": rules, "recurrence": recurrence})
    return {"profiles": normalised, "instanceWarmupSeconds": warmup}


def _in_recurrence(recurrence, now):
    local = now.astimezone(recurrence["timeZone"])
    clock, start, end = local.time(), recurrence["start"], recurrence["end"]
    if start < end:
        return DAYS[local.weekday()] in recurrence["days"] and start <= clock < end
    # Overnight window: the start day owns the period that runs past midnight.
    if clock >= start:
        return DAYS[local.weekday()] in recurrence["days"]
    return clock < end and DAYS[(local.weekday() - 1) % 7] in recurrence["days"]


def active_profile(policy, now):
    for profile in policy["profiles"]:
        if profile["recurrence"] is not None and _in_recurrence(profile["recurrence"], now):
            return profile
    return next(p for p in policy["profiles"] if p["recurrence"] is None)


def aggregate(instances, statistic, time_aggregation, window_minutes):
    """Aggregate ``[{minute: value}, ...]`` (one dict per instance).

    Returns ``(value, minutes_with_data)``. The window ends at the latest minute
    reported by any instance, which absorbs Azure Monitor ingestion latency.
    """
    by_minute = {}
    for series in instances:
        for minute, value in series.items():
            if value is not None:
                by_minute.setdefault(minute, []).append(value)
    if not by_minute:
        return None, 0
    start = max(by_minute) - timedelta(minutes=window_minutes - 1)
    values = [COMBINE[statistic](by_minute[m]) for m in sorted(by_minute) if m >= start]
    if time_aggregation == "Last":
        return values[-1], len(values)
    return COMBINE[time_aggregation](values), len(values)


def _target(rule, current):
    if rule["type"] == "ExactCount":
        return rule["value"]
    step = rule["value"] if rule["type"] == "ChangeCount" else max(1, math.ceil(current * rule["value"] / 100))
    return current + step if rule["direction"] == "Increase" else current - step


@dataclass
class Decision:
    current: int
    desired: int
    reason: str
    profile: str
    evaluations: list = field(default_factory=list)

    @property
    def scale(self):
        return self.desired != self.current

    def as_dict(self):
        return {"current": self.current, "desired": self.desired, "scale": self.scale,
                "reason": self.reason, "profile": self.profile, "rules": self.evaluations}


def decide(policy, now, current, metrics, last_scale_time=None, scale_in_not_before=None):
    """Return a :class:`Decision`.

    ``metrics`` maps a metric name to a list of per-instance ``{minute: value}``.
    ``last_scale_time`` is the last scale action (any direction); ``None`` means
    never. ``scale_in_not_before`` optionally delays scale-in (e.g. after the
    orchestrator restarts without saved state).
    """
    profile = active_profile(policy, now)
    lower, upper = profile["minimum"], profile["maximum"]
    if current < lower or current > upper:
        desired = min(max(current, lower), upper)
        return Decision(current, desired, f"Capacity outside profile bounds [{lower}, {upper}]", profile["name"])

    evaluations = []
    for rule in profile["rules"]:
        value, minutes = aggregate(metrics.get(rule["metric"], []), rule["statistic"],
                                   rule["timeAggregation"], rule["timeWindowMinutes"])
        # Require at least half the window so a single sample cannot drive scaling.
        sufficient = value is not None and minutes >= math.ceil(rule["timeWindowMinutes"] / 2)
        met = sufficient and OPERATORS[rule["operator"]](value, rule["threshold"])
        cooled = (last_scale_time is None
                  or now - last_scale_time >= timedelta(minutes=rule["cooldownMinutes"]))
        if rule["direction"] == "Decrease" and scale_in_not_before is not None and now < scale_in_not_before:
            cooled = False
        evaluations.append({"rule": rule, "value": value, "minutes": minutes,
                            "sufficient": sufficient, "met": met, "cooled": cooled})

    report = [{"metric": e["rule"]["metric"], "direction": e["rule"]["direction"],
               "operator": e["rule"]["operator"], "threshold": e["rule"]["threshold"],
               "value": None if e["value"] is None else round(e["value"], 2),
               "minutes": e["minutes"], "met": e["met"], "cooled": e["cooled"]} for e in evaluations]

    def result(desired, reason):
        return Decision(current, min(max(desired, lower), upper), reason, profile["name"], report)

    if evaluations and not any(e["sufficient"] for e in evaluations):
        if current < profile["default"]:
            return result(profile["default"], "Insufficient metric data; raising to default capacity")
        return result(current, "Insufficient metric data (need at least half of each rule window)")

    increases = [e for e in evaluations if e["rule"]["direction"] == "Increase"]
    decreases = [e for e in evaluations if e["rule"]["direction"] == "Decrease"]

    met_out = [e for e in increases if e["met"]]
    if met_out:
        ready = [e for e in met_out if e["cooled"]]
        if not ready:
            return result(current, "Scale-out rule met but in cooldown")
        desired = min(upper, max(_target(e["rule"], current) for e in ready))
        if desired <= current:
            return result(current, "Scale-out rule met but already at maximum")
        return result(desired, "Scale-out rule met: " + ", ".join(
            f'{e["rule"]["metric"]} {e["rule"]["operator"]} {e["rule"]["threshold"]}' for e in ready))

    if not decreases or not all(e["met"] for e in decreases):
        return result(current, "No scale rule met")
    candidate = max(lower, max(_target(e["rule"], current) for e in decreases))
    if candidate >= current:
        return result(current, "Scale-in rules met but already at minimum")
    if not all(e["cooled"] for e in decreases):
        return result(current, "Scale-in rules met but in cooldown")
    for new in range(candidate, current):
        if not _would_flap(increases, current, new):
            reason = "Scale-in rules met" if new == candidate else "Scale-in reduced by flapping protection"
            return result(new, reason)
    return result(current, "Scale-in skipped by flapping protection")


def _would_flap(increases, current, new):
    for evaluation in increases:
        if evaluation["sufficient"]:
            projected = evaluation["value"] * current / new
            if OPERATORS[evaluation["rule"]["operator"]](projected, evaluation["rule"]["threshold"]):
                return True
    return False
