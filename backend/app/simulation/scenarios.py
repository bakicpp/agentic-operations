"""Deterministic, synthetic incident scenarios.

Each scenario describes a fictional service, its recent change history, how its telemetry behaves
before and after the anomaly, and how the *current* environment state maps to health. The agent
never sees this file: it only sees what the tools return. The ground truth (``root_cause_hint``)
exists so tests can check the agent's conclusion, and is never exposed through any tool or API
the agent can reach.

All names (services, people, versions) are invented.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

Health = Literal["healthy", "at_risk", "degraded"]


@dataclass(frozen=True)
class DeploymentRecord:
    id: str
    kind: Literal["deploy", "config_change"]
    version: str | None
    offset_min: int  # minutes relative to detection (negative = before)
    author: str
    summary: str
    change_ref: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LogTemplate:
    level: Literal["DEBUG", "INFO", "WARN", "ERROR"]
    logger: str
    message: str
    weight: int = 1


@dataclass(frozen=True)
class MetricProfile:
    """Baseline value, value once fully degraded, and the curve between them."""

    baseline: float
    degraded: float
    curve: Literal["step", "ramp", "sawtooth"] = "step"
    noise: float = 0.03  # relative jitter
    unit: str = ""


@dataclass(frozen=True)
class Scenario:
    key: str
    title: str
    service: str
    severity: Literal["SEV1", "SEV2", "SEV3"]
    description: str
    initial_env: dict[str, Any]
    deployments: tuple[DeploymentRecord, ...]
    anomaly_onset_min: int
    metrics: dict[str, MetricProfile]
    baseline_logs: tuple[LogTemplate, ...]
    incident_logs: tuple[LogTemplate, ...]
    health: Callable[[dict[str, Any]], Health]
    root_cause_hint: str  # ground truth, for tests only
    expected_fix: str  # action name, for tests only
    flaky_tools: dict[str, int] = field(default_factory=dict)  # tool -> number of transient failures
    # Downstream systems and their published limits, as a service catalog would list them.
    dependencies: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Optional model of how telemetry responds to a changed environment: (state, metrics with no
    # intervention at that minute) -> metrics. Without it, a remediation that makes the service
    # healthy returns metrics to baseline, and one that doesn't leaves them as they were.
    telemetry_model: Callable[[dict[str, Any], dict[str, float]], dict[str, float]] | None = None


# --- Scenario 1: a bad deploy ---------------------------------------------------------------

def _checkout_health(env: dict[str, Any]) -> Health:
    return "healthy" if env["version"] == "v2.13.2" else "degraded"


CHECKOUT_BAD_DEPLOY = Scenario(
    key="checkout-bad-deploy",
    title="Checkout error rate above SLO",
    service="checkout-service",
    severity="SEV1",
    description=(
        "Alert 'checkout-service 5xx ratio > 2% for 5m' fired. Customers report failed payments "
        "at the final checkout step."
    ),
    initial_env={"service": "checkout-service", "version": "v2.14.0", "replicas": 8,
                 "flags": {"express_pay": True}, "restarts": 0,
                 "runtime": {"http_workers_per_replica": 32, "jvm_heap_max_mb": 2048}},
    dependencies={
        "payment-gateway": {"kind": "external HTTPS API (third-party payment provider)",
                            "authorize_p99_ms_contracted": 1200, "rate_limit_rps": 2000},
    },
    deployments=(
        DeploymentRecord("dep-7c21", "deploy", "v2.12.9", -7 * 24 * 60, "m.osei",
                         "Add idempotency keys to order submission", "PR-4410"),
        DeploymentRecord("dep-7d02", "deploy", "v2.13.2", -3 * 24 * 60 - 140, "r.lindqvist",
                         "Upgrade tracing library; minor logging changes", "PR-4471"),
        DeploymentRecord("dep-7e9f", "deploy", "v2.14.0", -18, "j.alvarez",
                         "Refactor payment-gateway client; move timeouts to typed config", "PR-4502",
                         {"config_diff": {"PAYMENT_GW_TIMEOUT_MS": {"from": 3000, "to": 500}}}),
    ),
    anomaly_onset_min=-16,
    metrics={
        "error_rate_pct": MetricProfile(0.3, 14.2, "step", 0.08, "%"),
        "p99_latency_ms": MetricProfile(420, 2950, "step", 0.05, "ms"),
        "rps": MetricProfile(860, 845, "step", 0.04, "req/s"),
        "cpu_pct": MetricProfile(41, 46, "step", 0.05, "%"),
        "memory_pct": MetricProfile(58, 59, "step", 0.02, "%"),
    },
    baseline_logs=(
        LogTemplate("INFO", "http.access", "POST /api/v1/checkout 200 in {lat}ms", 6),
        LogTemplate("INFO", "payments.client", "payment-gateway authorize ok in {lat}ms", 4),
        LogTemplate("DEBUG", "cart.pricing", "price recalculated for cart {cart}", 2),
    ),
    incident_logs=(
        LogTemplate("ERROR", "payments.client",
                    "UpstreamTimeout: payment-gateway authorize exceeded deadline of 500ms (trace={trace})", 7),
        LogTemplate("ERROR", "http.access", "POST /api/v1/checkout 502 in {lat}ms", 5),
        LogTemplate("WARN", "payments.client", "retrying authorize (attempt 2/2) after timeout", 3),
        LogTemplate("INFO", "config.loader",
                    "loaded typed config: PAYMENT_GW_TIMEOUT_MS=500 PAYMENT_GW_RETRIES=2", 1),
        LogTemplate("INFO", "http.access", "POST /api/v1/checkout 200 in {lat}ms", 2),
    ),
    health=_checkout_health,
    root_cause_hint="v2.14.0 lowered PAYMENT_GW_TIMEOUT_MS from 3000 to 500",
    expected_fix="rollback_deployment",
    flaky_tools={"get_metrics": 1},
)


# --- Scenario 2: a memory leak behind a feature flag ----------------------------------------

def _inventory_health(env: dict[str, Any]) -> Health:
    if not env["flags"].get("sku_cache_v2", False):
        return "healthy"
    return "at_risk" if env.get("restarts", 0) > 0 else "degraded"


INVENTORY_MEMORY_LEAK = Scenario(
    key="inventory-memory-leak",
    title="Inventory pods OOMKilled repeatedly",
    service="inventory-service",
    severity="SEV2",
    description=(
        "Alert 'inventory-service container restarts > 3 in 15m' fired. Stock lookups intermittently "
        "fail during pod restarts."
    ),
    initial_env={"service": "inventory-service", "version": "v4.8.1", "replicas": 4,
                 "flags": {"sku_cache_v2": True, "bulk_reservations": False}, "restarts": 0,
                 "runtime": {"jvm_heap_max_mb": 3072, "db_pool_max_per_replica": 25}},
    dependencies={
        "inventory-db": {"kind": "PostgreSQL 16 primary", "max_connections": 400,
                         "reserved_superuser_connections": 5,
                         "other_clients": [{"name": "inventory-sync-worker", "pool_max": 20}]},
    },
    deployments=(
        DeploymentRecord("dep-3a10", "deploy", "v4.8.0", -12 * 24 * 60, "t.nakamura",
                         "Introduce sku_cache_v2 behind flag (default off)", "PR-2290"),
        DeploymentRecord("dep-3a44", "deploy", "v4.8.1", -6 * 24 * 60, "t.nakamura",
                         "Fix pagination on /stock/search", "PR-2301"),
        DeploymentRecord("cfg-0918", "config_change", None, -125, "p.haddad",
                         "Enable feature flag sku_cache_v2 for 100% of traffic", "CHG-5531",
                         {"flag": "sku_cache_v2", "from": False, "to": True}),
    ),
    anomaly_onset_min=-120,
    metrics={
        "memory_pct": MetricProfile(52, 97, "sawtooth", 0.01, "%"),
        "error_rate_pct": MetricProfile(0.2, 3.1, "sawtooth", 0.1, "%"),
        "p99_latency_ms": MetricProfile(180, 640, "ramp", 0.05, "ms"),
        "rps": MetricProfile(1200, 1190, "step", 0.03, "req/s"),
        "cpu_pct": MetricProfile(35, 71, "ramp", 0.05, "%"),
        "gc_pause_ms": MetricProfile(12, 410, "ramp", 0.08, "ms"),
    },
    baseline_logs=(
        LogTemplate("INFO", "http.access", "GET /stock/{sku} 200 in {lat}ms", 6),
        LogTemplate("DEBUG", "cache.sku", "sku cache hit ratio 0.93", 1),
    ),
    incident_logs=(
        LogTemplate("WARN", "jvm.gc", "GC overhead high: {gc}ms pause, old gen 94% after collection", 4),
        LogTemplate("WARN", "cache.sku_v2", "sku_cache_v2 size={entries} entries (no eviction policy configured)", 3),
        LogTemplate("ERROR", "runtime", "java.lang.OutOfMemoryError: Java heap space", 2),
        LogTemplate("ERROR", "k8s.events", "container inventory-service OOMKilled (limit 2Gi), restarting", 2),
        LogTemplate("INFO", "http.access", "GET /stock/{sku} 200 in {lat}ms", 4),
        LogTemplate("ERROR", "http.access", "GET /stock/{sku} 503 in {lat}ms", 2),
    ),
    health=_inventory_health,
    root_cause_hint="feature flag sku_cache_v2 enabled an unbounded in-memory cache",
    expected_fix="toggle_feature_flag",
)


# --- Scenario 3: connection pool exhaustion under a traffic surge ---------------------------

ORDERS_DEPENDENCIES: dict[str, dict[str, Any]] = {
    "orders-db": {"kind": "PostgreSQL 16 primary (dedicated to orders)", "max_connections": 600,
                  "reserved_superuser_connections": 10,
                  "other_clients": [{"name": "orders-reporting-etl", "pool_max": 30},
                                    {"name": "orders-admin", "pool_max": 10}]},
}

# Demand model, calibrated on the scenario's own baseline telemetry and logs, so remediations
# behave the way the data implies:
#   baseline: 640 rps hold 46% of 6 x 40 connections (logs: "active=18") -> ~110 connections, so each
#   request holds a connection for ~0.17 s (Little's law: connections = rps x hold time).
#   During the campaign rps plateaus near 1540, so ~266 connections are needed. The pool is
#   saturated at 6 replicas (240), 9 replicas give ~74% utilization, 8 give ~83% (marginal).
ORDERS_HOLD_S = 0.46 * 6 * 40 / 640
ORDERS_OTHER_CLIENTS_IN_USE = 43  # reporting ETL + admin, observed baseline (153 - 110)
ORDERS_PLATEAU_RPS = 1540


def _orders_capacity(state: dict[str, Any]) -> tuple[int, int]:
    pool = state["runtime"]["db_pool_max_per_replica"]
    db = ORDERS_DEPENDENCIES["orders-db"]
    usable = db["max_connections"] - db["reserved_superuser_connections"] - sum(
        c["pool_max"] for c in db["other_clients"])
    return state["replicas"] * pool, usable


def _orders_telemetry(state: dict[str, Any], raw: dict[str, float]) -> dict[str, float]:
    rps = raw["rps"]
    configured, usable = _orders_capacity(state)
    capacity = min(configured, usable)  # the database refuses connections beyond its limit
    demand = rps * ORDERS_HOLD_S
    load = demand / capacity
    served = min(demand, capacity)
    saturation = min(1.0, max(0.0, (load - 0.85) / 0.15))  # queueing sets in near full utilization
    return {
        "rps": rps,
        "db_pool_utilization_pct": min(100.0, demand / configured * 100),
        "p99_latency_ms": 310 * (1 + 0.3 * max(0.0, load - 0.7) / 0.3) + saturation * (4200 - 310),
        "error_rate_pct": 0.1 + saturation * 6.7,
        "cpu_pct": 14 + 24 * (served / ORDERS_HOLD_S / 640) * (6 / state["replicas"]),
        "memory_pct": raw["memory_pct"],
        "orders_db_connections": served + ORDERS_OTHER_CLIENTS_IN_USE,
        "orders_db_cpu_pct": 27 + (served - 110) * 9 / 130,
        "orders_db_query_p99_ms": raw["orders_db_query_p99_ms"],
    }


def _orders_health(env: dict[str, Any]) -> Health:
    """Health at the campaign plateau, from the same demand model as the telemetry."""
    configured, usable = _orders_capacity(env)
    return "healthy" if ORDERS_PLATEAU_RPS * ORDERS_HOLD_S / min(configured, usable) <= 0.85 else "degraded"


ORDERS_POOL_EXHAUSTION = Scenario(
    key="orders-db-pool-exhaustion",
    title="Orders API latency and timeouts",
    service="orders-api",
    severity="SEV2",
    description=(
        "Alert 'orders-api p99 latency > 1500ms for 10m' fired during a scheduled promotional "
        "campaign. Order history pages time out."
    ),
    initial_env={"service": "orders-api", "version": "v5.2.0", "replicas": 6,
                 "flags": {"order_history_v3": True}, "restarts": 0,
                 "runtime": {"db_pool_max_per_replica": 40, "db_pool_acquire_timeout_ms": 3000}},
    # 600 - 10 reserved - 40 other clients = 550 for orders-api: at most 13 replicas x 40.
    dependencies=ORDERS_DEPENDENCIES,
    telemetry_model=_orders_telemetry,
    deployments=(
        DeploymentRecord("dep-9b01", "deploy", "v5.1.9", -9 * 24 * 60, "a.kowalski",
                         "Add order-history pagination cursor", "PR-8812"),
        DeploymentRecord("dep-9b37", "deploy", "v5.2.0", -4 * 24 * 60, "a.kowalski",
                         "Bump DB driver patch version", "PR-8840"),
    ),
    anomaly_onset_min=-22,
    metrics={
        "rps": MetricProfile(640, 1540, "ramp", 0.03, "req/s"),
        "db_pool_utilization_pct": MetricProfile(46, 100, "ramp", 0.02, "%"),
        "p99_latency_ms": MetricProfile(310, 4200, "ramp", 0.05, "ms"),
        "error_rate_pct": MetricProfile(0.1, 6.8, "ramp", 0.1, "%"),
        "cpu_pct": MetricProfile(38, 64, "ramp", 0.05, "%"),
        "memory_pct": MetricProfile(49, 53, "step", 0.02, "%"),
        # Database side: connections grow only to the app pools' ceiling (6 x 40 + other clients);
        # the database itself stays fast, the wait is in the application's pool.
        "orders_db_connections": MetricProfile(153, 284, "ramp", 0.02, "conn"),
        "orders_db_cpu_pct": MetricProfile(27, 36, "ramp", 0.04, "%"),
        "orders_db_query_p99_ms": MetricProfile(14, 15, "step", 0.05, "ms"),
    },
    baseline_logs=(
        LogTemplate("INFO", "http.access", "GET /orders/history 200 in {lat}ms", 6),
        LogTemplate("DEBUG", "db.pool", "pool stats active=18 idle=22 waiting=0", 1),
    ),
    incident_logs=(
        LogTemplate("ERROR", "db.pool",
                    "Timeout acquiring connection from pool after 3000ms (active=40 idle=0 waiting={wait})", 6),
        LogTemplate("WARN", "db.pool", "pool stats active=40 idle=0 waiting={wait}", 3),
        LogTemplate("ERROR", "http.access", "GET /orders/history 504 in {lat}ms", 4),
        LogTemplate("INFO", "campaign.router", "promo campaign SPRING-FLASH traffic share 58%", 1),
        LogTemplate("INFO", "http.access", "GET /orders/history 200 in {lat}ms", 3),
    ),
    health=_orders_health,
    root_cause_hint="campaign traffic (~2.4x) saturated the per-replica DB connection pool",
    expected_fix="scale_service",
)


SCENARIOS: dict[str, Scenario] = {
    s.key: s for s in (CHECKOUT_BAD_DEPLOY, INVENTORY_MEMORY_LEAK, ORDERS_POOL_EXHAUSTION)
}


def get_scenario(key: str) -> Scenario:
    try:
        return SCENARIOS[key]
    except KeyError as exc:
        raise KeyError(f"unknown scenario '{key}'") from exc
