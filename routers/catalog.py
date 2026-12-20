"""拾光（对话目录）窗口的跨插件入口。"""

from __future__ import annotations

from plugin.sdk.plugin import Err, Ok, SdkError, plugin_entry
from plugin.sdk.shared.core.router import PluginRouter


class CatalogRouter(PluginRouter):
    """把「打开拾光窗口」暴露成可跨插件调用的入口。

    原先只有 ``tool_catalog_open``（LLM 工具）和 ``#拾光`` 聊天命令两条路，
    别的插件没有入口可用；这里补一个 ``plugin_entry``，让桌面时钟之类的
    插件可以 ``call_entry("neko_daily_chronicle:catalog_open", {})``。
    """

    def __init__(self):
        super().__init__(name="catalog")

    @plugin_entry(
        id="catalog_open",
        name="打开拾光窗口",
        description="打开「拾光 · 对话目录」窗口；供桌面时钟等其他插件跨插件调用。",
        input_schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "预填的检索词，可留空",
                },
            },
        },
        llm_result_fields=["opened", "query", "reason"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_catalog_open(self, query: str = "", **_):
        plugin = self.main_plugin
        try:
            payload = await plugin.tool_catalog_open(query=str(query or ""))
        except Exception as exc:  # noqa: BLE001 - 跨插件调用不向外抛异常
            return Err(SdkError(f"拾光窗口启动失败：{exc}"))
        if isinstance(payload, dict) and payload.get("opened"):
            return Ok(payload)
        reason = ""
        if isinstance(payload, dict):
            reason = str(payload.get("reason") or "")
        return Err(SdkError(reason or "catalog_failed"))
