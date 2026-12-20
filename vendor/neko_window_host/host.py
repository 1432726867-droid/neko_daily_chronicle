"""插件进程这一侧：拉起宿主子进程、握手、按白名单应答 RPC。"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .env import clean_env, probe_python, python_candidates
from .log import HostLogger

HERE = Path(__file__).resolve().parent
RUNNER = HERE / "runner.py"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class WindowHostError(RuntimeError):
    pass


class WindowHost:
    """一个插件 ↔ 一个宿主进程（一个窗口）。

    生命周期：``start()`` → ``send()``/``is_alive()`` → ``stop()``。
    进程挂了不会抛异常，``is_alive()`` 返回 False，由插件决定是否重启。
    """

    def __init__(
        self,
        *,
        plugin_id: str,
        plugin_dir: str | Path,
        app_module: str = "window_host_app",
        handlers: Optional[Dict[str, Callable[..., Any]]] = None,
        fields: Optional[Dict[str, Any]] = None,
        logger: Any = None,
        log_path: Optional[str | Path] = None,
        python: str | None = None,
        python_hint: str | Path | None = None,
        start_timeout: float = 15.0,
    ) -> None:
        self.plugin_id = str(plugin_id)
        self.plugin_dir = Path(plugin_dir).resolve()
        self.app_module = str(app_module or "window_host_app")
        self.handlers: Dict[str, Callable[..., Any]] = dict(handlers or {})
        self.fields: Dict[str, Any] = dict(fields or {})
        self.logger = logger
        self._log_path = str(log_path or (self.plugin_dir / "window_host.log"))
        self._python = str(python or "")
        self._python_hint = python_hint
        self._start_timeout = float(start_timeout)

        self._srv: Optional[socket.socket] = None
        self._conn: Optional[socket.socket] = None
        self._proc: Optional[subprocess.Popen] = None
        self._reader: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._dead = False
        self.last_error = ""
        self.used_python = ""
        self._wlock = threading.Lock()
        self._alive = False

    # ── 对外 ──────────────────────────────────────────────────────
    def is_alive(self) -> bool:
        proc = self._proc
        return bool(
            self._alive
            and proc is not None
            and proc.poll() is None
            and not self._dead
            and self._conn is not None
        )

    def start(self) -> bool:
        if self.is_alive():
            self._ready.set()
            return True
        self.stop()
        self._dead = False
        self._alive = False
        self.last_error = ""
        self._ready.clear()

        candidates = self._candidate_pythons()
        if not candidates:
            self.last_error = "no_python_with_tk"
            self._log("找不到带完整 Tk 的 Python（可设 NEKO_WINDOW_PYTHON 指定）")
            return False

        # 探测只是加速：探得过的排前面；全挂了也照原顺序硬试，别让探测本身成为失败原因。
        probe_ok, probe_bad = [], []
        for exe in candidates:
            ok, why = probe_python(exe)
            self._log("候选 {} -> {}", exe, "ok" if ok else why)
            (probe_ok if ok else probe_bad).append(exe)
        ordered = probe_ok + probe_bad[:3]

        reasons = []
        for exe in ordered:
            ok, reason = self._spawn(exe)
            if ok:
                self.used_python = exe
                self._alive = True
                self._log("宿主已就绪：{}", exe)
                return True
            reasons.append(f"{Path(exe).name}: {reason}")
            self._log("spawn 失败 {} -> {}", exe, reason)
        self.last_error = "spawn_failed -> " + "; ".join(reasons[-4:])
        self._log("宿主启动失败：{}", self.last_error)
        return False

    def send(self, cmd: Dict[str, Any]) -> bool:
        """下行命令（窗口自己解释，比如 {"cmd": "show"}）。"""

        return self._write(dict(cmd))

    def stop(self, timeout: float = 3.0) -> None:
        self._alive = False
        if self._conn is not None:
            self._write({"cmd": "close"})
        conn, self._conn = self._conn, None
        try:
            if conn:
                conn.close()
        except OSError:
            pass
        srv, self._srv = self._srv, None
        try:
            if srv:
                srv.close()
        except OSError:
            pass
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=timeout)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass

    # ── 内部 ──────────────────────────────────────────────────────
    def _log(self, message: str, *args: Any) -> None:
        try:
            if self.logger is not None:
                self.logger.info("[window_host] " + message, *args)
        except Exception:  # noqa: BLE001
            pass
        HostLogger(self._log_path).info(message, *args)

    def _candidate_pythons(self) -> list[str]:
        if self._python:
            return [self._python]
        return python_candidates(python_home_hint=self._python_hint)

    def _spawn(self, exe: str) -> tuple[bool, str]:
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            srv.settimeout(self._start_timeout + 3.0)
        except Exception as exc:  # noqa: BLE001
            return False, f"listen_failed: {exc}"
        self._srv = srv
        port = srv.getsockname()[1]

        payload = {
            "plugin_id": self.plugin_id,
            "fields": self.fields,
            "initial": "",
        }
        try:
            fd, payload_path = tempfile.mkstemp(prefix="window_host_", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, default=str)
        except Exception as exc:  # noqa: BLE001
            self._cleanup_srv()
            return False, f"payload_failed: {exc}"

        args = [
            exe, "-u", str(RUNNER),
            "--port", str(port),
            "--plugin", str(self.plugin_dir),
            "--module", self.app_module,
            "--payload", payload_path,
            "--log", self._log_path,
        ]
        try:
            self._proc = subprocess.Popen(
                args,
                cwd=str(self.plugin_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
                env=clean_env({"PYTHONPATH": str(HERE.parent)}),
            )
        except Exception as exc:  # noqa: BLE001
            self._cleanup_srv()
            return False, f"popen_failed: {exc}"

        try:
            conn, _addr = srv.accept()
            conn.settimeout(None)
            self._conn = conn
        except Exception as exc:  # noqa: BLE001
            self._cleanup_srv()
            self._kill_proc()
            return False, f"accept_failed: {exc}"

        self._dead = False
        self._ready.clear()
        self._reader = threading.Thread(
            target=self._reader_loop, name=f"{self.plugin_id}-winhost", daemon=True,
        )
        self._reader.start()

        if not self._ready.wait(self._start_timeout):
            reason = self.last_error or "ready_timeout"
            self.stop()
            return False, reason
        if self.last_error:
            reason = self.last_error
            self.stop()
            return False, reason
        return True, ""

    def _cleanup_srv(self) -> None:
        srv, self._srv = self._srv, None
        try:
            if srv:
                srv.close()
        except OSError:
            pass

    def _kill_proc(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def _write(self, obj: Dict[str, Any]) -> bool:
        conn = self._conn
        if conn is None:
            return False
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            with self._wlock:
                conn.sendall(data)
            return True
        except OSError:
            self._dead = True
            return False

    def _reader_loop(self) -> None:
        buf = b""
        conn = self._conn
        while True:
            try:
                chunk = conn.recv(8192) if conn else b""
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
                    self._handle_rpc(msg)
                    continue
                event = msg.get("event")
                if event == "ready":
                    self._ready.set()
                elif event == "dead":
                    self.last_error = str(msg.get("error") or "host died")
                    self._dead = True
                    self._ready.set()
        self._dead = True
        self._alive = False
        self._ready.set()
        self._log("宿主通道断开")

    def _handle_rpc(self, msg: Dict[str, Any]) -> None:
        rid = msg.get("rpc")
        fn = str(msg.get("fn") or "")
        args = list(msg.get("args") or [])
        kwargs = dict(msg.get("kwargs") or {})
        resp: Dict[str, Any] = {"rpc": rid, "ok": False}
        handler = self.handlers.get(fn)
        if fn not in self.handlers:
            resp["error"] = f"fn not allowed: {fn}"
            self._write(resp)
            return
        try:
            result = handler(*args, **kwargs) if handler is not None else None
            if isinstance(result, tuple):
                result = list(result)
            resp["result"] = result
            resp["ok"] = True
        except Exception as exc:  # noqa: BLE001
            resp["error"] = f"{type(exc).__name__}: {exc}"
        self._write(resp)
