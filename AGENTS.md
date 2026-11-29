# AGENTS.md · 改动导航

给 AI/协作者的最小阅读地图：先按「改哪里」定位文件，只读相关函数，不要整文件通读。

## 不要读（与改动无关）

| 路径 | 原因 |
| --- | --- |
| `vendor/` | Tcl/Tk 运行时兜底，靠拾光窗口间接使用，改业务不涉及 |
| `.codegraph/` | CodeGraph 本地索引数据库 |
| `.tmp-tests/` `.pytest_cache/` `.ruff_cache/` `__pycache__/` | 测试与缓存产物 |
| `i18n/*.json` | 只在改文案时读对应 key |
| `static/index.html` 的 CSS（7–471 行） | 只在改样式时读 |
| `config.schema.json` | 只在增删配置项时读 |

`__init__.py` 约 3.6k 行：先用 Grep 定位方法名，再按行号局部读，不要整文件加载。

## 改哪里

| 需求 | 文件 |
| --- | --- |
| 章节编排、日记生成 | `chronicle/chapter.py`、`chronicle/diary.py` |
| 落盘/去重/检索/文件路径 | `chronicle/store.py`；编号与按序号取原文在 `chronicle/reader.py` |
| 轮次模型、宿主消息归一 | `chronicle/models.py`、`chronicle/harvest.py`、`chronicle/host_store.py` |
| 备忘录与章节标题 | `chronicle/memo.py` |
| 模型请求/重试/端点解析 | `chronicle/llm.py` |
| 时间胶囊 | `chronicle/capsule.py` + `routers/capsule.py` |
| 放映厅状态机/观后感 | `chronicle/screening.py`、`chronicle/screening_review.py` + `routers/screening.py` |
| 拾光对话目录 | 纯逻辑 `chronicle/catalog.py`；Tk 窗口 `chronicle/catalog_window.py` |
| 配置解析/热更新 | `chronicle/config.py`，字段默认值在 `plugin.toml` 与 `config.schema.json` |
| 某个前端入口（HTTP/ ui.action） | `routers/<功能域>.py`，每个 Router 只放 `@plugin_entry`，状态仍在主类 |
| 猫娘工具 `chronicle`（5 个 action） | `__init__.py`：`tool_chronicle` → `_run_chronicle_action` |
| 宿主面板 | `ui/panel.tsx` |
| 浏览页 | `static/index.html`（内联 CSS + JS 单文件） |

## 关键结构

- `routers/*.py`：按功能域拆分的入口，通过 `PluginRouter` 注册，经 `self.main_plugin` 访问主类状态。
- `chronicle/*.py`：纯逻辑，只依赖标准库，不 import `plugin.sdk`，可脱离宿主单测。
- 数据目录：`raw/`（原始 JSONL，只追加）、`chapters/`、`diary/`、`neko_diary/`、`capsules/`、`screenings/`、`images/`。
- 插件仅暴露 1 个 LLM 工具 `chronicle`（read_diary/write_diary/write_capsule/read_capsule/get_turn）。

## 验证

```powershell
python -m unittest discover -s tests -t .
python -m py_compile __init__.py   # 单文件语法检查
```

本仓库测试是 `unittest`；直接用 `pytest` 会因缺少宿主 `plugin` SDK 在收集阶段失败。
