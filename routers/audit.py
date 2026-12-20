"""工具调用审计：给浏览页弹窗读最近一次工具/入口调用记录。

记录由主插件 `_record_tool_call` 写入 ``tool_calls/<日期>.jsonl``，
这里只做只读汇总，不参与任何业务写入。
"""

from __future__ import annotations

import json
from pathlib import Path

from plugin.sdk.plugin import Err, Ok, SdkError, plugin_entry, tr
from plugin.sdk.shared.core.router import PluginRouter

from ..chronicle.models import local_day_key


class AuditRouter(PluginRouter):
    """只读：把当天的工具调用记录交给浏览页。"""

    def __init__(self):
        super().__init__(name="audit")

    @plugin_entry(
        id="tool_calls",
        name=tr("entries.toolCalls.name", default="叙白的工作记录"),
        description=tr(
            "entries.toolCalls.description",
            default="叙白最近帮猫娘做了哪些事、是否成功、耗时多少。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": tr("fields.toolCallsDate", default="日期（默认今天）"),
                },
                "limit": {
                    "type": "integer",
                    "description": tr(
                        "fields.toolCallsLimit", default="最多返回多少条（默认 200）"
                    ),
                },
            },
        },
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_tool_calls(self, date: str = "", limit: int = 200, **_):
        plugin = self.main_plugin
        if plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        day = (
            plugin._normalize_day(date)
            if str(date or "").strip()
            else local_day_key()
        )
        if not day:
            return Err(SdkError("日期格式应为 YYYY-MM-DD，或今天/昨天"))
        try:
            count = max(1, min(int(limit or 200), 1000))
        except (TypeError, ValueError):
            count = 200
        path = Path(plugin.data_root) / "tool_calls" / f"{day}.jsonl"
        items: list[dict] = []
        if path.exists():
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError as exc:
                return Err(SdkError(f"读取工具记录失败：{exc}"))
            for line in lines[-count:]:
                line = line.strip()
                if not line:
                    continue
                try:
                    items.append(json.loads(line))
                except ValueError:
                    continue
            items.reverse()  # 最新的在前
        return Ok({"date": day, "count": len(items), "items": items})
