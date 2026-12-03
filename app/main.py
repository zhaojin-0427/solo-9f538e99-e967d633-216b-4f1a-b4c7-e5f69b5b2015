"""FastAPI 入口：闭馆清场接口。

打开 http://localhost:8000/docs 可直接演示。
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Body, FastAPI, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .db import Database, utc_now
from .service import DutyError, DutyService, DoorRef
from .seed import seed_if_empty


DB_PATH = os.environ.get("CLEARANCE_DB", "data/clearance.sqlite3")


# ---------------------------------------------------------------------- #
# 请求 / 响应模型
# ---------------------------------------------------------------------- #
class DoorIn(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {"room_a": "101", "room_b": "102", "is_open": True}
        },
    )

    room_a: str = Field(min_length=1, description="一侧房间号")
    room_b: str = Field(min_length=1, description="另一侧房间号")
    is_open: bool = Field(default=True, description="录入时是否开着")


class SetupIn(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "rooms": ["101", "102", "103"],
                "doors": [
                    {"room_a": "101", "room_b": "102", "is_open": True},
                    {"room_a": "102", "room_b": "103", "is_open": False},
                ],
            }
        },
    )

    rooms: list[str] = Field(default_factory=list, description="要录入的房间号")
    doors: list[DoorIn] = Field(default_factory=list, description="要录入的门")


class DoorCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"example": {"room_a": "101", "room_b": "102", "is_open": True}},
    )

    room_a: str = Field(min_length=1)
    room_b: str = Field(min_length=1)
    is_open: bool = True


class DoorPatch(BaseModel):
    model_config = ConfigDict(
        extra="forbid", json_schema_extra={"example": {"is_open": True}}
    )

    is_open: bool


class TicketIssueIn(BaseModel):
    model_config = ConfigDict(
        extra="forbid", json_schema_extra={"example": {"room": "101"}}
    )

    room: str = Field(min_length=1, description="巡查员报的房间号")


class TicketCompleteIn(BaseModel):
    model_config = ConfigDict(
        extra="forbid", json_schema_extra={"example": {"ticket_id": 1}}
    )

    ticket_id: int = Field(gt=0)


class RoomOut(BaseModel):
    code: str
    status: str


class DoorOut(BaseModel):
    id: int
    room_a: str
    room_b: str
    is_open: bool


class SetupOut(BaseModel):
    rooms_created: int
    doors_created: int
    doors: list[DoorOut]
    scope_revision: int
    invalidated_tickets: list[int]


class DoorChangeOut(BaseModel):
    door: DoorOut
    changed: bool
    scope_revision: int
    invalidated_tickets: list[int]


class TicketRoomOut(BaseModel):
    code: str
    status: str


class TicketOut(BaseModel):
    id: int
    anchor: str
    status: str
    issued_revision: int
    current_revision: int
    rooms: list[TicketRoomOut]
    created_at: str
    completed_at: str | None
    invalidated_at: str | None
    invalid_reason: str | None


class RoomStatusOut(BaseModel):
    code: str
    status: str
    open_component: list[str]
    scope_revision: int


class RegionOut(BaseModel):
    rooms: list[RoomOut]
    pending_rooms: list[str]
    room_count: int


class PendingRegionsOut(BaseModel):
    scope_revision: int
    region_count: int
    pending_room_count: int
    regions: list[RegionOut]


class EventOut(BaseModel):
    seq: int
    kind: str
    payload: dict
    created_at: str


# ---------------------------------------------------------------------- #
# 应用装配
# ---------------------------------------------------------------------- #
@asynccontextmanager
async def lifespan(app: FastAPI):
    db = Database(DB_PATH)
    app.state.db = db
    app.state.service = DutyService(db)
    if os.environ.get("CLEARANCE_SEED_DEMO", "0") == "1":
        seed_if_empty(app.state.service)
    try:
        yield
    finally:
        db.close()


app = FastAPI(
    title="闭馆清场接口",
    description=(
        "值班员录入房间与门况；巡查员按房间号领取巡查单，单上列出当时"
        "经开门相通的整片房间；走完凭单号核销。范围一旦变动，未完成单"
        "立即作废，即使恢复原样也要重新领单。各组可同时上报门况与巡查"
        "结果，以入账先后为准。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


def svc(request: Request) -> DutyService:
    return request.app.state.service


@app.exception_handler(DutyError)
async def _duty_error_handler(_: Request, exc: DutyError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": {"code": exc.code, "message": exc.message}},
    )


# ---------------------------------------------------------------------- #
# 录入
# ---------------------------------------------------------------------- #
@app.post(
    "/api/setup",
    response_model=SetupOut,
    status_code=201,
    tags=["录入"],
    summary="批量录入房间与门（房间初始待查）",
)
def setup(payload: SetupIn, request: Request) -> dict:
    return svc(request).setup(
        payload.rooms,
        [DoorRef(d.room_a, d.room_b, d.is_open) for d in payload.doors],
    )


@app.post(
    "/api/rooms",
    response_model=SetupOut,
    status_code=201,
    tags=["录入"],
    summary="录入一个房间（初始待查）",
)
def create_room(request: Request, code: str = Body(embed=True, min_length=1)) -> dict:
    return svc(request).create_room(code)


@app.post(
    "/api/doors",
    response_model=DoorChangeOut,
    status_code=201,
    tags=["录入"],
    summary="新增一扇门（可指定开闭状态）",
)
def create_door(payload: DoorCreate, request: Request) -> dict:
    return svc(request).add_door(payload.room_a, payload.room_b, payload.is_open)


# ---------------------------------------------------------------------- #
# 查询
# ---------------------------------------------------------------------- #
@app.get(
    "/api/rooms",
    response_model=list[RoomOut],
    tags=["查询"],
    summary="列出所有房间及当前状态",
)
def list_rooms(request: Request) -> list[dict]:
    return svc(request).list_rooms()


@app.get(
    "/api/rooms/{code}",
    response_model=RoomStatusOut,
    tags=["查询"],
    summary="值班员查单间当前状态与开门连通片区",
)
def room_status(request: Request, code: Annotated[str, Path(min_length=1)]) -> dict:
    return svc(request).room_status(code)


@app.get(
    "/api/doors",
    response_model=list[DoorOut],
    tags=["查询"],
    summary="列出所有门及开闭状态",
)
def list_doors(request: Request) -> list[dict]:
    return svc(request).list_doors()


# ---------------------------------------------------------------------- #
# 门况上报
# ---------------------------------------------------------------------- #
@app.patch(
    "/api/doors/{door_id}",
    response_model=DoorChangeOut,
    tags=["门况"],
    summary="报门况：开/关一扇门",
)
def patch_door(
    request: Request,
    door_id: Annotated[int, Path(gt=0)],
    payload: DoorPatch,
) -> dict:
    return svc(request).set_door_state(door_id, payload.is_open)


# ---------------------------------------------------------------------- #
# 巡查单
# ---------------------------------------------------------------------- #
@app.post(
    "/api/tickets",
    response_model=TicketOut,
    status_code=201,
    tags=["巡查"],
    summary="巡查员报房号领单（返回当时经开门相通的整片房间）",
)
def issue_ticket(payload: TicketIssueIn, request: Request) -> dict:
    return svc(request).issue_ticket(payload.room)


@app.get(
    "/api/tickets/{ticket_id}",
    response_model=TicketOut,
    tags=["巡查"],
    summary="按单号看巡查单详情与状态",
)
def get_ticket(request: Request, ticket_id: Annotated[int, Path(gt=0)]) -> dict:
    return svc(request).get_ticket(ticket_id)


@app.post(
    "/api/tickets/{ticket_id}/complete",
    response_model=TicketOut,
    tags=["巡查"],
    summary="走完后凭单号确认清空（单上整片房间置为清空）",
)
def complete_ticket(request: Request, ticket_id: Annotated[int, Path(gt=0)]) -> dict:
    return svc(request).complete_ticket(ticket_id)


@app.post(
    "/api/tickets/complete",
    response_model=TicketOut,
    tags=["巡查"],
    summary="凭单号确认清空（body 传单号）",
)
def complete_ticket_by_body(payload: TicketCompleteIn, request: Request) -> dict:
    return svc(request).complete_ticket(payload.ticket_id)


# ---------------------------------------------------------------------- #
# 值班员总览
# ---------------------------------------------------------------------- #
@app.get(
    "/api/patrol/pending",
    response_model=PendingRegionsOut,
    tags=["值班员"],
    summary="列出剩余待巡片区（按开门连通关系聚合）",
)
def pending_regions(request: Request) -> dict:
    return svc(request).pending_regions()


@app.get(
    "/api/events",
    response_model=list[EventOut],
    tags=["值班员"],
    summary="按入账先后查看账目（越靠后越晚）",
)
def events(
    request: Request, limit: Annotated[int, Query(ge=1, le=1000)] = 100
) -> list[dict]:
    return svc(request).list_events(limit)


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict:
    return {"ok": True, "now": utc_now()}
