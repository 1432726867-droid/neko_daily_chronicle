"""记忆卡入口：只看本地 JSONL，不依赖 knowledge base。

四个入口：``cards_list`` / ``cards_save`` / ``cards_generate`` / ``cards_status``。
生成走后台线程，浏览页轮询状态；失败不弹窗，只在状态里留一行原因。
"""

from __future__ import annotations

import asyncio
import threading
import time

from plugin.sdk.plugin import Err, Ok, SdkError, plugin_entry, tr
from plugin.sdk.shared.core.router import PluginRouter

from ..chronicle import llm as llm_mod
from ..chronicle import memo as memo_mod
from ..chronicle import memories as mem_mod
from ..chronicle import tasks as tasks_mod

CARD_ATTEMPTS = 5  # 单日最多尝试 5 次；超时后重试，仍失败就跳过这一天
CARD_TIMEOUT = 60.0  # 后台线程不受入口超时约束；实测该端点常在 30~40s 返回

CARD_PROMPT = (
    "下面是 {day} 的备忘录。请输出三段内容，用【】标记分段，不要输出其他解释。\n"
    "第一段【备忘录】：原文整理，合并重复、去掉语气词，保留全部事实；\n"
    "第二段【章节标题】：一行、8~16 字，能看出那天最特别的事，不要用「整理」「总结」这类词；\n"
    "第三段【记忆卡】：最多 3 张，每张以「- 标题：」开头，后面跟这四行：\n"
    "  - 标题：4~20 字，要带区分信息（人、地点、物件，或「第一次」「最后一次」）；\n"
    "  - 时间：如「10 月 9 日上午」，只写备忘录里出现过的时间；\n"
    "  - 地点：只写备忘录里明确出现的地点，没有就整行留空，不要编造；\n"
    "  - 发生了什么：60~150 字，写清时间、地点、发生了什么、结果，不抒情、不加比喻；\n"
    "  - 标签：1~3 个短词，用顿号分隔。\n"
    "没有任何值得单独记住的事，就不输出【记忆卡】段。\n\n"
    "备忘录：\n{memo}"
)


class MemoriesRouter(PluginRouter):
    """记忆卡的浏览、编辑与生成。"""

    def _card_path(self):
        return mem_mod.path_for(self.main_plugin.data_root)

    def _load(self) -> dict:
        return mem_mod.load(self._card_path())

    @plugin_entry(
        id="cards_list",
        name=tr("entries.cardsList.name", default="记忆卡列表"),
        description=tr(
            "entries.cardsList.description",
            default="列出记忆卡；可按标题/别名搜索，或按来源、固定、归档筛选。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": tr("fields.query", default="标题或别名里的字")},
                "source": {"type": "string", "enum": ["", "chapter", "diary", "neko_diary", "manual"]},
                "pinned": {"type": "boolean", "default": False},
                "archived": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 300},
            },
        },
        llm_result_fields=["cards", "total", "counts"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_cards_list(
        self,
        query: str = "",
        source: str = "",
        pinned: bool = False,
        archived: bool = False,
        limit: int = 300,
        **_,
    ):
        data = await asyncio.to_thread(self._load)
        cards = data["cards"]
        counts = {
            "total": len([card for card in cards if not card.get("archived")]),
            "pinned": len([card for card in cards if card.get("pinned") and not card.get("archived")]),
            "archived": len([card for card in cards if card.get("archived")]),
            "draft": len([card for card in cards if card.get("status") == "draft"]),
            "by_source": {
                kind: len(
                    [
                        card
                        for card in cards
                        if not card.get("archived")
                        and str((card.get("source") or {}).get("kind") or "") == kind
                    ]
                )
                for kind in mem_mod.SOURCE_KINDS
            },
        }
        text = str(query or "").strip()
        if text:
            found = mem_mod.search(cards, text, limit=int(limit or 300))
            rows = list(found["title"]) + list(found["content"])
            return Ok({"cards": rows, "total": len(rows), "counts": counts, "query": text})
        rows = mem_mod.filter_cards(
            cards,
            source=str(source or ""),
            pinned=bool(pinned),
            archived=bool(archived),
            limit=int(limit or 300),
        )
        return Ok({"cards": rows, "total": len(rows), "counts": counts})

    @plugin_entry(
        id="cards_save",
        name=tr("entries.cardsSave.name", default="保存记忆卡"),
        description=tr(
            "entries.cardsSave.description",
            default="新建或修改一张记忆卡；标题重复会给出提示，但允许保存。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "card": {"type": "object", "description": tr("fields.card", default="卡片字段")},
                "force": {"type": "boolean", "default": False},
            },
            "required": ["card"],
        },
        llm_result_fields=["saved", "card", "similar"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_cards_save(self, card: dict | None = None, force: bool = False, **_):
        payload = dict(card or {})
        title = " ".join(str(payload.get("title") or "").split())
        summary = str(payload.get("summary") or "").strip()
        if not title:
            return Err(SdkError("标题不能为空"))
        if not summary:
            return Err(SdkError("「发生了什么」不能为空"))
        if len(title) > mem_mod.TITLE_MAX:
            return Err(SdkError(f"标题最多 {mem_mod.TITLE_MAX} 字"))
        if len(summary) > mem_mod.SUMMARY_MAX:
            return Err(SdkError(f"内容最多 {mem_mod.SUMMARY_MAX} 字"))
        path = self._card_path()
        data = await asyncio.to_thread(self._load)
        others = [item for item in data["cards"] if item["id"] != str(payload.get("id") or "")]
        similar = mem_mod.similar_title(others, title)
        if similar and not force:
            return Ok(
                {
                    "saved": False,
                    "similar": {"id": similar["id"], "title": similar["title"]},
                    "card": None,
                }
            )
        payload["title"] = title
        payload["summary"] = summary
        if not payload.get("date"):
            payload["date"] = time.strftime("%Y-%m-%d")
        if not payload.get("source"):
            payload["source"] = {"kind": "manual", "day": payload["date"], "private": False}
        if payload.get("pinned") is None:
            payload["pinned"] = False
        if payload.get("archived") is None:
            payload["archived"] = False
        saved = await asyncio.to_thread(mem_mod.save_card, path, payload)
        return Ok({"saved": True, "card": saved, "similar": None})

    # ── 生成 ────────────────────────────────────────────────────────

    @plugin_entry(
        id="cards_generate",
        name=tr("entries.cardsGenerate.name", default="生成记忆卡"),
        description=tr(
            "entries.cardsGenerate.description",
            default="用已有的备忘录生成记忆卡；后台线程执行，可随时离开页面。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "days": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": tr("fields.days", default="指定日期；留空 = 所有还没卡的日子"),
                },
                "limit": {"type": "integer", "default": 40},
                "max_cards": {
                    "type": "integer",
                    "default": 0,
                    "description": tr("fields.maxCards", default="本轮最多生成几张；0 = 用配置值（默认 5）"),
                },
                "force": {"type": "boolean", "default": False},
            },
        },
        llm_result_fields=["started", "reason", "days"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_cards_generate(
        self,
        days: list | None = None,
        limit: int = 40,
        max_cards: int = 0,
        force: bool = False,
        **_,
    ):
        if self.main_plugin.store is None:
            return Ok({"started": False, "reason": "not_ready"})
        job = getattr(self.main_plugin, "_cards_job", None) or {}
        if job.get("running"):
            return Ok({"started": False, "reason": "already_running", "running": True})
        try:
            self.main_plugin._refresh_llm()
        except Exception:  # noqa: BLE001 - 刷新失败就让生成阶段报 no_llm
            pass
        if getattr(self.main_plugin, "llm_endpoint", None) is None:
            return Ok({"started": False, "reason": "no_llm"})
        data = await asyncio.to_thread(self._load)
        covered = {str((card.get("source") or {}).get("day") or card.get("date")) for card in data["cards"]}
        store = self.main_plugin.store
        requested = [str(day) for day in (days or []) if str(day).strip()]
        candidates = requested or sorted(store.list_raw_days())
        if not force and not requested:
            candidates = [day for day in candidates if day not in covered]
        candidates = [day for day in candidates if (memo_mod.read(store, day) or "").strip()]
        candidates = candidates[: max(1, int(limit or 40))]
        if not candidates:
            return Ok({"started": False, "reason": "nothing_to_do", "days": []})
        # 本轮最多落库多少张：入口参数优先，0/缺省时用配置（默认 5 张）
        try:
            configured = int(getattr(self.main_plugin.cfg, "cards_run_limit", 5) or 5)
        except (TypeError, ValueError):
            configured = 5
        try:
            run_limit = int(max_cards or 0) or configured
        except (TypeError, ValueError):
            run_limit = configured
        run_limit = max(1, min(50, run_limit))
        self.main_plugin._cards_job = {
            "running": True,
            "stop": False,
            "started": time.time(),
            "total": len(candidates),
            "done": 0,
            "ok": 0,
            "failed": 0,
            "skipped": 0,
            "max_cards": run_limit,
            "created": 0,
            "log": [],
            "result": {},
        }
        threading.Thread(
            target=self._generate_worker,
            args=(candidates, bool(force), run_limit),
            daemon=True,
        ).start()
        return Ok(
            {
                "started": True,
                "days": candidates,
                "max_cards": run_limit,
                "running": True,
            }
        )

    @plugin_entry(
        id="cards_status",
        name=tr("entries.cardsStatus.name", default="记忆卡生成进度"),
        description=tr("entries.cardsStatus.description", default="看看记忆卡生成到哪一天了。"),
        input_schema={"type": "object", "properties": {}},
        llm_result_fields=["running", "done", "total", "log"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_cards_status(self, **_):
        job = dict(getattr(self.main_plugin, "_cards_job", None) or {})
        job.pop("started", None)
        return Ok(job or {"running": False, "done": 0, "total": 0, "log": []})

    @plugin_entry(
        id="cards_stop",
        name=tr("entries.cardsStop.name", default="停止生成记忆卡"),
        description=tr(
            "entries.cardsStop.description",
            default="让后台生成任务在当前这一天处理完后停下，已生成的卡不受影响。",
        ),
        input_schema={"type": "object", "properties": {}},
        llm_result_fields=["stopped", "running"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_cards_stop(self, **_):
        job = dict(getattr(self.main_plugin, "_cards_job", None) or {})
        if not job.get("running"):
            return Ok({"stopped": False, "running": False})
        job["stop"] = True
        self.main_plugin._cards_job = job
        self.main_plugin.logger.info("记忆卡生成收到停止请求，处理完当前这一天后停下")
        return Ok({"stopped": True, "running": True})

    def _generate_worker(self, days: list[str], force: bool, max_cards: int = 5) -> None:
        plugin = self.main_plugin
        job = dict(getattr(plugin, "_cards_job", None) or {})
        job.setdefault("log", [])
        job["running"] = True
        job["max_cards"] = int(max_cards or 5)
        job.setdefault("created", 0)
        plugin._cards_job = job
        stopped = False
        limit_reached = False
        try:
            for day in days:
                # 本轮到量就收工：剩下的日子留给下一次（或每日自动生成）
                if int(job.get("created") or 0) >= int(job.get("max_cards") or 5):
                    limit_reached = True
                    break
                # 停止标记每次从插件属性读，保证入口写入后立刻生效
                if bool((getattr(plugin, "_cards_job", None) or {}).get("stop")):
                    stopped = True
                    job["log"].append({"day": day, "status": "skip", "reason": "已手动停止"})
                    break
                memo_text = (memo_mod.read(plugin.store, day) or "").strip()
                if not memo_text:
                    job["skipped"] += 1
                    job["log"].append({"day": day, "status": "skip", "reason": "无备忘录"})
                    job["done"] += 1
                    continue
                started_at = time.time()
                remaining = int(job.get("max_cards") or 5) - int(job.get("created") or 0)
                created = self._generate_one(
                    day, memo_text, force=force, max_cards=max(1, remaining)
                )
                elapsed = round(time.time() - started_at, 1)
                if bool((getattr(plugin, "_cards_job", None) or {}).get("stop")):
                    stopped = True
                    if created:
                        job["created"] = int(job.get("created") or 0) + int(created)
                        job["ok"] += 1
                    job["log"].append(
                        {"day": day, "status": "skip", "reason": "已手动停止", "seconds": elapsed}
                    )
                    break
                if created is None:
                    job["failed"] += 1
                    job["log"].append(
                        {"day": day, "status": "fail", "reason": "模型未返回可用内容", "seconds": elapsed}
                    )
                elif created == 0:
                    job["skipped"] += 1
                    job["log"].append(
                        {"day": day, "status": "skip", "reason": "没有值得单独记的事", "seconds": elapsed}
                    )
                else:
                    job["ok"] += 1
                    job["created"] = int(job.get("created") or 0) + int(created)
                    job["log"].append(
                        {"day": day, "status": "ok", "count": created, "seconds": elapsed}
                    )
                job["done"] += 1
                job["log"] = job["log"][-20:]
                plugin._cards_job = dict(job)
        except Exception as exc:  # noqa: BLE001 - 后台线程不能把异常丢出去
            job["error"] = str(exc)
            job["log"].append({"day": "", "status": "fail", "reason": str(exc)})
        finally:
            job["running"] = False
            job["stopped"] = stopped
            job["limit_reached"] = limit_reached
            if limit_reached:
                job["log"] = job["log"][-20:] + [
                    {"day": "", "status": "skip", "reason": f"本轮已满 {job['max_cards']} 张，剩下的下次再生成"}
                ]
                job["log"] = job["log"][-20:]
            job["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            plugin._cards_job = dict(job)
            plugin.logger.info(
                "记忆卡生成结束：本轮 {} 张（上限 {}），成功 {} 天，失败 {} 天，跳过 {} 天{}{}",
                job.get("created") or 0,
                job.get("max_cards"),
                job["ok"],
                job["failed"],
                job["skipped"],
                "（手动停止）" if stopped else "",
                "（到量停止）" if limit_reached else "",
            )

    def _generate_one(
        self, day: str, memo_text: str, *, force: bool, max_cards: int = 3
    ) -> int | None:
        """同步调用模型生成卡片；返回新建数量，``None`` 表示模型失败。"""

        plugin = self.main_plugin
        endpoint = getattr(plugin, "llm_endpoint", None)
        if endpoint is None:
            return None

        async def run() -> tuple[str, str, int]:
            task = CARD_PROMPT.format(day=day, memo=memo_text)
            material = ""
            try:
                # 已结束的日期复用当天的共享素材包前缀，和日包任务命中同一份缓存
                material = plugin._completed_day_material(day, memo_text)
            except Exception:  # noqa: BLE001 - 取不到素材就退回只用备忘录
                material = ""
            prompt = (material + "\n" + task) if material else task
            text, reason, _ = await llm_mod.achat_completion_with_retry(
                endpoint,
                prompt,
                attempts=CARD_ATTEMPTS,
                timeout=CARD_TIMEOUT,
                temperature=0.3,
                logger=plugin.logger,
                retry_delay=1.0,
                system=tasks_mod.SYSTEM if material else None,
            )
            return text or "", reason or "", 0

        try:
            text, reason, _ = asyncio.run(run())
        except RuntimeError:
            # 后台线程里没有事件循环时会走到这里
            text, reason = "", "no_loop"
        if not text:
            plugin.logger.warning("生成记忆卡失败：{}（{}）", day, reason)
            return None
        sections = mem_mod.parse_sections(text)
        data = self._load()
        existing = data["cards"]
        cards = mem_mod.cards_from_sections(
            day,
            sections,
            memo=memo_text,
            source_kind="chapter",
            existing=existing,
            max_cards=max(1, int(max_cards or 3)),
        )
        if not cards and not sections.get("cards"):
            return 0
        if not cards:
            return None
        path = self._card_path()
        for card in cards:
            mem_mod.save_card(path, card)
        if sections.get("title"):
            mem_mod.save_title_suggestion(path, day, sections["title"])
        return len(cards)


__all__ = ["MemoriesRouter"]
