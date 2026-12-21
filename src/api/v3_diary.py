"""Owner-initiated daily journal actions, under the memory center's version guard."""
from fastapi import APIRouter, Request
from pydantic import BaseModel, StrictBool, StrictStr

from src.memory.v3 import diary
from .memory_v3 import CenterRoute, _check_read


router = APIRouter(prefix="/memory/{profile_id}/v3/diary", tags=["memory"], route_class=CenterRoute)


class Range(BaseModel, extra="forbid"):
    start: StrictStr
    end: StrictStr


class Day(BaseModel, extra="forbid"):
    date: StrictStr
    revision: StrictStr


class Generate(Day):
    overwrite: StrictBool = False


@router.post("/preview")
def preview(request: Request, body: Range):
    return diary.preview(request.app, request.state.session, request.state.manager, body.start, body.end)


@router.post("/generate")
async def generate(request: Request, body: Generate):
    _check_read(request)
    result = await diary.process(request.app, request.state.session, request.state.manager,
                                 date=body.date, revision=body.revision, overwrite=body.overwrite)
    return dict(date=body.date, status=result["status"])


@router.post("/delete")
def delete(request: Request, body: Day):
    _check_read(request)
    return diary.delete_day(request.app, request.state.session, request.state.manager, body.date, body.revision)
