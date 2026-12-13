from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.domain.enums import RemediationAction
from app.simulation import environment as sim
from app.simulation.scenarios import SCENARIOS, get_scenario

T0 = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


@pytest.mark.parametrize("key", list(SCENARIOS))
def test_telemetry_is_deterministic(key):
    s = get_scenario(key)
    assert sim.generate_logs(s, T0) == sim.generate_logs(s, T0)
    m1 = sim.query_metrics(s, T0, metrics=None, window_minutes=60)
    m2 = sim.query_metrics(s, T0, metrics=None, window_minutes=60)
    assert m1 == m2


@pytest.mark.parametrize("key", list(SCENARIOS))
def test_metric_values_independent_of_window(key):
    s = get_scenario(key)
    name = next(iter(s.metrics))
    short = sim.query_metrics(s, T0, metrics=[name], window_minutes=10, resolution="series")["metrics"][name]["series"]
    long = sim.query_metrics(s, T0, metrics=[name], window_minutes=60, resolution="series")["metrics"][name]["series"]
    assert short == long[-10:]


def test_onset_detected_near_ground_truth():
    s = get_scenario("checkout-bad-deploy")
    series = sim.query_metrics(s, T0, metrics=["error_rate_pct"], window_minutes=60,
                               resolution="series")["metrics"]["error_rate_pct"]["series"]
    idx = sim.detect_onset(series)
    assert idx is not None
    minute = idx - 60
    assert abs(minute - s.anomaly_onset_min) <= 1


def test_logs_shift_after_onset():
    s = get_scenario("orders-db-pool-exhaustion")
    out = sim.query_logs(s, T0, since_minutes=15, level="ERROR", contains=None, limit=10)
    assert out["total_matched"] > 0
    assert any("pool" in p["pattern"].lower() for p in out["top_patterns"])
    early = sim.query_logs(s, T0, since_minutes=180, level="ERROR", contains=None, limit=500)
    assert all(e["timestamp"] >= sim._iso(T0.replace(minute=8)) for e in early["entries"])


def test_unknown_metric_rejected():
    with pytest.raises(sim.SimulationError):
        sim.query_metrics(get_scenario("checkout-bad-deploy"), T0, metrics=["bogus"], window_minutes=30)


@pytest.mark.parametrize("key,action,params,expected", [
    ("checkout-bad-deploy", RemediationAction.ROLLBACK_DEPLOYMENT, {"target_version": "v2.13.2"}, "healthy"),
    ("checkout-bad-deploy", RemediationAction.RESTART_SERVICE, {}, "degraded"),
    ("inventory-memory-leak", RemediationAction.TOGGLE_FEATURE_FLAG, {"flag": "sku_cache_v2", "enabled": False}, "healthy"),
    ("inventory-memory-leak", RemediationAction.RESTART_SERVICE, {}, "at_risk"),
    ("orders-db-pool-exhaustion", RemediationAction.SCALE_SERVICE, {"replicas": 12}, "healthy"),
    # Demand ~266 connections at the campaign plateau (Little's law on the baseline telemetry).
    ("orders-db-pool-exhaustion", RemediationAction.SCALE_SERVICE, {"replicas": 7}, "degraded"),  # ~95%
    ("orders-db-pool-exhaustion", RemediationAction.SCALE_SERVICE, {"replicas": 9}, "healthy"),  # ~74%
    ("orders-db-pool-exhaustion", RemediationAction.SCALE_SERVICE, {"replicas": 13}, "healthy"),
    # 14 x 40 = 560 > 550 connections orders-db can give orders-api: fine today, refused if traffic grows.
    ("orders-db-pool-exhaustion", RemediationAction.SCALE_SERVICE, {"replicas": 14}, "at_risk"),
])
def test_remediation_effects(key, action, params, expected):
    s = get_scenario(key)
    env = dict(s.initial_env, flags=dict(s.initial_env["flags"]))
    assert sim.health_snapshot(s, env, 0)["status"] == "degraded"
    new_env, _ = sim.apply_remediation(s, env, action, {"service": s.service, **params})
    assert sim.health_snapshot(s, new_env, 0)["status"] == expected
    assert env == dict(s.initial_env, flags=dict(s.initial_env["flags"]))  # input not mutated


def test_invalid_remediations():
    s = get_scenario("checkout-bad-deploy")
    env = dict(s.initial_env)
    with pytest.raises(sim.SimulationError):
        sim.apply_remediation(s, env, RemediationAction.ROLLBACK_DEPLOYMENT, {"service": s.service, "target_version": "v0"})
    with pytest.raises(sim.SimulationError):
        sim.apply_remediation(s, env, RemediationAction.RESTART_SERVICE, {"service": "other"})


def _onset_minute(ts: str) -> float:
    from datetime import datetime
    return (datetime.fromisoformat(ts.replace("Z", "+00:00")) - T0).total_seconds() / 60


@pytest.mark.parametrize("key", list(SCENARIOS))
def test_summary_reports_anomalies_with_onset(key):
    s = get_scenario(key)
    out = sim.query_metrics(s, T0, metrics=None, window_minutes=30)
    assert out["anomalies_by_onset"], "every scenario has at least one anomalous metric"
    first = out["metrics"][out["anomalies_by_onset"][0]]
    assert abs(_onset_minute(first["onset"]) - s.anomaly_onset_min) <= 2
    assert all("series" not in m and len(m["shape"]) == 12 for m in out["metrics"].values())


def test_summary_sees_onset_before_a_short_window():
    s = get_scenario("inventory-memory-leak")  # onset at -120 min
    mem = sim.query_metrics(s, T0, metrics=["memory_pct"], window_minutes=30)["metrics"]["memory_pct"]
    assert mem["anomaly"] and mem["onset_before_window"]
    assert mem["pattern"].startswith("sawtooth")


def test_summary_is_much_smaller_than_series():
    import json
    s = get_scenario("orders-db-pool-exhaustion")
    small = len(json.dumps(sim.query_metrics(s, T0, metrics=None, window_minutes=90)))
    big = len(json.dumps(sim.query_metrics(s, T0, metrics=None, window_minutes=90, resolution="series")))
    assert small * 4 < big


def test_capacity_data_is_exposed_and_consistent_with_telemetry():
    s = get_scenario("orders-db-pool-exhaustion")
    d = sim.query_deployments(s, T0, s.initial_env, since_hours=24)
    pool = d["current"]["runtime_config"]["db_pool_max_per_replica"]
    db = d["dependencies"]["orders-db"]
    # The saturated pool in the logs is the configured pool size.
    logs = sim.query_logs(s, T0, since_minutes=20, level="ERROR", contains="acquiring", limit=1)
    assert f"active={pool} idle=0" in logs["entries"][0]["message"]
    # Database connections plateau at the app pools' ceiling plus other clients, below max_connections.
    conns = sim.query_metrics(s, T0, metrics=["orders_db_connections"], window_minutes=30)["metrics"]["orders_db_connections"]
    ceiling = s.initial_env["replicas"] * pool + sum(c["pool_max"] for c in db["other_clients"])
    assert abs(conns["current"] - ceiling) / ceiling < 0.06 and conns["max"] < db["max_connections"]
    # The database itself is not the bottleneck.
    q = sim.query_metrics(s, T0, metrics=["orders_db_query_p99_ms"], window_minutes=30)["metrics"]["orders_db_query_p99_ms"]
    assert not q["anomaly"]
    budget = sim.connection_budget(s, s.initial_env)
    assert budget["max_replicas"] == 13 and not budget["over_capacity"]


def _scaled(replicas: int):
    s = get_scenario("orders-db-pool-exhaustion")
    env, _ = sim.apply_remediation(s, s.initial_env, RemediationAction.SCALE_SERVICE,
                                   {"service": s.service, "replicas": replicas})
    return s, env


def test_health_checks_read_the_same_telemetry_the_agent_sees():
    s, env = _scaled(9)
    for i in range(3):
        h = sim.health_snapshot(s, env, i, detected_at=T0)
        assert h["status"] == "healthy" and h["all_slos_passing"]
        # get_metrics queried at that moment ends on exactly the values verify_health checked.
        env_at = {**env, "clock_min": env["clock_min"] + i + 1}
        m = sim.query_metrics(s, T0, metrics=None, window_minutes=5, resolution="series", env=env_at)["metrics"]
        for c in h["checks"]:
            assert m[c["metric"]]["series"][-1]["v"] == c["value"]


def test_agent_sees_the_effect_of_a_remediation():
    s, env = _scaled(9)
    before = sim.query_metrics(s, T0, metrics=None, window_minutes=30)["metrics"]
    after = sim.query_metrics(s, T0, metrics=None, window_minutes=30, env=env)["metrics"]
    assert before["db_pool_utilization_pct"]["current"] > 95 and after["db_pool_utilization_pct"]["current"] < 80
    assert after["p99_latency_ms"]["current"] < 800 and "recovered_at" in after["p99_latency_ms"]
    assert after["rps"]["current"] > 1400  # the campaign traffic is still there; capacity changed
    # Database connections stay consistent with demand (not with the larger pool ceiling).
    assert 280 < after["orders_db_connections"]["current"] < 330
    logs = sim.query_logs(s, T0, since_minutes=3, level="ERROR", contains=None, limit=5, env=env)
    assert logs["total_matched"] == 0
    change = sim.query_deployments(s, T0, env, since_hours=1)["changes"][0]
    assert change["kind"] == "remediation" and change["details"] == {"replicas": 9}


def test_insufficient_scale_keeps_consistent_degraded_telemetry():
    s, env = _scaled(7)
    after = sim.query_metrics(s, T0, metrics=None, window_minutes=30, env=env)["metrics"]
    assert 85 < after["db_pool_utilization_pct"]["current"] < 100  # less saturated, still above SLO
    assert sim.health_snapshot(s, env, 0, detected_at=T0)["status"] == "degraded"


def test_pre_remediation_telemetry_is_unchanged_by_the_clock():
    s, env = _scaled(9)
    a = sim.query_metrics(s, T0, metrics=["rps"], window_minutes=60, resolution="series")["metrics"]["rps"]["series"]
    b = sim.query_metrics(s, T0, metrics=["rps"], window_minutes=60 + env["clock_min"], resolution="series",
                          env=env)["metrics"]["rps"]["series"]
    assert b[:60] == a
