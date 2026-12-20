# neko_window_host

N.E.K.O 插件共用的「桌面悬浮窗宿主」。

## 为什么有它

插件 worker 是 Nuitka 打包过的内嵌 Python：有 `_tkinter.pyd`，但缺
`tkinter/font.py` 和 Tcl 脚本库，`tk.Tk()` 在插件进程里**必然失败**。
所以凡是画窗的插件，都必须把窗口放到一个「完整 Python」的子进程里，插件只当数据后端：

```
插件进程（业务/数据）  ──127.0.0.1 socket JSON 行──  宿主进程（真 Tk）
     WindowHost                                      runner.py + window_host_app.py
```

这一层以前每个插件各写一份（`catgirl_daily_planner/clock_host.py`）。
现在统一到这里。

## 目录

| 文件 | 跑在哪 | 作用 |
| --- | --- | --- |
| `host.py` | 插件进程 | `WindowHost`：拉起子进程、握手、按白名单应答 RPC、发下行命令 |
| `env.py` | 两边 | 找带完整 Tk 的 Python、洗环境变量、探测 `tkinter.font` |
| `log.py` | 两边 | `{}` 占位符风格的宿主日志 |
| `bridge.py` | 子进程 | JSON 行通道（RPC + 命令队列） |
| `api.py` | 子进程 | `PluginAPI`：窗口眼里的 plugin 对象（字段本地快照 / 方法走 RPC） |
| `runner.py` | 子进程 | 通用入口：import 插件的 `window_host_app`、建窗口、泵命令 |

## 协议

每行一个 JSON：

```
子 → 插件: {"rpc": 3, "fn": "catalog_search", "args": ["猫"], "kwargs": {"limit": 5}}
插件 → 子: {"rpc": 3, "ok": true, "result": [...]}
插件 → 子: {"cmd": "show", "query": "猫"}
子 → 插件: {"event": "ready"} / {"event": "dead", "error": "..."}
```

`handlers` 的键就是白名单，不在里面的 `fn` 一律回 `fn not allowed`。

## 接入一个插件（三步）

1）插件目录下写 `window_host_app.py`（子进程侧，可以放心 `import tkinter`）：

```python
def create_window(api):
    from my_plugin.window import MyWindow
    return MyWindow(api)          # api 提供 cfg / store / logger / RPC 方法

def map_command(cmd):             # 可选
    if cmd.get("cmd") == "show":
        return ("show", str(cmd.get("query") or ""))
    return None
```

2）插件侧建宿主（一般放在「打开窗口」的方法里）：

```python
from neko_window_host import WindowHost

host = WindowHost(
    plugin_id="my_plugin",
    plugin_dir=Path(__file__).resolve().parent,
    app_module="window_host_app",
    handlers={"search": self.search, "load_day": self.load_day},
    fields={"cfg": dataclasses.asdict(self.cfg), "store": {"root": str(self.store.root)}},
    logger=self.logger,
    log_path=Path(__file__).resolve().parent / "window_host.log",
    python_hint=r"D:\N.E.K.O\bandd\.venv\Scripts",   # 首选解释器目录，可省略
)
host.start()                      # True = 窗口已就绪
host.send({"cmd": "show", "query": "今天"})
```

3）窗口代码只认 `plugin` 对象的形状，保持原样即可：

```
plugin.cfg.xxx          -> 本地快照（AttrDict，只读）
plugin.store.root       -> 本地快照
plugin.logger.info(...) -> 宿主日志
plugin.some_method(...) -> RPC 回插件进程（必须出现在 handlers 里）
```

## 已踩过的坑（都已在代码里处理）

- **`Module use of python311.dll conflicts`**：`python -c` 会把 cwd 放进
  `sys.path`，而插件 worker 的 cwd 常是 N.E.K.O 的 `RESOURCES\bin`，那里有
  3.11 编的 `_tkinter.pyd`。探测必须切到临时目录跑。
- **`PYTHONHOME/PYTHONPATH` 污染**：一律剥掉，PATH 里带残缺 tkinter 的目录也剔除。
- **探测别当门槛**：探测只是排序，全挂了也要按原顺序硬试一次
  （`pythonw.exe` 探得过、`py.exe` 常常探不过，别让探测本身造成失败）。
- **窗口对象自建线程**：现有窗口都是「外部线程只 put 队列」，所以
  `map_command` 返回值直接进 `window._queue`（或窗口自己的 `inject()`）。

## 环境变量

- `NEKO_WINDOW_PYTHON`：指定解释器或目录，多个用 `os.pathsep` 分隔，优先级最高。

## 打包：插件要自带一份副本

`shared/` 是开发期的源码真身；插件发布包是独立 zip，装到别人机器上不一定有
`shared/`，所以每个用它的插件都要把包 **vendor** 进自己目录：

```
<plugin>/vendor/neko_window_host/     ← 从 shared 同步过来的副本
```

加载顺序固定为「插件 `vendor` 优先 → `shared` 兜底」，
所以开发期改 `shared` 立刻生效，发布前同步一次即可。

编年史插件里的同步脚本：

```bash
python tools/sync_window_host.py           # 同步
python tools/sync_window_host.py --check    # 只比对（CI/发版前用，有差异退出码 1）
```

打包用的 `tools/package_plugin.py` 会整目录复制（只排除 `__pycache__` 等），
所以 vendor 里的副本会自动进 zip，**不需要额外改打包配置**。

