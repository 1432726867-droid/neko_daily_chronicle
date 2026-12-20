"""通用宿主进程入口。

用法（由 WindowHost 拉起，不手工执行）：

    python runner.py --port 51234 --plugin <插件目录> --module window_host_app \\
                     --payload <payload.json> --log <日志文件>

插件目录里要有 ``window_host_app.py``，提供：

    create_window(api) -> 窗口对象      # 必须有 open()/close()/is_alive()
    map_command(cmd)   -> tuple | None  # 可选：下行命令 → 窗口队列项

``api`` 就是那个 plugin 代理（cfg 等字段 + RPC 方法 + logger）。
"""

from __future__ import annotations

import argparse
import importlib
import json
import queue
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
SHARED = HERE.parent
for _p in (str(HERE), str(SHARED)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neko_window_host.api import PluginAPI  # noqa: E402
from neko_window_host.bridge import Bridge  # noqa: E402
from neko_window_host.log import HostLogger  # noqa: E402


def _inject(window, item) -> None:
    """把一条命令塞进窗口自己的队列（现有窗口都是这个模型）。"""

    for attr in ("inject", "push_command"):
        handler = getattr(window, attr, None)
        if callable(handler):
            handler(item)
            return
    q = getattr(window, "_queue", None)
    if q is not None:
        q.put(item)
        return
    handler = getattr(window, "handle_command", None)
    if callable(handler):
        handler(item)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--plugin", required=True)
    parser.add_argument("--module", default="window_host_app")
    parser.add_argument("--payload", required=True)
    parser.add_argument("--log", default="")
    args, _unknown = parser.parse_known_args(argv)

    payload = {}
    try:
        with open(args.payload, "r", encoding="utf-8") as fh:
            payload = json.load(fh) or {}
    except Exception:  # noqa: BLE001
        payload = {}
    try:
        Path(args.payload).unlink()
    except Exception:  # noqa: BLE001
        pass

    logger = HostLogger(args.log or None)
    bridge = Bridge()
    if not bridge.connect(args.port):
        logger.error("runner: 连不上插件进程 127.0.0.1:{}", args.port)
        return 3
    bridge.start_reader()

    plugin_dir = str(Path(args.plugin).resolve())
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)

    try:
        module = importlib.import_module(args.module)
        factory = getattr(module, "create_window")
        mapper = getattr(module, "map_command", None)
    except Exception as exc:  # noqa: BLE001
        logger.error("runner: 加载 {}.{} 失败：{}\n{}", args.plugin, args.module, exc,
                     traceback.format_exc())
        bridge.send({"event": "dead", "error": f"import_failed: {exc}"})
        bridge.close()
        return 4

    api = PluginAPI(bridge, dict(payload.get("fields") or {}), logger)
    try:
        window = factory(api)
    except Exception as exc:  # noqa: BLE001
        logger.error("runner: create_window 失败：{}\n{}", exc, traceback.format_exc())
        bridge.send({"event": "dead", "error": f"create_failed: {exc}"})
        bridge.close()
        return 5

    opened = True
    opener = getattr(window, "open", None)
    if callable(opener):
        initial = str(payload.get("initial") or "")
        try:
            opened = bool(opener(initial)) if initial else bool(opener())
        except TypeError:
            opened = bool(opener())
        except Exception as exc:  # noqa: BLE001
            logger.error("runner: window.open 抛错：{}\n{}", exc, traceback.format_exc())
            opened = False

    if not opened:
        reason = str(getattr(window, "last_error", "") or "open_failed")
        logger.error("runner: 窗口没起来：{}", reason)
        bridge.send({"event": "dead", "error": reason})
        try:
            window.close()  # type: ignore[call-arg]
        except Exception:  # noqa: BLE001
            pass
        bridge.close()
        return 6

    bridge.send({"event": "ready"})
    logger.info("runner: 窗口就绪 pid={} py={}", __import__("os").getpid(),
                sys.version.split()[0])

    # 命令泵：只做搬运，业务含义由插件的 map_command 决定
    while True:
        try:
            cmd = bridge.cmd_queue.get(timeout=0.5)
        except queue.Empty:
            if bridge.closed:
                break
            alive = getattr(window, "is_alive", None)
            if callable(alive) and not alive():
                logger.info("runner: 窗口已关闭，退出")
                break
            continue

        kind = str(cmd.get("cmd") or cmd.get("event") or "")
        if kind == "close":
            logger.info("runner: 收到 close")
            break
        item = None
        if callable(mapper):
            try:
                item = mapper(cmd)
            except Exception:  # noqa: BLE001
                logger.exception("runner: map_command 抛错")
                continue
        if item is None:
            handler = getattr(window, "handle_host_event", None)
            if callable(handler):
                try:
                    handler(kind, cmd)
                except Exception:  # noqa: BLE001
                    logger.exception("runner: handle_host_event 抛错")
            continue
        try:
            _inject(window, item)
        except Exception:  # noqa: BLE001
            logger.exception("runner: 注入命令失败 {}", kind)

    try:
        window.close(1.5)  # type: ignore[call-arg]
    except TypeError:
        try:
            window.close()  # type: ignore[call-arg]
        except Exception:  # noqa: BLE001
            logger.exception("runner: window.close 抛错")
    except Exception:  # noqa: BLE001
        logger.exception("runner: window.close 抛错")
    bridge.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
