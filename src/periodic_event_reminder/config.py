"""周期性活动推送插件配置：游戏 → 周期活动/月卡两级集合、完成状态、通知去重与提醒设置。"""

from datetime import datetime
from typing import Annotated, Literal

from auto_mas_core import (
    ConfigCollection,
    ConfigEntry,
    ConfigGroup,
    PluginConfig,
    UiVisibility,
    collection,
    ui,
)
from auto_mas_core.host.config import tz
from auto_mas_core.utils import UTC8
from pydantic import Field

# 哨兵日期，沿用宿主日期字段约定，表示「从未完成」或「从未提醒」。
NEVER_DATE = datetime(2000, 1, 1, tzinfo=UTC8)


class EventEntry(ConfigEntry):
    """一个游戏周期活动或月卡条目：刷新/到期规则、状态与每日去重记录。"""

    class InfoFields(ConfigGroup):
        Name: str = Field(default="", description="活动或月卡名称")
        CycleType: Literal["monthly", "interval", "monthly_card"] = Field(
            default="monthly",
            description="周期类型：monthly 按月固定日；interval 按自定义天数循环；monthly_card 月卡到期提醒",
        )
        RefreshDay: int = Field(default=1, ge=1, le=31, description="每月刷新日（1-31）")
        IntervalDays: int = Field(
            default=7, ge=1, le=3650, description="自定义循环周期天数（1-3650）"
        )
        StartDate: Annotated[
            datetime, tz(UTC8), ui(format="date")
        ] = Field(
            default_factory=lambda: NEVER_DATE,
            description="自定义天数循环的起始基准日",
        )
        ExpireDate: Annotated[
            datetime, tz(UTC8), ui(format="date")
        ] = Field(
            default_factory=lambda: NEVER_DATE,
            description="月卡到期日期",
        )
        RemindEnabled: bool = Field(default=True, description="是否开启到期前倒计时提醒")
        Note: str = Field(default="", max_length=100, description="备注")

    Info: InfoFields = Field(default_factory=InfoFields)

    class StatusFields(ConfigGroup):
        CompletedCycle: Annotated[
            datetime, tz(UTC8), ui(format="date", visibility=UiVisibility.DISABLE)
        ] = Field(
            default_factory=lambda: NEVER_DATE,
            description="已确认完成的周期开始日；与当前周期起始日一致时本周期不再提醒",
        )

    Status: StatusFields = Field(default_factory=StatusFields)

    class NotifyFields(ConfigGroup):
        LastDate: Annotated[
            datetime, tz(UTC8), ui(format="date", visibility=UiVisibility.DISABLE)
        ] = Field(
            default_factory=lambda: NEVER_DATE,
            description="最近一次成功送达的自动提醒日期，用于当日去重",
        )

    Notify: NotifyFields = Field(default_factory=NotifyFields)


class GameEntry(ConfigEntry):
    """一个游戏，名下可登记多个按月刷新的周期活动。"""

    class InfoFields(ConfigGroup):
        Name: str = Field(default="", description="游戏名称")

    Info: InfoFields = Field(default_factory=InfoFields)

    Events: ConfigCollection[EventEntry] = collection(EventEntry)


class PeriodicEventConfig(PluginConfig):
    """插件自有配置根；由宿主绑定到 config/plugins/periodic_event_reminder.yaml。"""

    class SettingsFields(ConfigGroup):
        Enabled: bool = Field(default=True, description="是否启用周期活动提醒")
        NotifyTime: Annotated[datetime, tz(UTC8), ui(format="hm")] = Field(
            default_factory=lambda: datetime(2000, 1, 1, 9, 0, tzinfo=UTC8),
            description="每日提醒时间（北京时间）",
        )

    Settings: Annotated[
        SettingsFields, ui(visibility=UiVisibility.HIDE)
    ] = Field(default_factory=SettingsFields)

    Games: ConfigCollection[GameEntry] = collection(GameEntry)


__all__ = ["NEVER_DATE", "EventEntry", "GameEntry", "PeriodicEventConfig"]
