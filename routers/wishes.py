"""心愿单入口：查看猫娘写下的心愿，随机递一条给她。

猫娘自己写心愿走 `@llm_tool`（action=write_wish）；对话里出现「完成词 + 心愿
关键词」时插件在后台静默打钩，不调模型。这里的入口只负责浏览页读取与推送。
"""

from __future__ import annotations

from plugin.sdk.plugin import Err, Ok, SdkError, plugin_entry, tr
from plugin.sdk.shared.core.router import PluginRouter

from ..chronicle import wishes as wishes_mod


class WishesRouter(PluginRouter):
    """心愿单：她想要和主人一起完成的大事。"""

    def __init__(self):
        super().__init__(name="wishes")

    @plugin_entry(
        id="wish_list",
        name=tr("entries.wishList.name", default="看看心愿单"),
        description=tr(
            "entries.wishList.description",
            default="列出猫娘写下的心愿：还没实现的在前，已经实现的打钩保留、不删除。",
        ),
        input_schema={"type": "object", "properties": {}},
        llm_result_fields=["open_count", "achieved_count", "count", "items"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_wish_list(self, **_):
        plugin = self.main_plugin
        if plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        items = wishes_mod.list_items(plugin.store)
        open_count = sum(1 for item in items if not item["achieved"])
        return Ok(
            {
                "count": len(items),
                "open_count": open_count,
                "achieved_count": len(items) - open_count,
                "items": items,
            }
        )

    @plugin_entry(
        id="wish_nudge",
        name=tr("entries.wishNudge.name", default="递一条心愿给猫娘"),
        description=tr(
            "entries.wishNudge.description",
            default=(
                "从她还没实现的心愿里随机挑一条，用叙白的口吻递给她，并告诉她还剩几条；"
                "再点一次会自动换一条。"
            ),
        ),
        input_schema={"type": "object", "properties": {}},
        llm_result_fields=["picked", "text", "open_count", "pushed"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_wish_nudge(self, **_):
        plugin = self.main_plugin
        if plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        item, total = wishes_mod.pick_nudge(plugin.store)
        if item is None:
            message = "她还没写下心愿呢，等她想好了让她自己写吧。"
        else:
            message = (
                f"她还有 {total} 条心愿没实现，今天翻到的是「{item['text']}」——"
                "要不要问问她？想换一条就跟我说「换一条心愿」。"
            )
        pushed = plugin._xubai_say(message, level="speak", kind="wish")
        return Ok(
            {
                "picked": bool(item),
                "text": str(item["text"]) if item else "",
                "open_count": total,
                "pushed": pushed,
                "message": message,
            }
        )

    @plugin_entry(
        id="wish_add",
        name=tr("entries.wishAdd.name", default="添加一条心愿"),
        description=tr(
            "entries.wishAdd.description",
            default=(
                "主人直接往心愿单里写一条；不受每天一条和日常小事限制，"
                "但仍会查重、限字数、受未达成上限约束。"
            ),
        ),
        input_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "心愿内容（4–40 字）"}
            },
            "required": ["text"],
        },
        llm_result_fields=["item", "open_count"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_wish_add(self, text: str = "", **_):
        plugin = self.main_plugin
        if plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        item, error = wishes_mod.write(plugin.store, text, author="master")
        if item is None:
            return Err(SdkError(wishes_mod.write_error_text(error)))
        open_count, _ = wishes_mod.counts(plugin.store)
        return Ok({"item": item, "open_count": open_count})

    @plugin_entry(
        id="wish_edit",
        name=tr("entries.wishEdit.name", default="修改一条心愿"),
        description=tr(
            "entries.wishEdit.description",
            default="主人修改一条心愿的文字，达成状态与达成日期保持不变。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "wish_id": {"type": "string", "description": "心愿 id（从 wish_list 取）"},
                "text": {"type": "string", "description": "新的心愿内容（4–40 字）"},
            },
            "required": ["wish_id", "text"],
        },
        llm_result_fields=["item", "open_count"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_wish_edit(self, wish_id: str = "", text: str = "", **_):
        plugin = self.main_plugin
        if plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        item, error = wishes_mod.edit(plugin.store, wish_id, text)
        if item is None:
            return Err(SdkError(wishes_mod.edit_error_text(error)))
        open_count, _ = wishes_mod.counts(plugin.store)
        return Ok({"item": item, "open_count": open_count})
