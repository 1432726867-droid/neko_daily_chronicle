"""neko_daily_chronicle 的测试包。

测试只依赖标准库，因此在没有 N.E.K.O SDK 的环境里也能直接跑：

    python -m unittest discover -s tests -t . -v

临时目录统一走插件目录下的 ``.tmp-tests/``（不用 ``tempfile.mkdtemp``：它在部分受限
环境下会生成无法继续写入的目录），进程退出时整体清掉，避免留下成百上千个空的
``case-*`` 目录把 Glob/Grep 拖慢。
"""

import atexit
import gc
import pathlib
import shutil
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TMP_ROOT = ROOT / ".tmp-tests"


@atexit.register
def _cleanup_tmp_root() -> None:
    """测试进程结束时收掉 .tmp-tests（只在正常退出时；被强杀时留着也无妨）。"""
    gc.collect()  # 先把没关的 sqlite 连接收掉：Windows 上文件句柄没释放就删不掉 store.db
    shutil.rmtree(TMP_ROOT, ignore_errors=True)
    if TMP_ROOT.exists():
        for path in sorted(TMP_ROOT.rglob("*"), reverse=True):
            try:
                if path.is_file():
                    path.unlink()
                else:
                    path.rmdir()
            except OSError:
                pass
        shutil.rmtree(TMP_ROOT, ignore_errors=True)
