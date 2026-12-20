"""宿主进程用的极简日志：兼容 SDK logger 的 ``{}`` 占位符写法。"""

from __future__ import annotations

import time
import traceback
from pathlib import Path
from typing import Any, Optional


class HostLogger:
    def __init__(self, path: Optional[str | Path] = None) -> None:
        self.path = Path(path) if path else None

    def _write(self, level: str, message: str, args: tuple) -> None:
        try:
            text = message.format(*args) if args else str(message)
        except Exception:  # noqa: BLE001 - 占位符对不上也要把话写下来
            text = f"{message} {args}"
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{level}] {text}\n"
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception:  # noqa: BLE001
            pass

    def info(self, message: str, *args: Any) -> None:
        self._write("INFO", message, args)

    def warning(self, message: str, *args: Any) -> None:
        self._write("WARN", message, args)

    def error(self, message: str, *args: Any) -> None:
        self._write("ERROR", message, args)

    def exception(self, message: str, *args: Any) -> None:
        self._write("ERROR", message + "\n" + traceback.format_exc(), args)
