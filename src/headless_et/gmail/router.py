"""Optional Pub/Sub *push* endpoint, for when the service has a public HTTPS URL.

On the user's PC (no public URL) use the pull subscription instead (``GMAIL_PUBSUB_SUBSCRIPTION``).
The endpoint only wakes the sync; the notification's content is not trusted for anything.
"""

from __future__ import annotations

import secrets

from fastapi import APIRouter, HTTPException, Query, Request, Response


def build_gmail_router(push_token: str) -> APIRouter:
    router = APIRouter(prefix="/gmail", tags=["gmail"])

    @router.post("/pubsub", status_code=204)
    async def pubsub_push(request: Request, token: str = Query(default="")) -> Response:
        if not secrets.compare_digest(token.encode(), push_token.encode()):
            raise HTTPException(status_code=403)
        worker = getattr(request.app.state, "gmail_worker", None)
        if worker is not None:
            worker.notify()
        return Response(status_code=204)

    return router
