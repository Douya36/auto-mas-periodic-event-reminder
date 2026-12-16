"""周期性活动推送插件：导出宿主加载入口与协议版本。"""

from auto_mas_core import PLUGIN_API_VERSION

from .plugin import PeriodicEventReminderPlugin as PLUGIN

__all__ = ["PLUGIN", "PLUGIN_API_VERSION"]
