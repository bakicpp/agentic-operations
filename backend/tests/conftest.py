from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.agent.reasoner import HeuristicReasoner
from app.config import Settings
from app.container import Container, build_container
from app.policy.engine import ACTORS

PG_URL = os.environ.get("AOPS_TEST_DATABASE_URL")  # e.g. postgresql+asyncpg://localhost/agentic_ops_test


def fast_settings(database_url: str) -> Settings:
    return Settings(
        database_url=database_url, agent_mode="heuristic", sim_tool_latency_ms=0, tool_backoff_base_s=0.01,
        verify_interval_s=0.0, tool_timeout_s=5.0, resume_on_startup=False,
    )


async def _reset_postgres(url: str) -> None:
    eng = create_async_engine(url)
    async with eng.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    await eng.dispose()


@pytest.fixture(params=["sqlite"] + (["postgres"] if PG_URL else []))
async def db_url(request, tmp_path: Path) -> str:
    if request.param == "postgres":
        assert PG_URL
        await _reset_postgres(PG_URL)
        return PG_URL
    return f"sqlite+aiosqlite:///{tmp_path / f'test-{uuid.uuid4().hex[:8]}.db'}"


@pytest.fixture
def settings(db_url: str) -> Settings:
    return fast_settings(db_url)


@pytest.fixture
async def c(settings: Settings) -> AsyncIterator[Container]:
    async with build_container(settings, HeuristicReasoner()) as container:
        yield container


@pytest.fixture
def actors():
    return {
        "viewer": ACTORS["dana.viewer"],
        "operator": ACTORS["omar.operator"],
        "approver": ACTORS["alex.approver"],
        "lead": ACTORS["sam.lead"],
    }
