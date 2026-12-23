"""插件 HTTP 接口：游戏、周期活动与月卡增删改查、确认完成、月卡续费、设置与立即检查。

路由经宿主通用网关挂载在 /api/plugin/periodic_event_reminder/*（不进 OpenAPI）；
业务错误用 OutBase 信封表达（HTTP 200 + code），与宿主业务端点惯例一致。
"""

import re
from datetime import date, datetime, time, timedelta
from typing import Literal
from uuid import UUID

from auto_mas_core import plugin_route
from auto_mas_core.host.models_schema import OutBase
from auto_mas_core.notify import Notify, NotifyPayload
from auto_mas_core.utils import UTC8
from pydantic import BaseModel, Field, ValidationError, field_validator
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .config import NEVER_DATE, EventEntry, GameEntry, PeriodicEventConfig
from .reminder import (
    MAX_REMAINING_DAYS,
    MAX_RENEW_DAYS,
    MIN_REMAINING_DAYS,
    MIN_RENEW_DAYS,
    MONTHLY_CARD_RENEW_DAYS,
    CheckOutcome,
    CycleType,
    EventStatus,
    build_reminder_notification,
    cycle_window,
    days_until_refresh,
    event_status,
    is_completed_in_cycle,
    reminder_line,
    renew_monthly_card_date,
)

# ==================== 端点模型 ====================


def _strip_name(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("名称不能为空")
    return value


class GameNameIn(BaseModel):
    name: str = Field(min_length=1, max_length=50, description="游戏名称")

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _strip_name(value)


class GameRenameIn(GameNameIn):
    uid: str = Field(description="游戏标识")


class UidIn(BaseModel):
    uid: str = Field(description="目标标识")


class EventAddIn(BaseModel):
    gameUid: str = Field(description="所属游戏标识")
    name: str = Field(min_length=1, max_length=50, description="活动或月卡名称")
    cycleType: CycleType = Field(default="monthly", description="周期模式")
    refreshDay: int = Field(default=1, ge=1, le=31, description="每月刷新日（1-31）")
    intervalDays: int = Field(
        default=7, ge=1, le=3650, description="自定义循环周期天数（1-3650）"
    )
    startDate: str | None = Field(
        default=None, description="自定义天数循环的起始基准日 YYYY-MM-DD"
    )
    expireDate: str | None = Field(
        default=None, description="月卡到期日期 YYYY-MM-DD"
    )
    remainingDays: int | None = Field(
        default=None,
        ge=MIN_REMAINING_DAYS,
        le=MAX_REMAINING_DAYS,
        description="月卡当前剩余天数（0-3650）",
    )
    remindEnabled: bool = Field(default=True, description="是否开启倒计时提醒")
    note: str = Field(default="", max_length=100, description="备注")

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return _strip_name(value)


class EventUpdateIn(BaseModel):
    uid: str = Field(description="活动或月卡标识")
    name: str | None = Field(default=None, min_length=1, max_length=50)
    cycleType: CycleType | None = Field(default=None, description="周期模式")
    refreshDay: int | None = Field(default=None, ge=1, le=31)
    intervalDays: int | None = Field(default=None, ge=1, le=3650)
    startDate: str | None = Field(default=None, description="起始基准日 YYYY-MM-DD")
    expireDate: str | None = Field(default=None, description="月卡到期日期 YYYY-MM-DD")
    remainingDays: int | None = Field(
        default=None,
        ge=MIN_REMAINING_DAYS,
        le=MAX_REMAINING_DAYS,
        description="月卡当前剩余天数（0-3650）",
    )
    remindEnabled: bool | None = Field(default=None, description="是否开启倒计时提醒")
    note: str | None = Field(default=None, max_length=100)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        return None if value is None else _strip_name(value)


class EventCompleteIn(BaseModel):
    uid: str = Field(description="活动标识")
    completed: bool = Field(default=True, description="是否确认本周期已完成")


class EventRenewIn(BaseModel):
    uid: str = Field(description="月卡标识")
    days: int = Field(
        default=MONTHLY_CARD_RENEW_DAYS,
        ge=MIN_RENEW_DAYS,
        le=MAX_RENEW_DAYS,
        description="续费天数（默认 30 天）",
    )


class SettingsIn(BaseModel):
    enabled: bool | None = Field(default=None, description="提醒总开关")
    notifyTime: str | None = Field(default=None, description="每日提醒时间 HH:MM")


class EventView(BaseModel):
    uid: str
    name: str
    cycleType: CycleType
    refreshDay: int
    intervalDays: int
    startDate: str | None
    expireDate: str | None
    remindEnabled: bool
    note: str
    cycleStart: str
    nextRefreshDate: str
    daysRemaining: int
    completed: bool
    completedCycle: str | None
    status: EventStatus
    lastNotifyDate: str | None


class GameView(BaseModel):
    uid: str
    name: str
    events: list[EventView]


class StateData(BaseModel):
    enabled: bool
    notifyTime: str
    games: list[GameView]


class StateOut(OutBase):
    data: StateData | None = None


class UidOut(OutBase):
    data: str | None = None


class CheckNowData(BaseModel):
    result: Literal["sent", "nothing-due", "disabled", "failed"]
    dueCount: int = 0


class CheckNowOut(OutBase):
    data: CheckNowData | None = None


# ==================== 传输层辅助 ====================


class _ApiError(Exception):
    """业务拒绝：由路由统一转成信封错误。"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _ok(out: OutBase) -> Response:
    return JSONResponse(content=out.model_dump(mode="json"))


def _error(error: _ApiError) -> Response:
    return JSONResponse(
        content=OutBase(code=error.code, status="error", message=str(error)).model_dump(
            mode="json"
        )
    )


async def _parse_body[T: BaseModel](request: Request, model: type[T]) -> T:
    try:
        data = await request.json()
    except (ValueError, UnicodeDecodeError, RuntimeError):
        raise _ApiError(400, "请求体不是有效 JSON") from None
    try:
        return model.model_validate(data)
    except ValidationError as error:
        first = error.errors()[0]
        field = ".".join(str(part) for part in first["loc"]) or "请求体"
        raise _ApiError(400, f"{field}: {first['msg']}") from None


def _uid(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        raise _ApiError(400, "标识格式无效") from None


def _parse_notify_time(value: str) -> datetime:
    match = re.fullmatch(r"(\d{2}):(\d{2})", value.strip())
    if match is None:
        raise _ApiError(400, "提醒时间格式应为 HH:MM")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise _ApiError(400, "提醒时间格式应为 HH:MM")
    return datetime(2000, 1, 1, hour, minute, tzinfo=UTC8)


def _parse_iso_date(value: str, label: str) -> datetime:
    try:
        parsed = date.fromisoformat(value.strip())
    except ValueError:
        raise _ApiError(400, f"{label}格式应为 YYYY-MM-DD") from None
    return datetime(parsed.year, parsed.month, parsed.day, tzinfo=UTC8)


def _date_to_dt(value: date) -> datetime:
    return datetime(value.year, value.month, value.day, tzinfo=UTC8)


def _event_start_date(event: EventEntry) -> date | None:
    raw = event.Info.StartDate.date()
    return None if raw <= NEVER_DATE.date() else raw


def _event_expire_date(event: EventEntry) -> date | None:
    raw = event.Info.ExpireDate.date()
    return None if raw <= NEVER_DATE.date() else raw


def _event_view(event: EventEntry, today: date) -> EventView:
    cycle_type = event.Info.CycleType
    refresh_day = event.Info.RefreshDay
    interval_days = event.Info.IntervalDays
    start_date = _event_start_date(event)
    expire_date = _event_expire_date(event)
    cycle_start, next_refresh = cycle_window(
        refresh_day,
        today,
        cycle_type=cycle_type,
        interval_days=interval_days,
        start_date=start_date,
        expire_date=expire_date,
    )
    raw_completed = event.Status.CompletedCycle.date()
    completed_cycle = None if raw_completed <= NEVER_DATE.date() else raw_completed
    last = event.Notify.LastDate.date()
    return EventView(
        uid=str(event.uid),
        name=event.Info.Name,
        cycleType=cycle_type,
        refreshDay=refresh_day,
        intervalDays=interval_days,
        startDate=None if start_date is None else start_date.isoformat(),
        expireDate=next_refresh.isoformat() if cycle_type == "monthly_card" else None,
        remindEnabled=event.Info.RemindEnabled,
        note=event.Info.Note,
        cycleStart=cycle_start.isoformat(),
        nextRefreshDate=next_refresh.isoformat(),
        daysRemaining=days_until_refresh(
            refresh_day,
            today,
            cycle_type=cycle_type,
            interval_days=interval_days,
            start_date=start_date,
            expire_date=expire_date,
        ),
        completed=is_completed_in_cycle(
            refresh_day,
            completed_cycle,
            today,
            cycle_type=cycle_type,
            interval_days=interval_days,
            start_date=start_date,
            expire_date=expire_date,
        ),
        completedCycle=(
            None
            if cycle_type == "monthly_card" or completed_cycle is None
            else completed_cycle.isoformat()
        ),
        status=event_status(
            refresh_day,
            completed_cycle,
            today,
            remind_enabled=event.Info.RemindEnabled,
            cycle_type=cycle_type,
            interval_days=interval_days,
            start_date=start_date,
            expire_date=expire_date,
        ),
        lastNotifyDate=None if last <= NEVER_DATE.date() else last.isoformat(),
    )


# ==================== 路由（混入插件类） ====================


class PeriodicEventApi:
    """声明式路由与业务写入；由插件类继承，经宿主网关对外提供。"""

    config: PeriodicEventConfig

    def reschedule(self) -> None:
        """由插件主体覆写：设置变化后立即重排定时器。"""

    async def check_and_send(self, *, automatic: bool = True) -> CheckOutcome:
        """由插件主体覆写：执行一次到期检查与合并通知。"""
        return CheckOutcome()

    def _game(self, uid: str) -> GameEntry:
        game = self.config.Games.get(_uid(uid))
        if game is None:
            raise _ApiError(404, "游戏不存在")
        return game

    def _event(self, uid: str) -> tuple[GameEntry, EventEntry]:
        target = _uid(uid)
        for game in self.config.Games.values():
            event = game.Events.get(target)
            if event is not None:
                return game, event
        raise _ApiError(404, "活动不存在")

    @plugin_route("/state")
    async def state(self) -> Response:
        """整棵登记树 + 派生量（当前周期、下次刷新/到期、剩余天数、状态）+ 设置。"""
        today = datetime.now(tz=UTC8).date()
        settings = self.config.Settings
        return _ok(
            StateOut(
                data=StateData(
                    enabled=settings.Enabled,
                    notifyTime=settings.NotifyTime.strftime("%H:%M"),
                    games=[
                        GameView(
                            uid=str(game.uid),
                            name=game.Info.Name,
                            events=[
                                _event_view(event, today)
                                for event in game.Events.values()
                            ],
                        )
                        for game in self.config.Games.values()
                    ],
                )
            )
        )

    @plugin_route("/settings", methods=["POST"])
    async def settings(self, request: Request) -> Response:
        """局部更新总开关与每日提醒时间；保存后立即刷新调度定时器。"""
        try:
            body = await _parse_body(request, SettingsIn)
            changes = body.model_dump(exclude_unset=True)
            settings = self.config.Settings
            if changes.get("enabled") is not None:
                settings.Enabled = changes["enabled"]
            if changes.get("notifyTime") is not None:
                settings.NotifyTime = _parse_notify_time(changes["notifyTime"])
            await self.config.commit()
            self.reschedule()
            return _ok(OutBase(message="设置已保存"))
        except _ApiError as error:
            return _error(error)

    @plugin_route("/game/add", methods=["POST"])
    async def game_add(self, request: Request) -> Response:
        """新增游戏；同名游戏拒绝重复登记。"""
        try:
            body = await _parse_body(request, GameNameIn)
            if any(game.Info.Name == body.name for game in self.config.Games.values()):
                raise _ApiError(409, "同名游戏已存在")
            uid = self.config.Games.add(
                GameEntry, payload={"Info": {"Name": body.name}}
            )
            await self.config.Games.commit()
            return _ok(UidOut(data=str(uid), message="游戏已添加"))
        except _ApiError as error:
            return _error(error)

    @plugin_route("/game/rename", methods=["POST"])
    async def game_rename(self, request: Request) -> Response:
        """重命名游戏，不影响名下活动与月卡记录。"""
        try:
            body = await _parse_body(request, GameRenameIn)
            game = self._game(body.uid)
            if any(
                other.Info.Name == body.name and other.uid != game.uid
                for other in self.config.Games.values()
            ):
                raise _ApiError(409, "同名游戏已存在")
            game.Info.Name = body.name
            await game.commit()
            return _ok(OutBase(message="游戏已重命名"))
        except _ApiError as error:
            return _error(error)

    @plugin_route("/game/remove", methods=["POST"])
    async def game_remove(self, request: Request) -> Response:
        """删除游戏并级联删除名下活动与月卡。"""
        try:
            body = await _parse_body(request, UidIn)
            game = self._game(body.uid)
            self.config.Games.remove(uid=game.uid)
            await self.config.Games.commit()
            return _ok(OutBase(message="游戏已删除"))
        except _ApiError as error:
            return _error(error)

    @plugin_route("/event/add", methods=["POST"])
    async def event_add(self, request: Request) -> Response:
        """在指定游戏下新增周期活动或月卡。"""
        try:
            body = await _parse_body(request, EventAddIn)
            game = self._game(body.gameUid)
            today = datetime.now(tz=UTC8).date()
            if body.startDate:
                start_dt = _parse_iso_date(body.startDate, "起始日期")
            elif body.cycleType == "interval":
                start_dt = _date_to_dt(today)
            else:
                start_dt = NEVER_DATE

            if body.cycleType == "monthly_card":
                if body.expireDate:
                    expire_dt = _parse_iso_date(body.expireDate, "到期日期")
                elif body.remainingDays is not None:
                    expire_dt = _date_to_dt(today + timedelta(days=body.remainingDays))
                else:
                    expire_dt = _date_to_dt(
                        today + timedelta(days=MONTHLY_CARD_RENEW_DAYS)
                    )
            else:
                expire_dt = NEVER_DATE

            uid = game.Events.add(
                EventEntry,
                payload={
                    "Info": {
                        "Name": body.name,
                        "CycleType": body.cycleType,
                        "RefreshDay": body.refreshDay,
                        "IntervalDays": body.intervalDays,
                        "StartDate": start_dt,
                        "ExpireDate": expire_dt,
                        "RemindEnabled": body.remindEnabled,
                        "Note": body.note,
                    }
                },
            )
            await game.Events.commit()
            message = "月卡已添加" if body.cycleType == "monthly_card" else "活动已添加"
            return _ok(UidOut(data=str(uid), message=message))
        except _ApiError as error:
            return _error(error)

    @plugin_route("/event/update", methods=["POST"])
    async def event_update(self, request: Request) -> Response:
        """局部更新活动或月卡；若周期/到期规则变更，重置完成周期与今日去重标记。"""
        try:
            body = await _parse_body(request, EventUpdateIn)
            _, event = self._event(body.uid)
            changes = body.model_dump(exclude_unset=True)
            if changes.get("name") is not None:
                event.Info.Name = changes["name"]
            if changes.get("remindEnabled") is not None:
                event.Info.RemindEnabled = changes["remindEnabled"]
            if changes.get("note") is not None:
                event.Info.Note = changes["note"]

            rule_changed = False
            if (
                changes.get("cycleType") is not None
                and changes["cycleType"] != event.Info.CycleType
            ):
                event.Info.CycleType = changes["cycleType"]
                rule_changed = True
            if (
                changes.get("refreshDay") is not None
                and changes["refreshDay"] != event.Info.RefreshDay
            ):
                event.Info.RefreshDay = changes["refreshDay"]
                rule_changed = True
            if (
                changes.get("intervalDays") is not None
                and changes["intervalDays"] != event.Info.IntervalDays
            ):
                event.Info.IntervalDays = changes["intervalDays"]
                rule_changed = True
            if changes.get("startDate") is not None:
                parsed_start = _parse_iso_date(changes["startDate"], "起始日期")
                if parsed_start.date() != event.Info.StartDate.date():
                    event.Info.StartDate = parsed_start
                    rule_changed = True
            elif (
                event.Info.CycleType == "interval"
                and event.Info.StartDate.date() <= NEVER_DATE.date()
            ):
                today = datetime.now(tz=UTC8).date()
                event.Info.StartDate = _date_to_dt(today)
                rule_changed = True

            if changes.get("expireDate") is not None:
                parsed_expire = _parse_iso_date(changes["expireDate"], "到期日期")
                if parsed_expire.date() != event.Info.ExpireDate.date():
                    event.Info.ExpireDate = parsed_expire
                    rule_changed = True
            elif changes.get("remainingDays") is not None:
                today = datetime.now(tz=UTC8).date()
                parsed_expire = _date_to_dt(
                    today + timedelta(days=changes["remainingDays"])
                )
                if parsed_expire.date() != event.Info.ExpireDate.date():
                    event.Info.ExpireDate = parsed_expire
                    rule_changed = True
            elif (
                event.Info.CycleType == "monthly_card"
                and event.Info.ExpireDate.date() <= NEVER_DATE.date()
            ):
                today = datetime.now(tz=UTC8).date()
                event.Info.ExpireDate = _date_to_dt(
                    today + timedelta(days=MONTHLY_CARD_RENEW_DAYS)
                )
                rule_changed = True

            if rule_changed:
                event.Status.CompletedCycle = NEVER_DATE
                event.Notify.LastDate = NEVER_DATE
            await event.commit()
            return _ok(OutBase(message="已更新"))
        except _ApiError as error:
            return _error(error)

    @plugin_route("/event/complete", methods=["POST"])
    async def event_complete(self, request: Request) -> Response:
        """确认完成当前周期活动（或撤销完成）；确认后本周期不再发送提醒通知。"""
        try:
            body = await _parse_body(request, EventCompleteIn)
            _, event = self._event(body.uid)
            if event.Info.CycleType == "monthly_card":
                raise _ApiError(400, "月卡请使用续费操作")
            if body.completed:
                today = datetime.now(tz=UTC8).date()
                cycle_start, _ = cycle_window(
                    event.Info.RefreshDay,
                    today,
                    cycle_type=event.Info.CycleType,
                    interval_days=event.Info.IntervalDays,
                    start_date=_event_start_date(event),
                )
                event.Status.CompletedCycle = datetime.combine(
                    cycle_start, time.min, tzinfo=UTC8
                )
            else:
                event.Status.CompletedCycle = NEVER_DATE
            await event.commit()
            message = "已确认完成，本周期不再提醒" if body.completed else "已恢复为未完成"
            return _ok(OutBase(message=message))
        except _ApiError as error:
            return _error(error)

    @plugin_route("/event/renew", methods=["POST"])
    async def event_renew(self, request: Request) -> Response:
        """为月卡续费（默认 +30 天）：未过期在原到期日顺延，已过期从今日重新起算。"""
        try:
            body = await _parse_body(request, EventRenewIn)
            _, event = self._event(body.uid)
            if event.Info.CycleType != "monthly_card":
                raise _ApiError(400, "仅月卡支持续费操作")
            today = datetime.now(tz=UTC8).date()
            new_expire = renew_monthly_card_date(
                _event_expire_date(event), today, days=body.days
            )
            event.Info.ExpireDate = _date_to_dt(new_expire)
            event.Notify.LastDate = NEVER_DATE
            await event.commit()
            return _ok(
                OutBase(
                    message=f"已续费 {body.days} 天，到期日更新为 {new_expire.isoformat()}"
                )
            )
        except _ApiError as error:
            return _error(error)

    @plugin_route("/event/remove", methods=["POST"])
    async def event_remove(self, request: Request) -> Response:
        """删除单个活动或月卡。"""
        try:
            body = await _parse_body(request, UidIn)
            game, event = self._event(body.uid)
            game.Events.remove(uid=event.uid)
            await game.Events.commit()
            return _ok(OutBase(message="记录已删除"))
        except _ApiError as error:
            return _error(error)

    @plugin_route("/test-notification", methods=["POST"])
    async def test_notification(self) -> Response:
        """用示例正文测试全局渠道，不读取或更新活动记录。"""
        today = datetime.now(tz=UTC8).date()
        title, body_title, text = build_reminder_notification(
            [reminder_line("示例游戏", "深渊挑战", 3, 1, "这是一条测试通知")],
            [
                reminder_line(
                    "示例游戏",
                    "月卡",
                    2,
                    1,
                    "测试月卡提醒",
                    cycle_type="monthly_card",
                    expire_date=today + timedelta(days=2),
                )
            ],
        )
        result = await Notify.send_global(
            NotifyPayload(
                title=f"{title}（测试）",
                body_title=f"【{title}（测试）】",
                text=text,
            ),
            include_system=True,
            empty_policy="skip",
        )
        if result.succeeded:
            return _ok(OutBase())
        if not result.attempted and not result.failed:
            return _error(_ApiError(400, "请先在 MAS 全局通知设置中启用一个渠道"))
        return _error(_ApiError(502, "测试通知未送达，请检查 MAS 全局通知渠道"))

    @plugin_route("/check-now", methods=["POST"])
    async def check_now(self) -> Response:
        """立即检查并发送到期提醒，不占用当天的自动提醒去重次数。"""
        if not self.config.Settings.Enabled:
            return _ok(CheckNowOut(data=CheckNowData(result="disabled")))
        outcome = await self.check_and_send(automatic=False)
        result: Literal["sent", "nothing-due", "failed"] = (
            "failed"
            if outcome.retry_seconds is not None
            else "sent"
            if outcome.sent
            else "nothing-due"
        )
        return _ok(
            CheckNowOut(data=CheckNowData(result=result, dueCount=outcome.due_count))
        )


__all__ = ["PeriodicEventApi"]
