"""neko_window_host 的子进程入口：在真 Tk 进程里创建「拾光」窗口。

这个文件只被公共宿主进程 import（``python runner.py --plugin <本插件目录>``），
不进插件 worker，所以可以放心 ``import tkinter``。

窗口那边（``CatalogWindow``）只需要一个 ``plugin`` 对象，暴露：
    cfg / store / logger 三个字段 + catalog_search / catalog_day / catalog_days /
    catalog_get_history / catalog_send_text 五个方法。
公共包的 ``PluginAPI`` 正好就是这个形状，所以窗口代码一行都不用改。
"""

from __future__ import annotations

from typing import Any


def create_window(api: Any):
    from chronicle.catalog_window import CatalogWindow

    return CatalogWindow(api)


def map_command(cmd: dict) -> tuple | None:
    """把插件的下行命令翻译成 CatalogWindow 自己的队列项。

    窗口只认两种外部命令：``("show", query)`` 和 ``("close",)``。
    别的（比如 ``close``）由 runner 统一处理。
    """

    kind = str(cmd.get("cmd") or cmd.get("event") or "")
    if kind in ("show", "focus"):
        return ("show", str(cmd.get("query") or ""))
    return None
