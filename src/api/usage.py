"""Aggregate counters only. Served under the existing settings access guard."""
from datetime import datetime, time, timedelta
from fastapi import APIRouter, HTTPException, Query, Request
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
