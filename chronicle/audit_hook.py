"""入口审计：给宿主注册的 ``plugin_entry`` 套一层调用记录。

单独成文件的原因见插件入口里的安装点：审计必须在「装饰器真正执行之前」装好，
所以这一层只能依赖标准库，不能反过来 import 插件入口（否则包初始化就循环了）。
"""

from __future__ import annotations

import contextvars
import functools
import inspect
import time
from collections.abc import Mapping
from typing import Any

#: 当前调用来自哪里：``{"source": "llm"}`` 表示正处在 ``chronicle`` 工具内部。
_AUDIT_CTX: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "chronicle_audit_ctx", default=None
)

#: 纯前端刷新的入口不记审计，避免把记录淹掉。
_AUDIT_SKIP_ENTRIES = frozenset(
    {
        "status",
        "memories",
        "list_days",
        "dashboard_state",
        "tool_calls",
        "get_config",
        "list_models",
        "fetch_models",
        "check_llm",
        "list_images",
        "get_image_data",
        "get_image_thumb",
        "inspect_capture",
    }
)

#: 审计里永远不落盘的参数名（正文可能很长或私密）。
_AUDIT_DROP_KEYS = ("text", "content", "body", "password", "secret", "token", "api_key")
_AUDIT_STR_LIMIT = 120
_AUDIT_LIST_LIMIT = 5


async def _await_maybe(value):
    """入口可能是同步函数，统一成可 await 的结果。"""

    if inspect.isawaitable(value):
        return await value
    return value


def _audit_scalar(value: Any) -> Any:
    """把单个参数值压成短文本/基础类型。"""

    if isinstance(value, str):
        text = " ".join(value.split())
        return text if len(text) <= _AUDIT_STR_LIMIT else text[:_AUDIT_STR_LIMIT] + "…"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _audit_scalar(str(value))


def _audit_value(value: Any, depth: int = 0) -> Any:
    """递归压缩参数值：dict 最多留 12 个键，list 最多留前 5 项。"""

    if isinstance(value, Mapping):
        if depth >= 1:
            return {f"_{len(value)}项": True}
        out: dict[str, Any] = {}
        for key, item in list(value.items())[:12]:
            name = str(key)
            if any(word in name.lower() for word in _AUDIT_DROP_KEYS):
                continue
            if item in (None, ""):
                continue
            out[name] = _audit_value(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        if depth >= 1:
            return [f"…共 {len(value)} 项"]
        items = [_audit_value(item, depth + 1) for item in list(value)[:_AUDIT_LIST_LIMIT]]
        if len(value) > _AUDIT_LIST_LIMIT:
            items.append(f"…共 {len(value)} 项")
        return items
    return _audit_scalar(value)


def _audit_args(args: Mapping[str, Any] | None) -> dict:
    """整理一次调用的参数：去掉正文类参数，记忆卡只留标题等元信息。"""

    out: dict[str, Any] = {}
    for key, value in (args or {}).items():
        name = str(key)
        lower = name.lower()
        # 宿主塞进来的运行上下文（_ctx / run_id 之类）不是业务参数，不落审计
        if name.startswith("_"):
            continue
        if lower in ("text", "content", "body"):
            continue
        if any(word in lower for word in ("password", "secret", "token", "api_key")):
            continue
        if lower == "card" and isinstance(value, Mapping):
            out["card"] = {
                item_key: _audit_scalar(value.get(item_key))
                for item_key in ("id", "title", "date", "status")
                if value.get(item_key) not in (None, "")
            }
            out["card"]["archived"] = bool(value.get("archived"))
            out["card"]["pinned"] = bool(value.get("pinned"))
            continue
        if value in (None, ""):
            continue
        out[name] = _audit_value(value)
    return out


def _audit_result(result: Any) -> dict:
    """把一次调用的返回压成摘要：关键状态 + 返回键 + 条数 + 口播预览（不落长正文）。"""

    if result is None:
        return {}
    kind = type(result).__name__
    if kind == "Err":
        return {"is_error": True}
    value = getattr(result, "value", None) if kind == "Ok" else result
    if not isinstance(value, Mapping):
        return {"type": type(value).__name__}
    summary: dict[str, Any] = {}
    for key in (
        "ok", "found", "saved", "seq", "title", "count", "total", "date", "index", "day",
        "status", "reason", "error", "is_error", "action", "opened",
    ):
        item = value.get(key)
        if key in value and item not in (None, "") and isinstance(item, (bool, int, float, str)):
            summary[key] = _audit_scalar(item)
    for list_key in ("items", "results", "cards", "matches", "entries", "days", "models"):
        if isinstance(value.get(list_key), (list, tuple)):
            summary[f"{list_key}_n"] = len(value[list_key])
    keys = [str(key) for key in list(value.keys())]
    if keys:
        summary["keys"] = keys[:12]
    spoken = value.get("spoken")
    if isinstance(spoken, str) and spoken.strip():
        summary["spoken"] = _audit_scalar(spoken)
    return summary


def _audit_owner_plugin(owner):
    """从路由实例或插件实例上找到真正的插件对象。"""

    if owner is None:
        return None
    plugin = getattr(owner, "main_plugin", None)
    if plugin is not None:
        return plugin
    return owner if hasattr(owner, "_record_tool_call") else None


def _wrap_entry_fn(entry_id: str, fn):
    """在入口函数外面套一层审计（在装饰器注册之前包，宿主拿到的就是带记录的）。"""

    @functools.wraps(fn)
    async def _audited(*args, **kwargs):
        ctx = _AUDIT_CTX.get()
        plugin = _audit_owner_plugin(args[0] if args else None)
        if plugin is None or ctx is not None or entry_id in _AUDIT_SKIP_ENTRIES:
            return await _await_maybe(fn(*args, **kwargs))
        started = time.perf_counter()
        brief = dict(kwargs)
        try:
            result = await _await_maybe(fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001 - 记录后照常抛给宿主
            plugin._record_tool_call(
                entry=entry_id,
                source="entry",
                ok=False,
                started=started,
                args=brief,
                error=str(exc),
            )
            raise
        failed = type(result).__name__ == "Err"
        plugin._record_tool_call(
            entry=entry_id,
            source="entry",
            ok=not failed,
            started=started,
            args=brief,
            error=str(getattr(result, "error", "")) if failed else "",
            result=result,
        )
        return result

    return _audited


def _install_entry_audit(original_decorator):
    """把 ``plugin_entry`` 换成带审计的版本。"""

    def _audited_plugin_entry(*args, **kwargs):
        entry_id = str(kwargs.get("id") or (args[0] if args else "") or "")
        decorate = original_decorator(*args, **kwargs)
        if not entry_id:
            return decorate

        def _decorate(fn):
            return decorate(_wrap_entry_fn(entry_id, fn))

        return _decorate

    return _audited_plugin_entry
