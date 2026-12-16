"""按月刷新与自定义天数循环周期、到期窗口判定与提醒文案的纯逻辑：仅依赖标准库。"""

import calendar
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal

# 距离下次刷新剩余 3 / 2 / 1 天进入提醒窗口；刷新当天即切入新周期。
REMIND_WINDOW_DAYS = 3
RETRY_INTERVAL_SECONDS = 10 * 60
MIN_REFRESH_DAY = 1
MAX_REFRESH_DAY = 31
MIN_INTERVAL_DAYS = 1
MAX_INTERVAL_DAYS = 3650

CycleType = Literal["monthly", "interval"]
EventStatus = Literal["completed", "reminding", "normal", "muted"]


@dataclass(frozen=True)
class CheckOutcome:
    """一次检查的结果：供调度循环决定重试，供接口向前端汇报。"""

    sent: bool = False
    due_count: int = 0
    retry_seconds: int | None = None


def validate_refresh_day(refresh_day: int) -> int:
    """校验每月刷新日（1..31），防止布尔值或越界日期混入。"""
    if isinstance(refresh_day, bool) or not isinstance(refresh_day, int):
        raise TypeError("每月刷新日必须为整数")
    if not MIN_REFRESH_DAY <= refresh_day <= MAX_REFRESH_DAY:
        raise ValueError("每月刷新日必须在 1 到 31 之间")
    return refresh_day


def validate_interval_days(interval_days: int) -> int:
    """校验自定义循环天数（1..3650）。"""
    if isinstance(interval_days, bool) or not isinstance(interval_days, int):
        raise TypeError("循环天数必须为整数")
    if not MIN_INTERVAL_DAYS <= interval_days <= MAX_INTERVAL_DAYS:
        raise ValueError("循环天数必须在 1 到 3650 之间")
    return interval_days


def effective_refresh_date(year: int, month: int, refresh_day: int) -> date:
    """计算指定年月实际生效的刷新日期；小月自动对齐当月最后一天。"""
    validate_refresh_day(refresh_day)
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(refresh_day, last_day))


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    return divmod(total, 12)[0], divmod(total, 12)[1] + 1


def cycle_window(
    refresh_day: int,
    today: date,
    *,
    cycle_type: CycleType = "monthly",
    interval_days: int = 7,
    start_date: date | None = None,
) -> tuple[date, date]:
    """返回包含 today 的活动周期 [cycle_start, next_refresh)。"""
    if cycle_type == "interval":
        days = validate_interval_days(interval_days)
        anchor = today if start_date is None else start_date
        cycle_index = (today - anchor).days // days
        cycle_start = anchor + timedelta(days=cycle_index * days)
        next_refresh = cycle_start + timedelta(days=days)
        return cycle_start, next_refresh
    if cycle_type != "monthly":
        raise ValueError(f"不支持的周期类型: {cycle_type}")

    this_month_refresh = effective_refresh_date(today.year, today.month, refresh_day)
    if today >= this_month_refresh:
        cycle_start = this_month_refresh
        ny, nm = _shift_month(today.year, today.month, 1)
        next_refresh = effective_refresh_date(ny, nm, refresh_day)
    else:
        py, pm = _shift_month(today.year, today.month, -1)
        cycle_start = effective_refresh_date(py, pm, refresh_day)
        next_refresh = this_month_refresh
    return cycle_start, next_refresh


def days_until_refresh(
    refresh_day: int,
    today: date,
    *,
    cycle_type: CycleType = "monthly",
    interval_days: int = 7,
    start_date: date | None = None,
) -> int:
    """距离下一次刷新的自然日天数（>= 1）。"""
    _, next_refresh = cycle_window(
        refresh_day,
        today,
        cycle_type=cycle_type,
        interval_days=interval_days,
        start_date=start_date,
    )
    return (next_refresh - today).days


def is_completed_in_cycle(
    refresh_day: int,
    completed_cycle: date | None,
    today: date,
    *,
    cycle_type: CycleType = "monthly",
    interval_days: int = 7,
    start_date: date | None = None,
) -> bool:
    """判断本周期是否已确认完成。"""
    if completed_cycle is None:
        return False
    cycle_start, _ = cycle_window(
        refresh_day,
        today,
        cycle_type=cycle_type,
        interval_days=interval_days,
        start_date=start_date,
    )
    return completed_cycle == cycle_start


def event_status(
    refresh_day: int,
    completed_cycle: date | None,
    today: date,
    remind_enabled: bool = True,
    *,
    cycle_type: CycleType = "monthly",
    interval_days: int = 7,
    start_date: date | None = None,
) -> EventStatus:
    """计算前端展示与提醒判定的当前状态。"""
    if is_completed_in_cycle(
        refresh_day,
        completed_cycle,
        today,
        cycle_type=cycle_type,
        interval_days=interval_days,
        start_date=start_date,
    ):
        return "completed"
    if not remind_enabled:
        return "muted"
    remaining = days_until_refresh(
        refresh_day,
        today,
        cycle_type=cycle_type,
        interval_days=interval_days,
        start_date=start_date,
    )
    if 1 <= remaining <= REMIND_WINDOW_DAYS:
        return "reminding"
    return "normal"


def is_due(
    refresh_day: int,
    completed_cycle: date | None,
    today: date,
    last_notify: date | None,
    remind_enabled: bool = True,
    *,
    cycle_type: CycleType = "monthly",
    interval_days: int = 7,
    start_date: date | None = None,
) -> bool:
    """是否应在今天自动提醒：已开启倒计时提醒、未确认完成、处于最后三天窗口且今天尚未提醒过。"""
    if not remind_enabled:
        return False
    if is_completed_in_cycle(
        refresh_day,
        completed_cycle,
        today,
        cycle_type=cycle_type,
        interval_days=interval_days,
        start_date=start_date,
    ):
        return False
    if last_notify == today:
        return False
    remaining = days_until_refresh(
        refresh_day,
        today,
        cycle_type=cycle_type,
        interval_days=interval_days,
        start_date=start_date,
    )
    return 1 <= remaining <= REMIND_WINDOW_DAYS


def reminder_line(
    game: str,
    event_name: str,
    remaining: int,
    refresh_day: int,
    note: str,
    *,
    cycle_type: CycleType = "monthly",
    interval_days: int = 7,
) -> str:
    """单条活动提醒行；按周期模式展示刷新规则，备注为空省略末段。"""
    rule_text = (
        f"每{interval_days}天刷新"
        if cycle_type == "interval"
        else f"每月{refresh_day}号刷新"
    )
    parts = [game, event_name, f"剩{remaining}天（{rule_text}）"]
    if note:
        parts.append(note)
    return "【" + "|".join(parts) + "】"


def next_notify_time(now: datetime, notify_time: time) -> datetime:
    """下一个严格晚于 now 的每日提醒时刻；今日时刻已过则取明天。"""
    candidate = datetime.combine(now.date(), notify_time, tzinfo=now.tzinfo)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def initial_check_delay(now: datetime, notify_time: time) -> float:
    """启用或改时后距下次检查的秒数；今日时刻已过则立即检查（当日补发）。"""
    today_at = datetime.combine(now.date(), notify_time, tzinfo=now.tzinfo)
    return max(0.0, (today_at - now).total_seconds())


__all__ = [
    "MAX_INTERVAL_DAYS",
    "MAX_REFRESH_DAY",
    "MIN_INTERVAL_DAYS",
    "MIN_REFRESH_DAY",
    "REMIND_WINDOW_DAYS",
    "RETRY_INTERVAL_SECONDS",
    "CheckOutcome",
    "CycleType",
    "EventStatus",
    "cycle_window",
    "days_until_refresh",
    "effective_refresh_date",
    "event_status",
    "initial_check_delay",
    "is_completed_in_cycle",
    "is_due",
    "next_notify_time",
    "reminder_line",
    "validate_interval_days",
    "validate_refresh_day",
]
