"""Composition root: builds and tears down every long-lived component."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass

from langgraph.checkpoint.base import BaseCheckpointSaver

from app.agent.reasoner import Reasoner, build_reasoner
from app.agent.tools import ToolRuntime
from app.audit.log import AuditLog
from app.config import Settings
from app.db.session import Database
from app.events.bus import EventBus
from app.services.engine import WorkflowEngine


@dataclass
class Container:
    settings: Settings
    db: Database
    bus: EventBus
    audit: AuditLog
    tools: ToolRuntime
    reasoner: Reasoner
    engine: WorkflowEngine


@contextlib.asynccontextmanager
async def _checkpointer(database_url: str) -> AsyncIterator[BaseCheckpointSaver]:
    """LangGraph checkpoints live in the same database as the application state."""
    if database_url.startswith("postgresql"):
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        conn = database_url.replace("postgresql+asyncpg://", "postgresql://")
        async with AsyncPostgresSaver.from_conn_string(conn) as saver:
            await saver.setup()
            yield saver
    elif database_url.startswith("sqlite"):
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        path = database_url.split(":///", 1)[1] if ":///" in database_url else ":memory:"
        async with AsyncSqliteSaver.from_conn_string(path + ".checkpoints" if path != ":memory:" else path) as saver:
            await saver.setup()
            yield saver
    else:
        raise ValueError(f"unsupported database url {database_url!r}")


@contextlib.asynccontextmanager
async def build_container(settings: Settings, reasoner: Reasoner | None = None) -> AsyncIterator[Container]:
    db = Database(settings.database_url)
    await db.create_schema()
    bus = EventBus()
    audit = AuditLog(db, bus)
    tools = ToolRuntime(db, audit, settings)
    reasoner = reasoner or build_reasoner(settings)
    async with _checkpointer(settings.database_url) as saver:
        engine = WorkflowEngine(db=db, audit=audit, tools=tools, reasoner=reasoner, settings=settings,
                                checkpointer=saver)
        try:
            yield Container(settings, db, bus, audit, tools, reasoner, engine)
        finally:
            await engine.shutdown()
            await db.dispose()
