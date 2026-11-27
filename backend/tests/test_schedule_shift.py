"""施工排期调班的可靠性测试：候选窗口、并发占用、冲突说明与回执。"""
from __future__ import annotations

import concurrent.futures

import pytest

from app.services import schedule_shift
from app.services.construction_schedule import ConstructionScheduleService
from app.services.craftsman_assign import CraftsmanAssignService
from app.store import store

SCHEDULE_NORTH = 4   # 北廊挂瓦，2 小时
SCHEDULE_FRONT = 5   # 前殿补瓦，2 小时
DAY = "2026-12-01"


@pytest.fixture(autouse=True)
def reset_store():
    """每个测试前恢复到 seed 数据，并清掉调班产生的状态。"""
    from app.seed import SEED_ROWS

    store._idempotent_log.clear()
    store._resource_locks.clear()
    for name in list(store._tables.keys()):
        store._tables[name] = [dict(row) for row in SEED_ROWS.get(name, [])]
    for name, rows in SEED_ROWS.items():
        store._tables.setdefault(name, [dict(row) for row in rows])
    schedule_service = ConstructionScheduleService()
    schedule_service.last_action_detail = None
    yield


def _book(schedule_id: int, start: str, end: str, craftsman: str = "王瓦匠", key: str | None = None):
    return schedule_shift.create_shift_swap(schedule_id, {
        "工匠姓名": craftsman,
        "日期": DAY,
        "开始时间": start,
        "结束时间": end,
        "idempotency_key": key or f"{schedule_id}-{craftsman}-{start}-{end}",
    })


# ── 候选窗口 ──────────────────────────────────────────────────────
def test_windows_only_cover_full_duration():
    result = schedule_shift.available_windows(SCHEDULE_NORTH, day=DAY)
    assert result["ok"] is True
    assert result["windows"], "应有可用窗口"
    for window in result["windows"]:
        hours = schedule_shift._to_minutes(window["结束时间"]) - schedule_shift._to_minutes(window["开始时间"])
        assert hours >= 120, f"窗口 {window['标签']} 未完整覆盖 2 小时工序工时"


def test_windows_use_adjacent_shifts_and_skip_rescue():
    windows = schedule_shift.available_windows(SCHEDULE_NORTH, day=DAY)["windows"]
    labels = {(w["工匠姓名"], w["开始时间"], w["结束时间"]) for w in windows}
    # 王瓦匠 11:00-13:00 需要把首尾相接的 11-13 与 13-15 班次拼起来。
    assert ("王瓦匠", "11:00", "13:00") in labels
    # 16:00-18:00 是另一份申请正在发起的临时抢险调配，不能作为候选。
    assert not any(w["开始时间"] == "16:00" for w in windows)
    assert windows, "相邻班次合并后仍应有候选窗口"


def test_windows_exclude_other_craft():
    windows = schedule_shift.available_windows(SCHEDULE_NORTH, day=DAY)["windows"]
    assert windows and all(w["技艺类别"] == "瓦工" for w in windows)


# ── 排期与到岗台账一致 ────────────────────────────────────────────
def test_ledger_matches_schedule_shift():
    result = _book(SCHEDULE_NORTH, "09:00", "11:00")
    assert result["ok"], result["message"]
    ledger = schedule_shift.schedule_ledger(SCHEDULE_NORTH)
    assert ledger["consistent"] is True
    assert ledger["shift"]["开始时间"] == "09:00"
    assert ledger["shift"]["结束时间"] == "11:00"
    assert ledger["ledger"], "到岗台账应有对应班次"
    for row in ledger["ledger"]:
        assert row["开始时间"] == ledger["shift"]["开始时间"]
        assert row["结束时间"] == ledger["shift"]["结束时间"]


def test_confirmed_swap_creates_assignment_todo():
    result = _book(SCHEDULE_NORTH, "09:00", "11:00")
    assert result["ok"]
    assignments = [
        row for row in store.rows("craftsman_assign")
        if str(row.get("调班单号", "")) == str(result["swap_id"])
    ]
    assert assignments, "调班确认后应同步到工匠分配待办"
    assignment = assignments[0]
    assert assignment["分配工序"] == "北廊挂瓦"
    assert assignment["接收状态"] == "待接收"

    receive = schedule_shift.receive_shift_swap(result["swap_id"], "领工员甲")
    assert receive["ok"], receive["message"]
    assert store.find("craftsman_assign", assignment["id"])["status"] == "已到岗"
    ledger = schedule_shift.schedule_ledger(SCHEDULE_NORTH)["ledger"]
    assert all(row["status"] == "已到岗" for row in ledger)


def test_craftsman_confirm_onboard_receives_shift():
    """领工员在工匠分配模块确认到岗，同样能把到岗台账班次同步为已到岗。"""
    result = _book(SCHEDULE_NORTH, "09:00", "11:00")
    assert result["ok"]
    assignment = [
        row for row in store.rows("craftsman_assign")
        if str(row.get("调班单号", "")) == str(result["swap_id"])
    ][0]
    service = CraftsmanAssignService()
    updated, message = service.run_action(assignment["id"], "确认到岗")
    assert updated is not None, message
    ledger = schedule_shift.schedule_ledger(SCHEDULE_NORTH)["ledger"]
    assert ledger and all(row["status"] == "已到岗" for row in ledger)


# ── 并发与重叠 ────────────────────────────────────────────────────
def test_two_supervisors_cannot_book_overlapping_shift():
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(_book, SCHEDULE_NORTH, "09:00", "11:00"),
            executor.submit(_book, SCHEDULE_FRONT, "10:00", "12:00"),
        ]
        results = [future.result() for future in futures]

    successes = [item for item in results if item["ok"]]
    assert len(successes) == 1, f"同一瓦工的重叠时段只能确认一单：{results}"
    booked = [
        row for row in store.rows("craftsman_shift")
        if row["工匠姓名"] == "王瓦匠" and row["status"] in {"已排班", "已到岗"}
        and schedule_shift._overlap(
            *schedule_shift._row_interval(row) or (0, 0), 540, 660) > 0
    ]
    assert len(booked) == 1


def test_premise_case_both_requests_cannot_both_succeed():
    """核对：北廊挂瓦 9-11 与 前殿补瓦 10-12 同时申请，不能两单都成功。"""
    first = _book(SCHEDULE_NORTH, "09:00", "11:00")
    second = _book(SCHEDULE_FRONT, "10:00", "12:00")
    assert first["ok"] is True, first["message"]
    assert second["ok"] is False, "重叠时段不能让两道工序同时确认"
    assert second["conflict"]["计划工序"] == "北廊挂瓦"
    assert second["conflict"]["开始时间"] == "10:00"
    assert second["conflict"]["结束时间"] == "11:00"
    assert "北廊挂瓦" in second["message"] and "10:00-11:00" in second["message"]
    assert second["windows"], "冲突后仍应返回下一段可用窗口"


def test_retry_after_conflict_gets_independent_receipt():
    first = _book(SCHEDULE_NORTH, "09:00", "11:00", key="KEEP-1")
    assert first["ok"], first["message"]
    conflict = _book(SCHEDULE_FRONT, "10:00", "12:00", key="KEEP-2")
    assert conflict["ok"] is False

    # 主管刷新后重新选择 11:00-13:00，应拿到独立回执。
    retry = _book(SCHEDULE_FRONT, "11:00", "13:00", key="KEEP-2")
    assert retry["ok"] is True, retry["message"]
    assert retry["receipt"] and retry["receipt"] != first["receipt"]


def test_same_window_same_key_is_idempotent():
    first = _book(SCHEDULE_NORTH, "09:00", "11:00", key="SAME")
    repeat = _book(SCHEDULE_NORTH, "09:00", "11:00", key="SAME")
    assert first["ok"] and repeat["ok"]
    assert repeat["receipt"] == first["receipt"]


# ── 路径与动作层 ──────────────────────────────────────────────────
def test_conflict_via_action_returns_detail():
    service = ConstructionScheduleService()
    entry, message = service.run_action(SCHEDULE_NORTH, "确认调班", {
        "工匠姓名": "王瓦匠", "日期": DAY, "开始时间": "09:00", "结束时间": "11:00",
    })
    assert entry is not None, message
    detail = service.last_action_detail
    assert detail and detail["ok"] and detail["receipt"]


def test_receive_action_on_schedule():
    service = ConstructionScheduleService()
    entry, message = service.run_action(SCHEDULE_NORTH, "确认调班", {
        "工匠姓名": "王瓦匠", "日期": DAY, "开始时间": "09:00", "结束时间": "11:00",
    })
    assert entry is not None, message
    received, receive_message = service.run_action(SCHEDULE_NORTH, "接收调班", {})
    assert received is not None, receive_message
    assert schedule_shift.schedule_ledger(SCHEDULE_NORTH)["ledger"][0]["status"] == "已到岗"
