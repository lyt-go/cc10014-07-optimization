"""施工排期调班领域逻辑。

工程主管从延期排期查询同工种可用班次，选定时段直接确认调班。
确认过程在进程内串行化，保证同一位工匠的重叠时段最多只有一条确认记录。

核心约定：
- 可排班班次存放在 ``craftsman_shift``（到岗台账），排期确认后同一批班次
  会回写排期行，排期清单与到岗台账始终来自同一次原子更新。
- 候选窗口只能由状态为「可排班」的连续班次组成，且必须完整覆盖工序工时。
- 相邻班次首尾相接时可以合并成候选窗口，因此长工序可以跨多个班次施工。
- 已排班 / 已到岗 / 抢险占用 都属于占用，重叠时段不得再次确认。
"""
from __future__ import annotations

import re
import threading
from datetime import date as date_cls
from datetime import datetime, timedelta
from typing import Any

from app.store import store

# 占用班次的状态；只有「可排班」参与候选窗口。
BOOKED_STATUSES = {"已排班", "已到岗", "抢险占用"}
FREE_STATUS = "可排班"
REQUIRED_STATUS = {"待确认", "已确认", "已接收"}

_BOOKING_LOCK = threading.RLock()


# ── 基础工具 ──────────────────────────────────────────────────────
def _parse_hours(value: Any, default: float = 1.0) -> float:
    """把「2小时」「120分钟」之类的字段解析成小时数。"""
    if isinstance(value, (int, float)):
        return max(float(value), 0.0)
    text = str(value or "")
    match = re.search(r"(\d+(?:\.\d+)?)", text)
    if not match:
        return default
    number = float(match.group(1))
    if "分钟" in text:
        number = number / 60
    return max(number, 0.0)


def _to_minutes(value: Any) -> int | None:
    text = str(value or "").strip().replace("：", ":")
    if not text:
        return None
    if "-" in text:
        text = text.split("-")[0].strip()
    parts = text.split(":")
    try:
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
    except (TypeError, ValueError):
        return None
    if hour < 0 or hour > 24 or minute < 0 or minute > 59:
        return None
    return hour * 60 + minute


def _to_hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _row_interval(row: dict[str, Any]) -> tuple[int, int] | None:
    start = _to_minutes(row.get("开始时间"))
    end = _to_minutes(row.get("结束时间"))
    if start is None or end is None or end <= start:
        return None
    return start, end


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        # 首尾刚好接上的班次可以合并，允许跨班次连续施工。
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def _overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> int:
    return max(0, min(a_end, b_end) - max(a_start, b_start))


def _parse_date(value: Any) -> date_cls | None:
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _date_range(start: Any, end: Any, limit: int = 14) -> list[str]:
    start_date = _parse_date(start)
    end_date = _parse_date(end) or start_date
    if start_date is None:
        return []
    if end_date is None or end_date < start_date:
        end_date = start_date
    result: list[str] = []
    cursor = start_date
    while cursor <= end_date and len(result) < limit:
        result.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return result


# ── 排期/工序解析 ─────────────────────────────────────────────────
def _schedule(schedule_id: int) -> dict[str, Any] | None:
    return store.find("construction_schedule", int(schedule_id))


def _process_info(schedule: dict[str, Any]) -> dict[str, Any]:
    process = str(schedule.get("计划工序", "") or "")
    work = None
    for row in store.rows("work_sequence"):
        if str(row.get("工序名称", "")) == process:
            work = row
            break
    craft = str((work or {}).get("所需工匠", "") or schedule.get("资源配置", "") or "")
    hours = _parse_hours((work or {}).get("预计工时"), default=1.0)
    if hours <= 0:
        hours = 1.0
    return {
        "process": process,
        "craft": craft,
        "hours": hours,
        "work_status": str((work or {}).get("status", "")),
        "work": work,
    }


def _shift_rows(
    craft: str | None = None,
    date: str | None = None,
    craftsman: str | None = None,
) -> list[dict[str, Any]]:
    rows = []
    for row in store.rows("craftsman_shift"):
        if craft and str(row.get("技艺类别", "")) != craft:
            continue
        if date and str(row.get("日期", "")) != date:
            continue
        if craftsman and str(row.get("工匠姓名", "")) != craftsman:
            continue
        rows.append(row)
    return rows


def _group_free_segments(
    craft: str | None, date: str
) -> dict[str, list[dict[str, Any]]]:
    """按工匠聚合当天连续的可排班班次。"""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in _shift_rows(craft=craft, date=date):
        if str(row.get("status", "")) != FREE_STATUS:
            continue
        interval = _row_interval(row)
        if interval is None:
            continue
        grouped.setdefault(str(row.get("工匠姓名", "")), []).append(row)

    result: dict[str, list[dict[str, Any]]] = {}
    for craftsman, rows in grouped.items():
        rows.sort(key=lambda item: (_row_interval(item) or (0, 0))[0])
        segments: list[dict[str, Any]] = []
        for row in rows:
            start, end = _row_interval(row) or (0, 0)
            if segments and start <= segments[-1]["end"]:
                segments[-1]["end"] = max(segments[-1]["end"], end)
                segments[-1]["rows"].append(row)
            else:
                segments.append({"start": start, "end": end, "rows": [row]})
        result[craftsman] = segments
    return result


def _busy_rows(craftsman: str, date: str) -> list[dict[str, Any]]:
    return [
        row for row in _shift_rows(date=date, craftsman=craftsman)
        if str(row.get("status", "")) in BOOKED_STATUSES
    ]


def _find_existing_booking(
    craftsman: str, date: str, start: int, end: int
) -> tuple[dict[str, Any], int, int] | None:
    """找到与该时段重叠的已占用班次，并返回重叠区间。"""
    for row in _busy_rows(craftsman, date):
        interval = _row_interval(row)
        if interval is None:
            continue
        row_start, row_end = interval
        overlap = _overlap(start, end, row_start, row_end)
        if overlap <= 0:
            continue
        detail = dict(row)
        receipt = str(row.get("回执编号", "") or "")
        if receipt:
            for swap in store.rows("shift_swap"):
                if str(swap.get("回执编号", "")) == receipt:
                    detail = {**swap, **detail}
                    break
        return detail, max(start, row_start), min(end, row_end)
    return None


# ── 候选窗口 ─────────────────────────────────────────────────────
def available_windows(
    schedule_id: int,
    *,
    craft: str | None = None,
    day: str | None = None,
    duration_hours: float | None = None,
    step_minutes: int = 60,
) -> dict[str, Any]:
    """查询某条排期可用的同工种班次窗口。"""
    schedule = _schedule(schedule_id)
    if schedule is None:
        return {"ok": False, "message": f"排期 {schedule_id} 不存在", "windows": []}

    info = _process_info(schedule)
    craft = craft or info["craft"]
    hours = duration_hours if duration_hours and duration_hours > 0 else info["hours"]
    needed = int(round(hours * 60))
    step = max(int(step_minutes or 60), 15)

    dates = [day] if day else _date_range(schedule.get("开始日期"), schedule.get("结束日期"))
    if not dates:
        dates = sorted({str(row.get("日期", "")) for row in store.rows("craftsman_shift") if row.get("日期")})
    if day and day not in dates:
        dates = [day]

    windows: list[dict[str, Any]] = []
    for current_date in dates:
        for craftsman, segments in _group_free_segments(craft, current_date).items():
            for segment in segments:
                latest_start = segment["end"] - needed
                start = segment["start"]
                while start <= latest_start:
                    end = start + needed
                    # 连续可用段内任意窗口都完整覆盖工时；相邻班次首尾相接，
                    # 可以单独使用，也可以拼起来覆盖更长的工序。
                    covered = [
                        row for row in segment["rows"]
                        if _row_interval(row)
                        and _row_interval(row)[0] < end
                        and _row_interval(row)[1] > start
                    ]
                    if not covered:
                        start += step
                        continue
                    windows.append({
                        "工匠姓名": craftsman,
                        "技艺类别": craft,
                        "日期": current_date,
                        "开始时间": _to_hhmm(start),
                        "结束时间": _to_hhmm(end),
                        "工时": round(needed / 60, 2),
                        "班次编号": [int(row.get("id", 0)) for row in covered],
                        "可用": True,
                        "标签": f"{current_date} {_to_hhmm(start)}-{_to_hhmm(end)}",
                    })
                    start += step

    windows.sort(key=lambda item: (item["日期"], item["开始时间"], item["工匠姓名"]))
    return {
        "ok": True,
        "schedule_id": int(schedule_id),
        "process": info["process"],
        "craft": craft,
        "duration_hours": hours,
        "windows": windows,
        "message": "" if windows else f"工种「{craft}」暂无能完整覆盖 {hours:g} 小时工时的可用班次",
    }


# ── 调班确认 ─────────────────────────────────────────────────────
def _next_id(rows: list[dict[str, Any]]) -> int:
    return max((int(row.get("id", 0)) for row in rows), default=0) + 1


def _next_receipt(day: str) -> str:
    compact = str(day or "").replace("-", "")
    rows = store.rows("shift_swap")
    sequence = max((int(row.get("id", 0)) for row in rows), default=0) + 1
    existing = {str(row.get("回执编号", "")) for row in rows}
    while f"HD-{compact}-{sequence:04d}" in existing:
        sequence += 1
    return f"HD-{compact}-{sequence:04d}"


def _result(
    *,
    ok: bool,
    message: str,
    schedule: dict[str, Any],
    swap: dict[str, Any] | None = None,
    conflict: dict[str, Any] | None = None,
    day: str | None = None,
    craft: str | None = None,
) -> dict[str, Any]:
    info = _process_info(schedule)
    windows = available_windows(
        int(schedule.get("id", 0)), craft=craft or info["craft"], day=day
    ).get("windows", [])
    payload: dict[str, Any] = {
        "ok": ok,
        "message": message,
        "schedule_id": int(schedule.get("id", 0)),
        "process": info["process"],
        "craft": craft or info["craft"],
        "windows": windows,
    }
    if swap is not None:
        payload.update({
            "swap_id": int(swap.get("id", 0)),
            "status": swap.get("状态"),
            "receipt": swap.get("回执编号") or None,
            "swap": dict(swap),
            "window": {
                "工匠姓名": swap.get("工匠姓名"),
                "日期": swap.get("日期"),
                "开始时间": swap.get("开始时间"),
                "结束时间": swap.get("结束时间"),
            },
        })
    if conflict is not None:
        payload["conflict"] = conflict
    return payload


def _conflict_payload(
    message: str,
    schedule: dict[str, Any],
    *,
    conflict: dict[str, Any] | None = None,
    day: str | None = None,
    craft: str | None = None,
) -> dict[str, Any]:
    return _result(
        ok=False, message=message, schedule=schedule,
        conflict=conflict, day=day, craft=craft,
    )


def _sync_schedule_and_ledger(
    schedule: dict[str, Any],
    swap: dict[str, Any],
    covered: list[dict[str, Any]],
) -> None:
    """一次写入排期清单、到岗台账和工匠分配待办，三者班次保持一致。"""
    receipt = str(swap.get("回执编号", ""))
    process = str(swap.get("计划工序", ""))
    for row in covered:
        row["status"] = "已排班"
        row["计划工序"] = process
        row["排期ID"] = int(schedule.get("id", 0))
        row["回执编号"] = receipt
        row["调班单号"] = int(swap.get("id", 0))
        row["备注说明"] = f"{swap.get('日期')} {swap.get('开始时间')}-{swap.get('结束时间')} 调班确认"

    # 排期清单与到岗台账使用同一组班次时间。
    schedule["班次日期"] = swap.get("日期")
    schedule["班次开始"] = swap.get("开始时间")
    schedule["班次结束"] = swap.get("结束时间")
    schedule["工匠姓名"] = swap.get("工匠姓名")
    schedule["回执编号"] = receipt
    schedule["调班单号"] = int(swap.get("id", 0))
    schedule["调班状态"] = "已确认"
    schedule["status"] = "已发布"
    schedule["pending"] = False
    schedule["abnormal"] = False

    # 同步到工匠分配待办：领工员在工匠分配模块接收调班。
    assignments = store.rows("craftsman_assign")
    assignment = None
    for row in assignments:
        if str(row.get("调班单号", "")) == str(swap.get("id", "")):
            assignment = row
            break
    if assignment is None:
        qualification = "未核定"
        for row in assignments:
            if str(row.get("工匠姓名", "")) == str(swap.get("工匠姓名", "")):
                qualification = str(row.get("资质等级", "") or qualification)
                break
        assignment = {
            "id": _next_id(assignments),
            "工匠姓名": swap.get("工匠姓名"),
            "技艺类别": swap.get("技艺类别"),
            "资质等级": qualification,
            "分配工序": process,
            "到岗日期": swap.get("日期"),
            "分配人": swap.get("主管"),
            "班组编号": "调班班组",
            "备注说明": f"{swap.get('日期')} {swap.get('开始时间')}-{swap.get('结束时间')} 调班待接收（回执 {receipt}）",
            "status": "已分配",
            "pending": True,
            "abnormal": False,
        }
        assignments.append(assignment)
    else:
        assignment["status"] = "已分配"
        assignment["pending"] = True
        assignment["分配工序"] = process
    assignment.update({
        "调班单号": int(swap.get("id", 0)),
        "回执编号": receipt,
        "接收状态": "待接收",
        "班次日期": swap.get("日期"),
        "班次开始": swap.get("开始时间"),
        "班次结束": swap.get("结束时间"),
    })


def _resolve_request(
    schedule: dict[str, Any], payload: dict[str, Any]
) -> dict[str, Any]:
    """兼容顶层字段和嵌套 window 两种请求体。"""
    window = payload.get("window") or {}
    if not isinstance(window, dict):
        window = {}

    def pick(*keys: str) -> Any:
        for key in keys:
            if payload.get(key) not in (None, ""):
                return payload[key]
        for key in keys:
            if window.get(key) not in (None, ""):
                return window[key]
        return None

    info = _process_info(schedule)
    craftsman = pick("工匠姓名", "craftsman")
    day = pick("日期", "date")
    start_text = pick("开始时间", "start")
    end_text = pick("结束时间", "end")

    if craftsman is None or day is None or start_text is None or end_text is None:
        return {"error": "请先选择可用窗口的工匠、日期和起止时间，再确认调班"}

    return {
        "craftsman": str(craftsman),
        "date": str(day),
        "start": _to_minutes(start_text),
        "end": _to_minutes(end_text),
        "craft": str(pick("技艺类别", "craft") or info["craft"]),
        "operator": str(pick("主管", "operator") or "工程主管"),
        "note": str(pick("备注说明", "note") or ""),
        "idempotency_key": str(pick("idempotency_key", "幂等键") or ""),
        "source": str(pick("来源", "source") or "调班"),
        "confirm": payload.get("confirm", True) is not False,
    }


def _covered_free_rows(
    craftsman: str, day: str, craft: str | None, start: int, end: int
) -> list[dict[str, Any]] | None:
    """返回完整覆盖时段的可排班班次；覆盖不完整返回 None。"""
    rows = [
        row for row in _shift_rows(date=day, craftsman=craftsman)
        if str(row.get("status", "")) == FREE_STATUS
    ]
    if craft:
        rows = [row for row in rows if str(row.get("技艺类别", "")) == craft]
    intervals = []
    for row in rows:
        interval = _row_interval(row)
        if interval:
            intervals.append((interval[0], interval[1], row))
    merged = _merge_intervals([(s, e) for s, e, _ in intervals])
    if not any(s <= start and e >= end for s, e in merged):
        return None
    covered = [row for s, e, row in intervals if s < end and e > start]
    return covered


def _swap_status(swap: dict[str, Any]) -> str:
    return str(swap.get("状态") or swap.get("status") or "")


def _existing_idempotent(
    schedule: dict[str, Any], key: str, window: dict[str, Any]
) -> dict[str, Any] | None:
    """同一幂等键只有时段完全一致时才复用原回执。

    主管在冲突后改选别的窗口，应当得到一张新的调班单和独立回执。
    """
    if not key:
        return None
    for swap in store.rows("shift_swap"):
        if str(swap.get("幂等键", "")) != key:
            continue
        if str(swap.get("状态", "")) not in {"已确认", "已接收"}:
            continue
        if (
            str(swap.get("工匠姓名", "")) != window.get("craftsman")
            or str(swap.get("日期", "")) != window.get("date")
            or str(swap.get("开始时间", "")) != window.get("start")
            or str(swap.get("结束时间", "")) != window.get("end")
        ):
            continue
        return swap
    return None


def create_shift_swap(schedule_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """从查询结果直接确认调班（也支持 confirm=false 先建申请）。"""
    payload = dict(payload or {})
    with _BOOKING_LOCK:
        schedule = _schedule(schedule_id)
        if schedule is None:
            return {"ok": False, "message": f"排期 {schedule_id} 不存在", "windows": []}

        resolved = _resolve_request(schedule, payload)
        if resolved.get("error"):
            return _conflict_payload(str(resolved["error"]), schedule)

        existing = _existing_idempotent(schedule, resolved["idempotency_key"], {
            "craftsman": resolved["craftsman"],
            "date": resolved["date"],
            "start": _to_hhmm(resolved["start"]) if resolved["start"] is not None else "",
            "end": _to_hhmm(resolved["end"]) if resolved["end"] is not None else "",
        })
        if existing is not None:
            return _result(
                ok=True,
                message=f"该申请已确认，回执 {existing.get('回执编号')}",
                schedule=schedule,
                swap=existing,
                day=str(existing.get("日期", "")) or None,
                craft=str(existing.get("技艺类别", "")) or None,
            )

        craftsman = resolved["craftsman"]
        day = resolved["date"]
        start = resolved["start"]
        end = resolved["end"]
        craft = resolved["craft"]
        info = _process_info(schedule)
        needed = int(round(info["hours"] * 60))

        if start is None or end is None or end <= start:
            return _conflict_payload("请选择有效的班次时段", schedule, day=day, craft=craft)
        if resolved["end"] - resolved["start"] < needed:
            return _conflict_payload(
                f"{_to_hhmm(start)}-{_to_hhmm(end)} 只有 {(end - start) / 60:g} 小时，"
                f"不足工序「{info['process']}」需要的 {info['hours']:g} 小时",
                schedule, day=day, craft=craft,
            )

        covered = _covered_free_rows(craftsman, day, craft, start, end)
        if covered is None:
            conflict = _find_existing_booking(craftsman, day, start, end)
            if conflict is not None:
                row, overlap_start, overlap_end = conflict
                owner_process = str(row.get("计划工序", "") or row.get("工序", "") or "")
                if not owner_process and str(row.get("status", "")) == "抢险占用":
                    owner_process = "临时抢险调配"
                owner_process = owner_process or "其他工序"
                receipt = str(row.get("回执编号", "") or "")
                suffix = f"，回执 {receipt}" if receipt else ""
                return _conflict_payload(
                    f"{_to_hhmm(overlap_start)}-{_to_hhmm(overlap_end)} 已安排给"
                    f"「{owner_process}」（{craftsman}{suffix}），请选择其他可用窗口",
                    schedule,
                    conflict={
                        "开始时间": _to_hhmm(overlap_start),
                        "结束时间": _to_hhmm(overlap_end),
                        "计划工序": owner_process,
                        "工匠姓名": craftsman,
                        "回执编号": receipt or None,
                        "班次状态": row.get("status"),
                    },
                    day=day, craft=craft,
                )
            return _conflict_payload(
                f"{_to_hhmm(start)}-{_to_hhmm(end)} 不在「{craftsman}」的可排班班次内",
                schedule, day=day, craft=craft,
            )

        # 二次校验：同一工匠的所有已占用班次都不能重叠。
        conflict = _find_existing_booking(craftsman, day, start, end)
        if conflict is not None:
            row, overlap_start, overlap_end = conflict
            owner_process = str(row.get("计划工序", "") or "其他工序")
            return _conflict_payload(
                f"{_to_hhmm(overlap_start)}-{_to_hhmm(overlap_end)} 已安排给"
                f"「{owner_process}」，请选择其他可用窗口",
                schedule,
                conflict={
                    "开始时间": _to_hhmm(overlap_start),
                    "结束时间": _to_hhmm(overlap_end),
                    "计划工序": owner_process,
                    "工匠姓名": craftsman,
                    "回执编号": row.get("回执编号") or None,
                },
                day=day, craft=craft,
            )

        swaps = store.rows("shift_swap")
        swap = {
            "id": _next_id(swaps),
            "排期ID": int(schedule.get("id", 0)),
            "计划工序": info["process"],
            "工种": craft,
            "工匠姓名": craftsman,
            "日期": day,
            "开始时间": _to_hhmm(start),
            "结束时间": _to_hhmm(end),
            "主管": resolved["operator"],
            "来源": resolved["source"],
            "状态": "待确认" if not resolved["confirm"] else "已确认",
            "回执编号": "" if not resolved["confirm"] else _next_receipt(day),
            "冲突说明": resolved["note"],
            "幂等键": resolved["idempotency_key"],
            "创建时间": datetime.now().isoformat(timespec="seconds"),
        }
        swaps.append(swap)

        if not resolved["confirm"]:
            return _result(
                ok=True,
                message=f"调班申请已提交，等待确认（申请单 {swap['id']}）",
                schedule=schedule, swap=swap, day=day, craft=craft,
            )

        _sync_schedule_and_ledger(schedule, swap, covered)
        return _result(
            ok=True,
            message=(
                f"调班已确认：{info['process']} {day} {swap['开始时间']}-"
                f"{swap['结束时间']} 由「{craftsman}」施工，回执 {swap['回执编号']}"
            ),
            schedule=schedule, swap=swap, day=day, craft=craft,
        )


def confirm_shift_swap(swap_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """确认一张待确认调班单；已确认的重复调用直接返回原回执。"""
    payload = payload or {}
    with _BOOKING_LOCK:
        swap = store.find("shift_swap", int(swap_id))
        if swap is None:
            return {"ok": False, "message": f"调班单 {swap_id} 不存在", "windows": []}
        schedule = _schedule(int(swap.get("排期ID", 0)))
        if schedule is None:
            return {"ok": False, "message": "关联排期不存在", "windows": []}

        if _swap_status(swap) in {"已确认", "已接收"}:
            return _result(
                ok=True,
                message=f"该调班已确认，回执 {swap.get('回执编号')}",
                schedule=schedule, swap=swap,
                day=str(swap.get("日期", "")) or None,
                craft=str(swap.get("工种", "")) or None,
            )

        craftsman = str(swap.get("工匠姓名", ""))
        day = str(swap.get("日期", ""))
        start = _to_minutes(swap.get("开始时间"))
        end = _to_minutes(swap.get("结束时间"))
        craft = str(swap.get("工种", ""))
        if start is None or end is None:
            return _conflict_payload("调班单时段无效", schedule, day=day, craft=craft)

        covered = _covered_free_rows(craftsman, day, craft, start, end)
        if covered is None:
            conflict = _find_existing_booking(craftsman, day, start, end)
            if conflict is not None:
                row, overlap_start, overlap_end = conflict
                owner_process = str(row.get("计划工序", "") or "其他工序")
                message = (
                    f"{_to_hhmm(overlap_start)}-{_to_hhmm(overlap_end)} 已安排给"
                    f"「{owner_process}」，请选择其他可用窗口"
                )
            else:
                message = "所选班次已不可用，请重新选择"
            swap["状态"] = "已冲突"
            swap["冲突说明"] = message
            return _conflict_payload(message, schedule, day=day, craft=craft)

        conflict = _find_existing_booking(craftsman, day, start, end)
        if conflict is not None:
            row, overlap_start, overlap_end = conflict
            owner_process = str(row.get("计划工序", "") or "其他工序")
            message = (
                f"{_to_hhmm(overlap_start)}-{_to_hhmm(overlap_end)} 已安排给"
                f"「{owner_process}」，请选择其他可用窗口"
            )
            swap["状态"] = "已冲突"
            swap["冲突说明"] = message
            return _conflict_payload(message, schedule, day=day, craft=craft)

        swap["状态"] = "已确认"
        swap["回执编号"] = str(swap.get("回执编号") or _next_receipt(day))
        _sync_schedule_and_ledger(schedule, swap, covered)
        return _result(
            ok=True,
            message=(
                f"调班已确认：{swap.get('计划工序')} {day} {swap.get('开始时间')}-"
                f"{swap.get('结束时间')}，回执 {swap['回执编号']}"
            ),
            schedule=schedule, swap=swap, day=day, craft=craft,
        )


def receive_shift_swap(swap_id: int, operator: str | None = None) -> dict[str, Any]:
    """领工员接收调班，到岗台账与工匠分配同步为已到岗。"""
    with _BOOKING_LOCK:
        swap = store.find("shift_swap", int(swap_id))
        if swap is None:
            return {"ok": False, "message": f"调班单 {swap_id} 不存在"}
        if _swap_status(swap) == "已接收":
            return {"ok": True, "message": f"该调班已由 {swap.get('接收人') or '领工员'} 接收", "swap": dict(swap)}

        schedule = _schedule(int(swap.get("排期ID", 0)))
        if schedule is None:
            return {"ok": False, "message": "关联排期不存在"}
        if _swap_status(swap) != "已确认":
            return {"ok": False, "message": "调班尚未确认，不能接收"}

        receipt = str(swap.get("回执编号", ""))
        for row in store.rows("craftsman_shift"):
            if receipt and str(row.get("回执编号", "")) == receipt:
                row["status"] = "已到岗"
        for assignment in store.rows("craftsman_assign"):
            if str(assignment.get("调班单号", "")) == str(swap.get("id", "")):
                assignment["status"] = "已到岗"
                assignment["pending"] = False
                assignment["接收状态"] = "已接收"
                assignment["接收人"] = operator or "领工员"
                assignment["到岗日期"] = swap.get("日期")
        swap["状态"] = "已接收"
        swap["接收人"] = operator or "领工员"
        return {
            "ok": True,
            "message": f"已接收「{swap.get('计划工序')}」调班，回执 {receipt}",
            "swap": dict(swap),
            "schedule_id": int(schedule.get("id", 0)),
        }


def receive_for_assignment(assignment: dict[str, Any], operator: str | None = None) -> None:
    """工匠分配动作的副作用：按调班单号同步到岗台账。"""
    swap_id = assignment.get("调班单号")
    if not swap_id:
        return
    swap = store.find("shift_swap", int(swap_id))
    if swap is None:
        return
    receipt = str(swap.get("回执编号", "") or assignment.get("回执编号", ""))
    for row in store.rows("craftsman_shift"):
        if receipt and str(row.get("回执编号", "")) == receipt:
            row["status"] = "已到岗"
    if _swap_status(swap) == "已确认":
        swap["状态"] = "已接收"
    swap["接收人"] = operator or str(assignment.get("接收人") or "领工员")


def schedule_ledger(schedule_id: int) -> dict[str, Any]:
    """排期清单与到岗台账的班次一致性视图。"""
    schedule = _schedule(schedule_id)
    if schedule is None:
        return {"ok": False, "message": f"排期 {schedule_id} 不存在", "ledger": []}
    receipt = str(schedule.get("回执编号", "") or "")
    ledger = [
        dict(row) for row in store.rows("craftsman_shift")
        if (receipt and str(row.get("回执编号", "")) == receipt)
        or str(row.get("排期ID", "")) == str(schedule_id)
    ]
    ledger.sort(key=lambda row: (_to_minutes(row.get("开始时间")) or 0))
    return {
        "ok": True,
        "schedule": dict(schedule),
        "ledger": ledger,
        "consistent": all(
            str(row.get("日期", "")) == str(schedule.get("班次日期", ""))
            for row in ledger
        ) if ledger else True,
        "shift": {
            "日期": schedule.get("班次日期"),
            "开始时间": schedule.get("班次开始"),
            "结束时间": schedule.get("班次结束"),
            "工匠姓名": schedule.get("工匠姓名"),
            "回执编号": receipt or None,
        },
    }
