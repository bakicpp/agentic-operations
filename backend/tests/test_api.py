from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest

from app.agent.reasoner import HeuristicReasoner
from app.main import create_app
from tests.helpers import wait_for_status

OP = {"X-Actor-Id": "omar.operator"}
VIEW = {"X-Actor-Id": "dana.viewer"}
APPROVER = {"X-Actor-Id": "alex.approver"}


@pytest.fixture
async def api(settings) -> AsyncIterator[tuple[httpx.AsyncClient, object]]:
    app = create_app(settings, HeuristicReasoner())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, app.state.container


async def test_auth_and_rbac(api):
    client, _ = api
    assert (await client.get("/api/incidents")).status_code == 401
    assert (await client.get("/api/incidents", headers={"X-Actor-Id": "mallory"})).status_code == 401
    r = await client.post("/api/incidents", json={"scenario_key": "orders-db-pool-exhaustion"}, headers=VIEW)
    assert r.status_code == 403
    r = await client.post("/api/incidents", json={"scenario_key": "nope"}, headers=OP)
    assert r.status_code == 404
    r = await client.post("/api/incidents", json={"scenario_key": "x", "extra": 1}, headers=OP)
    assert r.status_code == 422


async def test_full_flow_over_http(api):
    client, c = api
    r = await client.post("/api/incidents", json={"scenario_key": "orders-db-pool-exhaustion"}, headers=OP)
    assert r.status_code == 201
    body = r.json()
    inc_id, wf_id = body["incident"]["id"], body["workflow"]["id"]
    await wait_for_status(c, wf_id, "awaiting_approval")

    overview = (await client.get("/api/overview", headers=VIEW)).json()
    assert len(overview["pending_approvals"]) == 1 and overview["active"] == 1
    approval = (await client.get("/api/approvals?status=pending", headers=VIEW)).json()[0]

    r = await client.post(f"/api/approvals/{approval['id']}/decision", json={"decision": "approve"}, headers=VIEW)
    assert r.status_code == 403
    r = await client.post(f"/api/approvals/{approval['id']}/decision", json={"decision": "approve"}, headers=APPROVER)
    assert r.status_code == 200 and r.json()["status"] == "approved"
    r = await client.post(f"/api/approvals/{approval['id']}/decision", json={"decision": "reject", "reason": "x"},
                          headers=APPROVER)
    assert r.status_code == 409
    await wait_for_status(c, wf_id, "resolved")

    detail = (await client.get(f"/api/incidents/{inc_id}", headers=VIEW)).json()
    assert detail["workflow"]["status"] == "resolved"
    assert detail["incident"]["environment"]["replicas"] >= 10

    events = (await client.get(f"/api/workflows/{wf_id}/events", headers=VIEW)).json()
    seqs = [e["seq"] for e in events]
    assert seqs == sorted(seqs)
    assert all(e["correlation_id"] == body["workflow"]["correlation_id"] for e in events)

    page = (await client.get("/api/audit", params={"q": "approved", "limit": 5}, headers=VIEW)).json()
    assert any(e["event_type"] == "approval.approved" for e in page["items"])
    tools = (await client.get("/api/audit", params={"event_type": "tool.", "limit": 500}, headers=VIEW)).json()
    assert tools["items"] and all(e["event_type"].startswith("tool.") for e in tools["items"])
    assert (await client.get("/api/audit/verify", headers=VIEW)).json()["valid"] is True
