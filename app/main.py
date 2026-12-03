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


class ReturnAuditIn(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"example": {"ticket_id": 1, "room_code": "101"}},
    )

    ticket_id: int = Field(gt=0, description="已核销单号")
    room_code: str | None = Field(default=None, min_length=1, description="该单内的房号")
    room: str | None = Field(default=None, min_length=1, description="room_code 的等价别名")

    def resolved_room(self) -> str:
        code = self.room_code or self.room
        if not code:
            raise ValueError("需要 room_code（或 room）指定单内房号")
        return code


class OtherSideOut(BaseModel):
    endpoint: str = Field(description="触发门在「另一侧」的端点房号")
    rooms: list[str] = Field(description="开门前该侧经当时开门连通的全部房间")
    pending_rooms: list[str] = Field(description="开门前该侧仍处于待巡的房间")


class ReturnCauseOut(BaseModel):
    door_id: int = Field(description="触发返巡的门号")
    event_seq: int = Field(description="触发开门那笔入账的入账序号（events.seq）")
    trigger_kind: str = Field(
        description="触发账目类型：setup（批量录入）/ door_added（新增门）/ door_state_changed（门况变化）"
    )
    batch_index: int | None = Field(
        description="一笔录入含多扇打开的门时，触发门在录入顺序中的下标（从 0 开始）；非批量账目为 null"
    )
    door_room_a: str
    door_room_b: str
    triggered_at: str | None = Field(description="触发账目入账时间")
    other_side: OtherSideOut
    other_side_pending_rooms: list[str] = Field(
        description="开门前另一侧有哪些房间待巡（与 other_side.pending_rooms 相同，便于直接取用）"
    )
    message: str


class ReturnAuditOut(BaseModel):
    ticket_id: int
    room_code: str
    status: str = Field(
        description="returned_pending=已查到核销后首次返巡原因；not_returned=截至查账快照尚未返巡"
    )
    returned: bool
    cached: bool = Field(
        description="true=命中已查明的缓存结论，未重扫旧账；false=本次现场重放账目得出"
    )
    snapshot_seq: int = Field(description="本次查账截止的入账序号，只含查账开始时已入账记录")
    completion_seq: int | None = Field(description="该单核销账目的入账序号")
    room_status_at_snapshot: str | None = Field(
        description="查账快照重放末态中该房状态（pending/cleared）"
    )
    # 平铺关键字段，方便直接取用；结构化明细见 cause。
    door_id: int | None = Field(default=None, description="触发返巡的门号（同 cause.door_id）")
    event_seq: int | None = Field(default=None, description="触发开门的入账序号（同 cause.event_seq）")
    other_side_pending_rooms: list[str] = Field(
        default_factory=list, description="开门前另一侧待巡房间（同 cause.other_side_pending_rooms）"
    )
    cause: ReturnCauseOut | None = Field(description="首次返巡原因；未返巡时为 null")
    message: str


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
        "结果，以入账先后为准。\n\n"
        "新增「返巡查账」：房间核销后又被列为待巡时，用 "
        "`GET /api/tickets/{ticket_id}/return-audit?room_code=房号` "
        "查该房核销后第一次转回待巡是哪次开门引起的——回包给出门号、"
        "入账序号，以及开门前另一侧仍待巡的房间；一笔录入多扇开门时按"
        "录入顺序取最先触发的门；尚未返巡会直接说明；查明后结论落库，"
        "重查不再重扫旧账，后续再核销或开关门也不改变当初原因。每次查账"
        "只认查账开始时已入账的记录，查账期间的新入账不影响本次结论。"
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


# ---------------------------------------------------------------------- #
# 返巡查账：已核销房间又被列为待巡，查是哪次开门引起的
# ---------------------------------------------------------------------- #
def _resolve_room_code(room_code: str | None, room: str | None) -> str:
    code = room_code or room
    if not code:
        raise DutyError(422, "missing_room", "需要 room_code（或 room）查询参数指定单内房号")
    return code


@app.get(
    "/api/tickets/{ticket_id}/return-audit",
    response_model=ReturnAuditOut,
    tags=["返巡查账"],
    summary="凭已核销单号+单内房号，查核销后第一次转回待巡的开门原因",
)
@app.get(
    "/api/tickets/{ticket_id}/return-reason",
    response_model=ReturnAuditOut,
    tags=["返巡查账"],
    summary="返巡查账别名（同 /api/tickets/{ticket_id}/return-audit）",
)
def audit_ticket_room_return(
    request: Request,
    ticket_id: Annotated[int, Path(gt=0, description="已核销单号")],
    room_code: Annotated[str | None, Query(min_length=1, description="该单内的房号")] = None,
    room: Annotated[str | None, Query(min_length=1, description="room_code 的等价别名")] = None,
) -> dict:
    return svc(request).audit_room_return(ticket_id, _resolve_room_code(room_code, room))


@app.get(
    "/api/return-audit",
    response_model=ReturnAuditOut,
    tags=["返巡查账"],
    summary="返巡查账（query 版：ticket_id + room_code/room）",
)
@app.get(
    "/api/audit/room-return",
    response_model=ReturnAuditOut,
    tags=["返巡查账"],
    summary="返巡查账别名（query 版，同 /api/return-audit）",
)
def audit_room_return_query(
    request: Request,
    ticket_id: Annotated[int, Query(gt=0, description="已核销单号")],
    room_code: Annotated[str | None, Query(min_length=1, description="该单内的房号")] = None,
    room: Annotated[str | None, Query(min_length=1, description="room_code 的等价别名")] = None,
) -> dict:
    return svc(request).audit_room_return(ticket_id, _resolve_room_code(room_code, room))


@app.post(
    "/api/return-audit",
    response_model=ReturnAuditOut,
    tags=["返巡查账"],
    summary="返巡查账（body 版：{ticket_id, room_code}，room 亦可）",
)
def audit_room_return_body(payload: ReturnAuditIn, request: Request) -> dict:
    try:
        room_code = payload.resolved_room()
    except ValueError as exc:
        raise DutyError(422, "missing_room", str(exc)) from exc
    return svc(request).audit_room_return(payload.ticket_id, room_code)


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict:
    return {"ok": True, "now": utc_now()}
