from __future__ import annotations

from fastapi import Header, HTTPException, Query, Request

from app.container import Container
from app.policy.engine import ACTORS, Actor


def container(request: Request) -> Container:
    return request.app.state.container


def current_actor(
    x_actor_id: str | None = Header(default=None),
    actor: str | None = Query(default=None, description="For EventSource clients that cannot set headers"),
) -> Actor:
    """Resolve the calling identity.

    PoC simplification: identities come from a fixed directory and are selected with the
    ``X-Actor-Id`` header. In production this is where an OIDC/SAML token would be verified.
    """
    actor_id = x_actor_id or actor
    if not actor_id:
        raise HTTPException(401, "missing X-Actor-Id header")
    found = ACTORS.get(actor_id)
    if found is None:
        raise HTTPException(401, f"unknown actor '{actor_id}'")
    return found
