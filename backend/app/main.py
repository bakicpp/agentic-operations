from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.agent.reasoner import Reasoner
from app.api.routes import router
from app.config import Settings, get_settings
from app.container import build_container
from app.services.engine import DomainError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("agentic-ops")


def create_app(settings: Settings | None = None, reasoner: Reasoner | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with build_container(settings, reasoner) as container:
            app.state.container = container
            log.info("agent mode: %s (%s)", container.reasoner.name, container.reasoner.model or "no LLM")
            if settings.resume_on_startup:
                resumed = await container.engine.recover()
                if resumed:
                    log.info("recovered %d in-flight workflow(s): %s", len(resumed), resumed)
            yield

    app = FastAPI(title="Agentic Operations PoC", version="0.1.0", lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["*"],
                       allow_headers=["*"], allow_credentials=False)

    @app.exception_handler(DomainError)
    async def _domain_error(_: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})

    app.include_router(router)
    return app


app = create_app()
