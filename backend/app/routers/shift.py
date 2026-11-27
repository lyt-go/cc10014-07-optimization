"""施工排期调班接口：延期排期查询、可用窗口、调班单与到岗台账。

这些固定路径必须注册在通用 `/{module}` 动态路由之前，否则会被当成
模块名或记录 id 抢先匹配。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.services import schedule_shift
from app.store import store

router = APIRouter(prefix="/api", tags=["施工排期调班"])


class ShiftSwapPayload(BaseModel):
    schedule_id: int | None = None
    scheduleId: int | None = None
    window: dict[str, Any] = Field(default_factory=dict)
    工匠姓名: str | None = None
    技艺类别: str | None = None
    日期: str | None = None
    开始时间: str | None = None
    结束时间: str | None = None
    主管: str | None = None
    备注说明: str | None = None
    idempotency_key: str | None = None
    confirm: bool = True

    def values(self) -> dict[str, Any]:
        data = {key: value for key, value in self.model_dump().items() if value is not None}
        return data


def _swap_or_404(swap_id: int) -> dict[str, Any]:
    swap = store.find("shift_swap", int(swap_id))
    if swap is None:
        raise HTTPException(status_code=404, detail=f"调班单 {swap_id} 不存在")
    return swap


@router.get("/shift-swap")
def list_swaps(
    status: str | None = Query(default=None),
    process: str | None = Query(default=None),
    schedule_id: int | None = Query(default=None),
) -> dict[str, Any]:
    rows = list(store.rows("shift_swap"))
    if status:
        rows = [row for row in rows if str(row.get("状态", "")) == status]
    if process:
        rows = [row for row in rows if str(row.get("计划工序", "")) == process]
    if schedule_id:
        rows = [row for row in rows if str(row.get("排期ID", "")) == str(schedule_id)]
    rows.sort(key=lambda row: int(row.get("id", 0)))
    return {"items": rows, "total": len(rows)}


@router.get("/shift-swap/ledger")
def shift_ledger(
    date: str | None = Query(default=None),
    craftsman: str | None = Query(default=None),
    craft: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> dict[str, Any]:
    """到岗台账：与排期清单共用同一组班次时段。"""
    rows = list(store.rows("craftsman_shift"))
    if date:
        rows = [row for row in rows if str(row.get("日期", "")) == date]
    if craftsman:
        rows = [row for row in rows if str(row.get("工匠姓名", "")) == craftsman]
    if craft:
        rows = [row for row in rows if str(row.get("技艺类别", "")) == craft]
    if status:
        rows = [row for row in rows if str(row.get("status", "")) == status]
    rows.sort(key=lambda row: (
        str(row.get("日期", "")), str(row.get("开始时间", "")), str(row.get("工匠姓名", ""))))
    return {"items": rows, "total": len(rows)}


@router.get("/construction_schedule/delayed/list")
def delayed_schedules(
    craft: str | None = Query(default=None),
    keyword: str | None = Query(default=None),
) -> dict[str, Any]:
    """工程主管的延期排期待办，附带同工种可用窗口预览。"""
    items: list[dict[str, Any]] = []
    for row in store.rows("construction_schedule"):
        if str(row.get("status", "")) != "已延期":
            continue
        process = str(row.get("计划工序", ""))
        if keyword and keyword not in process:
            continue
        preview = schedule_shift.available_windows(int(row.get("id", 0)), craft=craft)
        if craft and preview.get("craft") != craft:
            continue
        items.append({
            **row,
            "工种": preview.get("craft"),
            "工时": preview.get("duration_hours"),
            "可用窗口数": len(preview.get("windows", [])),
            "首个可用窗口": preview.get("windows", [None])[0],
        })
    items.sort(key=lambda row: int(row.get("id", 0)))
    return {"items": items, "total": len(items)}


@router.get("/construction_schedule/{entry_id}/available-windows")
def available_windows(
    entry_id: int,
    craft: str | None = Query(default=None),
    date: str | None = Query(default=None),
    duration_hours: float | None = Query(default=None, gt=0),
    step_minutes: int = Query(default=60, ge=15, le=240),
) -> dict[str, Any]:
    """查询能完整覆盖工序工时的同工种可用窗口。"""
    return schedule_shift.available_windows(
        entry_id, craft=craft, day=date,
        duration_hours=duration_hours, step_minutes=step_minutes,
    )


@router.get("/construction_schedule/{entry_id}/shift-ledger")
def schedule_ledger(entry_id: int) -> dict[str, Any]:
    """排期清单与到岗台账的班次一致性视图。"""
    return schedule_shift.schedule_ledger(entry_id)


@router.post("/shift-swap")
def create_swap(payload: ShiftSwapPayload) -> dict[str, Any]:
    schedule_id = payload.schedule_id or payload.scheduleId
    if schedule_id is None:
        raise HTTPException(status_code=422, detail="缺少 schedule_id")
    return schedule_shift.create_shift_swap(int(schedule_id), payload.values())


@router.post("/shift-swap/{swap_id}/confirm")
def confirm_swap(swap_id: int, payload: ShiftSwapPayload | None = None) -> dict[str, Any]:
    _swap_or_404(swap_id)
    return schedule_shift.confirm_shift_swap(
        swap_id, (payload.values() if payload else {}))


@router.post("/shift-swap/{swap_id}/receive")
def receive_swap(swap_id: int, payload: ShiftSwapPayload | None = None) -> dict[str, Any]:
    _swap_or_404(swap_id)
    values = payload.values() if payload else {}
    return schedule_shift.receive_shift_swap(
        swap_id, values.get("主管") or values.get("operator"))


@router.get("/shift-swap/{swap_id}")
def get_swap(swap_id: int) -> dict[str, Any]:
    swap = _swap_or_404(swap_id)
    return {"swap": swap}
