"""周期性活动推送插件测试：覆盖按月周期计算、3 天窗口提醒、确认完成停推及接口契约。"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from auto_mas_core import config_manager
from starlette.requests import Request

from periodic_event_reminder.config import NEVER_DATE, PeriodicEventConfig
from periodic_event_reminder.plugin import PeriodicEventReminderPlugin
from periodic_event_reminder.reminder import (
    cycle_window,
    days_until_refresh,
    effective_refresh_date,
    event_status,
    initial_check_delay,
    is_completed_in_cycle,
    is_due,
    next_notify_time,
    reminder_line,
)


def _make_request(payload: object | None = None) -> Request:
    body = b"" if payload is None else json.dumps(payload).encode("utf-8")
    sent = False

    async def receive() -> dict[str, object]:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/", "headers": []}, receive)


def _json_body(response) -> dict:
    return json.loads(response.body.decode("utf-8"))


# ==================== 纯逻辑测试 ====================


def test_effective_refresh_date_clamps_short_months() -> None:
    assert effective_refresh_date(2026, 2, 31) == date(2026, 2, 28)
    assert effective_refresh_date(2024, 2, 31) == date(2024, 2, 29)
    assert effective_refresh_date(2026, 4, 31) == date(2026, 4, 30)
    assert effective_refresh_date(2026, 12, 16) == date(2026, 12, 16)


def test_cycle_window_across_month_and_year_boundaries() -> None:
    # 刷新日当天切入新周期
    assert cycle_window(1, date(2026, 12, 1)) == (date(2026, 12, 1), date(2027, 1, 1))
    # 刷新日前属于上月开启的周期
    assert cycle_window(16, date(2026, 12, 15)) == (date(2026, 11, 16), date(2026, 12, 16))
    assert cycle_window(16, date(2026, 12, 16)) == (date(2026, 12, 16), date(2027, 1, 16))
    # 1 月刷新日前回退至上年 12 月
    assert cycle_window(20, date(2027, 1, 5)) == (date(2026, 12, 20), date(2027, 1, 20))


def test_three_day_window_and_completion_mute() -> None:
    # 每月 1 号刷新 -> 下次刷新 2027-01-01
    assert days_until_refresh(1, date(2026, 12, 28)) == 4
    assert days_until_refresh(1, date(2026, 12, 29)) == 3
    assert days_until_refresh(1, date(2026, 12, 30)) == 2
    assert days_until_refresh(1, date(2026, 12, 31)) == 1

    # 剩余 4 天不提醒；3/2/1 天提醒
    assert not is_due(1, None, date(2026, 12, 28), None)
    assert is_due(1, None, date(2026, 12, 29), None)
    assert is_due(1, None, date(2026, 12, 30), None)
    assert is_due(1, None, date(2026, 12, 31), None)

    # 当天已提醒过不重复
    assert not is_due(1, None, date(2026, 12, 29), date(2026, 12, 29))
    assert is_due(1, None, date(2026, 12, 30), date(2026, 12, 29))

    # 本周期确认完成后，不再提醒；进入下个周期自动恢复未完成
    current_cycle = date(2026, 12, 1)
    assert is_completed_in_cycle(1, current_cycle, date(2026, 12, 30))
    assert event_status(1, current_cycle, date(2026, 12, 30)) == "completed"
    assert not is_due(1, current_cycle, date(2026, 12, 29), None)
    assert not is_due(1, current_cycle, date(2026, 12, 31), None)

    # 到 2027-01-01 进入新周期，旧周期完成记录自动失效
    assert not is_completed_in_cycle(1, current_cycle, date(2027, 1, 1))
    assert event_status(1, current_cycle, date(2027, 1, 1)) == "normal"
    # 新周期末尾（2027-01-29，距 2027-02-01 剩 3 天）恢复提醒
    assert event_status(1, current_cycle, date(2027, 1, 29)) == "reminding"
    assert is_due(1, current_cycle, date(2027, 1, 29), None)

    # 关闭倒计时提醒后，即使处于最后 3 天且未完成也不提醒，状态为 muted
    assert event_status(1, None, date(2026, 12, 29), remind_enabled=False) == "muted"
    assert not is_due(1, None, date(2026, 12, 29), None, remind_enabled=False)


def test_reminder_line_and_schedule_helpers() -> None:
    assert (
        reminder_line("原神", "深境螺旋", 2, 16, "记得打 12 层")
        == "【原神|深境螺旋|剩2天（每月16号刷新）|记得打 12 层】"
    )
    assert reminder_line("鸣潮", "逆境深塔", 1, 1, "") == "【鸣潮|逆境深塔|剩1天（每月1号刷新）】"

    tz = NEVER_DATE.tzinfo
    now = datetime(2026, 12, 16, 10, 0, tzinfo=tz)
    assert initial_check_delay(now, time(9, 0)) == 0.0
    assert initial_check_delay(now, time(10, 30)) == 1800.0
    assert next_notify_time(now, time(9, 0)) == datetime(2026, 12, 17, 9, 0, tzinfo=tz)
    assert next_notify_time(now, time(10, 30)) == datetime(2026, 12, 16, 10, 30, tzinfo=tz)


# ==================== 插件接口与提醒流程测试 ====================


async def _build_plugin(tmp_path: Path) -> tuple[PeriodicEventReminderPlugin, PeriodicEventConfig]:
    config = PeriodicEventConfig.build(file=tmp_path / "periodic_event_reminder.yaml")
    await config.activate()
    plugin = PeriodicEventReminderPlugin(config=config)
    bg = MagicMock()
    bg.spawn = MagicMock(return_value=MagicMock())
    plugin.bind_background_tasks(bg)
    return plugin, config


async def _release_config(config: PeriodicEventConfig) -> None:
    handle = config_manager._save_handle
    if handle is not None and not handle.done():
        handle.cancel()
    config_manager._save_handle = None
    config_manager._roots.pop(config.uid, None)


def test_api_crud_and_confirm_complete_stops_notifications(tmp_path: Path) -> None:
    async def scenario() -> None:
        plugin, config = await _build_plugin(tmp_path)
        plugin._active = True
        try:
            # 1. 添加游戏
            res = await plugin.game_add(_make_request({"name": "绝区零"}))
            game_uid = _json_body(res)["data"]
            assert _json_body(res)["code"] == 200

            # 2. 添加一个恰好处于最后 3 天窗口内的活动（mock 今天为 2026-12-29，刷新日 1 号）
            res = await plugin.event_add(
                _make_request(
                    {
                        "gameUid": game_uid,
                        "name": "式舆防卫战",
                        "refreshDay": 1,
                        "note": "月度刷新",
                    }
                )
            )
            event_uid = _json_body(res)["data"]
            assert _json_body(res)["code"] == 200

            fake_now = datetime(2026, 12, 29, 9, 5, tzinfo=NEVER_DATE.tzinfo)
            mock_dt = MagicMock(wraps=datetime)
            mock_dt.now.return_value = fake_now

            send_mock = AsyncMock(
                return_value=SimpleNamespace(succeeded=True, attempted=1, failed=[])
            )

            with (
                patch("periodic_event_reminder.plugin.datetime", mock_dt),
                patch("periodic_event_reminder.api.datetime", mock_dt),
                patch("periodic_event_reminder.plugin.Notify.send_global", send_mock),
            ):
                # 状态应为 reminding，剩余 3 天
                state = _json_body(await plugin.state())["data"]
                ev = state["games"][0]["events"][0]
                assert ev["daysRemaining"] == 3
                assert ev["status"] == "reminding"
                assert ev["completed"] is False

                # 自动检查发送一次提醒
                outcome = await plugin.check_and_send(automatic=True)
                assert outcome.sent is True
                assert outcome.due_count == 1
                assert send_mock.await_count == 1
                sent_payload = send_mock.await_args.args[0]
                assert "绝区零" in sent_payload.text
                assert "式舆防卫战" in sent_payload.text

                # 同一天再次自动检查不再重复发
                outcome_again = await plugin.check_and_send(automatic=True)
                assert outcome_again.sent is False
                assert send_mock.await_count == 1

                # 用户点击「确认完成」
                res_complete = await plugin.event_complete(
                    _make_request({"uid": event_uid, "completed": True})
                )
                assert _json_body(res_complete)["code"] == 200

                # 状态变为 completed
                state2 = _json_body(await plugin.state())["data"]
                ev2 = state2["games"][0]["events"][0]
                assert ev2["completed"] is True
                assert ev2["status"] == "completed"

                # 即使次日（12-30，剩 2 天）自动检查或立即检查，也不再提醒！
                mock_dt.now.return_value = datetime(
                    2026, 12, 30, 9, 5, tzinfo=NEVER_DATE.tzinfo
                )
                outcome_next_day = await plugin.check_and_send(automatic=True)
                assert outcome_next_day.sent is False
                assert outcome_next_day.due_count == 0
                res_now = _json_body(await plugin.check_now())["data"]
                assert res_now["result"] == "nothing-due"
                assert send_mock.await_count == 1

                # 撤销完成后恢复提醒
                await plugin.event_complete(
                    _make_request({"uid": event_uid, "completed": False})
                )
                res_now2 = _json_body(await plugin.check_now())["data"]
                assert res_now2["result"] == "sent"
                assert send_mock.await_count == 2

                # 在编辑活动时关闭「倒计时提醒」开关，状态变为 muted 且不再推送
                await plugin.event_update(
                    _make_request({"uid": event_uid, "remindEnabled": False})
                )
                state3 = _json_body(await plugin.state())["data"]
                ev3 = state3["games"][0]["events"][0]
                assert ev3["remindEnabled"] is False
                assert ev3["status"] == "muted"
                res_now3 = _json_body(await plugin.check_now())["data"]
                assert res_now3["result"] == "nothing-due"
                assert send_mock.await_count == 2
        finally:
            await plugin.on_disable()
            await _release_config(config)

    asyncio.run(scenario())


def test_update_refresh_day_resets_completion(tmp_path: Path) -> None:
    async def scenario() -> None:
        plugin, config = await _build_plugin(tmp_path)
        try:
            res = await plugin.game_add(_make_request({"name": "崩坏：星穹铁道"}))
            game_uid = _json_body(res)["data"]
            res = await plugin.event_add(
                _make_request({"gameUid": game_uid, "name": "混沌回忆", "refreshDay": 1})
            )
            event_uid = _json_body(res)["data"]

            await plugin.event_complete(_make_request({"uid": event_uid, "completed": True}))
            state1 = _json_body(await plugin.state())["data"]
            assert state1["games"][0]["events"][0]["completed"] is True

            # 修改刷新日后，重置本周期完成状态
            await plugin.event_update(_make_request({"uid": event_uid, "refreshDay": 16}))
            state2 = _json_body(await plugin.state())["data"]
            assert state2["games"][0]["events"][0]["completed"] is False
            assert state2["games"][0]["events"][0]["refreshDay"] == 16
        finally:
            await _release_config(config)

    asyncio.run(scenario())


def test_interval_cycle_window_and_reminders() -> None:
    anchor = date(2026, 12, 1)
    # 14 天循环：第一轮 [2026-12-01, 2026-12-15)
    assert cycle_window(1, date(2026, 12, 1), cycle_type="interval", interval_days=14, start_date=anchor) == (
        date(2026, 12, 1),
        date(2026, 12, 15),
    )
    assert days_until_refresh(1, date(2026, 12, 12), cycle_type="interval", interval_days=14, start_date=anchor) == 3
    assert is_due(1, None, date(2026, 12, 12), None, cycle_type="interval", interval_days=14, start_date=anchor)
    assert not is_due(1, None, date(2026, 12, 11), None, cycle_type="interval", interval_days=14, start_date=anchor)

    # 确认第一轮完成后不再提醒；进入第二轮 [2026-12-15, 2026-12-29) 自动重置
    assert not is_due(1, date(2026, 12, 1), date(2026, 12, 14), None, cycle_type="interval", interval_days=14, start_date=anchor)
    assert cycle_window(1, date(2026, 12, 15), cycle_type="interval", interval_days=14, start_date=anchor) == (
        date(2026, 12, 15),
        date(2026, 12, 29),
    )
    assert is_due(1, date(2026, 12, 1), date(2026, 12, 26), None, cycle_type="interval", interval_days=14, start_date=anchor)
    assert (
        reminder_line("原神", "幽境危战", 2, 1, "", cycle_type="interval", interval_days=14)
        == "【原神|幽境危战|剩2天（每14天刷新）】"
    )


def test_api_switch_cycle_type_and_interval_notifications(tmp_path: Path) -> None:
    async def scenario() -> None:
        plugin, config = await _build_plugin(tmp_path)
        plugin._active = True
        try:
            game_uid = _json_body(
                await plugin.game_add(_make_request({"name": "崩坏：星穹铁道"}))
            )["data"]
            event_uid = _json_body(
                await plugin.event_add(
                    _make_request(
                        {
                            "gameUid": game_uid,
                            "name": "末日幻影",
                            "cycleType": "monthly",
                            "refreshDay": 1,
                        }
                    )
                )
            )["data"]
            await plugin.event_complete(_make_request({"uid": event_uid, "completed": True}))

            # 切换为「按自定义天数循环」：每 14 天，起始日 2026-12-01 -> 下次刷新 2026-12-15
            fake_now = datetime(2026, 12, 13, 9, 5, tzinfo=NEVER_DATE.tzinfo)
            mock_dt = MagicMock(wraps=datetime)
            mock_dt.now.return_value = fake_now
            send_mock = AsyncMock(
                return_value=SimpleNamespace(succeeded=True, attempted=1, failed=[])
            )

            with (
                patch("periodic_event_reminder.plugin.datetime", mock_dt),
                patch("periodic_event_reminder.api.datetime", mock_dt),
                patch("periodic_event_reminder.plugin.Notify.send_global", send_mock),
            ):
                res_upd = await plugin.event_update(
                    _make_request(
                        {
                            "uid": event_uid,
                            "cycleType": "interval",
                            "intervalDays": 14,
                            "startDate": "2026-12-01",
                        }
                    )
                )
                assert _json_body(res_upd)["code"] == 200

                ev = _json_body(await plugin.state())["data"]["games"][0]["events"][0]
                assert ev["cycleType"] == "interval"
                assert ev["intervalDays"] == 14
                assert ev["startDate"] == "2026-12-01"
                assert ev["nextRefreshDate"] == "2026-12-15"
                assert ev["daysRemaining"] == 2
                assert ev["completed"] is False
                assert ev["status"] == "reminding"

                outcome = await plugin.check_and_send(automatic=True)
                assert outcome.sent is True
                assert "每14天刷新" in send_mock.await_args.args[0].text

                # 确认完成后本轮不再提醒
                await plugin.event_complete(_make_request({"uid": event_uid, "completed": True}))
                assert _json_body(await plugin.check_now())["data"]["result"] == "nothing-due"
        finally:
            await plugin.on_disable()
            await _release_config(config)

    asyncio.run(scenario())
