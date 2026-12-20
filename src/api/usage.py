"""Aggregate counters only. Served under the existing settings access guard."""
from datetime import datetime, time, timedelta
from fastapi import APIRouter, HTTPException, Query, Request

router = APIRouter()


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
