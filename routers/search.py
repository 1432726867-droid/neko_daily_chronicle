"""对话原文的检索、按序号取原文、按天读取与手动补记。"""

from __future__ import annotations

import asyncio
import random
import threading
import time
from pathlib import Path

from plugin.sdk.plugin import Err, Ok, SdkError, plugin_entry, tr, ui
from plugin.sdk.shared.core.router import PluginRouter

from .. import _parse_turn_index
from ..chronicle import memo as memo_mod
from ..chronicle import memories as memories_mod
from ..chronicle import reader as reader_mod
from ..chronicle import semantic as semantic_mod
from ..chronicle import voice as voice_mod
from ..chronicle.models import ROLE_USER, Turn, local_day_key

#: 叙白翻不到记录时的呆萌回答，随机挑一条，避免宿主弹「任务执行失败」。
NOT_FOUND_REPLIES = voice_mod.EMPTY_LINES


class SearchRouter(PluginRouter):
    """对话原文的检索、按序号取原文、按天读取与手动补记。"""

    def __init__(self):
        super().__init__(name="search")

    @plugin_entry(
        id="recent",
        name=tr("entries.recent.name", default="最近的对话记录"),
        description=tr(
            "entries.recent.description",
            default="返回最近的几条对话原文，带当天序号、时间与说话人。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "count": {
                    "type": "integer",
                    "description": tr("fields.count", default="要几条（默认 10）"),
                    "default": 10,
                },
                "date": {
                    "type": "string",
                    "description": tr("fields.date", default="日期（YYYY-MM-DD，留空为今天）"),
                },
            },
        },
        llm_result_fields=["date", "items", "total"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_recent(self, count: int = 10, date: str = "", **_):
        if self.main_plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        wanted = self.main_plugin._normalize_day(date)
        day = wanted or local_day_key()
        if wanted:
            day = self.main_plugin._day_with_data(day)
        turns = self.main_plugin._turns_for(day)
        if not turns and not wanted:
            latest = self.main_plugin.store.list_raw_days()
            if latest:
                day = latest[-1]
                turns = self.main_plugin._turns_for(day)
        size = max(1, min(int(count or 10), 200))
        total = len(turns)
        rows = reader_mod.day_rows(
            turns,
            master_name=self.main_plugin.cfg.master_name,
            catgirl_name=self.main_plugin.cfg.catgirl_name,
            start=max(1, total - size + 1),
            count=size,
        )
        return Ok({"date": day, "count": len(rows), "total": total, "items": rows})

    # 故意不加 @plugin_entry：这个方法只给猫娘工具和内部直出用。
    # 暴露成插件入口后，宿主后台代理会扫到并再调一次，然后必发「任务已完成」通知，
    # 把猫娘叫起来多回一句；摘掉入口后后台代理就看不到、也不会再触发通知。
    async def entry_get_turn(self, index: int = 0, date: str = "", **_):
        if self.main_plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        day = self.main_plugin._normalize_day(date) or self.main_plugin._panel_day or local_day_key()
        day = self.main_plugin._day_with_data(day)
        turns = self.main_plugin._turns_for(day)
        # 兼容"13""第十三""第13条""最后一条""倒数第二条"
        wanted = _parse_turn_index(index, len(turns)) or 0
        found = reader_mod.find_turn(turns, wanted)
        if found is None:
            # 找不到不算失败：叙白用呆萌口吻回一句，宿主不会弹「任务执行失败」。
            return Ok(
                {
                    "date": day,
                    "index": wanted,
                    "total": len(turns),
                    "found": False,
                    "spoken": random.choice(NOT_FOUND_REPLIES),
                    "note": f"{day} 这一天共 {len(turns)} 条记录",
                }
            )
        position, turn = found
        # 本轮叙白已经可见地回答过这一条：入口（宿主后台代理）再来取只回短句，
        # 不再把原文送第二遍，避免同一答案在上下文和聊天里重复。
        # 后台代理的 _ctx 里带 latest_user_request，用请求原文比对，轮次号被别的消息顶掉也能拦住。
        ctx = _.get("_ctx") if isinstance(_, dict) else None
        request = ""
        if isinstance(ctx, dict):
            request = str(ctx.get("latest_user_request") or "")
        from_tool = bool(_.get("_from_tool")) if isinstance(_, dict) else False
        if not from_tool and self.main_plugin._spirit_answer_for(f"turn:{day}:{position}", request=request):
            # 本轮叙白已经可见地回答过这一条：入口（宿主后台代理）再来取只回短句，
            # 不再把原文送第二遍，避免同一答案在上下文和聊天里重复。
            # 后台代理的 _ctx 里带 latest_user_request，用请求原文比对，轮次号被别的消息顶掉也能拦住。
            return Ok(
                {
                    "date": day,
                    "index": position,
                    "total": len(turns),
                    "found": True,
                    "already_given": True,
                    "spoken": "叙白这一轮已经回答过这一条了，直接接话就行。",
                }
            )
        # 猫娘本轮已经用工具拿到过这条（L0 因此没开口）：后台代理再来取也只回短句。
        # 猫娘自己的工具调用（_from_tool）不走这里，由 tool_get_turn 自己判重。
        if not from_tool and self.main_plugin._l1_was_delivered(f"turn:{day}:{position}"):
            return Ok(
                {
                    "date": day,
                    "index": position,
                    "total": len(turns),
                    "found": True,
                    "already_given": True,
                    "spoken": "这一轮已经给过了，直接接话就行。",
                }
            )
        row = reader_mod.turn_row(
            position,
            turn,
            master_name=self.main_plugin.cfg.master_name,
            catgirl_name=self.main_plugin.cfg.catgirl_name,
            text_limit=reader_mod.SINGLE_TEXT_LIMIT,
        )
        row["total"] = len(turns)
        row["found"] = True
        # 念原文的口吻：哥哥说的 → 「哥哥说过…」；猫娘自己说的 → 「你说过…」。
        row["spoken"] = voice_mod.spoken(
            row.get("text") or "",
            from_master=turn.role == ROLE_USER,
            master_name=self.main_plugin.cfg.master_name,
        )
        return Ok(row)

    @plugin_entry(
        id="read_day",
        name=tr("entries.readDay.name", default="读取某天的对话记录"),
        description=tr(
            "entries.readDay.description",
            default="按序号区间读取某一天的对话原文（默认从第 1 条开始，最多 50 条）。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": tr("fields.date", default="日期（YYYY-MM-DD，留空为今天）"),
                },
                "start": {
                    "type": "integer",
                    "description": tr("fields.start", default="从第几条开始（默认 1）"),
                    "default": 1,
                },
                "count": {
                    "type": "integer",
                    "description": tr("fields.count", default="要几条（默认 50）"),
                    "default": 50,
                },
            },
        },
        llm_result_fields=["date", "items", "total", "start"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_read_day(self, date: str = "", start: int = 1, count: int = 50, **_):
        if self.main_plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        day = self.main_plugin._normalize_day(date) or self.main_plugin._panel_day or local_day_key()
        day = self.main_plugin._day_with_data(day)
        turns = self.main_plugin._turns_for(day)
        rows = reader_mod.day_rows(
            turns,
            master_name=self.main_plugin.cfg.master_name,
            catgirl_name=self.main_plugin.cfg.catgirl_name,
            start=int(start or 1),
            count=max(1, min(int(count or 50), 200)),
        )
        return Ok(
            {
                "date": day,
                "start": int(start or 1),
                "count": len(rows),
                "total": len(turns),
                "items": rows,
            }
        )

    @ui.action(
        label=tr("actions.searchChat.label", default="检索对话原文"),
        tone="primary",
        group="chronicle",
        order=50,
        refresh_context=False,
    )
    @plugin_entry(
        id="search_chat",
        name=tr("entries.searchChat.name", default="检索对话原文"),
        description=tr(
            "entries.searchChat.description",
            default="在对话原文里搜索关键词，返回命中的日期、序号、时间与片段。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": tr("fields.query", default="要查找的文字")},
                "limit": {
                    "type": "integer",
                    "description": tr("fields.searchLimit", default="最多返回几条（0 = 用插件配置）"),
                    "default": 0,
                },
                "days": {
                    "type": "integer",
                    "description": tr("fields.days", default="往回查几天（0 = 用插件配置）"),
                    "default": 0,
                },
            },
            "required": ["query"],
        },
        llm_result_fields=["query", "count", "days_searched", "impressions", "results"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_search_chat(
        self,
        query: str = "",
        limit: int = 0,
        days: int = 0,
        per_day: int = 0,
        skip_meta: bool = False,
        **_,
    ):
        if self.main_plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        text = str(query or "").strip()
        if not text:
            return Err(SdkError("query 不能为空"))
        # 缺省时用配置里的检索默认值（任务2：可自由配置）
        size = max(1, min(int(limit or self.main_plugin.cfg.search_default_limit), 200))
        day_span = max(1, min(int(days or self.main_plugin.cfg.search_default_days), 3650))
        # 抽稀：给猫娘的检索每天最多留几条（0 = 不抽稀，浏览页要看到全部命中）
        per_day_cap = max(0, min(int(per_day or 0), 10))
        payload = await asyncio.to_thread(
            self.main_plugin._search_chat_payload,
            text,
            size,
            day_span,
            per_day_cap,
            bool(skip_meta),
        )
        return Ok(payload)

    @plugin_entry(
        id="search",
        name=tr("entries.search.name", default="检索章节与日记"),
        description=tr(
            "entries.search.description",
            default="在已生成的章节和日记里做全文检索，返回命中的日期与片段。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": tr("fields.query", default="要查找的文字")},
                "limit": {"type": "integer", "default": 10},
            },
            "required": ["query"],
        },
        llm_result_fields=["results", "count"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_search(self, query: str = "", limit: int = 10, **_):
        if self.main_plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        if not str(query).strip():
            return Err(SdkError("query 不能为空"))
        results = await asyncio.to_thread(self.main_plugin.store.search, str(query), limit=int(limit))
        return Ok({"count": len(results), "results": results})

    @plugin_entry(
        id="capture",
        name=tr("entries.capture.name", default="手动补记一句话"),
        description=tr(
            "entries.capture.description",
            default="手动往当天记录里补一句话（用于测试或记下不在聊天里的内容）。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": tr("fields.text", default="要记下的内容")},
                "role": {
                    "type": "string",
                    "enum": ["user", "assistant", "system"],
                    "default": "user",
                },
                "speaker": {"type": "string", "description": tr("fields.speaker", default="说话人显示名")},
            },
            "required": ["text"],
        },
        llm_result_fields=["added", "day"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_capture(self, text: str = "", role: str = "user", speaker: str = "", **_):
        content = str(text or "").strip()
        if not content:
            return Err(SdkError("text 不能为空"))
        turn = Turn(ts=time.time(), text=content, role=str(role or "user"), speaker=speaker, source="manual")
        added = self.main_plugin._ingest([turn])
        return Ok({"added": sum(added.values()), "day": turn.day})

    @plugin_entry(
        id="inspect_capture",
        name=tr("entries.inspectCapture.name", default="查看采集来源"),
        description=tr(
            "entries.inspectCapture.description",
            default="排障用：显示消息总线返回的记录字段名与角色识别结果，不写入任何记录。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "sample": {
                    "type": "integer",
                    "description": tr("fields.sample", default="取样条数（1-5）"),
                    "default": 2,
                }
            },
        },
        llm_result_fields=["available", "memory_keys", "conversation_keys", "detected", "errors"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_inspect_capture(self, sample: int = 2, **_):
        if self.main_plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        return Ok(await self.main_plugin._probe_bus(sample=int(sample or 2)))

    # ── 语义检索 · basic-memory 旁挂（只给浏览页用，不进猫娘工具）────────
    #
    # 平时什么都不跑：只在浏览页点「同步索引」/发起语义检索时才起一次 bm 子进程。

    def _semantic_plan(self) -> dict:
        cfg = self.main_plugin.cfg
        cli = semantic_mod.which_cli(getattr(cfg, "semantic_cli", ""))
        vault = semantic_mod.resolve_vault(getattr(cfg, "semantic_vault", ""))
        project = semantic_mod.resolve_project(getattr(cfg, "semantic_project", ""))
        return {
            "enabled": bool(getattr(cfg, "semantic_enabled", False)),
            "cli": cli,
            "vault": vault,
            "project": project,
        }

    def _semantic_note_count(self, vault: str) -> int:
        total = 0
        for folder, _, _ in semantic_mod.NOTE_KINDS.values():
            base = Path(vault) / semantic_mod.VAULT_SUBDIR / folder
            if not base.is_dir():
                continue
            try:
                total += sum(1 for _ in base.glob("*.md"))
            except OSError:
                continue
        return total

    @plugin_entry(
        id="semantic_status",
        name=tr("entries.semanticStatus.name", default="语义检索状态"),
        description=tr(
            "entries.semanticStatus.description",
            default="看看 basic-memory 是否可用、库里有多少篇笔记、正在不在建索引。",
        ),
        input_schema={"type": "object", "properties": {}},
        llm_result_fields=["enabled", "available", "notes", "indexing", "reason"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_semantic_status(self, **_):
        plan = self._semantic_plan()
        job = getattr(self.main_plugin, "_semantic_job", None) or {}
        notes = await asyncio.to_thread(self._semantic_note_count, plan["vault"]) if plan["vault"] else 0
        reason = ""
        if not plan["enabled"]:
            reason = "disabled"
        elif not plan["cli"]:
            reason = "cli_not_found"
        elif not plan["vault"]:
            reason = "vault_not_found"
        return Ok(
            {
                "enabled": plan["enabled"],
                "available": not reason,
                "reason": reason,
                "cli": plan["cli"],
                "vault": plan["vault"],
                "project": plan["project"],
                "notes": notes,
                "semantic_index_enabled": semantic_mod.semantic_enabled_in_bm(),
                "indexing": bool(job.get("running")),
                "last": job.get("result") or {},
            }
        )

    @plugin_entry(
        id="semantic_sync",
        name=tr("entries.semanticSync.name", default="同步语义索引"),
        description=tr(
            "entries.semanticSync.description",
            default="把章节/日记/备忘录/猫娘日记（不含私密）导出到 basic-memory，并重建检索索引。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "full": {
                    "type": "boolean",
                    "description": tr("fields.full", default="true = 连向量一起全部重建（更慢）"),
                    "default": False,
                }
            },
        },
        llm_result_fields=["started", "reason", "vault", "indexing"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_semantic_sync(self, full: bool = False, **_):
        plan = self._semantic_plan()
        if not plan["enabled"]:
            return Ok({"started": False, "reason": "disabled"})
        if not plan["cli"]:
            return Ok({"started": False, "reason": "cli_not_found"})
        if not plan["vault"]:
            return Ok({"started": False, "reason": "vault_not_found"})
        job = getattr(self.main_plugin, "_semantic_job", None) or {}
        if job.get("running"):
            return Ok({"started": False, "reason": "already_running", "indexing": True})
        self.main_plugin._semantic_job = {
            "running": True,
            "started": time.time(),
            "result": {},
        }
        threading.Thread(
            target=self._semantic_sync_worker, args=(plan, bool(full)), daemon=True
        ).start()
        return Ok(
            {
                "started": True,
                "vault": plan["vault"],
                "project": plan["project"],
                "indexing": True,
            }
        )

    def _semantic_sync_worker(self, plan: dict, full: bool) -> None:
        """导出 + 重建索引。整段在后台线程里跑，浏览页轮询 status 就行。"""

        state: dict = {"running": True, "started": time.time(), "result": {}}
        plugin = self.main_plugin
        try:
            store = plugin.store
            if store is None:
                state["result"] = {"ok": False, "error": "插件尚未初始化完成"}
                return
            days = sorted(set(store.list_raw_days()) | set(store.list_cat_diary_days()))

            def read_body(kind: str, day: str) -> str:
                if kind == "chapter":
                    # 语义导出只在内存里现排章节，不为它多写一份文件
                    return plugin._chapter_text(day, write=False)
                if kind == "diary":
                    return store.read_diary(day) or ""
                if kind == "memo":
                    return memo_mod.read(store, day) or ""
                if kind == "cat_diary":
                    # 私密条目一律不导出（过滤口径仍在 store 层）
                    return store.cat_diary_markdown(day, include_private=False) or ""
                return ""

            notes = semantic_mod.collect_notes(days, read_body)
            counts = semantic_mod.export_notes(notes, plan["vault"])
            # 记忆卡单独导出：一张卡一篇，草稿/归档/私密卡不出去
            card_counts = {"written": 0, "unchanged": 0}
            try:
                cards = memories_mod.exportable(
                    memories_mod.load(memories_mod.path_for(plugin.data_root))["cards"]
                )
                card_counts = semantic_mod.export_cards(cards, plan["vault"])
            except Exception as exc:  # noqa: BLE001 - 卡片导出失败不影响正文同步
                self.main_plugin.logger.warning("导出记忆卡失败：{}", exc)
            index = semantic_mod.run_reindex(
                plan["cli"],
                plan["project"],
                timeout=float(getattr(plugin.cfg, "semantic_sync_timeout", 900)),
                full=full,
            )
            state["result"] = {
                "ok": bool(index.get("ok")),
                "days": len(days),
                "notes": len(notes),
                "written": counts.get("written", 0),
                "unchanged": counts.get("unchanged", 0),
                "cards": card_counts,
                "reindex": index,
                "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
        except Exception as exc:  # noqa: BLE001 - 后台线程不能把异常丢出去
            state["result"] = {"ok": False, "error": str(exc)}
        finally:
            state["running"] = False
            plugin._semantic_job = state

    @plugin_entry(
        id="semantic_search",
        name=tr("entries.semanticSearch.name", default="语义检索"),
        description=tr(
            "entries.semanticSearch.description",
            default="按意思在章节/日记里找（不要求出现原字），结果来自 basic-memory 的向量检索。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": tr("fields.query", default="要找的内容")},
                "mode": {
                    "type": "string",
                    "enum": ["hybrid", "vector", "keyword"],
                    "description": tr("fields.mode", default="混合/纯向量/纯关键词，留空用配置"),
                },
                "limit": {
                    "type": "integer",
                    "description": tr("fields.searchLimit", default="最多返回几条（0 = 用插件配置）"),
                    "default": 0,
                },
            },
            "required": ["query"],
        },
        llm_result_fields=["query", "count", "reason", "results"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_semantic_search(self, query: str = "", mode: str = "", limit: int = 0, **_):
        text = str(query or "").strip()
        if not text:
            return Err(SdkError("query 不能为空"))
        plan = self._semantic_plan()
        if not plan["enabled"]:
            return Ok({"available": False, "reason": "disabled", "count": 0, "results": []})
        cfg = self.main_plugin.cfg
        payload = await asyncio.to_thread(
            semantic_mod.search,
            text,
            cli=plan["cli"],
            project=plan["project"],
            mode=str(mode or getattr(cfg, "semantic_mode", "hybrid") or "hybrid"),
            page_size=int(limit or getattr(cfg, "semantic_page_size", 20)),
            timeout=float(getattr(cfg, "semantic_timeout", 45)),
            snippet_limit=int(getattr(cfg, "semantic_snippet_limit", 160)),
        )
        payload["enabled"] = True
        payload.setdefault("count", len(payload.get("results") or []))
        return Ok(payload)
