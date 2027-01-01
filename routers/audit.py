"""工具调用审计：给浏览页弹窗读最近一次工具/入口调用记录。

记录由主插件 `_record_tool_call` 写入 ``tool_calls/<日期>.jsonl``，
这里只做只读汇总，不参与任何业务写入。
"""

from __future__ import annotations

import json
import time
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

    @plugin_entry(
        id="llm_usage",
        name=tr("entries.llmUsage.name", default="模型用量"),
        description=tr(
            "entries.llmUsage.description",
            default="看最近的调用次数、token 消耗、缓存命中与按单价估算的花费。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": tr(
                        "fields.llmUsageDays", default="统计最近多少天（默认 30）"
                    ),
                },
            },
        },
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_llm_usage(self, days: int = 30, **_):
        plugin = self.main_plugin
        if plugin.store is None or plugin.data_root is None:
            return Err(SdkError("插件尚未初始化完成"))
        try:
            span = max(1, min(int(days or 30), 365))
        except (TypeError, ValueError):
            span = 30
        path = Path(plugin.data_root) / "llm_calls.jsonl"
        rows: list[dict] = []
        if path.exists():
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError as exc:
                return Err(SdkError(f"读取模型用量失败：{exc}"))
            cutoff = time.time() - span * 86400
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if float(item.get("ts") or 0) < cutoff:
                    continue
                rows.append(item)

        def bucket() -> dict:
            return {
                "calls": 0,
                "failed": 0,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "cache_miss_tokens": 0,
                "completion_tokens": 0,
                "ms": 0,
                "cost_cny": 0.0,
            }

        def add(target: dict, item: dict) -> None:
            prompt = int(item.get("prompt_tokens") or 0)
            cached = int(item.get("cached_tokens") or 0)
            miss = item.get("cache_miss_tokens")
            miss = max(0, prompt - cached) if miss is None else int(miss or 0)
            completion = int(item.get("completion_tokens") or 0)
            cost = item.get("cost_cny")
            if cost is None:
                cost = plugin._llm_cost_cny(cached, miss, completion)
            target["calls"] += 1
            if not item.get("ok", True):
                target["failed"] += 1
            target["prompt_tokens"] += prompt
            target["cached_tokens"] += cached
            target["cache_miss_tokens"] += miss
            target["completion_tokens"] += completion
            target["ms"] += int(item.get("ms") or 0)
            target["cost_cny"] += float(cost or 0)

        totals = bucket()
        by_day: dict[str, dict] = {}
        by_task: dict[str, dict] = {}
        for item in rows:
            add(totals, item)
            day_key = str(item.get("day") or "")
            if day_key:
                add(by_day.setdefault(day_key, bucket()), item)
            task_key = str(item.get("task") or "")
            if task_key:
                add(by_task.setdefault(task_key, bucket()), item)

        def finish(target: dict) -> dict:
            target["cost_cny"] = round(target["cost_cny"], 4)
            target["ms_avg"] = int(target["ms"] / target["calls"]) if target["calls"] else 0
            return target

        finish(totals)
        days_out = [
            {"day": key, **finish(value)}
            for key, value in sorted(by_day.items(), reverse=True)
        ]
        tasks_out = sorted(
            ({"task": key, **finish(value)} for key, value in by_task.items()),
            key=lambda row: row["cost_cny"],
            reverse=True,
        )
        hit_price, miss_price, out_price = plugin._llm_price()
        recent = []
        for item in rows[-20:][::-1]:
            recent.append(
                {
                    "ts": item.get("ts"),
                    "time": time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(float(item.get("ts") or 0))
                    ),
                    "day": item.get("day") or "",
                    "target_day": item.get("target_day") or "",
                    "task": item.get("task") or "",
                    "prompt_tokens": item.get("prompt_tokens") or 0,
                    "cached_tokens": item.get("cached_tokens") or 0,
                    "completion_tokens": item.get("completion_tokens") or 0,
                    "ms": int(item.get("ms") or 0),
                    "ok": bool(item.get("ok", True)),
                    "cost_cny": round(
                        float(
                            item.get("cost_cny")
                            if item.get("cost_cny") is not None
                            else plugin._llm_cost_cny(
                                int(item.get("cached_tokens") or 0),
                                max(
                                    0,
                                    int(item.get("prompt_tokens") or 0)
                                    - int(item.get("cached_tokens") or 0),
                                ),
                                int(item.get("completion_tokens") or 0),
                            )
                        ),
                        6,
                    ),
                }
            )
        return Ok(
            {
                "days": span,
                "currency": "CNY",
                "prices": {
                    "cache_hit": hit_price,
                    "cache_miss": miss_price,
                    "output": out_price,
                },
                "totals": totals,
                "by_day": days_out,
                "by_task": tasks_out,
                "recent": recent,
            }
        )
