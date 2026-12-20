#!/usr/bin/env python3
"""把公共包 ``shared/neko_window_host`` 同步到插件自带的 ``vendor`` 里。

为什么要有这一份副本：
    插件打包后是独立 zip，装上时 ``.neko-plugin-installations/shared`` 不一定存在。
    所以发布版的插件必须自带一份宿主包。

用法：
    python tools/sync_window_host.py           # 同步（改 shared 后跑）
    python tools/sync_window_host.py --check    # 只比对，有差异退出码 1
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
VENDOR = PLUGIN_DIR / "vendor" / "neko_window_host"
SHARED = PLUGIN_DIR.parent.parent / "shared" / "neko_window_host"
PATTERNS = ("*.py", "README.md")


def _files(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not root.is_dir():
        return out
    for pattern in PATTERNS:
        for path in sorted(root.glob(pattern)):
            if path.name.startswith("."):
                continue
            out[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--check", action="store_true", help="只比对不写入")
    args = parser.parse_args(argv)

    if not SHARED.is_dir():
        print(f"找不到公共包源码：{SHARED}")
        return 2

    source = _files(SHARED)
    target = _files(VENDOR)
    if source == target:
        print(f"已同步（{len(source)} 个文件）：{VENDOR}")
        return 0

    diff = sorted(
        name for name in set(source) | set(target) if source.get(name) != target.get(name)
    )
    if args.check:
        print("vendor 副本与 shared 不一致：" + ", ".join(diff))
        return 1

    VENDOR.mkdir(parents=True, exist_ok=True)
    for name in diff:
        src = SHARED / name
        dst = VENDOR / name
        if name in source:
            shutil.copy2(src, dst)
        elif dst.exists():
            dst.unlink()
    shutil.rmtree(VENDOR / "__pycache__", ignore_errors=True)
    print(f"已同步 {len(diff)} 个文件到 {VENDOR}：" + ", ".join(diff))
    return 0


if __name__ == "__main__":
    sys.exit(main())
