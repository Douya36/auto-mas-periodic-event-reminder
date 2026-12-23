"""周期性活动与月卡推送插件入口：每日检查循环、当日补发、分组合并通知与去重落盘。"""

import asyncio
from datetime import date, datetime
from typing import Any

from auto_mas_core import config_manager
from auto_mas_core.adapters.tool import ToolDecl, ToolEntry, ToolPlugin
from auto_mas_core.notify import Notify, NotifyPayload
from auto_mas_core.utils import UTC8, get_logger

from .api import PeriodicEventApi
from .config import NEVER_DATE, EventEntry, PeriodicEventConfig
from .reminder import (
    RETRY_INTERVAL_SECONDS,
    CheckOutcome,
    build_reminder_notification,
    days_until_refresh,
    initial_check_delay,
    is_due,
    next_notify_time,
    reminder_line,
)

logger = get_logger("周期活动提醒")


class PeriodicEventReminderPlugin(PeriodicEventApi, ToolPlugin):
    """登记各游戏周期活动与月卡：活动到期前三天提醒，月卡剩三天及到期当天提醒，合并推送。

    调度采用「定时器 + 短任务」链：检查是限时后台任务，等待间隔交由事件循环定时器，
    不长期占用后台任务槽位，停用或重载预检可随时通过。
    """

    tool_type_key = "periodic_event_reminder"
    decl = ToolDecl(tool_class=ToolEntry)
    config_class = PeriodicEventConfig
    config: PeriodicEventConfig

    def __init__(self, config: Any = None, record: Any = None) -> None:
        super().__init__(config=config, record=record)
        self._timer: asyncio.TimerHandle | None = None
        self._active = False
        self._check_lock = asyncio.Lock()

    async def on_enable(self) -> None:
        """排定首次检查；今日设定时刻已过则立即补发检查。"""
        self._active = True
        self.reschedule()
        logger.info("周期性活动推送插件已启用")

    def _cleanup_runtime(self) -> None:
        """幂等释放运行态标志与定时器，供停用、退出及启用失败回滚共用。"""
        self._active = False
        self._cancel_timer()

    async def on_disable(self) -> None:
        """取消待执行定时器；在途检查任务由宿主任务组回收。"""
        self._cleanup_runtime()

    async def on_fail_cleanup(
        self, during: Any, lifecycle_context: Any, exc: BaseException
    ) -> None:
        """启用或重载失败回滚时清理定时器与活动标志，避免残留后台触发。"""
        _ = (during, lifecycle_context, exc)
        self._cleanup_runtime()

    async def on_teardown(self) -> None:
        self._cleanup_runtime()

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def reschedule(self) -> None:
        """按当前设置重新排定检查定时器；停用状态下忽略。"""
        if not self._active:
            return
        if not self.config.Settings.Enabled:
            self._cancel_timer()
            return
        delay = initial_check_delay(
            datetime.now(tz=UTC8), self.config.Settings.NotifyTime.time()
        )
        self._schedule(delay)

    def _schedule(self, delay: float) -> None:
        self._cancel_timer()
        loop = asyncio.get_running_loop()
        self._timer = loop.call_later(max(0.0, delay), self._spawn_check)

    def _spawn_check(self) -> None:
        self._timer = None
        if not self._active:
            return
        handle = self.background_tasks.spawn(
            lambda: self._run_check(), retain_result=False
        )
        if handle is None:
            logger.warning("周期活动提醒检查任务未受理，稍后重试")
            self._schedule(RETRY_INTERVAL_SECONDS)

    async def _run_check(self) -> None:
        try:
            outcome = await self.check_and_send()
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            logger.opt(exception=error).warning("周期活动提醒检查失败，稍后重试")
            outcome = CheckOutcome(retry_seconds=RETRY_INTERVAL_SECONDS)
        if not self._active or not self.config.Settings.Enabled:
            return
        if outcome.retry_seconds is not None:
            self._schedule(outcome.retry_seconds)
        else:
            now = datetime.now(tz=UTC8)
            next_at = next_notify_time(now, self.config.Settings.NotifyTime.time())
            self._schedule((next_at - now).total_seconds())

    async def check_and_send(self, *, automatic: bool = True) -> CheckOutcome:
        """检查快到期的周期活动与月卡，并发送一条分组合并通知。"""
        async with self._check_lock:
            return await self._check_and_send_locked(automatic=automatic)

    async def _check_and_send_locked(self, *, automatic: bool) -> CheckOutcome:
        config = self.config
        if not config.Settings.Enabled:
            return CheckOutcome()
        now = datetime.now(tz=UTC8)
        due = self._due_entries(now.date(), automatic=automatic)
        if not due:
            return CheckOutcome()

        event_lines: list[str] = []
        card_lines: list[str] = []
        for game_name, event, remaining in due:
            raw_expire = event.Info.ExpireDate.date()
            expire_date = None if raw_expire <= NEVER_DATE.date() else raw_expire
            line = reminder_line(
                game_name,
                event.Info.Name,
                remaining,
                event.Info.RefreshDay,
                event.Info.Note,
                cycle_type=event.Info.CycleType,
                interval_days=event.Info.IntervalDays,
                expire_date=expire_date,
            )
            if event.Info.CycleType == "monthly_card":
                card_lines.append(line)
            else:
                event_lines.append(line)

        title, body_title, text = build_reminder_notification(event_lines, card_lines)
        payload = NotifyPayload(
            title=title,
            body_title=body_title,
            text=text,
        )
        result = await Notify.send_global(
            payload,
            include_system=True,
            empty_policy="skip",
            attempts=3,
            retry_delay=3,
        )
        if not result.succeeded:
            if result.attempted == 0 and not result.failed:
                logger.info("没有已启用的通知渠道，周期活动与月卡提醒稍后重试")
            else:
                logger.warning(f"周期活动与月卡提醒发送失败：{'、'.join(result.failed)}")
            return CheckOutcome(
                due_count=len(due), retry_seconds=RETRY_INTERVAL_SECONDS
            )
        if automatic:
            async with config_manager.transaction():
                for _, event, _ in due:
                    event.Notify.LastDate = now
                    await event.commit()
        logger.info(f"周期活动与月卡到期提醒已发送：{len(due)} 条")
        return CheckOutcome(sent=True, due_count=len(due))

    def _due_entries(
        self, today: date, *, automatic: bool
    ) -> list[tuple[str, EventEntry, int]]:
        """按登记顺序收集今天应提醒的活动/月卡及其距下次刷新/到期剩余天数。"""
        due: list[tuple[str, EventEntry, int]] = []
        for game in self.config.Games.values():
            for event in game.Events.values():
                raw_completed = event.Status.CompletedCycle.date()
                completed_cycle = (
                    None if raw_completed <= NEVER_DATE.date() else raw_completed
                )
                last = event.Notify.LastDate.date()
                last_notify = last if automatic and last > NEVER_DATE.date() else None
                raw_start = event.Info.StartDate.date()
                start_date = (
                    None if raw_start <= NEVER_DATE.date() else raw_start
                )
                raw_expire = event.Info.ExpireDate.date()
                expire_date = (
                    None if raw_expire <= NEVER_DATE.date() else raw_expire
                )
                if is_due(
                    event.Info.RefreshDay,
                    completed_cycle,
                    today,
                    last_notify,
                    remind_enabled=event.Info.RemindEnabled,
                    cycle_type=event.Info.CycleType,
                    interval_days=event.Info.IntervalDays,
                    start_date=start_date,
                    expire_date=expire_date,
                ):
                    due.append(
                        (
                            game.Info.Name,
                            event,
                            days_until_refresh(
                                event.Info.RefreshDay,
                                today,
                                cycle_type=event.Info.CycleType,
                                interval_days=event.Info.IntervalDays,
                                start_date=start_date,
                                expire_date=expire_date,
                            ),
                        )
                    )
        return due


__all__ = ["PeriodicEventReminderPlugin"]
