from __future__ import annotations

import asyncio

from sqlalchemy import select

from app.container import Container
from app.db.models import Approval, AuditEvent, Workflow


async def wait_for_status(c: Container, workflow_id: str, *statuses: str, timeout: float = 20.0) -> Workflow:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        async with c.db.session() as s:
            wf = await s.get(Workflow, workflow_id)
            assert wf is not None
        if wf.status in statuses:
            return wf
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"workflow stuck in {wf.status} (wanted {statuses}); error={wf.error}")
        await asyncio.sleep(0.02)


async def pending_approval(c: Container, workflow_id: str) -> Approval:
    async with c.db.session() as s:
        rows = (await s.execute(select(Approval).where(Approval.workflow_id == workflow_id,
                                                       Approval.status == "pending"))).scalars().all()
    assert len(rows) == 1, f"expected one pending approval, found {len(rows)}"
    return rows[0]


async def event_types(c: Container, workflow_id: str) -> list[str]:
    async with c.db.session() as s:
        return list((await s.execute(select(AuditEvent.event_type).where(AuditEvent.workflow_id == workflow_id)
                                     .order_by(AuditEvent.seq))).scalars())
