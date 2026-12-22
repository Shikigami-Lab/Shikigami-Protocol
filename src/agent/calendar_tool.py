"""Host calendar arithmetic for model-authored plans. No writes or reminders."""
from datetime import datetime, timedelta
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from src.agent.tool_registry import BusinessToolSpec, register_business_tool

Offset = Annotated[int, Field(strict=True, ge=-36500, le=36500)]
LocalTime = Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]
LocalDate = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]


class CalendarQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    days: Offset = 0
    date: LocalDate | None = None
    at: LocalTime | None = None


async def resolve(app, session, args):
    now = datetime.now()
    base = datetime.fromisoformat(args.date) if args.date else now
    target = base.date() + timedelta(days=args.days)
    result = dict(ok=True, now=now.astimezone().isoformat(timespec="seconds"),
                  date=target.isoformat(), iso_weekday=target.isoweekday())
    if args.at:
        local = datetime.fromisoformat(f"{target}T{args.at}")
        stamps = set()
        for fold in (0, 1):
            stamp = local.replace(fold=fold).timestamp()
            if datetime.fromtimestamp(stamp) == local:
                stamps.add(stamp)
        if len(stamps) != 1:
            raise ValueError("Local time is missing or ambiguous")
        result.update(due_date=stamps.pop(), local=local.astimezone().isoformat())
    return result


def wrapper(call):
    from mcp.server.fastmcp import Context

    async def calendar_resolve(ctx: Context, days: Offset = 0, date: LocalDate | None = None,
                               at: LocalTime | None = None) -> dict[str, Any]:
        """Resolve host-local dates. days is relative to today or YYYY-MM-DD date.
        For tomorrow use days=1. Supply at=HH:MM only for a known time to get a Unix due_date.
        Never guess timestamps. This tool does not schedule anything."""
        args = CalendarQuery(days=days, date=date, at=at)
        return await call("calendar_resolve", args.model_dump(), ctx.request_id)
    return calendar_resolve


register_business_tool(BusinessToolSpec(name="calendar_resolve", args_model=CalendarQuery,
    handler=resolve, capability="todo_enabled", wrapper_factory=wrapper,
    error_message="Check date and local time. Use a valid unambiguous calendar time."))
