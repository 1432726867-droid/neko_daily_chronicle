"""按符号定位代码：不用读完整个文件，先查「哪个类/函数在第几行」。

用法（在插件目录下）：

    python tools/symbols.py                     # 列出全部符号（按文件分组）
    python tools/symbols.py 记忆卡 cards         # 只看路径或符号名命中关键词的部分
    python tools/symbols.py --file routers/     # 只看某些文件（可给多个前缀）
    python tools/symbols.py --tests 序号         # 连 tests/ 一起搜

输出格式：``   行号  Kind name``，Kind 为 class / def / async def。
行号只对当前工作区有效；代码改动后重跑一次即可，不必手抄进文档。
"""

from __future__ import annotations

import argparse
import ast
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKIP_DIRS = {"__pycache__", ".tmp-tests", ".git", ".codegraph", ".pytest_cache", ".venv", "vendor", "dist"}


def iter_files(include_tests: bool):
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if not include_tests and rel.parts[0] == "tests":
            continue
        yield path, rel.as_posix()


def docstring_head(path: pathlib.Path) -> str:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return ""
    doc = ast.get_docstring(tree) or ""
    for line in doc.splitlines():
        line = line.strip()
        if line:
            return line[:70]
    return ""


def symbols(path: pathlib.Path):
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            yield node.lineno, "class", node.name
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            kind = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            yield node.lineno, kind, node.name


def main() -> int:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("keywords", nargs="*", help="路径或符号名里包含的词")
    parser.add_argument("--file", action="append", default=[], help="只搜这些路径前缀")
    parser.add_argument("--tests", action="store_true", help="连 tests/ 一起搜")
    args = parser.parse_args()

    keywords = [k.lower() for k in args.keywords]
    prefixes = [p.replace("\\", "/").lstrip("./") for p in args.file]
    hits = 0
    total = 0
    for path, rel in iter_files(args.tests):
        if prefixes and not any(rel.startswith(p) for p in prefixes):
            continue
        rows = list(symbols(path))
        total += len(rows)
        if keywords:
            path_hit = any(k in rel.lower() for k in keywords)
            rows = [r for r in rows if path_hit or any(k in r[2].lower() for k in keywords)]
            if not rows and not path_hit:
                continue
        elif not rows:
            continue
        print(f"\n{rel}  —  {docstring_head(path)}")
        for lineno, kind, name in rows:
            print(f"{lineno:>6}  {kind:<9} {name}")
        hits += len(rows)

    print(f"\n共 {total} 个符号；本次命中 {hits} 个。")
    return 0 if hits else 1


if __name__ == "__main__":
    sys.exit(main())
