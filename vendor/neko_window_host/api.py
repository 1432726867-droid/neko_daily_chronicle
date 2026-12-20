"""窗口进程这一侧看到的「插件」：字段是本地快照，方法走 RPC。

现有窗口类（拾光、小时钟）都是「纯 Tk + 一个 plugin 对象」的写法，
所以这里把这个 plugin 对象做成代理，窗口代码一行都不用改：

    window.plugin.cfg.catalog_search_limit      -> 本地快照（AttrDict）
    window.plugin.catalog_search("猫", limit=5) -> RPC 回插件进程
    window.plugin.logger.info("...")            -> 写宿主日志
"""

from __future__ import annotations

from typing import Any, Dict

from .bridge import _FAIL, Bridge


class AttrDict(dict):
    """让 dict 能像配置对象一样 ``cfg.xxx`` 取值。"""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


def _wrap(value: Any) -> Any:
    if isinstance(value, dict):
        return AttrDict({k: _wrap(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_wrap(v) for v in value]
    return value


class _RpcMethod:
    """``api.foo(...)`` 的真实身份：一次同步 RPC。"""

    __slots__ = ("_api", "_name")

    def __init__(self, api: "PluginAPI", name: str) -> None:
        self._api = api
        self._name = name

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._api.call(self._name, *args, **kwargs)

    def __repr__(self) -> str:  # pragma: no cover - 只为排障好看
        return f"<rpc {self._name}>"


class PluginAPI:
    """窗口眼里的 plugin 对象。"""

    def __init__(self, bridge: Bridge, fields: Dict[str, Any], logger: Any) -> None:
        object.__setattr__(self, "_bridge", bridge)
        object.__setattr__(self, "_fields", {k: _wrap(v) for k, v in (fields or {}).items()})
        object.__setattr__(self, "logger", logger)
        object.__setattr__(self, "raw_fields", fields or {})

    # ── 字段 ──
    def __getattr__(self, name: str) -> Any:
        fields = object.__getattribute__(self, "_fields")
        if name in fields:
            return fields[name]
        return _RpcMethod(self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        self._fields[name] = _wrap(value)

    # ── 显式 RPC ──
    def call(self, fn: str, *args: Any, **kwargs: Any) -> Any:
        res = self._bridge.call(fn, *args, timeout=8.0, **kwargs)
        if res is _FAIL:
            raise RuntimeError(f"插件方法 {fn} 调用失败（宿主已断开或超时）")
        return _wrap(res)

    def alive(self) -> bool:
        return not self._bridge.closed

    # ── 事件上行 ──
    def notify(self, kind: str, **payload: Any) -> None:
        body = {"event": str(kind)}
        body.update(payload)
        self._bridge.send(body)
