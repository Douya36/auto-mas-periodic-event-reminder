"""ToolPlugin 协议适配：工具注册、ToolEntry 生命周期、热重载、失败回滚与配置持久化。"""

from __future__ import annotations

import asyncio
import json
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from auto_mas_core import ConfigCollection, PluginPrecheckError, config_manager
from auto_mas_core.adapters.tool import ToolDecl, ToolEntry, ToolPlugin
from auto_mas_core.utils import UTC8
from starlette.requests import Request

import app.core as app_core
import periodic_event_reminder
from app.config.wire import config_contract
from app.core.background_tasks import BackgroundTaskManager
from app.models.config import PluginRecord
from app.plugin.calls import CallGate
from app.plugin.frontend import MountedFrontend
from app.plugin.types import LifecycleContext, PluginState
from periodic_event_reminder import PLUGIN
from periodic_event_reminder.config import EventEntry, GameEntry, PeriodicEventConfig
from periodic_event_reminder.plugin import PeriodicEventReminderPlugin


def _import_tool_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    from app.core.plugin.extensions import ToolPluginRuntime

    return ToolPluginRuntime


def _make_request(payload: object | None = None) -> Request:
    body = b"" if payload is None else json.dumps(payload).encode("utf-8")
    sent = False

    async def receive() -> dict[str, object]:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {"type": "http", "method": "POST", "path": "/", "headers": []}, receive
    )


def test_package_exports_and_tool_plugin_declaration() -> None:
    assert PLUGIN is PeriodicEventReminderPlugin
    assert issubclass(PLUGIN, ToolPlugin)
    assert not hasattr(periodic_event_reminder, "PLUGIN_API_VERSION")
    assert PLUGIN.tool_type_key == "periodic_event_reminder"
    assert isinstance(PLUGIN.decl, ToolDecl)
    assert PLUGIN.decl.tool_class is ToolEntry
    assert PLUGIN.config_class is PeriodicEventConfig
    assert len(PLUGIN.provides_services) == 0


def test_tool_plugin_init_validates_mro_and_record() -> None:
    record = PluginRecord.build(info={"plugin_name": "periodic_event_reminder"})
    plugin = PeriodicEventReminderPlugin(config=None, record=record)
    assert plugin.record is record
    assert plugin.plugin_name == "periodic_event_reminder"
    assert plugin.tool_type_key == "periodic_event_reminder"


def test_plugin_config_contract_compatible_with_tool_plugin(tmp_path: Path) -> None:
    cfg_file = tmp_path / "periodic_event_reminder.yaml"
    cfg = PeriodicEventConfig.build(file=cfg_file)
    try:
        assert cfg is not None
        assert config_manager.get_file(cfg) == cfg_file
        config_contract(PeriodicEventConfig, mode="input")
        config_contract(PeriodicEventConfig, mode="output")
        schema = PeriodicEventConfig.model_json_schema()
        assert "properties" in schema
        assert "Settings" in schema["properties"]
        assert "Games" in schema["properties"]
    finally:
        config_manager.unregister_root(cfg)


def test_frontend_manifest_requires_tool_plugin_surface() -> None:
    package_dir = Path(periodic_event_reminder.__file__).resolve().parent
    mounted = MountedFrontend.load(
        package_dir,
        name="periodic_event_reminder",
        script_key=None,
        plan_type=None,
        gate=CallGate(),
        tool=True,
    )
    assert mounted is not None
    assert mounted.diagnostics == []
    assert [(b.surface, b.page) for b in mounted.bindings] == [("tools", "overview")]
    assert mounted.pages["overview"]["web"].panelApi == 2

    non_tool = MountedFrontend.load(
        package_dir,
        name="periodic_event_reminder",
        script_key=None,
        plan_type=None,
        gate=CallGate(),
        tool=False,
    )
    assert non_tool is not None
    assert non_tool.diagnostics


@pytest.mark.asyncio
async def test_tool_runtime_lifecycle_preserves_plugin_config_and_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ToolPluginRuntime = _import_tool_runtime(tmp_path, monkeypatch)

    tools = ConfigCollection.build(ToolEntry, file=tmp_path / "plugin_tools.yaml")
    await tools.activate()
    fake_config = SimpleNamespace(ToolConfig=tools)
    fake_plugin_mgr = SimpleNamespace(tool_types={})
    monkeypatch.setattr(app_core, "Config", fake_config, raising=False)
    monkeypatch.setattr(app_core, "Plugin", fake_plugin_mgr, raising=False)

    cfg_file = tmp_path / "periodic_event_reminder.yaml"
    config = PeriodicEventConfig.build(file=cfg_file)
    await config.activate()
    config.Settings.NotifyTime = datetime(2000, 1, 1, 23, 59, tzinfo=UTC8)
    await config.commit()

    record = PluginRecord.build(info={"plugin_name": "periodic_event_reminder"})
    group1 = BackgroundTaskManager.register_group(
        f"test:per-tool-life-1:{uuid4()}", max_running=2, max_retained=4
    )
    plugin = PeriodicEventReminderPlugin(config=config, record=record)
    plugin.bind_runtime(ToolPluginRuntime(plugin))
    plugin.bind_background_tasks(group1)

    try:
        await plugin.on_enable()
        await plugin.system_enable()
        assert record.uid in fake_plugin_mgr.tool_types
        registration = fake_plugin_mgr.tool_types[record.uid]
        assert registration.key == "periodic_event_reminder"
        assert registration.tool_class.__name__ == "ToolEntry_periodic_event_reminder"

        instances = tuple(plugin.instances())
        assert len(instances) == 1
        entry = instances[0]
        assert isinstance(entry, ToolEntry)
        assert entry.uid in tools
        assert entry.ui.tag is None

        # 通过既有 @plugin_route 写入游戏与活动，验证数据落入 PluginConfig。
        res_game = await plugin.game_add(_make_request({"name": "原神"}))
        game_uid = json.loads(res_game.body.decode("utf-8"))["data"]
        res_event = await plugin.event_add(
            _make_request(
                {
                    "gameUid": game_uid,
                    "name": "深境螺旋",
                    "cycleType": "monthly",
                    "refreshDay": 16,
                    "note": "记得打 12 层",
                }
            )
        )
        event_uid = json.loads(res_event.body.decode("utf-8"))["data"]
        res_state = json.loads((await plugin.state()).body.decode("utf-8"))
        assert res_state["code"] == 200
        assert res_state["data"]["games"][0]["events"][0]["uid"] == event_uid

        # 工具配置加锁时，precheck_locks 应拒绝停用。
        ticket = await entry.lock_s()
        try:
            with pytest.raises(PluginPrecheckError, match="工具配置"):
                plugin.precheck_locks()
        finally:
            await entry.unlock(ticket)

        # 按宿主停用顺序：system_disable -> 关闭任务组 -> on_disable。
        await plugin.system_disable()
        assert await BackgroundTaskManager.unregister_group(group1) is True
        await plugin.on_disable()
        assert record.uid not in fake_plugin_mgr.tool_types
        assert tuple(plugin.instances()) == ()
        assert entry.uid not in tools
        assert plugin._active is False
        assert plugin._timer is None
    finally:
        plugin._cleanup_runtime()
        await BackgroundTaskManager.unregister_group(group1)

    # 真实刷盘并重新加载 PluginConfig，模拟停用后再次启用：ToolEntry 重建，用户活动数据完整保留。
    await config_manager.flush()
    config_manager.unregister_root(config)
    reloaded = PeriodicEventConfig.build(file=cfg_file)
    await reloaded.activate()

    group2 = BackgroundTaskManager.register_group(
        f"test:per-tool-life-2:{uuid4()}", max_running=2, max_retained=4
    )
    plugin_re = PeriodicEventReminderPlugin(config=reloaded, record=record)
    plugin_re.bind_runtime(ToolPluginRuntime(plugin_re))
    plugin_re.bind_background_tasks(group2)
    try:
        await plugin_re.on_enable()
        await plugin_re.system_enable()
        re_instances = tuple(plugin_re.instances())
        assert len(re_instances) == 1
        assert re_instances[0].uid != entry.uid

        state_after = json.loads((await plugin_re.state()).body.decode("utf-8"))["data"]
        assert len(state_after["games"]) == 1
        assert state_after["games"][0]["name"] == "原神"
        ev = state_after["games"][0]["events"][0]
        assert ev["uid"] == event_uid
        assert ev["name"] == "深境螺旋"
        assert ev["refreshDay"] == 16
        assert ev["note"] == "记得打 12 层"

        await plugin_re.system_disable()
        assert await BackgroundTaskManager.unregister_group(group2) is True
        await plugin_re.on_disable()
    finally:
        plugin_re._cleanup_runtime()
        await BackgroundTaskManager.unregister_group(group2)
        config_manager.unregister_root(reloaded)
        config_manager.unregister_root(tools)


@pytest.mark.asyncio
async def test_tool_runtime_reload_keeps_tool_uid_and_event_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ToolPluginRuntime = _import_tool_runtime(tmp_path, monkeypatch)

    tools = ConfigCollection.build(ToolEntry, file=tmp_path / "plugin_tools.yaml")
    await tools.activate()
    fake_config = SimpleNamespace(ToolConfig=tools)
    fake_plugin_mgr = SimpleNamespace(tool_types={})
    monkeypatch.setattr(app_core, "Config", fake_config, raising=False)
    monkeypatch.setattr(app_core, "Plugin", fake_plugin_mgr, raising=False)

    cfg_file = tmp_path / "periodic_event_reminder.yaml"
    config = PeriodicEventConfig.build(file=cfg_file)
    await config.activate()
    config.Settings.NotifyTime = datetime(2000, 1, 1, 23, 59, tzinfo=UTC8)
    await config.commit()
    game_uid = config.Games.add(GameEntry, payload={"Info": {"Name": "绝区零"}})
    await config.Games.commit()
    event_uid = config.Games[game_uid].Events.add(
        EventEntry,
        payload={
            "Info": {
                "Name": "式舆防卫战",
                "CycleType": "interval",
                "IntervalDays": 14,
                "StartDate": datetime(2026, 12, 1, tzinfo=UTC8),
                "Note": "双周刷新",
            }
        },
    )
    await config.Games[game_uid].Events.commit()
    completed_at = datetime(2026, 12, 15, tzinfo=UTC8)
    config.Games[game_uid].Events[event_uid].Status.CompletedCycle = completed_at
    await config.Games[game_uid].Events[event_uid].commit()
    card_uid = config.Games[game_uid].Events.add(
        EventEntry,
        payload={
            "Info": {
                "Name": "绳网会员",
                "CycleType": "monthly_card",
                "ExpireDate": datetime(2027, 1, 15, tzinfo=UTC8),
                "Note": "月卡测试",
            }
        },
    )
    await config.Games[game_uid].Events.commit()

    record = PluginRecord.build(info={"plugin_name": "periodic_event_reminder"})
    group1 = BackgroundTaskManager.register_group(
        f"test:per-tool-reload-1:{uuid4()}", max_running=2, max_retained=4
    )
    plugin_old = PeriodicEventReminderPlugin(config=config, record=record)
    plugin_old.bind_runtime(ToolPluginRuntime(plugin_old))
    plugin_old.bind_background_tasks(group1)
    try:
        await plugin_old.on_enable()
        await plugin_old.system_enable()
        (entry_before,) = tuple(plugin_old.instances())

        record.info.lifecycle_context = LifecycleContext.RELOAD.value
        await plugin_old.on_reload()
        await plugin_old.system_disable()
        assert await BackgroundTaskManager.unregister_group(group1) is True
        await plugin_old.on_disable()
        assert entry_before.uid in tools
        assert plugin_old._active is False
        assert plugin_old._timer is None
    finally:
        plugin_old._cleanup_runtime()
        await BackgroundTaskManager.unregister_group(group1)

    await config_manager.flush()
    config_manager.unregister_root(config)
    reloaded_cfg = PeriodicEventConfig.build(file=cfg_file)
    await reloaded_cfg.activate()

    group2 = BackgroundTaskManager.register_group(
        f"test:per-tool-reload-2:{uuid4()}", max_running=2, max_retained=4
    )
    plugin_new = PeriodicEventReminderPlugin(config=reloaded_cfg, record=record)
    plugin_new.bind_runtime(ToolPluginRuntime(plugin_new))
    plugin_new.bind_background_tasks(group2)
    try:
        await plugin_new.on_enable()
        await plugin_new.system_enable()
        (entry_after,) = tuple(plugin_new.instances())
        assert entry_after.uid == entry_before.uid
        restored_event = reloaded_cfg.Games[game_uid].Events[event_uid]
        assert restored_event.Info.Name == "式舆防卫战"
        assert restored_event.Info.CycleType == "interval"
        assert restored_event.Info.IntervalDays == 14
        assert restored_event.Status.CompletedCycle.date() == completed_at.date()
        restored_card = reloaded_cfg.Games[game_uid].Events[card_uid]
        assert restored_card.Info.Name == "绳网会员"
        assert restored_card.Info.CycleType == "monthly_card"
        assert restored_card.Info.ExpireDate.date() == datetime(2027, 1, 15, tzinfo=UTC8).date()

        record.info.lifecycle_context = LifecycleContext.NORMAL.value
        await plugin_new.system_disable()
        assert await BackgroundTaskManager.unregister_group(group2) is True
        await plugin_new.on_disable()
    finally:
        plugin_new._cleanup_runtime()
        await BackgroundTaskManager.unregister_group(group2)
        config_manager.unregister_root(reloaded_cfg)
        config_manager.unregister_root(tools)


@pytest.mark.asyncio
async def test_enable_failure_cleans_up_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """复现宿主先 on_enable 再 system_enable 失败时的回滚路径：必须清理定时器与活动标志。"""
    ToolPluginRuntime = _import_tool_runtime(tmp_path, monkeypatch)

    tools = ConfigCollection.build(ToolEntry, file=tmp_path / "plugin_tools.yaml")
    await tools.activate()
    fake_config = SimpleNamespace(ToolConfig=tools)
    other_owner = uuid4()
    fake_plugin_mgr = SimpleNamespace(
        tool_types={
            other_owner: SimpleNamespace(
                key="periodic_event_reminder", tool_class=ToolEntry
            )
        }
    )
    monkeypatch.setattr(app_core, "Config", fake_config, raising=False)
    monkeypatch.setattr(app_core, "Plugin", fake_plugin_mgr, raising=False)

    cfg_file = tmp_path / "periodic_event_reminder.yaml"
    config = PeriodicEventConfig.build(file=cfg_file)
    await config.activate()
    config.Settings.NotifyTime = datetime(2000, 1, 1, 0, 0, tzinfo=UTC8)
    await config.commit()

    record = PluginRecord.build(info={"plugin_name": "periodic_event_reminder"})
    group = BackgroundTaskManager.register_group(
        f"test:per-tool-fail:{uuid4()}", max_running=2, max_retained=4
    )
    plugin = PeriodicEventReminderPlugin(config=config, record=record)
    plugin.bind_runtime(ToolPluginRuntime(plugin))
    plugin.bind_background_tasks(group)

    try:
        await plugin.on_enable()
        assert plugin._active is True
        assert plugin._timer is not None

        with pytest.raises(ValueError, match="重复"):
            await plugin.system_enable()

        config_manager.unregister_root(config)
        await BackgroundTaskManager.unregister_group(group)
        err = ValueError("工具类型键或配置类名重复")
        await plugin.system_rollback(PluginState.ENABLING, LifecycleContext.NORMAL, err)
        await plugin.on_fail_cleanup(PluginState.ENABLING, LifecycleContext.NORMAL, err)

        assert plugin._active is False
        assert plugin._timer is None

        await asyncio.sleep(0.05)
        assert plugin._timer is None
    finally:
        plugin._cleanup_runtime()
        await BackgroundTaskManager.unregister_group(group)
        config_manager.unregister_root(config)
        config_manager.unregister_root(tools)
