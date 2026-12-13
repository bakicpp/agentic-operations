"""Synthetic telemetry and state transitions for the simulated environment.

Everything here is a pure function of (scenario, environment state, detection time), seeded by the
scenario key, so the same incident always produces the same logs, metrics and deployment history.
"""

from __future__ import annotations

import copy
import math
import random
import re
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from app.domain.enums import RemediationAction
from app.simulation.scenarios import MetricProfile, Scenario

LOG_HORIZON_MIN = 180
LOG_LINES_PER_MIN = 3
SAWTOOTH_PERIOD_MIN = 25

# Service-level objectives used by verify_health.
SLO_THRESHOLDS: dict[str, float] = {
    "error_rate_pct": 1.0,
    "p99_latency_ms": 800.0,
    "memory_pct": 85.0,
    "db_pool_utilization_pct": 85.0,
}


class SimulationError(ValueError):
    """Raised when a request is invalid for the simulated environment (bad service, version...)."""


def _rng(*parts: object) -> random.Random:
    return random.Random(":".join(str(p) for p in parts))


def _iso(ts: datetime) -> str:
    return ts.isoformat(timespec="seconds").replace("+00:00", "Z")


def _metric_value(p: MetricProfile, minute: int, onset: int, rng: random.Random) -> float:
    if minute < onset:
        base = p.baseline
    else:
        elapsed = minute - onset
        span = max(1, -onset)
        if p.curve == "step":
            frac = min(1.0, (elapsed + 1) / 2)  # reaches degraded within ~2 minutes
        elif p.curve == "ramp":
            frac = min(1.0, (elapsed + 1) / span)
        else:  # sawtooth: climbs, then resets (e.g. OOM kill -> restart)
            frac = ((elapsed % SAWTOOTH_PERIOD_MIN) + 1) / SAWTOOTH_PERIOD_MIN
        base = p.baseline + (p.degraded - p.baseline) * frac
    jitter = 1 + rng.uniform(-p.noise, p.noise)
    return round(base * jitter, 2)


def _fill(template: str, rng: random.Random, degraded: bool) -> str:
    values = {
        "lat": str(rng.randint(2400, 3100) if degraded else rng.randint(60, 380)),
        "cart": f"c_{rng.randrange(16**6):06x}",
        "trace": f"{rng.randrange(16**12):012x}",
        "sku": f"SKU-{rng.randint(10000, 99999)}",
        "gc": str(rng.randint(280, 520)),
        "entries": f"{rng.uniform(0.9, 1.6):.2f}M",
        "wait": str(rng.randint(12, 96)),
    }
    return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)), template)


# --- Simulated clock and change timeline ----------------------------------------------------
# Minutes are relative to detection (0 = detected_at). The clock starts at 0 and only advances when
# execute_remediation changes the environment, so a re-investigation after a change sees telemetry
# that reflects it. Every observation is still a pure function of (scenario, environment).

SETTLE_MIN = 5  # simulated minutes between a change being applied and the next observation
_STATE_KEYS = ("version", "replicas", "flags", "restarts", "runtime")


def clock_min(env: dict[str, Any]) -> int:
    return int(env.get("clock_min", 0))


def now(detected_at: datetime, env: dict[str, Any]) -> datetime:
    return detected_at + timedelta(minutes=clock_min(env))


def _state(env: dict[str, Any]) -> dict[str, Any]:
    return {k: copy.deepcopy(env[k]) for k in _STATE_KEYS if k in env}


def _changes_in_effect(env: dict[str, Any], minute: int) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(change in effect at ``minute``, the one before it). None means the original environment."""
    current = previous = None
    for h in env.get("history", []):
        if h["at_min"] <= minute:
            previous, current = current, h
    return current, previous


def _normalize(message: str) -> str:
    """Collapse variable parts so identical errors group together (like a log-pattern view)."""
    msg = re.sub(r"\b[0-9a-f]{12}\b", "<id>", message)
    msg = re.sub(r"SKU-\d+", "SKU-<n>", msg)
    msg = re.sub(r"\d+(\.\d+)?", "<n>", msg)
    return msg


def generate_logs(scenario: Scenario, detected_at: datetime, env: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    env = env or scenario.initial_env
    rng = _rng(scenario.key, "logs")
    lines: list[dict[str, Any]] = []
    for minute in range(-LOG_HORIZON_MIN, clock_min(env)):
        degraded = minute >= scenario.anomaly_onset_min
        change, _ = _changes_in_effect(env, minute)
        if degraded and change is not None:
            degraded = scenario.health(change["state"]) == "degraded"
        pool = scenario.incident_logs if degraded else scenario.baseline_logs
        weights = [t.weight for t in pool]
        for i in range(LOG_LINES_PER_MIN):
            tpl = rng.choices(pool, weights=weights, k=1)[0]
            ts = detected_at + timedelta(minutes=minute, seconds=i * (60 // LOG_LINES_PER_MIN) + rng.randint(0, 9))
            lines.append({
                "timestamp": _iso(ts),
                "level": tpl.level,
                "logger": tpl.logger,
                "message": _fill(tpl.message, rng, degraded and tpl.level in {"ERROR", "WARN"}),
            })
    lines.sort(key=lambda r: r["timestamp"], reverse=True)
    return lines


def query_logs(
    scenario: Scenario,
    detected_at: datetime,
    *,
    since_minutes: int,
    level: str | None,
    contains: str | None,
    limit: int,
    env: dict[str, Any] | None = None,
) -> dict[str, Any]:
    env = env or scenario.initial_env
    end = now(detected_at, env)
    cutoff = _iso(end - timedelta(minutes=since_minutes))
    rows = [r for r in generate_logs(scenario, detected_at, env) if r["timestamp"] >= cutoff]
    if level:
        order = ["DEBUG", "INFO", "WARN", "ERROR"]
        rows = [r for r in rows if order.index(r["level"]) >= order.index(level)]
    if contains:
        needle = contains.lower()
        rows = [r for r in rows if needle in r["message"].lower() or needle in r["logger"].lower()]
    by_level = Counter(r["level"] for r in rows)
    patterns = Counter((r["level"], r["logger"], _normalize(r["message"])) for r in rows if r["level"] in {"WARN", "ERROR"})
    first_seen: dict[tuple[str, str, str], str] = {}
    for r in reversed(rows):
        key = (r["level"], r["logger"], _normalize(r["message"]))
        first_seen.setdefault(key, r["timestamp"])
    return {
        "service": scenario.service,
        "window": {"from": cutoff, "to": _iso(end)},
        "total_matched": len(rows),
        "counts_by_level": dict(by_level),
        "top_patterns": [
            {"level": lv, "logger": lg, "pattern": pat, "count": n, "first_seen": first_seen[(lv, lg, pat)]}
            for (lv, lg, pat), n in patterns.most_common(6)
        ],
        "entries": rows[:limit],
    }


SHAPE_POINTS = 12


def _raw_values(scenario: Scenario, end_min: int) -> dict[str, list[float]]:
    """Telemetry as it evolves with no intervention, minutes -LOG_HORIZON_MIN..end_min-1.

    The RNG stream is consumed minute by minute, so a value never depends on the query window.
    """
    out: dict[str, list[float]] = {}
    for name, profile in scenario.metrics.items():
        rng = _rng(scenario.key, "metric", name)
        out[name] = [_metric_value(profile, m, scenario.anomaly_onset_min, rng)
                     for m in range(-LOG_HORIZON_MIN, end_min)]
    return out


def _target(scenario: Scenario, change: dict[str, Any] | None, minute: int,
            raw: dict[str, float]) -> dict[str, float]:
    """Noise-free metric values at ``minute`` under the change in effect (None = untouched)."""
    if change is None:
        return raw
    state = change["state"]
    if scenario.telemetry_model is not None:
        return scenario.telemetry_model(state, raw)
    status = scenario.health(state)
    if status == "degraded":
        return raw
    out = {n: p.baseline for n, p in scenario.metrics.items()}
    if status == "at_risk":
        # Restart cleared the heap but the leak is still there: memory climbs again (~10% of the
        # leak's range per minute), so it will degrade again without a real fix.
        frac = min(0.9, 0.1 * (minute - change["at_min"]))
        for n in ("memory_pct", "gc_pause_ms"):
            if n in scenario.metrics:
                p = scenario.metrics[n]
                out[n] = p.baseline + (p.degraded - p.baseline) * frac
    return out


def _all_series(scenario: Scenario, detected_at: datetime, env: dict[str, Any],
                end_min: int | None = None) -> dict[str, list[dict[str, Any]]]:
    """Every metric, minute by minute, up to the simulated "now", including the effect of changes."""
    end = clock_min(env) if end_min is None else end_min
    raw = _raw_values(scenario, end)
    names = list(scenario.metrics)
    series: dict[str, list[dict[str, Any]]] = {n: [] for n in names}
    for i, minute in enumerate(range(-LOG_HORIZON_MIN, end)):
        raw_now = {n: raw[n][i] for n in names}
        change, previous = _changes_in_effect(env, minute)
        values = raw_now
        if change is not None:
            values = dict(_target(scenario, change, minute, raw_now))
            if minute - change["at_min"] < 2:  # changes take ~2 minutes to show fully
                before = _target(scenario, previous, minute, raw_now)
                values = {n: (values[n] + before[n]) / 2 for n in names}
            for n in names:
                p = scenario.metrics[n]
                jitter = _rng(scenario.key, "post", n, minute).uniform(-p.noise, p.noise)
                values[n] = round(values[n] * (1 + jitter), 2) if values[n] is not raw_now[n] else raw_now[n]
        t = _iso(detected_at + timedelta(minutes=minute))
        for n in names:
            series[n].append({"t": t, "v": values[n]})
    return series


def _pattern(post: list[float], baseline: float) -> str:
    if len(post) < 2:
        return "change"
    direction = "rise" if post[-1] >= baseline else "drop"
    span = max(abs(v - baseline) for v in post) or 1.0
    resets = sum(1 for a, b in zip(post, post[1:], strict=False) if abs(b - a) > 0.3 * span and abs(b - baseline) < abs(a - baseline))
    if resets >= 2:
        return f"sawtooth ({resets} resets, repeated climb then drop)"
    peak_idx = next(i for i, v in enumerate(post) if abs(v - baseline) >= 0.9 * span)
    return f"step {direction} (within {peak_idx + 1} min)" if peak_idx <= 2 else f"gradual {direction} over {peak_idx + 1} min"


def _recovery_index(full: list[dict[str, Any]], onset_idx: int, baseline: float) -> int | None:
    """Start of a trailing run (>= 2 points) back within 15% of baseline, after the onset."""
    tol = max(abs(baseline) * 0.15, 1e-9)
    i = len(full)
    while i > onset_idx + 1 and abs(full[i - 1]["v"] - baseline) <= tol:
        i -= 1
    return i if len(full) - i >= 2 else None


def _shape(values: list[float], points: int = SHAPE_POINTS) -> list[float]:
    """Bucket means: a coarse picture of the curve for a fraction of the tokens."""
    n = len(values)
    if n <= points:
        return [round(v, 1) for v in values]
    out = []
    for i in range(points):
        chunk = values[i * n // points:(i + 1) * n // points]
        out.append(round(sum(chunk) / len(chunk), 1))
    return out


def summarize_metric(name: str, unit: str, full: list[dict[str, Any]], window_minutes: int) -> dict[str, Any]:
    window = full[-window_minutes:]
    values = [p["v"] for p in window]
    onset_idx = detect_onset(full)
    if onset_idx is not None:
        pre = [p["v"] for p in full[max(0, onset_idx - 30):onset_idx]]
        baseline = sum(pre) / len(pre)
    else:
        baseline = sum(values[:5]) / min(5, len(values))
    current = values[-1]
    out: dict[str, Any] = {
        "unit": unit,
        "baseline": round(baseline, 2),
        "current": round(current, 2),
        "min": round(min(values), 2),
        "max": round(max(values), 2),
        "change_pct": round((current - baseline) / baseline * 100, 1) if baseline else None,
        "anomaly": onset_idx is not None,
    }
    if onset_idx is not None:
        out["onset"] = full[onset_idx]["t"]
        out["onset_before_window"] = onset_idx < len(full) - window_minutes
        recovered = _recovery_index(full, onset_idx, baseline)
        segment = full[onset_idx:recovered] if recovered is not None else full[onset_idx:]
        out["pattern"] = _pattern([p["v"] for p in segment], baseline)
        if recovered is not None:
            out["recovered_at"] = full[recovered]["t"]
            out["pattern"] += f"; back near baseline since {full[recovered]['t'][11:16]}Z"
    threshold = SLO_THRESHOLDS.get(name)
    if threshold is not None:
        breach = next((p["t"] for p in window if p["v"] > threshold), None)
        out["slo"] = {"threshold": threshold, "breached": current > threshold, "first_breach_in_window": breach}
    out["shape"] = _shape(values)
    return out


def query_metrics(
    scenario: Scenario,
    detected_at: datetime,
    *,
    metrics: list[str] | None,
    window_minutes: int,
    resolution: str = "summary",
    env: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Aggregated statistics and detected anomalies by default; raw minute points on request.

    Onset detection and baselines use the full 3-hour history, so an anomaly that began before a
    short window is still reported (``onset_before_window``) instead of being missed.
    """
    names = metrics or list(scenario.metrics)
    unknown = [m for m in names if m not in scenario.metrics]
    if unknown:
        raise SimulationError(f"unknown metric(s) {unknown}; available: {sorted(scenario.metrics)}")
    env = env or scenario.initial_env
    all_series = _all_series(scenario, detected_at, env)
    out: dict[str, Any] = {}
    for name in names:
        full = all_series[name]
        out[name] = summarize_metric(name, scenario.metrics[name].unit, full, window_minutes)
        if resolution == "series":
            out[name]["series"] = full[-window_minutes:]
    anomalies = sorted((n for n, m in out.items() if m["anomaly"]), key=lambda n: out[n]["onset"])
    return {
        "service": scenario.service,
        "window": {"from": _iso(now(detected_at, env) - timedelta(minutes=window_minutes)),
                   "to": _iso(now(detected_at, env)), "minutes": window_minutes},
        "shape_points": min(SHAPE_POINTS, window_minutes),
        "anomalies_by_onset": anomalies,
        "metrics": out,
    }


def query_deployments(scenario: Scenario, detected_at: datetime, env: dict[str, Any], *, since_hours: int) -> dict[str, Any]:
    cutoff = now(detected_at, env) - timedelta(hours=since_hours)
    records = []
    for h in reversed(env.get("history", [])):
        records.append({"id": h["id"], "kind": "remediation", "version": h["state"].get("version"),
                        "timestamp": _iso(detected_at + timedelta(minutes=h["at_min"])), "author": h["by"],
                        "summary": h["summary"], "change_ref": h["id"], "details": h["details"]})
    for d in sorted(scenario.deployments, key=lambda d: d.offset_min, reverse=True):
        ts = detected_at + timedelta(minutes=d.offset_min)
        if ts < cutoff:
            continue
        records.append({
            "id": d.id, "kind": d.kind, "version": d.version, "timestamp": _iso(ts),
            "author": d.author, "summary": d.summary, "change_ref": d.change_ref, "details": d.details,
        })
    out: dict[str, Any] = {
        "service": scenario.service,
        "current": {"version": env["version"], "replicas": env["replicas"], "feature_flags": env["flags"],
                    "runtime_config": env.get("runtime", {})},
        "available_versions": sorted({d.version for d in scenario.deployments if d.version}),
        "changes": records,
    }
    if scenario.dependencies:
        out["dependencies"] = scenario.dependencies
    return out


def connection_budget(scenario: Scenario, env: dict[str, Any]) -> dict[str, Any] | None:
    """Database connections the service's pools can open vs. what the database accepts.

    Returns None when the service has no pooled database dependency.
    """
    pool = env.get("runtime", {}).get("db_pool_max_per_replica")
    db = next(((n, d) for n, d in scenario.dependencies.items() if "max_connections" in d), None)
    if pool is None or db is None:
        return None
    name, spec = db
    others = sum(c["pool_max"] for c in spec.get("other_clients", []))
    available = spec["max_connections"] - spec.get("reserved_superuser_connections", 0) - others
    demand = env["replicas"] * pool
    return {"database": name, "service_pool_total": demand, "available_for_service": available,
            "max_replicas": available // pool, "over_capacity": demand > available}


def health_snapshot(scenario: Scenario, env: dict[str, Any], check_index: int,
                    detected_at: datetime | None = None) -> dict[str, Any]:
    """SLO checks at simulated now + ``check_index`` minutes, read from the same series get_metrics serves."""
    from datetime import UTC
    detected_at = detected_at or datetime(2026, 1, 1, tzinfo=UTC)
    at = clock_min(env) + check_index
    series = _all_series(scenario, detected_at, env, end_min=at + 1)
    current = {n: s[-1]["v"] for n, s in series.items()}
    checks = []
    for name, threshold in SLO_THRESHOLDS.items():
        if name in current:
            checks.append({"metric": name, "value": current[name], "threshold": threshold,
                           "passed": current[name] <= threshold})
    passing = all(c["passed"] for c in checks)
    budget = connection_budget(scenario, env)
    warnings: list[str] = []
    if scenario.telemetry_model is not None:
        state = "healthy" if passing else "degraded"
    else:
        state = scenario.health(env)
    if budget and budget["over_capacity"]:
        warnings.append(f"{budget['database']}: {env['replicas']} replicas can open up to "
                        f"{budget['service_pool_total']} connections but only {budget['available_for_service']} "
                        "are available; a further traffic increase would be refused (too many clients)")
        if state == "healthy":
            state = "at_risk"
    if state == "at_risk" and scenario.telemetry_model is None:
        warnings.append("memory_pct trending upward since last restart (~+4.5%/min); recurrence likely")
    return {
        "service": scenario.service,
        "status": state,
        "observed_at": _iso(detected_at + timedelta(minutes=at)),
        "checks": checks,
        "all_slos_passing": passing,
        "warnings": warnings,
        "current": current,
        "environment": {"version": env["version"], "replicas": env["replicas"], "feature_flags": env["flags"]},
    }


def apply_remediation(
    scenario: Scenario, env: dict[str, Any], action: RemediationAction, params: dict[str, Any],
    by: str = "workflow-engine",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (new_env, result). Raises SimulationError if the action is not applicable."""
    if params.get("service") != scenario.service:
        raise SimulationError(f"service '{params.get('service')}' is not part of this incident")
    new = copy.deepcopy(env)
    if action is RemediationAction.RESTART_SERVICE:
        new["restarts"] = env.get("restarts", 0) + 1
        result = {"message": f"rolling restart of {env['replicas']} replicas completed"}
    elif action is RemediationAction.SCALE_SERVICE:
        replicas = int(params["replicas"])
        new["replicas"] = replicas
        result = {"message": f"scaled from {env['replicas']} to {replicas} replicas", "from": env["replicas"], "to": replicas}
    elif action is RemediationAction.ROLLBACK_DEPLOYMENT:
        target = params["target_version"]
        versions = {d.version for d in scenario.deployments if d.version}
        if target not in versions:
            raise SimulationError(f"version '{target}' was never deployed for {scenario.service}")
        if target == env["version"]:
            raise SimulationError(f"{target} is already the running version")
        new["version"] = target
        result = {"message": f"rolled back from {env['version']} to {target}", "from": env["version"], "to": target}
    elif action is RemediationAction.TOGGLE_FEATURE_FLAG:
        flag, enabled = params["flag"], bool(params["enabled"])
        if flag not in env["flags"]:
            raise SimulationError(f"feature flag '{flag}' does not exist")
        new["flags"][flag] = enabled
        result = {"message": f"feature flag {flag} set to {enabled}", "flag": flag, "from": env["flags"][flag], "to": enabled}
    else:  # pragma: no cover - enum is exhaustive
        raise SimulationError(f"unsupported action {action}")
    at = clock_min(env) + 1  # the change lands one simulated minute after it is executed
    history = new.setdefault("history", [])
    history.append({"id": f"chg-{len(history) + 1}", "at_min": at, "by": by, "action": action.value,
                    "summary": result["message"], "details": {k: v for k, v in params.items() if k != "service"},
                    "state": _state(new)})
    new["clock_min"] = at + SETTLE_MIN
    return new, result


def detect_onset(series: list[dict[str, Any]]) -> int | None:
    """Index of the first sustained deviation from the early-window baseline (simple change-point)."""
    values = [p["v"] for p in series]
    if len(values) < 8:
        return None
    base = values[:5]
    mean = sum(base) / len(base)
    sd = math.sqrt(sum((v - mean) ** 2 for v in base) / len(base)) or abs(mean) * 0.02 or 1.0
    for i in range(5, len(values) - 2):
        if all(abs(values[j] - mean) > max(4 * sd, abs(mean) * 0.25) for j in range(i, i + 3)):
            # The threshold fires late on a gradual ramp; walk back to where the excursion in the
            # same direction began, so a slow rise and a sudden step get comparable onset times.
            sign = 1 if values[i] > mean else -1
            while i > 5 and (values[i - 1] - mean) * sign > 2.5 * sd:
                i -= 1
            return i
    return None
