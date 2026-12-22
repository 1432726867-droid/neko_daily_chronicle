"""「女儿」小实验的浏览页入口：读取/保存资料卡与记忆、手动让她离场。"""

from __future__ import annotations

import asyncio

from plugin.sdk.plugin import Err, Ok, SdkError, plugin_entry, tr
from plugin.sdk.shared.core.router import PluginRouter


class DaughterRouter(PluginRouter):
    """浏览页「女儿」页面用的入口（只给页面按钮调用，不进 Agent 路由）。"""

    def __init__(self):
        super().__init__(name="daughter")

    @plugin_entry(
        id="daughter_page",
        name=tr("entries.daughterPage.name", default="读取女儿页面"),
        description=tr(
            "entries.daughterPage.description",
            default="返回女儿小实验的开关、资料卡、记忆与运行状态，供浏览页「女儿」页面使用。",
        ),
        llm_result_fields=["enabled", "card", "state"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_daughter_page(self, **_):
        plugin = self.main_plugin
        return Ok(plugin.daughter_page_payload())

    @plugin_entry(
        id="daughter_save",
        name=tr("entries.daughterSave.name", default="保存女儿资料卡与记忆"),
        description=tr(
            "entries.daughterSave.description",
            default="保存浏览页「女儿」页面里改过的人设卡与记忆，下一句立刻生效。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": tr("fields.daughterName", default="女儿的名字"),
                },
                "persona": {
                    "type": "string",
                    "description": tr("fields.daughterPersona", default="人设正文"),
                },
                "start_words": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": tr("fields.daughterStartWords", default="启动词（最多 3 个）"),
                },
                "exit_words": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": tr("fields.daughterExitWords", default="退出词（最多 3 个）"),
                },
                "leave_fallback": {
                    "type": "string",
                    "description": tr("fields.daughterLeaveFallback", default="模型不可用时的离场兜底话"),
                },
                "max_chars": {
                    "type": "integer",
                    "description": tr("fields.daughterMaxChars", default="单句台词字数上限"),
                },
                "recent_turns": {
                    "type": "integer",
                    "description": tr("fields.daughterRecentTurns", default="带给模型的最近对话条数"),
                },
                "memory_text": {
                    "type": "string",
                    "description": tr("fields.daughterMemoryText", default="记忆原文（一行一条）"),
                },
            },
            "required": ["name", "persona", "start_words", "exit_words"],
        },
        llm_result_fields=["enabled", "card", "state"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_daughter_save(self, **kwargs):
        plugin = self.main_plugin
        try:
            payload = await asyncio.to_thread(plugin.daughter_save_page, kwargs)
        except Exception as exc:  # noqa: BLE001 - 保存失败把原因带回页面
            return Err(SdkError(str(exc) or "保存失败"))
        return Ok(payload)

    @plugin_entry(
        id="daughter_exit",
        name=tr("entries.daughterExit.name", default="让女儿先离场"),
        description=tr(
            "entries.daughterExit.description",
            default="手动把女儿切回静默状态（不出声），方便测试或不想让她再插话时使用。",
        ),
        llm_result_fields=["enabled", "state"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_daughter_exit(self, **_):
        plugin = self.main_plugin
        return Ok(plugin.daughter_force_exit())