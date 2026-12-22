# KNOWLEDGE.md · 知识目录

> **这一页是给"下一个 AI"看的入口。**一个新对话里被要求改功能时，先在这里定位，再只读那一段代码。
> 不要整读 `__init__.py`（约 6.5k 行）或 `static/index.html`（约 3.7k 行）。
> 行号/行数会随改动漂移；要精确行号就跑 `python tools/symbols.py 关键词`。

## 0. 三步定位法

1. 在 §3「需求 → 位置」找到功能对应的文件与符号名。
2. `python tools/symbols.py <符号名或中文关键词>` 拿到 `文件:行号`（`--file routers/` 可限定目录，`--tests` 连测试一起搜）。
3. `Read` 那一小段（带 `offset` / `limit`），改完再跑 §10 的验证。

判断"这个文件该不该读"看 §4 最后一列。标了 **禁读** 的不要读。

## 1. 这是什么（30 秒）

对外定位（`plugin.toml` 的 `description`）：**赋予猫娘一只记录精灵「叙白」，把属于你与猫娘的记忆留下来——照片、记忆卡、日记一样不落。**
底层仍是"原始对话先行"：把 N.E.K.O 里每天的对话**完整留存**，并按日期产出两样东西：

- `raw/<日期>.jsonl` —— 原始对话，**只追加、永不修改**，唯一事实来源；
- `chapters/<日期>.md` —— 小说式章节（程序只做分场景/排序/标说话人，不编内容）；
- `diary/<日期>.md` —— 第一人称日记（模型写或本地摘要）。

因为原始记录先行，章节/日记随时可以 `build_all` 重算。围着这条线还挂了：放映厅（和猫娘回看某天）、拾光对话目录悬浮窗、时间胶囊、记忆卡、猫娘日记、章节图集。

## 2. 数据流（改动前先认清这条线）

```
采集：@message(source="chat") / bus 轮询 / 宿主 memory store
      → chronicle/harvest.py 归一成 Turn
      → chronicle/store.py   append_raw 去重追加  raw/<日期>.jsonl

每日整理：finalize_tick(600s) → _run_day_pack(昨天)
      material_for（一天一份素材包，最先落盘）→ ① 备忘录补充（新对话→当天记录）
      ② 备忘录整理 ③ 标题 ④ 记忆卡 ⑤ 日记
      全部走 _llm_task（同一 SYSTEM + 同一素材前缀 + 各自尾巴），串行执行
      → chapters/  diary/  +  store.db（备忘录/标题/猫娘日记条目）

历史补录：backfill_tick → _backfill_step（一个心跳补一天，带日配额，失败不扣额度）

读取：routers/search.py 的序号体系（当天第几条）贯穿章节、浏览页、给猫娘的工具
```

## 3. 需求 → 位置

| 你要改的事 | 先看这里 |
| --- | --- |
| 日记正文/语气/字数/分段写 | `chronicle/diary.py`（analyze_day / local 摘要 / 提示词 / `clamp_diary_body` 硬截断）、`chronicle/tasks.py`（`diary_word_limit` / `diary_segment_budget` 按段平分 400 字上限 / `diary_full_task` / `diary_segment_task`）、`chronicle/voice.py`（叙白口吻文案） |
| 一天的任务集与提示词结构（缓存友好） | `chronicle/tasks.py`（`SYSTEM` + 各任务尾巴）、`chronicle/material.py`；顺序在 `__init__.py::_run_day_pack`：素材包 → 备忘录补充 → 备忘录整理 → 标题 → 记忆卡 → 日记；所有日级模型调用都走 `_llm_task(material=同一份素材)`；手动整理备忘录/手动生成记忆卡在已结束日期也调 `_completed_day_material` 复用同一份素材 |
| 章节编排：分场景、时间、标题格式 | `chronicle/chapter.py`（build_index / 场景切分），`chronicle/reader.py`（编号） |
| 备忘录抓取/追加（第一条→前情提要，之后对话生成 / 无模型去重兜底） | `chronicle/memo.py`（write_preface / append_records / append_deduped / split_sections）、`__init__.py::_fetch_memo_once` / `_generate_memo_from_turns`（用模型把新对话改写成第三人称概括句，`tasks.filter_memo_echo` 过滤照抄原文的条目）；旧策略键 `memo_append_mode` 仅兼容保留 |
| 备忘录/标题/猫娘日记条目的存储 | `chronicle/meta_db.py`（SQLite `store.db`） |
| 记忆卡（生成/去重/校验/前端卡片墙） | `chronicle/memories.py`（JSONL 纯逻辑）、`routers/memories.py`（4 个入口 + 后台线程）、`__init__.py::_tidy_memo_content`（整理时顺带补卡） |
| 叙白/猫娘档位（`spirit_tier` 三档：1 叙白模式最省、口令全由叙白直出、猫娘只留写日记/封胶囊 / 2 混合默认、口令直出+猫娘也能调工具 / 3 猫娘模式、清除叙白人设全靠猫娘调工具） | `chronicle/config.py::SPIRIT_TIERS` + `LEGACY_SPIRIT_MODE_TIERS`（旧 `spirit_mode` 自动换算：spirit_only→1、mixed→2、catgirl_only→3；旧 `tool_description_tier` 不再生效统一落回 2）；`__init__.py::_spirit_tier`；`_route_chat_turn` 里 `spirit_on = tier != 3` 统一开关全部 L0 口令；`_run_chronicle_action` 在 1 档下拒绝 `CATGIRL_OWN_ACTIONS`（write_diary/write_capsule）以外的动作并返回 `delegated_to_spirit`；3 档 `_emit_photo` 发图走 `_push_to_catgirl(respond=False)` 且文案不含「叙白」；`chronicle_tool_description(name, tier, master_name)` 三档长度递增（1 档短 / 2 档精简人设无动作小抄 / 3 档中性功能说明无叙白，动作含义放 `CHRONICLE_TOOL_PARAMS` 的 description）；`_sync_tool_description` 同步；schema/plugin.toml/config.example.toml/浏览页「基本」分组都已改 |
| 记忆卡序号 + 按序号/名称调用（「<精灵名> 记忆卡 3」/「记忆卡 油菜花」） | `chronicle/memories.py::assign_seq` / `resolve_card` / `format_card`；口令触发 `__init__.py::_handle_memory_card_call`；工具 `tool_memory_card`（action=memory_card） |
| 「女儿」小实验（启动词/退出词 3+3，完整词出现在句子里即命中；启动只进运行态不当场开口；退出说一句离场的话；每轮用户消息最多插一句、令牌+用户轮数判过期；模型超时/不可用静默；运行态超 1 小时或变猫自动离场；重载延续状态但不主动出声；配置 `daughter_enabled` 完全关闭） | `chronicle/daughter.py`（纯逻辑：资料卡 card.json / 记忆 memory.txt / 状态 state.json，均在数据目录 `daughter/`）；`__init__.py::_daughter_startup` / `_daughter_sync_config` / `_daughter_tick` / `_daughter_on_turn` / `_daughter_worker` / `_push_daughter_line` / `_record_daughter_line`；`_route_chat_turn` 在 `_remember_routed` 后调用 `_daughter_on_turn`（L0 命中时让路）；`route_tick` 顶部检查自动离场；`models.py::ROLE_DAUGHTER`；配置项 `daughter_enabled`（config.py / plugin.toml / config.example.toml / config.schema.json）；浏览页「叙白」旁边的「👧 女儿」按钮（功能开时显示）与 `routers/daughter.py` 的 `daughter_page` / `daughter_save` / `daughter_exit` 三个入口，`routers/config.py` 的 `_status_payload` 多带 `daughter_enabled` |
| 拿照片口令（「叙白把12月18号 第一张照片拿出来」/「最后一张照片发给我」） | `__init__.py::parse_photo_request` / `_parse_photo_index` → `_handle_photo_request`（L0 链在记忆卡口令之后）→ `_emit_photo`（`_xubai_say(..., parts=[image], kind="photo", visible=True)`，图片显示在聊天里）；同天序号口径 = `_image_items` 列表顺序（上传时间倒序，1 起，`item["index"]`），浏览页缩略图左上角 `.idx-tag` 显示「第N张」；工具 `tool_send_image`（action=send_image，date + index）；`_look_images` 清单也带「第N张：」 |
| 记录精灵名字（默认「叙白」，配置 `spirit_name`） / 是否回应叙白（`spirit_auto_reply`，默认 false） / 档位见上一行 `spirit_tier` | `chronicle/config.py`（解析+校验）、`chronicle/voice.py::stamp/stamp_name/tease_line/OPENERS/pick_opener`、`__init__.py::_spirit_name` / `chronicle_tool_description` / `_sync_tool_description` / `_xubai_say`（`spirit_auto_reply=true` 时 whisper 用 `respond`）；浏览器标签与卡片序号在 `static/index.html` |
| 叙白精灵改造（统一「叙白（动作）台词」口吻 / L0 直出 / 你想起专线：不带叙白前缀、写成「你忽然想起……」；其他直出带「叙白（动作）」头 / 点名+日期+条数 / 低功耗三档 / 叙白台词入库 / L1 先调用不重复开口） | 原需求文档已删除，结论并入本表：`__init__.py::_route_chat_turn`（L0 统一入口）、`_handle_remember_cue` / `parse_remember_request`、`_handle_exact_reference` / `_handle_fuzzy_memory` / `_handle_memory_card_call` / `_handle_love_diary_trigger` / `_handle_spirit_diary_write`（`_shy_suffix`→`voice.tease_line` 心情调侃，同一轮最多一句）、`_xubai_say(prefix=False)`（仅「你想起」专线，不加头/不写记录）、`_record_spirit_line`（当天 raw 追加 `（动作）台词`，`role=spirit`、`speaker=叙白`、`source=spirit`，旧记录不动）、`_note_l1_delivery`/`_l1_was_delivered`/`_catgirl_already_said`（猫娘先用 L1 拿到同一条/已说出原文则 L0 不开口，180s 窗口且只认主人本轮开口之后她的发言）、`_catgirl_recent_actions`（开场动作避开她刚写的）、`_harvest_from_bus`、`chronicle_tool_description(name, tier)`；`chronicle/models.py::ROLE_SPIRIT/display_speaker`；`chronicle/voice.py::stamp/tease_line/spoken/OPENERS/pick_opener`（开场动作池 ≤10 汉字按场景随机） |
| 发一条消息猫娘回好几条 / 叙白直出后猫娘又接一句 / 「来自插件的新消息」「任务已完成，请YUI汇报」/ 插件推送该用 respond、read 还是 blind | 先看 §9「宿主推送选型：respond / read / blind」和「整插件退出 Agent 分派」两条。代码位：`__init__.py::_push_to_catgirl`（`ai_behavior` 三选一）、`_xubai_say`（`speak`→`respond`）、`catalog_send_text`（拾光手动送入，另一路）；`plugin.toml` 的 `[plugin] passive`、各 `@plugin_entry(metadata={...})` |
| 低功耗（醒着 1s / 打盹 3s / 睡觉 5s，叫叙白或新消息立刻唤醒） | `__init__.py::POWER_*` 常量、`route_tick`、`_power_state`、`_note_cat_sleep`（宿主 system 提示「变成猫咪的样子」→ sleep，「把你叫/叫回来」→ awake）、`_last_user_ts`/`_cat_sleep` |
| 精灵调用记录（`tool_calls` 审计：参数摘要/结果摘要/耗时） | `__init__.py::_record_tool_call` / `_audit_args` / `_audit_result`、`routers/audit.py`、`static/index.html::loadToolCalls`；正文类参数（text/content/body）永不落盘 |
| 放映厅（状态机/手记/观后感） | `chronicle/screening.py`、`chronicle/screening_review.py`、`routers/screening.py`、前端 `screening_*` 函数 |
| 拾光 · 对话目录悬浮窗 | `chronicle/catalog.py`（纯逻辑）、`chronicle/catalog_window.py`（Tk 窗口，跑在 `vendor/neko_window_host` 子进程，只在开启时启动；tkinter 惰性导入，插件进程不加载 Tk）、`__init__.py::_maybe_open_catalog` / `_catalog_watch_loop` |
| 运行内存（按需加载） | `chronicle/catalog_window.py`（`_LazyModule` 延迟 import tkinter）、`chronicle/llm.py::_urllib`（惰性 urllib）、`chronicle/meta_db.py::_backup`（惰性 zipfile）、`chronicle/store.py::DAY_CACHE_LIMIT` / `__init__.py::TURNS_CACHE_DAYS`（各 8 天） |
| 时间胶囊 | `chronicle/capsule.py`、`routers/capsule.py`、`__init__.py::_notify_due_capsules`；浏览页解锁日期为年/月/日三个输入框（4 位年份自动跳月份），见 `static/index.html` 的 `CAPSULE_DATE_INPUTS` |
| 猫娘自己写的日记（含叙白代笔 `author/author_name`，Markdown 显示「✍ 叙白代笔」） | `routers/cat_diary.py`、`chronicle/store.py::append_cat_diary/_entry_meta_text/_clean_cat_entry`、`chronicle/meta_db.py` 的 entries 表；对话触发见 `__init__.py::_handle_spirit_diary_write` |
| 章节图集/图片记忆/发图给猫娘 | `routers/images.py`、`__init__.py::_image_*` 一族（缩略图、data-url、右键菜单后端） |
| 序号「第 N 条」/取原文/跨天检索 | `chronicle/reader.py`、`__init__.py::tool_get_turn` / `tool_search_chat`；聊天引用解析 `parse_turn_reference`（提到「<精灵名> + 日期 + 条数」可省「第」，如「叙白12月14号115条」）、`_reference_day`（「10月30」这种省「号/日」的写法也认；日期写了却认不出来时不再退回当日）、日期缺省补全 `_normalize_day_text`（缺年→今年、缺月→本月、缺日→当日） |
| 「我说过…吗」的检索默认值 | `__init__.py::tool_look` 与 `_look_*` 系列、配置 `search_default_*` |
| 模型端点/密钥/重试/超时/探测 | `chronicle/llm.py`、`__init__.py::_refresh_llm` / `_probe_llm` / `_record_llm_call`、`routers/config.py` |
| 配置项（新增/改名/校验） | `chronicle/config.py`（解析，非法值回落 + warnings）、`config.schema.json`（浏览页表单）、`plugin.toml` + `config.example.toml`（默认值）—— 四处要同步 |
| 采集不到对话/角色错乱 | `chronicle/harvest.py`、`chronicle/host_store.py`、`__init__.py::_harvest_from_bus` / `_probe_bus` |
| 定时器频率/开关 | `__init__.py` 里 `@timer_interval(id=...)`：`route_tick` 1s（L0 路由；按低功耗状态退避：醒着 1s / 打盹 3s / 睡觉 5s）、`harvest_tick` 60s、`finalize_tick` 600s、`memo_tick` 1800s、`capsule_tick` 3600s、`backfill_tick` |
| 浏览页 UI / 样式 / 弹窗 | `static/index.html`（单文件：CSS 1–563、HTML 从 565、JS 从约 996 起按 `// ──` 分段）；9 个页签在 `.tabs`，顺序：对话记录 / 放映厅 / 章节 / 备忘录 / 日记 / 猫娘日记 / 记忆卡 / 回忆录 / 时间胶囊；「对话记录」顶部快捷按钮：立即补录 / 整理备忘录（选中日期）/ 生成日记 / 生成记忆卡（选中日期）；未选日期先提示，已有结果（整理记录/日记/记忆卡）先弹窗确认，生成时按钮显示进行中状态并在完成后提示；章节不再设手动按钮，打开章节页按需自动排版；顶栏是搜索·相册合集·叙白·模型配置·插件配置 |
| 用户看不懂/要补教程（导出、上传照片、放映、拾光、记忆卡怎么用） | `docs/quickstart.md`（宿主「使用说明」面板就是它；改文案只改这里） |
| 插件描述 / 使用说明（「描述改一下」「教程按新功能更新」） | 描述只在 `plugin.toml` 的 `description`（中文）/ `short_description`（英文）；教程是 `docs/quickstart.md`（同时是宿主「使用说明」面板），改完 `python tools/check_plugin.py` 验资源 |
| 打包/清单/自检 | `tools/check_plugin.py`、`tools/package_plugin.py`、`tools/check_i18n.py` |

## 4. 文件地图

| 路径 | 规模 | 职责 | 读法 |
| --- | --- | --- | --- |
| `__init__.py` | ~6.5k 行 | 插件类本体：生命周期、采集、定时器、日记/章节生成、叙白 L0 直出、图片、胶囊、拾光、模型探测 | **禁整读**。Grep 方法名后局部读 |
| `routers/*.py` | 31–785 行 | 每个文件一组 `@plugin_entry`，只做参数校验与转发，状态在主类 | 按功能域整读，单文件不大 |
| `chronicle/*.py` | 19–1670 行 | 纯逻辑，**不 import `plugin.sdk`**，可脱宿主机单测 | 改算法读这里 |
| `static/index.html` | ~3.8k 行 | 浏览页（内联 CSS+JS 单文件，9 个页签） | **禁整读**。CSS 段不读；JS 按 `// ──` 段名跳读 |
| `static/screening_mini.html` | 491 行 | 放映厅小窗 | 改小窗才读 |
| `tests/*.py` | 共 ~5.5k 行（296 条） | `unittest`；`test_entry_smoke.py` 用替身 SDK 跑整条链路 | 改入口先看对应的 test |
| `tools/*.py` | 40–210 行 | check_plugin / check_i18n / package_plugin / make_demo / **symbols（符号定位）** | 需要时读 |
| `plugin.toml` | 208 行 | 清单、面板/说明声明、`[chronicle]` 出厂默认值 | 改配置项必读 |
| `config.schema.json` | ~975 行 | 浏览页配置表单的描述与分组 | 只按字段名 Grep |
| `config.example.toml` | ~157 行 | 首次运行复制给用户的示例（注释版） | 跟 `plugin.toml` 同步（键必须一一对应） |
| `DEVELOPER.md` / `README.md` | 36KB / 25KB | 面向人和历史背景的文档（含 CHANGELOG） | **不要为定位功能而读** |
| `docs/quickstart.md` | 237 行 | 给用户的使用说明，也是宿主「使用说明」面板（按现功能写的教程） | 改用户可见文案才读 |
| `examples/` | 3 个小文件 | README 引用的示例章节/日记，`tools/make_demo.py` 可重新生成 | 不用读 |
| `vendor/` | 2.4MB | Tcl/Tk 运行时兜底 + `neko_window_host`（**别手改**，用 `tools/sync_window_host.py` 同步） | **禁读**，也不要删 |
| `i18n/*.json` | 各 222 行 | 入口名/描述/字段名的中英文 | 只按 key 改 |

## 5. 入口 id 全表（对外契约，改 id 要同步 i18n 与前端）

`routers/` 下的 `@plugin_entry(id=...)`：

- **chronicle.py**：`harvest_now` `build_day` `build_today` `build_all` `generate_diary` `toggle_memory` `memories` `fetch_memo_now` `save_memo` `save_title` `save_diary` `memo_state` `tidy_memo` `list_days` `read_chapter` `read_diary` `select_day` `backfill_start` `backfill_stop` `backfill_status`
- **search.py**：`recent` `read_day` `search_chat` `search` `capture` `inspect_capture`
- **cat_diary.py**：`cat_write_diary` `cat_read_diary` `cat_list_days` `list_cat_diaries` `cat_search_diary` `cat_diary_stats` `cat_diary_throwback` `cat_update_diary_entry` `cat_delete_diary_entry`
- **memories.py**（记忆卡）：`cards_list` `cards_save` `cards_generate` `cards_status` `cards_stop`
- **screening.py**：`screening_state` `screening_read` `screening_open` `screening_control` `screening_comment` `screening_invite` `screening_reflection` `screening_set_cover`
- **capsule.py**：`capsule_write` `capsule_list` `capsule_nudge` `capsule_read`
- **images.py**：`list_images` `get_image_data` `get_image_thumb` `upload_image` `delete_image` `save_image_memory` `send_image_to_catgirl`
- **config.py**：`status` `dashboard_state` `check_llm` `list_models` `save_models` `fetch_models` `get_config` `save_config`
- **catalog.py**：`catalog_open`（打开拾光窗口，供桌面时钟等其他插件跨插件调用）
- **audit.py**：`tool_calls`

实现在 `entry_<id 名>` 方法（如 `entry_cards_list`），可用 `python tools/symbols.py entry_cards` 定位。

## 6. LLM 工具

只注册 **1 个**：`chronicle`，按 `action` 分发 —— `look`（帮她找）、`read_diary`、`write_diary`、`write_capsule`、`read_capsule`、`get_turn`、`memory_card`（`index` 序号或 `text` 名称模糊匹配，返回 `spoken`）、`send_image`（`date` + `index`，把照片发进聊天）。
入口在 `__init__.py::tool_chronicle` → `_run_chronicle_action`；参数表 `CHRONICLE_TOOL_PARAMS`、描述 `chronicle_tool_description(name)`，精灵名改配置后 `_sync_tool_description()` 会重新通知宿主更新描述。其余 `tool_*` 方法（`tool_look` / `tool_read_diary` / `tool_list_capsules` …）是**内部实现**，不再逐个注册给模型，别照着加新工具。

## 7. 落盘布局（相对插件 data 目录）

| 路径 | 内容 | 可重建 |
| --- | --- | --- |
| `raw/<日期>.jsonl` | 原始对话，只追加 | **否，绝不可删** |
| `chapters/<日期>.md`、`chapters/README.md` | 章节与章节目录 | 是（`build_all`） |
| `diary/<日期>.md`、`diary/README.md` | 日记与日记目录 | 是 |
| `store.db` | SQLite：备忘录、整理标记、章节标题、猫娘日记条目 | 否（用户手写内容在里面） |
| `state.json` | 运行状态（已结算日期等） | 是 |
| `memories.jsonl` | 记忆卡（一张卡一行） | 否 |
| `memories.json` | 回忆录收藏清单 | 否 |
| `capsules/<id>.json` | 时间胶囊，一枚一个 | 否 |
| `screenings/<日期>.json` | 放映进度与手记 | 否（手记是用户写的） |
| `neko_diary/` | 旧版猫娘日记 Markdown，只在首次打开时迁入 `store.db`；现在读时渲染、不再落盘 | 迁移后即可丢 |
| `images/<日期>/` | 章节图集、`thumbs/` 缩略图与 `<文件名>.memory.json` 图片记忆 | 否 |
| `material/<日期>.txt` | 当天素材包缓存（**逐字节稳定，永不重建**；删了会重算并让当天前缀缓存失效） | 是（但别删） |
| `capsule_notified.json` | 已提醒过的胶囊 id，避免重复催 | 是 |
| `catalog_ui.json` | 拾光窗口上次的检索词/开关/窗口尺寸 | 是 |
| `tool_calls/<日期>.jsonl` | 工具/入口调用审计 | 是 |

## 8. 不变量（改代码不能破）

1. **`raw/` 只追加**：去重后 append，任何"修正"都必须靠重算章节/日记，不能回写原始记录。
2. **序号口径唯一**：章节里的 `#12`、浏览页表格、`get_turn`、检索结果共用 `reader.py` 的编号，改动只改一处。
3. **素材包逐字节稳定**：同一天的 `material` 只能生成一次；改提示词拼接顺序会让前缀缓存全部失效（费用与耗时都会涨）。
4. **只在前一天及更早的日期上跑模型任务**（`day < today`），当天数据还在增长。
5. **胶囊到期前不下发正文**；猫娘日记、记忆卡只增不覆盖（`append` 而非重写）。
6. **日记模型不可用就留空**，不自动降级成本地摘要（`diary_engine=auto` 的语义）。
7. **并发**：定时器各跑在独立线程，`@message` 也可能并发；`store` 内已有进程内锁，新写盘路径必须加锁或复用 store 的写方法。

## 9. 已知坑（都真踩过）

- **插件管理器多出空的 `main` 入口**：宿主会给任何带 `static/` 的插件补一个 legacy `main`，所以 `plugin.toml` 的 panel `id` 必须写成 `main` 按 id 去重。改完要 reload 宿主，`GET /plugin/neko_daily_chronicle/surfaces` 验证只剩一条。
- **`ui/panel.tsx` 已删除**：现在只有静态浏览页 `static/index.html`。任何"面板"字样都指浏览页。
- **采集只拿到用户那一半**：`bus.memory` 只有 `user_message`，角色回复只在宿主 `<用户数据根>\memory\<角色>\time_indexed.db`（兜底 `recent.json`）。字段形态见 README「消息总线的角色信息」。
- **测试跑法**：只能 `python -m unittest discover -s tests -t .`；直接用 `pytest` 会在收集阶段因缺宿主 SDK 失败。
- **`tools/check_i18n.py` 必须保持全绿**：它同时查"代码引用了但 json 里没有"和"json 里有但没人用"。新增入口时 key 命名规则是 `entries.<camelCase(id)>.name` / `.description`，字段是 `fields.<name>`；2026-12 已补齐 backfill / cards 两组的欠账。
- **`.tmp-tests/` 是测试临时目录**，测试自己创建；残留可以随手删，不进 git。
- **`static/index.html` 是单文件**：CSS 1–471 行与业务无关，JS 从约 996 行起按 `// ── 段名` 分段，用段名跳读比读全文快一个数量级。
- **配置热更新会重建 store**：`_apply_config` 换新 `ChronicleStore` 前必须先 `self.store.meta.close()`，否则每保存一次配置泄漏一个 sqlite 连接（Windows 上还会一直占着 store.db）。
- **补录入口是并发的**：`route_tick`（1s）与 `harvest_tick`（60s）都会调 `_harvest_from_bus`，靠 `_harvest_busy_lock` 保证同一时刻只跑一个；新增调用方也走这个入口即可，不要绕过锁直接调 `_harvest_from_bus_locked`。
- **称呼不许写死**：工具描述（`chronicle_tool_description(..., master_name=...)`）、叙白文案（`voice.tease_line(..., master_name=...)`）都按 `cfg.master_name` / `cfg.spirit_name` 传入；新增文案一律用参数，不写「主人」「哥哥」。
- **分段写日记必须给边界和前文**：`_llm_diary` 的每段调用共享整份素材前缀，若任务尾巴只给一行 hint，模型会把当天最抓人的场景在相邻两段各写一遍（12-10、12-17 都踩过）。现在 `parse_outline` 严格要求解析出 N 行时间线（不够就退回整篇生成），`build_segment_task` 尾巴带全部时间线 + 已写好的前文；改这段时别把这两样去掉，也别把素材前缀顺序动掉（缓存靠它）。
- **前情提要固定约 100 字**：当天第一次抓到宿主 system 备忘录时，`_summarize_preface` 先把它压成约 100 字（`tasks.preface_task`，走 `_llm_task` 记日志；没模型/失败时 `_clamp_preface_text` 本地按句截断，硬上限约 110 字）再写入【前情提要】。别再把宿主整段 800 字摘要原样塞进去（12-19 实测前情提要比当天记录还长）。
- **备忘录别再直接追抄宿主快照**：宿主 system 备忘录是一整段会被反复改写的滚动摘要，旧版「末段锚点/整行追加」会把它反复堆进当天备忘录（12-17 素材里同一段重复 4 次）。现行设计：当天第一条快照 → `【前情提要】`（之后不再覆盖）；后续记录有模型时 `_generate_memo_from_turns` 用新增对话生成（游标 `state["memo_turns_cursor"]` 按轮次数记），无模型/失败时 `append_deduped` 按句去重只追加新句。整理备忘录（`_tidy_memo_content` / 日包 memo 步骤）只动【当天记录】，【前情提要】原样拼回。
- **备忘录不许再有对话原文**：旧版 `memo_dialogue_task` 写成「时间 谁：做了什么」且没用 `SYSTEM`，模型直接把 `14:36 黄豆粉：原话……` 一行行抄进【当天记录】（12-19～12-22 实测）。现在提示词明确要求第三人称概括、禁止「HH:MM 说话人：」格式和整句引用，并在 `_generate_memo_from_turns` 里用 `tasks_mod.filter_memo_echo` 兜底过滤（全被过滤时判 `echoed_raw`、不推进游标）。整理备忘录的提示词（`memo_task` / `_tidy_memo_content`）同样要求改写成概括句。
- **日记 400 字上限要三处一起管**：只写 `diary_word_limit = 400` 不够——分段任务尾巴原来没有全篇上限、也没被告知每段预算，模型每段写 700 字，12-19 日记正文超过 2000 字。现在 `diary_segment_budget` 把全篇上限按段数平分（400÷3≈133，且不超过 `diary_segment_chars`），骨架任务/分段任务/整篇任务都写明全篇上限，`compose_diary` 再用 `clamp_diary_body` 在句末硬截断到 `diary_word_limit`，保证落盘正文不超限。
- **日级模型任务一律「同一 SYSTEM + 同一素材包 + 各自尾巴」**：`_run_day_pack` 先落盘素材包，再按「备忘录补充 → 备忘录整理 → 标题 → 记忆卡 → 日记」串行调用 `_llm_task`；`_generate_memo_from_turns`（日包内）、`_llm_diary`（含整篇/回退分支）都不能再自己拼一套提示词去调 `achat_completion`，否则前缀缓存只命中一半。今天的临时素材用 `_material_text`（不落盘，免得把半天素材冻住）；只有女儿实时插话、放映厅观后感是独立场景，不走日素材。
- **`diary_source` 两条路线互斥（素材包 v2）**：`chronicle/material.py::build` 只拼统计+当天对话原话（不再夹备忘录）；`build_memo_pack` 只拼统计+当天备忘录（不附原话）。`_llm_diary` 里 `memor`/`auto` 且有当天备忘录时改用 `build_memo_pack`，`transcript` 或没有备忘录时用原话素材。已落盘的旧素材包仍按规则永不重建（新日期才用新格式）。
- **整理结果「差异过大」阈值别用 0.5**：`_text_overlap` 按实义字符集合算重合率，把对话原文概括改写成第三人称后大量原字会被换掉，0.5 会把正常整理判成跑偏（12-22 整理 19 号实测报「差异太大」）。现在统一用 `MEMO_MIN_OVERLAP = 0.2`，两处（日包 memo 步骤、`_tidy_memo_content`）共用。
- **手动「整理备忘录」不再让模型改写整份旧备忘录，而是清空「当天记录」按对话分段重生成**：20 号近 4k 字长备忘录让模型一次改写要 1 分钟以上，40s/90s 预算都会 `Plugin execution timed out`，且原文回声难控。现在 `_regenerate_memo_from_dialogue` 保留【前情提要】，先把「当天记录」清空、游标归零，再循环调用 `_generate_memo_from_turns`（每批约 4500 字、最多 8 条、单次 45s×2），逐批概括追加；全部失败会恢复原备忘录，成功写整理标记。对应入口 `tidy_memo` 超时 600s。自动日包的备忘录整理仍走 `memo_task`（基于共享素材），若日期在 `state["memo_tidy_pause_days"]` 里则跳过（`skipped:paused`），方便暂停某天自动整理后手动测试；手动「整理备忘录」不受影响。
- **「10月30 第156条」不能退回当日**：`_reference_day` 原来只认「10月30号/日」，省了「号」就解析不出日期；句子又带「念」→ `parse_turn_reference` 返回 `("", "第156条")`，`_handle_exact_reference` 把空日期当今天，念出的是今天第 156 条（12-19 用户实测报「取出来的内容不对」）。现在 `_reference_day` 补了 `\d{1,2}月\d{1,2}(?!数字)` 规则，且句子里明显写了日期（`_DAY_HINT_RE`）却解析失败时返回 `None`，不再静默退回当日取错条目。
- **`parse_memo` 去序号不能把年份/时间吃掉**：删掉「- 」后只能用正则剥 `12.` / `12、` / `12)` 这类序号，不能用 `lstrip(数字)` 或带冒号的规则（`2026年…`、`12:10 …` 会被削成 `年…` / `10 …`）。
- **递给猫娘的 inline 图片有硬上限（~390KB 原图）**：宿主 `push_message` 实测 limit=524061B payload，图片走 base64（约 1.33 倍）→ 原图超过 ~390KB 就会 `payload_too_large` 拒收（2026-12-19 12-18 的三张 3~4MB PNG 发图整条 L0/L1 都失败，猫娘只回「照片呢」）。`PUSH_IMAGE_MAX_BYTES` 现为 260KB，超过走 `_ensure_thumb`（480px JPEG 约 30KB），仍超再做 `_shrink_image_bytes`；改发图相关逻辑别再把阈值调大。`_emit_photo` 只有推送成功才 `_mark_l0_delivered`，失败会允许重试。
- **推给猫娘的可见消息会被宿主包成「======[系统通知]」回声再喂回来**：回声在 bus.conversations 里是 unknown 角色，以前会被当成用户消息再跑一遍 L0（12-19 实测叙白发一次照片被自己回声又触发一次，猫娘回复两遍）。现在 `harvest.HOST_PROMPT_MARKERS` 收了 `======[系统通知]`，`_route_chat_turn` 的 active 也滤掉 `looks_like_host_prompt` 文本；`parse_photo_request` 同样拒绝这类文本。
- **L1 工具发图不要再触发一轮回应**：猫娘自己调 `chronicle(action=send_image)` 时 `_emit_photo(..., speak=False)`（whisper → ai_behavior=read），只把图显示在聊天里；L0 口令才 `speak=True`（当前走 respond，宿主会当成新消息要求猫娘再回应一次，这正是「一条消息多条回复」的来源之一；改成 blind 后只显示、不再叫她开口，见下面「宿主推送选型」）。否则宿主把推送当成新消息要求猫娘再回应一次，同一件事答两遍还前后矛盾。
- **`send_image_to_catgirl` 别给模型当工具用**：它是浏览页右键菜单入口（date+filename），模型看到会拿 `filename="第2张照片"` 乱调，成功后宿主还会发「任务已完成，请YUI汇报」→多出一句「插件任务完成啦」。只改 `tr(..., default=...)` 没用：**i18n/zh-CN.json、en.json 里的 `entries.sendImageToCatgirl.*` 会覆盖默认值**，两处都要改成「【浏览页专用】…助手不要调用」。`chronicle` 工具小抄也写了「别调 send_image_to_catgirl 入口」（tier2 描述 636/640，加字要同步删字）。
- **推送目标别再用配置里的猫娘称呼名**：宿主是按真实会话角色名（用户消息 `meta.lanlan`，例如 `YUI`）认归属的，配置里的「黄豆粉」只是称呼；拿它当 `target_lanlan` 每次都会被宿主 `rerouted ... missing, fallback_session=YUI`，耳语/图片会被排进待办 `enqueued callback (passive); next user turn will carry it`，当轮模型看不到、下一轮才补送（12-19 实测：15:46 的图到 15:59 才随消息送进多模态）。现在 `_route_chat_turn` 从用户消息 `meta.lanlan` 学到 `_host_lanlan`，`_target_lanlan` 优先级：宿主当前角色钩子 → 学到的真实名 → 配置称呼名。
- **猫娘先调工具、L0 后到被抑制时，入口也要拦**：12-19 16:40 实测——宿主总线轮询较慢，猫娘 2 秒后先用 `chronicle(get_turn)` 拿到第 71 条，L0 4 秒后才判定「猫娘先一步拿到，叙白不重复开口」而没记 `_spirit_answered`；后台代理 16:40:32 再调 `entry_get_turn` 就不受 `_spirit_answer_for` 约束，又取了一遍原文并发「任务已完成」。现在 `entry_get_turn` 对非 `_from_tool` 调用还检查 `_l1_was_delivered(key)`（猫娘本轮已用工具拿到过）也只回短句；`tool_get_turn` 调入口时带 `_from_tool=True` 绕过入口拦截，由工具自己判重。
- **入口拦截别只认轮次号**：12-19 16:35 实测——叙白当轮可见回答后，中间混进一条被误判为 user 的猫娘消息（`src=bus.conversations`，如「喵呜！（脸瞬间红…）」）把 `_turn_seq` 顶掉，宿主后台代理 16:35:08 再调 `entry_get_turn` 就没被拦住，又取了一遍原文并发「任务已完成」通知。现在 `_spirit_answered[key]` 同时记 `seq`、请求原文和叙白原话：入口用 `_ctx.latest_user_request` 按请求原文比对（去空白标点），猫娘工具没带请求就用轮次号，并把叙白原话交回给她（否则她只拿到短句会说「又已经给过啦？」）。
- **`read` 型推送永远是待办，改目标名也不救当轮**：12-19 16:24 实测——推送目标改成真实角色名 `lanlan=YUI` 后 `rerouted` 警告消失，但日志仍是 `enqueued callback (passive); next user turn will carry it`；上輪 15:59 排队的耳语到 16:24 才补送，猫娘第一句把旧轮当当前说「又问一遍呀」。所以点名叙白的直出不能靠 read 求当轮送达：要猫娘当轮接话只能 `respond`，只要「显示在聊天里、别叫她再开口」用 `blind`（两者都是 `visibility=["chat"]`），见下面「宿主推送选型」。
- **点名口令改可见直出 + 同轮拦截（入口层也要拦）**：精确引用、记忆卡、关键词回忆、叫叙白拿照片的 L0 直出当前走 `speak + visible=True`（`ai_behavior=respond`；12-19 晚建议把可见直出改 blind，见下），并 `_mark_spirit_answered(key)`；同一轮里 `tool_get_turn` / `tool_memory_card` / `entry_get_turn` 查到 `_spirit_answered_this_turn(key)` 只回短句（`tool_get_turn` / `tool_memory_card` 另有 `_turn_seq` + `_llm_turn_delivered` 兜底，同轮第二次再取也回短句）。宿主后台代理会直接以「入口」身份调 `entry_get_turn`（tool_calls 记录 `source=entry`，参数带 `_ctx` 含 `lanlan_name/latest_user_request/run_id`，随后宿主发「任务已完成」系统通知），它绕过 `tool_chronicle` 的 llm 路径，所以入口层必须一起拦。
- **旧坑留档：L0 耳语直出不能让工具回「已经给过」了事**：耳语 `visible=False` 时聊天窗里主人什么都看不到，猫娘工具再拿到短句就会对主人说「叙白说已经给过了」；这也是现在点名口令改可见直出的原因。
- **档位合并成 `spirit_tier` 后旧配置怎么算**：用户配置里若还是旧的 `spirit_mode`，按 spirit_only→1、mixed→2、catgirl_only→3 自动换算；旧的 `tool_description_tier` 不再单独生效，一律落回默认 2 档。三档描述长度必须 1 档 < 2 档 < 3 档（测试 `test_tool_description_token_budget` 锁着），2 档不带动作清单（动作说明只在 `CHRONICLE_TOOL_PARAMS` 的字段 description 里），3 档文案不能出现「叙白」。
- **递给猫娘的日记只给正文**：`diary_body()` 去掉 `# 标题`、`> 心情/关键词/生成声明`、`---`、`### 当天数据` 统计；`_handle_love_diary_trigger`、`tool_love_diary`、`tool_read_diary`（猫娘日记只拼条目正文）已统一。`_day_narrative` / `_happened_note` 用的 `diary_paragraphs` 本来就是正文段。
- **插件入口要标 `metadata` Agent 隐藏，不能只摘一个入口**：12-19 16:45 实测——宿主后台代理在 turn_end 后做 BM25+LLM 筛选（`UserPlugin Stage 1`），扫到 `get_turn` 入口就会自己去调（`source=entry`，带 `_ctx.latest_user_request`），无论入口返回什么，宿主都会发「任务已完成，请YUI汇报」`task_result` 通知并把猫娘再叫起来多回一句；16:58 把 `get_turn` 摘成普通方法后，代理立刻改选 `read_day` 入口，问题照旧。宿主 `DirectTaskExecutor._is_plugin_entry_agent_hidden` 认入口 `metadata` 里的 `agent_hidden=True`（以及 `agent_exposed` / `llm_exposed` / `agent_auto`），标了之后入口只对浏览页 `action:call` 和内部调用生效，不进自动 Agent 路由（`Pre-filtered plugin(s) with no visible entries` 后整插件被跳过）。现在所有 `@plugin_entry` 都带 `metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False}`；`entry_get_turn` 仍不挂入口（只给猫娘工具 `tool_chronicle(action="get_turn")` 和 L0 直出用）。新增入口记得照抄这行 metadata。宿主文档 `docs/zh-CN/plugins/entries.md`「Agent 能看到哪些入口」与此一致：`agent_hidden=true` 或 `agent_auto` / `agent_exposed` / `llm_exposed` 任一为 false 即不参与，只影响 Agent，浏览页 `action:call` 和内部调用照常。
- **宿主推送选型：respond / read / blind 与「一条消息多条回复」**（2026-12-19 晚据宿主 `main` 分支源码核对：`docs/zh-CN/plugins/push-message.md`、`plugin/server/messaging/proactive_bridge.py`、`app/main_server/character_runtime.py`）：
  - `visibility` 只管**给用户看在哪**：`["chat"]` → `render_chat_blocks` 渲染为带插件来源的聊天气泡（不是猫娘头像/名字）；`[]` 不直接显示。
  - `ai_behavior` 管**模型怎么处理**：`respond` = 进上下文 **且立即起一个新回合**（`proactive_bridge` 映射 `delivery_mode=proactive` → `submit_proactive_callback`）；`read` = 进上下文、不打断（文本会话走 `enqueue_agent_callback` 队列，下一次用户开口才带上）；`blind` = **不进模型上下文、不起回合**（`character_runtime.py` 看到 `blind` 会把 `delivery_mode` 强制改成 `silent`，silent 不入队也不提交主动回调）。
  - 结论：想让叙白直出「只显示在聊天里、不再叫猫娘开口」→ `visibility=["chat"]` + `ai_behavior="blind"`；想保留「她接叙白的话」就得 `respond`，并接受多一条。`result_kind="event"` / `meta.agent.delivery` 只改汇报措辞或直达调用的投递，不改会不会被唤醒；`finish(delivery="silent")` 是不汇报。
  - 12-19 16:58 实机对账：一条用户消息 3 个回合——① 猫娘对用户原话的正常回复（唯一合理的一条）；② 叙白 `speak`→`respond`→ 主日志 `submitting proactive callback` → 16:58:26/28 猫娘回叙白（多出来）；③ Agent 16:58:30 `TRIGGER entry=read_day` → `task_result` 通知「来自插件「对话编年史」的任务已完成，请YUI…汇报」→ 16:58:34～37 又一个回合（多出来）。
  - **现状（截至 12-19 晚整理时）**：`plugin.toml` 还没写 `passive`，`_push_to_catgirl` 还是 `ai_behavior="respond" if respond else "read"`（`__init__.py` 约 2315 行）。待改两处：① `[plugin]` 段加 `passive = true`；② `_push_to_catgirl` 里 `visible=True` 时发 `ai_behavior="blind"`。改完要重载宿主再实测：插件日志 `[xubai] speak 已递送` 仍在、宿主主日志不再出现 `submitting proactive callback` / `TRIGGER entry=`，「任务已完成」系统通知消失。
  - 取舍：`blind` 不进模型上下文，猫娘不知道叙白刚说了什么；她若自己调 `chronicle` 工具拿到同一条，`_spirit_answered` / `_l1_was_delivered` 仍会拦成短句。文本会话下没有「让她知道但不开口」的干净选项（`read` 会排队到下一轮）。
- **整插件退出 Agent 分派：`[plugin] passive = true`**：宿主 `docs/zh-CN/plugins/plugin-toml.md` 写明「纯监听/集成插件可设置 `passive = true`，使其完全不参与 Agent 分派」，`plugin/core/registry.py` 读的就是 `[plugin]` 表的 `passive`（默认 false）。编年史给猫娘的检索已由 `@llm_tool chronicle` 覆盖，不靠喵能力 Agent 自动路由，这比逐个入口 `agent_hidden` 更彻底：整插件不是候选，不跑 BM25+LLM 精选，关键词也不会再把这一轮送进事后检查。它只影响 Agent，浏览页 `action:call`、其他插件调用、工具调用照常。
- **插件 `keywords` 是正则、而且会触发事后检查**：宿主文档 `docs/zh-CN/architecture/agent-system.md`「事后检查」写：用户发起的一轮结束后，若她没调会动手的工具，主服会发 `turn_check_request`；「用户原话命中任一插件关键词」是进入检查的信号之一。插件 `keywords` 里的「对话」「记录」「日记」「备忘录」「回忆」都是日常词，只要插件仍参与 Agent 分派，普通聊天也可能被挑中入口 → `task_result` → 多一句「任务已完成」。设 `passive = true` 或全部入口 `agent_hidden` 后才不进候选。`result_kind="event"` 只能把「任务已完成，请汇报」换成「新消息，请回应」，仍会起一个回合。

## 10. 验证与交付

```powershell
python tools/check_plugin.py                              # 清单/入口/资源/全部文件可编译
python tools/check_i18n.py                                # 入口名/字段名中英文是否对齐（必须全绿）
python -m unittest discover -s tests -t .                 # 296 条：单元 + 入口冒烟（约 6 分钟）
python -m py_compile __init__.py                          # 单文件语法
python -m ruff check . --select F,B                       # 只看真问题；vendor/ 的告警是同步副本，别手改
python tools/symbols.py <关键词>                           # 新对话里重新定位用
```

改完源码必须让宿主 reload 才生效（插件管理器重载，或 `POST /plugin/neko_daily_chronicle/reload`）。需要交付安装包时用 `python tools/package_plugin.py`（N.E.K.O 必须在运行）。

## 11. 这个目录的维护约定

- 改了功能，**同步 §3 对应行**（关键词要写用户会说的话）和 §4 的规模/职责；改入口 id 必须同步 §5、`i18n/*.json` 和 `static/index.html` 的调用点。
- 新增可选产物（缓存、日志、临时目录）**立刻加进 `.gitignore`**，否则下个 AI 会把它当源码。
- 可以随时删除：`__pycache__/`、`.pytest_cache/`、`.tmp-tests/`、`.screenshots/`、`dist/`、`.codegraph/`（都可重建）。
- 不要删除：`vendor/`（拾光窗口的 Tk 兜底）、`examples/`（README 引用）、`raw/` `store.db` `capsules/` `screenings/` 等用户数据。
- 文档分工固定，别再加新文件：`README.md`（怎么用 + 实测结论）、`docs/quickstart.md`（用户入门）、`DEVELOPER.md`（架构与 CHANGELOG，只往里追加变更记录）、`KNOWLEDGE.md`（这份，给 AI 定位）。给 AI 的入口页只有这一份。

## 12. 发布指南（新窗口只说「发布」即可执行）

> 这一节是给 AI 的执行手册：在新窗口里说「发布」（可带版本号），按 §12.0 → §12.9 顺序做完，
> 不需要再问用户任何问题。所有路径、地址、通过标准都在这里。

### 12.0 固定信息与触发规则

| 项 | 值 |
| --- | --- |
| 插件目录 | `d:\N.E.K.O\.neko-plugin-installations\plugins\neko_daily_chronicle` |
| 仓库地址 | `https://github.com/1432726867-droid/neko_daily_chronicle.git`（remote `origin`，分支 `main`） |
| 发布方式 | 推 `v*` 标签 → `.github/workflows/release.yml` 自动构建并发布 GitHub Release |
| 产物 | `<id>.neko-plugin`、`market-evidence.json`、`<id>.market-release-check.txt` |
| stable 判定 | `draft=false` 且 `prerelease=false` |

触发规则：

- 用户说「发布」但没给版本号 → 当前 patch +1（例：0.3.1 → 0.3.2）。
- 用户给了版本号 → 直接用；`plugin.toml` 与标签必须逐字一致（`v0.3.2` ↔ `0.3.2`）。
- 用户说「先不发布」→ 只做到 §12.2 为止，不提交、不打标签。

### 12.1 版本号同步（5 处，缺一不可）

| 文件 | 改什么 |
| --- | --- |
| `plugin.toml` | `[plugin].version` |
| `pyproject.toml` | `[project].version` |
| `DEVELOPER.md` | 开头「版本：」+ 变更记录表顶部追加一行（日期/版本/摘要/涉及文件） |
| `README.md` | 「验证状态」里的当前版本；测试数量变了也一起改 |
| `KNOWLEDGE.md` | §4 或 §10 里的测试条数（仅当数量变化） |

标签与版本不一致会直接导致 CI 拒绝（`Release tag must match ...`）。

### 12.2 发布前测试（硬门槛，全过才允许发布）

按顺序执行，**任何一项不过就停下修，不允许跳过或寄希望于 CI**：

| # | 命令 | 通过标准 |
| --- | --- | --- |
| 1 | `python tools/check_plugin.py` | 末尾 `0 个错误，0 个提醒` |
| 2 | `python tools/check_i18n.py` | `zh-CN.json` / `en.json` 的 key 全部对得上 |
| 3 | 见下方 Ruff 命令 | `All checks passed!` |
| 4 | `python -m unittest discover -s tests -t .` | 末尾 `OK`（当前 296 条，约 7 分钟） |
| 5 | 可选但推荐：§12.7 官方 `check --release` | `[OK] ... passed`、`tests=passed`、`payload_hash_verified=True` |

Ruff 必须用 CI 的**完全相同参数**（仓库里的 `ruff.toml` 在 CI 不生效）：

```bash
python -m ruff check --ignore-noqa --isolated --no-respect-gitignore \
  --target-version py311 --line-length 120 --select E4,E7,E9,F,I --exclude vendor .
```

测试失败时的判断原则：

- 断言失败先看是不是**本次改动的预期行为**变了（例如默认值从开改成关），是就改测试；
- 不是预期行为 → 是代码回归，修代码，不要改测试迁就。

### 12.3 提交并推送

```bash
git status --short          # 确认只有本次改动
git add -A
git commit -m "release: v0.3.2"
git push origin main
```

GitHub 连接可能间歇失败（`Connection was reset` / `Failed to connect`）：
**最多重试 8 次，间隔 5–20 秒**，成功判断以 `git status -sb` 不再显示 `ahead` 为准。

### 12.4 打标签并触发发布

```bash
git tag -a v0.3.2 -m "对话编年史 v0.3.2"
git push origin v0.3.2      # 触发 release.yml
```

推送后确认标签在远程：

```bash
git ls-remote --tags origin | grep v0.3.2
```

### 12.5 等待 CI 并验收（必须做完才算发布成功）

Actions 会跑 3 条：`Verify`（main）、`Verify`（tag）、`Release`（tag），一般 10–15 分钟。

验收清单：

1. 三条 run 全部 `completed / success`；
2. Release 页面 `draft=false`、`prerelease=false`；
3. 附件 3 个：`<id>.neko-plugin`、`market-evidence.json`、`<id>.market-release-check.txt`；
4. 安装包大小与本地一致量级（约 0.5 MB），`market-release-check.txt` 里没有 `[ERROR]`。

可用 GitHub API 快速确认（无需登录）：

```bash
curl -s "https://api.github.com/repos/1432726867-droid/neko_daily_chronicle/actions/runs?per_page=3"
curl -s "https://api.github.com/repos/1432726867-droid/neko_daily_chronicle/releases/tags/v0.3.2"
```

### 12.6 常见失败与处理

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `startup_failure`，0 个 job | 调用方缺 `id-token: write` / `attestations: write` | 按官方模板补 `permissions` |
| Ruff 失败 | CI 用 `--isolated`，本地按 `ruff.toml` 跑绿不算数 | 用 §12.2 的命令重跑并修 |
| `must declare seconds > 0` | `@timer_interval(seconds=常量)` | 改成字面量（如 `seconds=300`）并删常量 |
| `Release tag must match` | 标签与 `plugin.toml` 版本不一致 | 改版本号或重打标签 |
| 权限 warning / error | 代码扫描到未声明的权限 | 见 §12.8 |
| 标签已推但 CI 失败 | 工作流跑的是标签指向的旧提交 | 修完 `git tag -f -a vX.Y.Z ...` + `git push -f origin vX.Y.Z` |
| 本地打包 `unsafe compression ratio` | 目录里有 `.codegraph/`、`window_host.log` | 打包前移出，打完放回（CI 干净 checkout 不受影响） |

### 12.7 本地复现官方检查（可选，最省排查时间）

```bash
git clone --filter=blob:none --depth 1 --sparse https://github.com/Project-N-E-K-O/N.E.K.O.git neko-src
cd neko-src && git sparse-checkout set plugin config utils
# 把插件复制到 plugin/plugins/neko_daily_chronicle（剔除 .git / 缓存）
python -m plugin.neko_plugin_cli.cli check -r neko_daily_chronicle --skip-tests   # ≈ verify
python -m plugin.neko_plugin_cli.cli check -r neko_daily_chronicle                # ≈ plugin-tests
```

注意：宿主 root `conftest.py` 依赖 `tests/clock_guard.py`、`tests/fake_clock.py`、
`tests/real_data_write_guard.py`、`tests/process_isolation.py`、`tests/storage_root_env_guard.py`，
稀疏检出时需补齐，否则报 conftest ImportError；跑测试还需要 `pytest-randomly`、`pytest-timeout`、`pytest-asyncio`。
验证完删掉 `neko-src`。

### 12.8 权限声明维护

`plugin.toml` 顶层 `[permissions.require]` / `[permissions.ask]` 必须覆盖代码扫描到的权限，每条带 `reason`：

- `require`：核心功能必需，不要写 `background`；
- `ask`：可选功能，可加 `background = true` + `background_reason`；
- 当前插件声明：`system.fs:read`、`system.fs:write`、`system.env:read`、
  `plugin_sdk.main_agent.messages:push`（require），`system.network:connect`（ask）。

新增/删除功能后，若扫描到的权限集合变化，必须同步这张表；官方已说明未来缺声明会从 warning 升级为 error。

### 12.9 市场投稿表单填法

| 字段 | 填什么 |
| --- | --- |
| 仓库地址 | `https://github.com/1432726867-droid/neko_daily_chronicle` |
| 插件 ID | 自动读取 `plugin.toml`，不用填 |
| 仓库内目录 | 留空（`plugin.toml` 在仓库根目录） |
| 安装包附件 | 只有一个 `.neko-plugin` 时留空；同一 Release 有多个包时填附件全名 |

不要手动改 Release 附件名，必须由标准发布流程生成。
