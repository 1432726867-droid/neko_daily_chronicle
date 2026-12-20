"""宿主进程（子进程）这一侧的通道：连回插件、发 RPC、收命令。

协议（每行一个 JSON，UTF-8）：
    子 -> 插件：{"rpc": 3, "fn": "catalog_search", "args": ["猫"], "kwargs": {}}
    插件 -> 子：{"rpc": 3, "ok": true, "result": [...]}
    插件 -> 子：{"cmd": "show", "query": "猫"}
    子 -> 插件：{"event": "ready"} / {"event": "dead", "error": "..."}
"""

from __future__ import annotations

import json
import queue
import socket
import threading
import time
import traceback
from typing import Any, Dict, Optional

_FAIL = object()  # RPC 失败哨兵（跨模块判断身份用）


class Bridge:
    def __init__(self) -> None:
        self.sock: Optional[socket.socket] = None
        self.cmd_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self.closed = False
        self._wlock = threading.Lock()
        self._plock = threading.Lock()
        self._pending: Dict[int, list] = {}
        self._seq = 0

    # ── 连接 ──
    def connect(self, port: int, host: str = "127.0.0.1", timeout: float = 10.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline and not self.closed:
            try:
                sock = socket.create_connection((host, port), timeout=1.5)
                sock.settimeout(None)
                self.sock = sock
                return True
            except OSError:
                time.sleep(0.12)
        return False

    # ── 发送 ──
    def send(self, obj: Dict[str, Any]) -> bool:
        if self.sock is None or self.closed:
            return False
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            with self._wlock:
                self.sock.sendall(data)
            return True
        except OSError:
            self.closed = True
            return False

    # ── RPC（同步） ──
    def call(self, fn: str, *args: Any, timeout: float = 8.0, **kwargs: Any) -> Any:
        if self.sock is None or self.closed:
            return _FAIL
        with self._plock:
            self._seq += 1
            rid = self._seq
            box = [threading.Event(), None]
            self._pending[rid] = box
        payload: Dict[str, Any] = {"rpc": rid, "fn": fn, "args": list(args)}
        if kwargs:
            payload["kwargs"] = kwargs
        if not self.send(payload):
            with self._plock:
                self._pending.pop(rid, None)
            return _FAIL
        if not box[0].wait(timeout):
            with self._plock:
                self._pending.pop(rid, None)
            return _FAIL
        with self._plock:
            self._pending.pop(rid, None)
        resp = box[1] or {}
        if resp.get("ok"):
            return resp.get("result")
        if resp.get("fatal"):
            raise RuntimeError(str(resp.get("error") or "rpc failed"))
        return _FAIL

    # ── 接收 ──
    def start_reader(self) -> None:
        threading.Thread(target=self._reader, name="window-host-reader", daemon=True).start()

    def _reader(self) -> None:
        buf = b""
        while not self.closed:
            try:
                chunk = self.sock.recv(8192) if self.sock else b""
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8", "replace"))
                except Exception:  # noqa: BLE001
                    continue
                if "rpc" in msg:
                    with self._plock:
                        box = self._pending.get(int(msg["rpc"]))
                    if box is not None:
                        box[1] = msg
                        box[0].set()
                else:
                    self.cmd_queue.put(msg)
        self.closed = True
        with self._plock:
            for box in self._pending.values():
                box[1] = {"ok": False}
                box[0].set()

    def close(self) -> None:
        self.closed = True
        sock, self.sock = self.sock, None
        try:
            if sock:
                sock.close()
        except OSError:
            pass


def fail_sentinel() -> Any:
    return _FAIL


def is_fail(value: Any) -> bool:
    return value is _FAIL


def format_exc() -> str:
    return traceback.format_exc()
