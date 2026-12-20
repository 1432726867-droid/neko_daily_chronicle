"""neko_window_host — 通用桌面悬浮窗宿主（插件共用）。

为什么需要它：
    N.E.K.O 的插件 worker 是打包过的内嵌 Python，里面的 ``tkinter`` 是残缺的
    （有 ``_tkinter.pyd``，但缺 ``tkinter/font.py`` 和 Tcl 脚本库），
    ``tk.Tk()`` 在插件进程里必然失败。所有画窗口的插件都得换成

        插件进程（数据/逻辑） ── 127.0.0.1 socket JSON 行 ── 宿主进程（真 Tk）

    这一层以前每个插件各写一份。本包把它抽出来：环境探测、进程拉起、
    握手、RPC 白名单、事件下行、日志，全部一次写好。

用法（插件侧）：

    from neko_window_host import WindowHost

    host = WindowHost(
        plugin_id="neko_daily_chronicle",
        plugin_dir=Path(__file__).resolve().parent,
        app_module="window_host_app",       # 插件目录里的子进程入口模块
        handlers={                          # 白名单：窗口能回调插件的方法
            "catalog_search": self.catalog_search,
            ...
        },
        fields={                            # 一次性下发给窗口的静态数据（JSON）
            "cfg": {...},
            "store": {"root": "..."},
        },
        logger=self.logger,
    )
    host.start()                            # True 表示窗口已就绪
    host.send({"cmd": "show", "query": "x"})
    host.is_alive()
    host.stop()

用法（插件目录里的 ``window_host_app.py``）：

    def create_window(api):
        from chronicle.catalog_window import CatalogWindow
        return CatalogWindow(api)           # api 提供 cfg / store / logger / RPC 方法

    def map_command(cmd):                   # 可选：把下行命令转成窗口自己的队列项
        if cmd.get("cmd") == "show":
            return ("show", str(cmd.get("query") or ""))
        return None
"""

from __future__ import annotations

from .host import WindowHost, WindowHostError
from .log import HostLogger

__all__ = ["WindowHost", "WindowHostError", "HostLogger", "add_shared_path"]


def add_shared_path(plugin_dir) -> None:
    """把 ``<...>/.neko-plugin-installations/shared`` 塞进 sys.path。

    插件不能假设自己一定被本来就能 import 到这里；调用一次是幂等的。
    """

    import sys
    from pathlib import Path

    root = Path(plugin_dir).resolve().parent.parent / "shared"
    text = str(root)
    if root.is_dir() and text not in sys.path:
        sys.path.insert(0, text)
