"""挑一个真的带完整 Tk 的 Python 来跑宿主进程。

插件 worker 自己的解释器一定不合格（tkinter 残缺），所以这里按顺序给候选：
    1. ``NEKO_WINDOW_PYTHON``（可用 ``os.pathsep`` 写多个）
    2. 调用方显式指定的 exe
    3. 用户目录下装的官方 Python（``%LOCALAPPDATA%\\Programs\\Python\\Python3*``）
    4. ``py`` 启动器 / PATH 里的 python / pythonw
    5. N.E.K.O 自己的 bandd venv（本项目长期实测可用）

每个候选先做一次 ``from tkinter import font`` 的快速探测——这一句正好能
区分「完整 Tk」和「N.E.K.O 打包版残缺 tkinter」，比真去 ``Tk()`` 快得多。
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable, List

PROBE_CODE = "import tkinter, sys; from tkinter import font, ttk, messagebox; sys.exit(0)"
PROBE_TIMEOUT = 8.0


def clean_env(extra: dict | None = None) -> dict:
    """给子进程一份干净环境。

    插件 worker 是打包版，环境里塞着 ``PYTHONHOME/PYTHONPATH`` 指向 N.E.K.O
    自己那套 tkinter（``_tkinter.pyd`` 是按 3.11 编的）。子进程一旦继承，
    就会报 ``Module use of python311.dll conflicts with this version of Python``，
    连 ``from tkinter import font`` 都过不去。所以：

    * 所有 ``PYTHON*`` 变量一律清掉
    * PATH 里指向 N.E.K.O / 豆包运行时的目录也剔除
    """

    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
    path = env.get("PATH") or env.get("Path") or ""
    if path:
        keep = [p for p in path.split(os.pathsep) if p and not _is_neko_tkinter_dir(p)]
        env["PATH"] = os.pathsep.join(keep)
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env


def _is_neko_tkinter_dir(part: str) -> bool:
    """判断 PATH 里的某一项是不是 N.E.K.O 那套残缺 tkinter 目录。

    不去猜路径名（打包版用的是 8.3 短名，猜不准），直接看内容：
    同时有 ``tkinter/__init__.py`` 和 ``_tkinter.pyd`` 的就是它。
    """

    try:
        base = Path(part)
        return (base / "tkinter" / "__init__.py").exists() and (base / "_tkinter.pyd").exists()
    except OSError:
        return False


def probe_python(exe: str, timeout: float = PROBE_TIMEOUT) -> tuple[bool, str]:
    """探测某个解释器有没有完整 Tk；返回 ``(是否可用, 失败原因)``。"""

    if not exe:
        return False, "empty"
    try:
        done = subprocess.run(
            [exe, "-c", PROBE_CODE],
            capture_output=True,
            timeout=timeout,
            env=clean_env(),
            # 关键：``-c`` 会把当前工作目录放进 sys.path。插件 worker 的 cwd 往往
            # 就是 N.E.K.O 的 RESOURCES\bin，那里躺着一个 3.11 编的 _tkinter.pyd，
            # 3.12 解释器一 import 就报 python311.dll conflicts。所以换到临时目录跑。
            cwd=tempfile.gettempdir(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001 - 探测失败就是不合格
        return False, f"probe_error: {type(exc).__name__}: {exc}"
    if done.returncode == 0:
        return True, ""
    detail = (done.stderr or b"").decode("utf-8", "replace").strip().splitlines()
    tail = detail[-1] if detail else ""
    return False, f"rc={done.returncode} {tail[:120]}".strip()


def tk_python_ok(exe: str, timeout: float = PROBE_TIMEOUT) -> bool:
    return probe_python(exe, timeout)[0]


def _existing(paths: Iterable[str]) -> List[str]:
    out: List[str] = []
    for raw in paths:
        if not raw:
            continue
        path = os.path.expandvars(os.path.expanduser(str(raw)))
        if os.path.isfile(path) and path not in out:
            out.append(path)
    return out


def python_candidates(extra: Iterable[str] = (), python_home_hint: Path | None = None) -> List[str]:
    raw: List[str] = []
    env_value = os.environ.get("NEKO_WINDOW_PYTHON", "")
    for item in env_value.split(os.pathsep):
        raw.append(item.strip())
    raw.extend(str(p) for p in extra)

    # 同目录（虚拟环境）里的解释器
    exe_dir = Path(sys.executable).parent
    for name in ("pythonw.exe", "python.exe"):
        raw.append(str(exe_dir / name))

    # 官方安装的 Python
    local_appdata = os.environ.get("LOCALAPPDATA", "")
    if local_appdata:
        for pattern in (
            os.path.join(local_appdata, "Programs", "Python", "Python3*", "pythonw.exe"),
            os.path.join(local_appdata, "Programs", "Python", "Python3*", "python.exe"),
        ):
            raw.extend(sorted(glob.glob(pattern), reverse=True))

    for name in ("pythonw.exe", "python.exe", "pyw.exe", "py.exe"):
        found = shutil.which(name)
        if found:
            raw.append(found)

    if python_home_hint is not None:
        for name in ("pythonw.exe", "python.exe", "pyw.exe", "py.exe"):
            raw.append(str(Path(python_home_hint).expanduser() / name))

    return _existing(raw)


def first_working(candidates: Iterable[str]) -> str:
    for exe in candidates:
        if tk_python_ok(exe):
            return exe
    return ""
