"""Usage counters and explicitly authorized local diagnostic sessions."""
from datetime import datetime, time, timedelta
from typing import Literal
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter()


class Price(BaseModel):
    """USD per million tokens. Without input and output the model has no price of its own."""
    model_config = ConfigDict(extra="forbid")
    model: str = Field(min_length=1, max_length=150)
    input: float | None = Field(default=None, ge=0, le=100000)
    output: float | None = Field(default=None, ge=0, le=100000)
    cached: float | None = Field(default=None, ge=0, le=100000)


@router.put("/api/settings/usage/prices")
def set_price(request: Request, body: Price):
    store = getattr(request.app.state, "usage", None)
    if store is None:
        raise HTTPException(503, "Usage unavailable")
    if (body.input is None) != (body.output is None) or (body.input is None and body.cached is not None):
        raise HTTPException(422, "Input and output prices go together")
    try:
        store.set_price(body.model, None if body.input is None else (body.input, body.output, body.cached))
    except Exception:
        raise HTTPException(503, "Usage unavailable") from None
    return {"ok": True}


@router.get("/api/settings/usage")
def usage(request: Request, days: int = Query(7, ge=1, le=90)):
    today = datetime.now().date()
    start = datetime.combine(today - timedelta(days=days - 1), time.min)
    end = datetime.combine(today + timedelta(days=1), time.min)
    store = getattr(request.app.state, "usage", None)
    if store is None:
        raise HTTPException(503, "Usage unavailable")
    try:
        return store.summary(start.timestamp(), end.timestamp())
    except Exception:
        raise HTTPException(503, "Usage unavailable") from None

class DiagnosticControl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: str = Field(min_length=1, max_length=128)
    action: Literal["start", "status", "stop", "disk_on", "disk_off"]
    ttl: Literal[900, 1800, 3600] = 1800
    call_id: str | None = Field(default=None, max_length=32)


@router.post("/api/settings/usage/diagnostics")
def model_diagnostics(body: DiagnosticControl, request: Request, response: Response):
    """Only the direct, same-origin loopback settings UI may enable or inspect text."""
    from src.usage.diagnostics import manage
    if (not request.client or request.client.host not in {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
            or request.url.hostname not in {"localhost", "127.0.0.1", "::1"}
            or request.headers.get("origin") != str(request.base_url).rstrip("/")
            or request.headers.get("x-shikigami-local") != "diagnostics"
            or any(h.startswith(("forwarded", "x-forwarded-", "cf-")) for h in request.headers)):
        raise HTTPException(403, "Direct local access required")
    response.headers["Cache-Control"] = "no-store"
    if body.action != "stop":
        manager = request.app.state.session_manager
        if (body.profile in getattr(request.app.state,"deleting_profiles", ())
                or body.profile not in {s.profile_id for s in manager.list_sessions()}):
            manage(body.profile,"stop")
            raise HTTPException(404, "Character unavailable")
    try:
        from src.utils import debug_logger
        if body.action in ("disk_on", "disk_off"):
            debug_logger.set_detailed_logs(body.action == "disk_on")
        result = manage(body.profile, body.action, body.ttl, body.call_id)
        return dict(result, detailed_logs=debug_logger.detailed_logs())
    except ValueError:
        raise HTTPException(409, "Cannot start diagnostics") from None
