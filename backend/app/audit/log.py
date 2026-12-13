"""Append-only, hash-chained audit log.

Every record stores ``prev_hash`` and ``hash = sha256(prev_hash || canonical(record))``. Changing,
deleting or re-ordering any row breaks the chain, which ``verify_chain`` detects. On PostgreSQL
the table additionally rejects UPDATE/DELETE/TRUNCATE at the database level, and appends are
serialized with a transaction-scoped advisory lock so the chain is linear.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditEvent, new_id, utcnow
from app.db.session import Database
from app.domain.enums import ActorType
from app.events.bus import EventBus

GENESIS_HASH = "0" * 64
_ADVISORY_LOCK_KEY = 0x41554449  # "AUDI"


def _ts(dt: datetime) -> str:
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt.isoformat(timespec="microseconds")


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def compute_hash(prev_hash: str, *, id: str, occurred_at: datetime, correlation_id: str | None,
                 workflow_id: str | None, incident_id: str | None, event_type: str, actor_type: str,
                 actor_id: str, summary: str, payload: dict[str, Any], latency_ms: float | None) -> str:
    body = json.dumps(
        {
            "id": id, "occurred_at": _ts(occurred_at), "correlation_id": correlation_id,
            "workflow_id": workflow_id, "incident_id": incident_id, "event_type": event_type,
            "actor_type": actor_type, "actor_id": actor_id, "summary": summary, "payload": payload,
            "latency_ms": None if latency_ms is None else round(float(latency_ms), 3),
        },
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256((prev_hash + body).encode()).hexdigest()


def serialize(ev: AuditEvent) -> dict[str, Any]:
    return {
        "seq": ev.seq, "id": ev.id, "occurred_at": _ts(ev.occurred_at) + "Z",
        "correlation_id": ev.correlation_id, "workflow_id": ev.workflow_id, "incident_id": ev.incident_id,
        "event_type": ev.event_type, "actor_type": ev.actor_type, "actor_id": ev.actor_id,
        "summary": ev.summary, "payload": ev.payload, "latency_ms": ev.latency_ms, "hash": ev.hash,
        "prev_hash": ev.prev_hash,
    }


class AuditLog:
    def __init__(self, db: Database, bus: EventBus) -> None:
        self.db = db
        self.bus = bus
        self._local_lock = asyncio.Lock()  # SQLite has no advisory locks; serialize in-process

    async def append(
        self,
        session: AsyncSession,
        *,
        event_type: str,
        actor_type: ActorType,
        actor_id: str,
        summary: str,
        payload: dict[str, Any] | None = None,
        correlation_id: str | None = None,
        workflow_id: str | None = None,
        incident_id: str | None = None,
        latency_ms: float | None = None,
    ) -> AuditEvent:
        """Add an event inside the caller's transaction. Call ``commit`` to persist + publish."""
        await self.lock(session)
        pending: list[AuditEvent] = session.info.setdefault("pending_audit", [])
        if pending:
            prev_hash = pending[-1].hash
        else:
            prev_hash = (await session.execute(
                select(AuditEvent.hash).order_by(AuditEvent.seq.desc()).limit(1)
            )).scalar_one_or_none() or GENESIS_HASH
        payload = _jsonable(payload or {})
        ev = AuditEvent(
            id=new_id(), occurred_at=utcnow(), correlation_id=correlation_id, workflow_id=workflow_id,
            incident_id=incident_id, event_type=event_type, actor_type=actor_type.value, actor_id=actor_id,
            summary=summary[:2000], payload=payload,
            latency_ms=None if latency_ms is None else round(float(latency_ms), 3), prev_hash=prev_hash,
        )
        ev.hash = compute_hash(
            prev_hash, id=ev.id, occurred_at=ev.occurred_at, correlation_id=correlation_id,
            workflow_id=workflow_id, incident_id=incident_id, event_type=event_type,
            actor_type=ev.actor_type, actor_id=actor_id, summary=ev.summary, payload=payload,
            latency_ms=ev.latency_ms,
        )
        session.add(ev)
        pending.append(ev)
        return ev

    async def lock(self, session: AsyncSession) -> None:
        """Serialize audit writers until this transaction ends (re-entrant within a transaction).

        On SQLite, ``transaction()`` already holds an in-process lock.
        """
        if self.db.is_postgres and not session.info.get("audit_locked"):
            await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _ADVISORY_LOCK_KEY})
            session.info["audit_locked"] = True

    async def commit(self, session: AsyncSession) -> None:
        """Commit the caller's transaction, then publish its audit events to live subscribers."""
        pending: list[AuditEvent] = session.info.pop("pending_audit", [])
        session.info.pop("audit_locked", None)
        await session.commit()
        for ev in pending:
            self.bus.publish(serialize(ev))

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        """A unit of work whose state changes and audit events commit atomically.

        All writers that append audit events go through here, so the hash chain stays linear:
        on Postgres via the advisory lock taken in ``append``; on SQLite via an in-process lock.
        """
        async with self._local_lock if not self.db.is_postgres else _null():
            async with self.db.session() as s:
                try:
                    yield s
                except BaseException:
                    s.info.pop("pending_audit", None)
                    s.info.pop("audit_locked", None)
                    await s.rollback()
                    raise
                await self.commit(s)

    async def record(self, **kwargs: Any) -> dict[str, Any]:
        """Append a single event in its own transaction."""
        async with self.transaction() as s:
            ev = await self.append(s, **kwargs)
        return serialize(ev)

    async def verify_chain(self) -> dict[str, Any]:
        prev = GENESIS_HASH
        checked = 0
        async with self.db.session() as s:
            result = await s.stream_scalars(select(AuditEvent).order_by(AuditEvent.seq))
            async for ev in result:
                expected = compute_hash(
                    prev, id=ev.id, occurred_at=ev.occurred_at, correlation_id=ev.correlation_id,
                    workflow_id=ev.workflow_id, incident_id=ev.incident_id, event_type=ev.event_type,
                    actor_type=ev.actor_type, actor_id=ev.actor_id, summary=ev.summary, payload=ev.payload,
                    latency_ms=ev.latency_ms,
                )
                if ev.prev_hash != prev or ev.hash != expected:
                    return {"valid": False, "checked": checked, "broken_at_seq": ev.seq}
                prev = ev.hash
                checked += 1
        return {"valid": True, "checked": checked, "head": prev}


class _null:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> None:
        return None
