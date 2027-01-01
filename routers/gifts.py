"""礼物册入口：浏览页读取、递清单给猫娘、主人手动增改与收起。

猫娘自己记礼物走 `@llm_tool`（action=write_gift，op=add / redeem）；
对话里的实时草稿与日包定稿都在插件后台做，不经过这里。

礼物册总开关关闭（``gift_enabled=false``）时：读类返回 ``enabled: false`` 的空结果，
写类直接报「先去配置里打开」，不读写 gifts.jsonl。
"""

from __future__ import annotations

import asyncio
from typing import Any

from plugin.sdk.plugin import Err, Ok, SdkError, plugin_entry, tr
from plugin.sdk.shared.core.router import PluginRouter

from ..chronicle import gifts as gifts_mod


def _enabled(plugin: Any) -> bool:
    return bool(getattr(getattr(plugin, "cfg", None), "gift_enabled", False))


def _book(plugin: Any):
    return gifts_mod.path_for(plugin.store.root)


def _truthy(value: Any) -> bool | None:
    """``redeemed`` 这类「传了才改」的布尔参数：空串表示不改。"""

    text = str(value or "").strip().lower()
    if text in ("1", "true", "yes", "on", "是"):
        return True
    if text in ("0", "false", "no", "off", "否"):
        return False
    return None


class GiftsRouter(PluginRouter):
    """礼物册：主人送她的、她送主人的，还有承诺券。"""

    def __init__(self):
        super().__init__(name="gifts")

    @plugin_entry(
        id="gift_list",
        name=tr("entries.giftList.name", default="看看礼物册"),
        description=tr(
            "entries.giftList.description",
            default="列出礼物册里的礼物：按时间倒序，可只看某一方向或只看券；草稿默认不显示。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "direction": {
                    "type": "string",
                    "enum": ["", "to_cat", "to_master"],
                    "description": tr("fields.giftDirection", default="方向筛选：空=全部，to_cat=我送她的，to_master=她送我的"),
                    "default": "",
                },
                "kind": {
                    "type": "string",
                    "enum": ["", "item", "coupon"],
                    "description": tr("fields.giftKind", default="类型筛选：空=全部，item=礼物，coupon=承诺券"),
                    "default": "",
                },
                "include_draft": {
                    "type": "boolean",
                    "description": tr("fields.giftIncludeDraft", default="是否显示还没确认的草稿"),
                    "default": False,
                },
            },
        },
        llm_result_fields=["enabled", "count", "items", "counts"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_gift_list(
        self, direction: str = "", kind: str = "", include_draft: bool = False, **_
    ):
        plugin = self.main_plugin
        if plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        if not _enabled(plugin):
            return Ok(
                {"enabled": False, "count": 0, "items": [], "counts": gifts_mod.counts([])}
            )
        data = await asyncio.to_thread(gifts_mod.load, _book(plugin))
        items = gifts_mod.visible(data["gifts"])
        if direction in ("to_cat", "to_master"):
            side = "cat" if direction == "to_cat" else "master"
            items = [item for item in items if item["to"] == side]
        if kind in gifts_mod.KINDS:
            items = [item for item in items if item["kind"] == kind]
        if not include_draft:
            items = [item for item in items if item["status"] != "draft"]
        return Ok(
            {
                "enabled": True,
                "count": len(items),
                "items": items,
                "counts": gifts_mod.counts(data["gifts"]),
            }
        )

    @plugin_entry(
        id="gift_nudge",
        name=tr("entries.giftNudge.name", default="把礼物清单递给猫娘"),
        description=tr(
            "entries.giftNudge.description",
            default=(
                "把礼物清单用叙白的口吻递给她：先念最近几件（带序号），"
                "她想看哪一件的小故事再按序号点。"
            ),
        ),
        input_schema={"type": "object", "properties": {}},
        llm_result_fields=["picked", "count", "text", "pushed"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_gift_nudge(self, **_):
        plugin = self.main_plugin
        if plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        if not _enabled(plugin):
            message = "礼物册还没打开呢，先去插件配置里把「启用礼物册」打开吧。"
            return Ok({"enabled": False, "picked": False, "count": 0, "text": "", "message": message})
        data = await asyncio.to_thread(gifts_mod.load, _book(plugin))
        items = gifts_mod.visible(data["gifts"])
        text = gifts_mod.format_list(items)
        if items:
            message = f"这些是记在礼物册里的东西：\n{text}"
        else:
            message = text
        pushed = plugin._xubai_say(message, level="speak", kind="gift")
        return Ok(
            {
                "enabled": True,
                "picked": bool(items),
                "count": len(items),
                "text": text,
                "pushed": pushed,
                "message": message,
            }
        )

    @plugin_entry(
        id="gift_add",
        name=tr("entries.giftAdd.name", default="添一件礼物"),
        description=tr(
            "entries.giftAdd.description",
            default=(
                "主人手动往礼物册里添一件：礼物或承诺券；券需要写清能要求什么。"
                "手动添加的直接算定稿，模型不会再改写。"
            ),
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": tr("fields.giftName", default="物件名或券名（2–20 字）")},
                "kind": {
                    "type": "string",
                    "enum": ["item", "coupon"],
                    "description": tr("fields.giftKind", default="item=礼物，coupon=承诺券（撒娇券那类）"),
                    "default": "item",
                },
                "giver": {
                    "type": "string",
                    "enum": ["master", "cat"],
                    "description": tr("fields.giftGiver", default="谁送的：master=主人，cat=猫娘"),
                    "default": "master",
                },
                "day": {"type": "string", "description": tr("fields.giftDay", default="发生日期 YYYY-MM-DD，留空=今天")},
                "at": {"type": "string", "description": tr("fields.giftAt", default="发生时间 HH:MM，可留空")},
                "story": {"type": "string", "description": tr("fields.giftStory", default="小故事：40–100 字描写，可留空")},
                "quote": {"type": "string", "description": tr("fields.giftQuote", default="当时的一句原话，可留空")},
                "redeem_text": {
                    "type": "string",
                    "description": tr("fields.giftRedeem", default="券面承诺（8–40 字，仅承诺券需要）"),
                },
            },
            "required": ["name"],
        },
        llm_result_fields=["item", "counts"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_gift_add(
        self,
        name: str = "",
        kind: str = "item",
        giver: str = "master",
        day: str = "",
        at: str = "",
        story: str = "",
        quote: str = "",
        redeem_text: str = "",
        **_,
    ):
        plugin = self.main_plugin
        if plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        if not _enabled(plugin):
            return Err(SdkError("礼物册还没打开，先去插件配置里启用它"))

        def _run():
            record, error = gifts_mod.add(
                _book(plugin),
                name,
                day=day,
                at=at,
                story=story,
                quote=quote,
                kind=kind,
                giver=giver,
                status="confirmed",
                source_kind="manual",
                redeem_text=redeem_text,
            )
            if record is None:
                return None, error, None
            return record, "", gifts_mod.counts(gifts_mod.load(_book(plugin))["gifts"])

        record, error, counts = await asyncio.to_thread(_run)
        if record is None:
            return Err(SdkError(gifts_mod.add_error_text(error)))
        return Ok({"item": record, "counts": counts})

    @plugin_entry(
        id="gift_edit",
        name=tr("entries.giftEdit.name", default="改一件礼物"),
        description=tr(
            "entries.giftEdit.description",
            default=(
                "改名称、时间、小故事或券面；承诺券还能在这里标已兑现 / 撤回。"
                "方向与日期不改，改错了就收起来重记。"
            ),
        ),
        input_schema={
            "type": "object",
            "properties": {
                "gift_id": {"type": "string", "description": tr("fields.giftId", default="礼物 id（从 gift_list 取）")},
                "name": {"type": "string", "description": tr("fields.giftName", default="新的物件名或券名（留空=不改）")},
                "at": {"type": "string", "description": tr("fields.giftAt", default="新的时间 HH:MM（留空=不改）")},
                "story": {"type": "string", "description": tr("fields.giftStory", default="新的小故事（留空=不改）")},
                "quote": {"type": "string", "description": tr("fields.giftQuote", default="新的原话（留空=不改）")},
                "redeem_text": {"type": "string", "description": tr("fields.giftRedeem", default="新的券面承诺（留空=不改）")},
                "redeemed": {
                    "type": "string",
                    "enum": ["", "true", "false"],
                    "description": tr("fields.giftRedeemed", default="券状态：true=已兑现，false=撤回，空=不改"),
                    "default": "",
                },
                "note": {"type": "string", "description": tr("fields.giftNote", default="兑现时的一句话，可留空")},
            },
            "required": ["gift_id"],
        },
        llm_result_fields=["item", "counts"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_gift_edit(
        self,
        gift_id: str = "",
        name: str = "",
        at: str = "",
        story: str = "",
        quote: str = "",
        redeem_text: str = "",
        redeemed: str = "",
        note: str = "",
        **_,
    ):
        plugin = self.main_plugin
        if plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        if not _enabled(plugin):
            return Err(SdkError("礼物册还没打开，先去插件配置里启用它"))
        flag = _truthy(redeemed)

        def _run():
            record, error = gifts_mod.edit(
                _book(plugin),
                gift_id,
                name=name or None,
                at=None if not at else at,
                story=None if story == "" else story,
                quote=None if quote == "" else quote,
                redeem_text=None if redeem_text == "" else redeem_text,
                redeemed=flag,
                note=note,
            )
            if record is None:
                return None, error, None
            return record, "", gifts_mod.counts(gifts_mod.load(_book(plugin))["gifts"])

        record, error, counts = await asyncio.to_thread(_run)
        if record is None:
            return Err(SdkError(gifts_mod.add_error_text(error)))
        return Ok({"item": record, "counts": counts})

    @plugin_entry(
        id="gift_hide",
        name=tr("entries.giftHide.name", default="收起一件礼物"),
        description=tr(
            "entries.giftHide.description",
            default="认错了就收起来：从礼物册里消失，数据仍留着，模型不会把它再捞出来。",
        ),
        input_schema={
            "type": "object",
            "properties": {
                "gift_id": {"type": "string", "description": tr("fields.giftId", default="礼物 id（从 gift_list 取）")},
                "reason": {"type": "string", "description": tr("fields.giftHideReason", default="为什么收起，可留空")},
            },
            "required": ["gift_id"],
        },
        llm_result_fields=["item", "counts"],
        metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False},
    )
    async def entry_gift_hide(self, gift_id: str = "", reason: str = "", **_):
        plugin = self.main_plugin
        if plugin.store is None:
            return Err(SdkError("插件尚未初始化完成"))
        if not _enabled(plugin):
            return Err(SdkError("礼物册还没打开，先去插件配置里启用它"))

        def _run():
            record, error = gifts_mod.hide(_book(plugin), gift_id, reason=reason)
            if record is None:
                return None, error, None
            return record, "", gifts_mod.counts(gifts_mod.load(_book(plugin))["gifts"])

        record, error, counts = await asyncio.to_thread(_run)
        if record is None:
            return Err(SdkError(gifts_mod.add_error_text(error)))
        return Ok({"item": record, "counts": counts})
