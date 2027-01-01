"""「女儿」小实验的浏览页入口：资料卡/记忆、五维记忆整理、手动离场。

女儿是可选模块：删除本文件、``chronicle/daughter.py``、``chronicle/daughter_memory.py``
与 ``data/daughter/`` 即可整段摘除，不影响插件其余功能。
"""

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

    @plugin_entry(
        id="daughter_memory_list",
        name=tr("entries.daughterMemoryList.name", default="读取女儿五维记忆"),
        description=tr(
            "entries.daughterMemoryList.description",
            default="返回女儿的事实、反思、人格与最近台词四层记忆，以及「一键整理」的进度。",
        ),
        llm_result_fields=["enabled", "facts", "reflections", "persona", "counts", "job"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_daughter_memory_list(self, **_):
        plugin = self.main_plugin
        payload = await asyncio.to_thread(plugin.daughter_memory_payload)
        return Ok(payload)

    @plugin_entry(
        id="daughter_memory_tidy",
        name=tr("entries.daughterMemoryTidy.name", default="整理女儿记忆"),
        description=tr(
            "entries.daughterMemoryTidy.description",
            default="后台把最近对话整理成事实与反思，并按规则晋升人格记忆；整个过程只在这一次点击时调用模型。",
        ),
        input_schema={"type": "object", "properties": {}},
        llm_result_fields=["started", "reason", "job"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_daughter_memory_tidy(self, **_):
        plugin = self.main_plugin
        plugin._allow_manual_llm()
        payload = await asyncio.to_thread(plugin.daughter_memory_tidy_start)
        return Ok(payload)

    @plugin_entry(
        id="daughter_memory_delete",
        name=tr("entries.daughterMemoryDelete.name", default="删除女儿的一条记忆"),
        description=tr(
            "entries.daughterMemoryDelete.description",
            default="删掉一条模型整理出的事实、反思或人格条目；手写记忆请在记忆框里改。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "layer": {
                    "type": "string",
                    "enum": ["facts", "reflections", "persona"],
                    "description": tr("fields.daughterMemoryLayer", default="要删哪一层"),
                },
                "entry_id": {
                    "type": "string",
                    "description": tr("fields.daughterMemoryId", default="条目的 id"),
                },
            },
            "required": ["layer", "entry_id"],
        },
        llm_result_fields=["enabled", "facts", "reflections", "persona", "counts"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_daughter_memory_delete(self, layer: str = "", entry_id: str = "", **_):
        plugin = self.main_plugin
        try:
            payload = await asyncio.to_thread(plugin.daughter_memory_delete, layer, entry_id)
        except Exception as exc:  # noqa: BLE001 - 删除失败把原因带回页面
            return Err(SdkError(str(exc) or "删除失败"))
        return Ok(payload)
