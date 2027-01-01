# KNOWLEDGE.md · 知识目录

> **这一页是给"下一个 AI"看的入口。**一个新对话里被要求改功能时，先在这里定位，再只读那一段代码。
> 不要整读 `__init__.py`（约 8.57k 行）或 `static/index.html`（约 4.66k 行）。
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

每日整理：finalize_tick(600s，只在 18:00–21:00 动模型；当天开工时刻在 18:00–20:00 随机挑
      一刻，`_finalize_target_ts`，掷完写 state.finalize_schedule.target_ts)
      → _run_day_pack（节奏外壳：整包把单闸最小间隔抬到 20s，错开 4 请求/分钟的限流窗口）
      → _run_day_pack_tasks(昨天)
      material_for（一天一份素材包，最先落盘）→ ① 备忘录补充（新对话→当天记录）
      ② 备忘录整理 ③ 标题 ④ 记忆卡 ⑤ 礼物 ⑥ 日记
      全部走 _llm_task（同一 SYSTEM + 同一素材前缀 + 各自尾巴），串行执行
      → chapters/  diary/  +  store.db（备忘录/标题/猫娘日记条目）
      完成/失败只写插件日志，不再向猫娘播报「都收好了」这类耳语

历史补漏：backfill_tick(3600s) → _backfill_step（5 天一个周期；只在 18-21 点动模型，
      一次最多补 5 天；插件中途没开、错过周期就在下次窗口把漏掉的日期一起补，state.backfill_job.runs 留最近 20 次运行记录）

读取：routers/search.py 的序号体系（当天第几条）贯穿章节、浏览页、给猫娘的工具
```

## 3. 需求 → 位置

| 你要改的事 | 先看这里 |
| --- | --- |
| 日记正文/语气/字数/分段写 | `chronicle/diary.py`（analyze_day / local 摘要 / 提示词 / `clamp_diary_body` 硬截断）、`chronicle/tasks.py`（`diary_word_limit` / `diary_segment_budget` 按段平分 400 字上限 / `diary_full_task` / `diary_segment_task`）、`chronicle/voice.py`（叙白口吻文案） |
| 漏调用纠正 / 叙白代笔（2026-12-31 改） | 叙白不再主动催她写日记（`_handle_diary_moment` 已删）。`__init__.py::_handle_diary_intent` 只在她嘴上说「记进日记」却没调用工具时补一句「刚才说要记下的那段，还没落到日记里」，30 分钟冷却，**不教用法、不给动作选项、不附原话**（调用契约常驻 `chronicle` 工具描述）。`_handle_catgirl_diary_record` 认她 assistant 回复里的 `CATGIRL_RECORD_CUES`（「帮我记 / 替我记 / 让叙白记」…），**只看这句话本身是不是代笔请求，不再依赖「叙白刚催过」的时间窗口**；正文由 `_catgirl_record_content` 取：引号里的原话 > 她上一句 > 主人上一句（她提到「主人说/他说」时优先主人的话），不调模型；可见性跟随当天最后一条条目的 visibility；写前查当天条目是否已有同样内容防双写，成功后关窗口。她自己调 `write_diary` 或主人说「叙白记一下 xxx」时仍走原路径，互不重复 |
| 一天的任务集与提示词结构（缓存友好） | `chronicle/tasks.py`（`SYSTEM` + 各任务尾巴）、`chronicle/material.py`；顺序在 `__init__.py::_run_day_pack_tasks`：素材包 → 备忘录补充 → 备忘录整理 → 标题 → 记忆卡 → 礼物 → 日记；所有日级模型调用都走 `_llm_task(material=同一份素材)`；手动生成记忆卡也走 `_day_branch_material` 按 `diary_source` 取同一天分支素材 |
| 日包几点跑 / 又撞 429 了 / 用量表的次数按哪天算 | 开工时刻：`__init__.py::_finalize_target_ts`（18:00–20:00 随机，留 1 小时给重试，存 `state.finalize_schedule.target_ts`）；节奏：`_run_day_pack` 外壳把 `self._llm_pacer.min_interval` 抬到 `PACK_REQUEST_GAP_SECONDS`=20s（`_run_day_pack_tasks` 才是正文），拉长不影响缓存价（素材前缀逐字节不变，前缀缓存几小时有效）；用量口径：`_record_llm_call` 里 `day`=**调用发生日**、`target_day`=被整理的那天，`routers/audit.py::entry_llm_usage` 按 `day` 聚合 |
| 章节编排：分场景、时间、标题格式 | `chronicle/chapter.py`（build_index / 场景切分），`chronicle/reader.py`（编号） |
| 备忘录抓取/追加（第一条→前情提要，之后抄宿主 system 记录并按小句去重追加） | `chronicle/memo.py`（write_preface / append_host_snapshot / append_records / append_deduped / split_hidden / archive_records / restore_archived / read_archived / split_sections）、`__init__.py::_fetch_memo_once` / `_remember_host_memo`（最后读到的宿主快照存在 `state["memo_host_seen"]`，只作诊断用，**不再参与去重**）；2026-12-31 改：当天首次抓取写前情提要（尾部 100–200 字）后，**整段剩余小句当场补进【当天记录】**；`append_host_snapshot` 只跟"备忘录已收下的内容"比小句，不再拿上次快照当去重池（旧写法会把"快照有、备忘录没有"的内容永久压住）；不再用对话生成当天记录（旧 `_generate_memo_from_turns` 现在只被分支 2 的重构调用）；旧策略键 `memo_append_mode` 仅兼容保留；抓取只有一个 60 秒心跳 `memo_tick`，三条触发线共用：**宿主对话存储签名变了**（`_take_host_store_change` → `host_store.store_signature`，只看 recent.json / time_indexed.db(-wal) 的 mtime+size，按角色存 `_memo_host_store_sig`）**或** 当天新对话满 `MEMO_TURN_TRIGGER`=20 条 **或** 距上次抓取满 `cfg.memo_fetch_seconds`（默认 30 分钟，`MEMO_FETCH_SECONDS`）兜底就抓一次，抓完条数与时间两条线一起归零（条数在 `_ingest`→`_note_memo_pending` 累计，`_fetch_memo_once`→`_note_memo_fetched` 清零并记 `_memo_last_fetch_ts`，`_memo_fetch_busy` 防重入） |
| 素材选择（整天一条路线，`diary_source`：memor=使用备忘录 / transcript=使用对话 / auto） | `__init__.py::_run_day_pack`（分支判定 `branch`；分支 1：整理备忘录→标题/记忆卡/日记全用 `material.build_memo_pack` 的整理后备忘录，整理步 `material=""` 不挂对话；分支 2：`memo.archive_records` 把原当天记录挪进同文件末尾 `【原记录·已隐藏】`→`_regenerate_memo_from_dialogue` 用对话重构备忘录（重构完不再重复整理，`tasks.memo=skipped:transcript`）→标题/记忆卡/日记全用落盘的对话素材包；两条路线素材互不混用）；`_day_branch_material` 是单日任务的统一入口（手动生成记忆卡也用它，按配置只取备忘录或只取对话）；`_material_for` 发现已落盘的是 v1 混合素材时按当前对话格式临时重建、不覆盖旧文件；选 memor 但备忘录为空/只有前情提要/长度不够时自动切 transcript（兜底：<30 句只查空，30 句 120 字、60 句 240 字、120 句 480 字，按 4 字/句、上限 1500），`_memo_branch_decision` 是唯一判定入口；隐藏存档对 `memo.read()`/界面/素材不可见，`memo.write()` 自动保留，重建失败 `restore_archived` 并记 `state["memo_rebuild_pending"]` 让 finalize 下一拍重试 |
| 备忘录/标题/猫娘日记条目的存储 | `chronicle/meta_db.py`（SQLite `store.db`） |
| 记忆卡（生成/去重/校验/前端卡片墙） | `chronicle/memories.py`（JSONL 纯逻辑）、`routers/memories.py`（4 个入口 + 后台线程；生成时用 `_day_branch_material` + `tasks_mod.cards_task`，校验也针对同一份分支素材）、`__init__.py::_tidy_memo_content`（仅 `memor/auto` 分支整理时顺带补卡；transcript 分支不补，标题/卡片交给日包从对话生成） |
| 叙白/猫娘档位（`spirit_tier` 三档：1 叙白模式最省、口令全由叙白直出、猫娘只留写日记/封胶囊 / 2 混合默认、口令直出+猫娘也能调工具 / 3 猫娘模式、清除叙白人设全靠猫娘调工具） | `chronicle/config.py::SPIRIT_TIERS` + `LEGACY_SPIRIT_MODE_TIERS`（旧 `spirit_mode` 自动换算：spirit_only→1、mixed→2、catgirl_only→3；旧 `tool_description_tier` 不再生效统一落回 2）；`__init__.py::_spirit_tier`；`_route_chat_turn` 里 `spirit_on = tier != 3` 统一开关全部 L0 口令；`_run_chronicle_action` 在 1 档下拒绝 `CATGIRL_OWN_ACTIONS`（write_diary/write_capsule）以外的动作并返回 `delegated_to_spirit`；3 档 `_emit_photo` 发图走 `_push_to_catgirl(respond=False)` 且文案不含「叙白」；`chronicle_tool_description(name, tier, master_name)` 三档长度递增（1 档短 / 2 档精简人设无动作小抄 / 3 档中性功能说明无叙白，动作含义放 `CHRONICLE_TOOL_PARAMS` 的 description）；`_sync_tool_description` 同步；schema/plugin.toml/config.example.toml/浏览页「基本」分组都已改 |
| 记忆卡序号 + 按序号/名称调用（「<精灵名> 记忆卡 3」/「记忆卡 油菜花」） | `chronicle/memories.py::assign_seq` / `resolve_card` / `format_card`；口令触发 `__init__.py::_handle_memory_card_call`；工具 `tool_memory_card`（action=memory_card） |
| 「女儿」小实验（启动词/退出词 3+3，完整词出现在句子里即命中；**启动词当场上场说一句招呼（greet），不留空窗**；招呼与离场都走 `greet_line` / `leave_line` 模板句（不调模型，`card.json` 的 `greet_fallback` / `leave_fallback` 可改）；**主人直呼名字 = 点名，跳过 20 秒冷却立刻接话**；**接话前先等猫娘回完主人这句**（`REPLY_WAIT_SECONDS=6`，`_daughter_wait_for_reply`），再由 `_daughter_focus_lines` 补「主人这句 + 猫娘刚回的那句」喂进 `build_prompt`（流水里已经有的会跳过，不重复占 token），女儿不用猜刚才发生了什么、能接住两个人的话；`_daughter_send_handoff` 在她上场（启动词 / 重载延续 / 重新打开）时发一条不可见的「上场说明」约定（`visibility=[] + read`，一次上场只发一条，离场/关闭复位），read 队列语义让它正好落在**下一轮用户发言开头**：先等艾利自己开口、她说完再接，不许替她回答/编台词/叙述动作；之后 `_daughter_hint_boundary` 每 60 秒兜底补一条同样的边界提示（`visibility=[] + read`，运行态下每轮用户消息都会触发一次）；每轮用户消息最多插一句、令牌+用户轮数判过期；模型超时/不可用静默（**单句调用超时 = min(配置 llm_timeout_seconds, 60s)**；20 秒会把慢模型整轮拖成不吭声，2026-12-29 实测 22 秒超时；同一天还出现过一次约 60 秒才返回的慢请求，几乎撞上限——「已递送/生成失败」日志现在都带耗时，先看耗时再判是慢还是没发）；**接话与记忆整理都不受 18-21 点模型窗口限制**；没接可用模型时启动/打开功能会推送「请先添加模型」提示（`_daughter_model_ready` / `_daughter_notice_no_model`，10 分钟冷却），浏览页女儿弹窗顶部也显示同一条警告；运行态超 1 小时或变猫自动离场；运行态持久化：上次在运行就写进 `state.json`，重载/重启后 `_daughter_startup` 继续保持运行态（1 小时计时从重载重算），不用再说启动词；重载后不主动出声，等下一轮用户消息再插嘴；配置 `daughter_enabled` 完全关闭；五维记忆：近期 recent.json / 事实 facts.json / 反思 reflections.json / 人格 persona.json + 手写 memory.txt，只有「一键整理」调模型，召回纯本地 BM25；**提示词按「稳定 → 追加 → 变化」排（2026-12-29 改造）**：`build_system` = 人设 + 固定说话规则（一次一句 / max_chars / 不旁白，改人设才变），`build_prompt` = 【你记得的事】长期记忆（`_daughter_recall` 上场算一次就冻结）→【刚刚的对话】在场流水（`_daughter_transcript_lines` + `_daughter_append_turn_locked` 只追加、按时间戳从 store 增量补，`trim_transcript` 超 `TRANSCRIPT_CHARS`=2400 字才从最老处整块丢）→【此刻】唯一每轮变的一段，DeepSeek 前缀缓存才吃得到；单句 `max_tokens=daughter_mod.MAX_OUTPUT_TOKENS`（100）；插话与整理的用量都记账（`_record_llm_call`，label = `daughter_chat` / `daughter_facts` / `daughter_reflections`），`llm_calls.jsonl` 与日包缓存命中率里都看得到；卡里 `recent_turns` 现在是流水条数（0=不要流水，其余夹到 20–80，太少等于滑动窗口、缓存每轮都断）） | `chronicle/daughter.py`（纯逻辑：资料卡 card.json / 记忆 memory.txt / 状态 state.json）、`chronicle/daughter_memory.py`（纯逻辑：五维记忆的读写/解析/去重/晋升/衰减/召回，只依赖标准库；`promote_reflections` 规则晋升不调模型）；均在数据目录 `daughter/`，删目录即清数据；`__init__.py::_daughter_startup` / `_daughter_sync_config` / `_daughter_tick` / `_daughter_on_turn` / `_daughter_worker`（插话与整理共用 `_daughter_llm_lock`）/ `_push_daughter_line` / `_record_daughter_line`（台词仍进 raw，role=daughter）/ `daughter_memory_payload` / `daughter_memory_tidy_start` / `_daughter_memory_tidy_worker` / `daughter_memory_delete`；`_route_chat_turn` 在 `_remember_routed` 后调用 `_daughter_on_turn`（L0 命中时让路）；`route_tick` 顶部检查自动离场；`models.py::ROLE_DAUGHTER`；配置项 `daughter_enabled`（config.py / plugin.toml / config.example.toml / config.schema.json）；浏览页「叙白」旁边的「👧 女儿」按钮（功能开时显示）与 `routers/daughter.py` 的 `daughter_page` / `daughter_save` / `daughter_exit` / `daughter_memory_list` / `daughter_memory_tidy` / `daughter_memory_delete` 六个入口，`routers/config.py` 的 `_status_payload` 多带 `daughter_enabled`；摘除清单见 §7 |
| 拿照片口令（「叙白把12月18号 第一张照片拿出来」/「最后一张照片发给我」） | `chronicle/text_parse.py::parse_photo_request` / `_parse_photo_index` → `_handle_photo_request`（L0 链在记忆卡口令之后）→ `_emit_photo`（`_xubai_say(..., parts=[image], kind="photo", visible=True)`，图片显示在聊天里）；同天序号口径 = `_image_items` 列表顺序（上传时间倒序，1 起，`item["index"]`），浏览页缩略图左上角 `.idx-tag` 显示「第N张」；工具 `tool_send_image`（action=send_image，date + index）；`_look_images` 清单也带「第N张：」 |
| 记录精灵名字（默认「叙白」，配置 `spirit_name`） / 是否回应叙白（`spirit_auto_reply`，默认 false） / 档位见上一行 `spirit_tier` | `chronicle/config.py`（解析+校验）、`chronicle/voice.py::stamp/stamp_name/tease_line/OPENERS/pick_opener`、`__init__.py::_spirit_name` / `chronicle_tool_description` / `_sync_tool_description` / `_xubai_say`（`spirit_auto_reply=true` 时 whisper 用 `respond`）；浏览器标签与卡片序号在 `static/index.html` |
| 叙白精灵改造（统一「叙白（动作）台词」口吻 / L0 直出 / 你想起专线：不带叙白前缀、写成「你忽然想起……」；其他直出带「叙白（动作）」头 / 点名+日期+条数 / 低功耗三档 / 叙白台词入库 / L1 先调用不重复开口） | 原需求文档已删除，结论并入本表：`__init__.py::_route_chat_turn`（L0 统一入口）、`_handle_remember_cue` / `chronicle/text_parse.py::parse_remember_request`、`_handle_exact_reference` / `_handle_fuzzy_memory` / `_handle_memory_card_call` / `_handle_capsule_open`（「叙白打开时间胶囊」→ 可见直出）/ `_handle_love_diary_trigger` / `_handle_spirit_diary_write`（`_shy_suffix`→`voice.tease_line` 心情调侃，同一轮最多一句）、`_xubai_say(prefix=False)`（仅「你想起」专线，不加头/不写记录）、`_record_spirit_line`（当天 raw 追加 `（动作）台词`，`role=spirit`、`speaker=叙白`、`source=spirit`，旧记录不动）、`_note_l1_delivery`/`_l1_was_delivered`/`_catgirl_already_said`（猫娘先用 L1 拿到同一条/已说出原文则 L0 不开口，180s 窗口且只认主人本轮开口之后她的发言）、`_catgirl_recent_actions`（开场动作避开她刚写的）、`_harvest_from_bus`、`chronicle_tool_description(name, tier)`；`chronicle/models.py::ROLE_SPIRIT/display_speaker`；`chronicle/voice.py::stamp/tease_line/spoken/OPENERS/pick_opener`（开场动作池 ≤10 汉字按场景随机）。日包完成/失败不再主动播报（2026-12-24 移除 `_xubai_health` 与 `finalize` 两条健康耳语） |
| 发一条消息猫娘回好几条 / 叙白直出后猫娘又接一句 / 「来自插件的新消息」「任务已完成，请YUI汇报」/ 插件推送该用 respond、read 还是 blind | 先看 §9「宿主推送选型：respond / read / blind」和「整插件退出 Agent 分派」两条。代码位：`__init__.py::_push_to_catgirl`（`ai_behavior` 三选一）、`_xubai_say`（`speak`→`respond`）、`catalog_send_text`（拾光手动送入，另一路）；`plugin.toml` 的 `[plugin] passive`、各 `@plugin_entry(metadata={...})` |
| 低功耗（醒着 1s / 打盹 3s / 睡觉 5s，叫叙白或新消息立刻唤醒） | `__init__.py::POWER_*` 常量、`route_tick`、`_power_state`、`_note_cat_sleep`（宿主 system 提示「变成猫咪的样子」→ sleep，「把你叫/叫回来」→ awake）、`_last_user_ts`/`_cat_sleep` |
| 精灵调用记录（`tool_calls` 审计：参数摘要/结果摘要/耗时） | `__init__.py::_record_tool_call` / `chronicle/audit_hook.py::_audit_args` / `_audit_result`、`routers/audit.py`、`static/index.html::loadToolCalls`；正文类参数（text/content/body）与宿主运行上下文（`_ctx` 等下划线参数）永不落盘；弹窗里的动作名、参数键、结果位都走 `TOOLCALL_LABELS` / `TOOLCALL_ARG_LABELS` 显示中文 |
| 放映厅（状态机/手记/观后感） | `chronicle/screening.py`、`chronicle/screening_review.py`、`routers/screening.py`、前端 `screening_*` 函数 |
| 拾光 · 对话目录悬浮窗 | `chronicle/catalog.py`（纯逻辑；`parse_command` 只认 `#拾光`、「打开拾光」、「叙白打开拾光」三种写法，尾部语气词会剔掉，别的说法一律不认以防误触）、`chronicle/catalog_window.py`（Tk 窗口，跑在 `vendor/neko_window_host` 子进程，只在开启时启动；tkinter 惰性导入，插件进程不加载 Tk）、`__init__.py::_maybe_open_catalog` / `_catalog_watch_loop`；开窗要「外部带完整 Tk 的 Python」（宿主内置的残缺），解释器候选由 `_window_python_hint(plugin_dir)` 从插件目录上溯安装根找 `vendor/python` 或 `bandd/.venv/Scripts`（不再写死开发机路径），再交给 `neko_window_host.env` 按 `NEKO_WINDOW_PYTHON`/系统 Python/PATH 兜底；开不起来时 `_open_catalog_async` 退回 `_catalog_text_fallback`（文字拾光），失败原因经 `_catalog_reason_text` 翻成人话（`no_python_with_tk` / `spawn_failed` / `tk_*` / `timeout`）；缺 Python 这类失败（`_python_needs_install`）会先 `_prompt_python_install` 弹一次 Windows 原生对话框（`_ask_install_python`，ctypes 调 `MessageBoxW`，不依赖 Tk；`PYTHON_PROMPT_COOLDOWN`=3600s 冷却），点「是」用默认浏览器打开 `PYTHON_DOWNLOAD_URL`（python.org 下载页） |
| 运行内存（按需加载） | `chronicle/catalog_window.py`（`_LazyModule` 延迟 import tkinter）、`chronicle/llm.py::_urllib`（惰性 urllib）、`chronicle/meta_db.py::_backup`（惰性 zipfile）、`chronicle/store.py::DAY_CACHE_LIMIT` / `__init__.py::TURNS_CACHE_DAYS`（各 8 天） |
| 时间胶囊（含「叙白打开时间胶囊」→ 叙白可见直出到期正文） | `chronicle/capsule.py`、`routers/capsule.py`、`__init__.py::_notify_due_capsules`（到期提醒，whisper 不可见，**一次只提一枚**）、`_handle_capsule_open`（对话 L0 口令，`visible=True` 直出正文，**一次只开一枚**）；顺序按 `capsule.py::by_time`（解锁日 + 封存时间升序，先到期先开），开过的 id 记 `capsule_opened.json`（`opened_ids` / `save_opened_ids`），全开完回 `all_opened`；浏览页解锁日期为年/月/日三个输入框（4 位年份自动跳月份），见 `static/index.html` 的 `CAPSULE_DATE_INPUTS` |
| 生日 / 纪念日胶囊（每年重复） | 写入时带 `repeat_yearly`：浏览页胶囊页「每年这一天」勾选框（`capsule_write` 的 `repeat_yearly`）、猫娘工具 `chronicle` 的 `repeat=true`；到期提醒成功后 `chronicle/capsule.py::roll_next_year` **本地**续封下一年一枚（正文/作者照抄，旧的那枚不改写，`repeat_from` 保证同一枚只续一次，2 月 29 日回落 2 月 28 日），受配置 `capsule_repeat_enabled` 控制（默认关；关掉只当普通胶囊提醒一次） |
| 心愿单（她写下想和主人一起完成的大事 / 对话说「去海边的愿望达成」自动打钩） | `chronicle/wishes.py`（`wishes.json` 纯逻辑：校验 / 去重 / 关键词提取 / 达成匹配 / 随机递送；未达成 ≤12、已达成永久保留不删除；`keywords_of` 按连接词与标点把心愿切成多段候选词，判定用「整串出现或 bigram 覆盖 ≥7 成」，否则长句心愿要一字不差说出来才算达成）、`routers/wishes.py`（`wish_list` / `wish_nudge` / `wish_add` / `wish_edit`）、`__init__.py::tool_read_wish` / `tool_write_wish` / `tool_achieve_wish`（`chronicle` 的 action：看心愿单 / 写 / 打钩）、`_scan_wishes`（入库后本地扫「完成词 + 心愿关键词」，静默打钩，不调模型）、`_handle_wish_switch`（「换一条心愿」→ 随机再递一条）、`_handle_wish_intent`（主人聊到心愿时**只记上下文时间戳、不开口**，给漏调用纠正用）、`_handle_wish_write_now`（主人说「写吧 / 记下来」而心愿没落库时，只纠正「刚才答应的那条心愿，还没写进心愿单」，不教 action 名）；浏览页第 10 个页签「🌠 心愿单」，主人可直接添加 / 修改，添加不受每天一条与小事黑名单限制，修改保留达成状态 |
| 礼物册（我送她的 / 她送我的礼物，每件带时间和一句小故事；撒娇券这类承诺券单列一类） | `chronicle/gifts.py`（`gifts.jsonl` 纯逻辑：校验 / 去重 / 稳定序号 / 本地窄规则识别 / 模型四动作换算；`kind=item` 礼物、`kind=coupon` 承诺券；未兑现券 ≤5 张；故事 40–100 字硬截断；序号按 `(day, at, id)` 全量固定，收起不回填）、`routers/gifts.py`（`gift_list` / `gift_nudge` / `gift_add` / `gift_edit` / `gift_hide`）、`__init__.py::tool_read_gift` / `tool_write_gift`（`op=add` 记一件、`op=redeem` 兑现券）、`_scan_gifts`（入库后只落 `draft` 草稿，不调模型不播报）、`_run_day_pack` 第 6 步 + `_save_gift_blocks`（日包补小故事、判否、合并；**不产出券**）、`_handle_gift_call` + `text_parse.parse_gift_request`（只认「叙白，礼物」「礼物第 3 件」「看看撒娇券」这类整句，先念清单再点序号）；浏览页顶栏 `🎁 礼物`（相册右边）弹窗里先看清单、点开看故事 |
| 猫娘自己写的日记（含叙白代笔 `author/author_name`，Markdown 显示「✍ 叙白代笔」） | `routers/cat_diary.py`、`chronicle/store.py::append_cat_diary/_entry_meta_text/_clean_cat_entry`、`chronicle/meta_db.py` 的 entries 表；对话触发见 `__init__.py::_handle_spirit_diary_write`（主人叫叙白记）、`_handle_catgirl_self_diary`（她自己把正文写在对话里，`SELF_DIARY_LEAD_RE` 日期/今天开头 + `SELF_DIARY_PEN_HINTS` 动笔描写才收，查重后 append）、`_handle_diary_pen_cue`（主人说「拿出纸笔写下来」→ 开 `DIARY_PEN_WINDOW` 收录窗口，不再额外提醒）、`_handle_catgirl_diary_record`（她喊「叙白帮我记」→ 代笔，不再需要催促窗口）、`_handle_diary_intent`（她嘴上说「记进日记」却没调用工具 → 只补一句「还没记上」，`_diary_hint_allowed` + `DIARY_HINT_COOLDOWN` 半小时一次，只报事、不教用法）；`_handle_diary_moment`（约定/誓言时刻催她写）已于 2026-12-31 删除 |
| 章节图集/图片记忆/发图给猫娘 | `routers/images.py`、`chronicle/imaging.py`（缩略图、data-url、推送 part、图片记忆 sidecar）、`__init__.py::_image_*` 一族薄壳 |
| 序号「第 N 条」/取原文/跨天检索 | `chronicle/reader.py`、`__init__.py::tool_get_turn` / `tool_search_chat`；聊天引用解析 `chronicle/text_parse.py::parse_turn_reference`（提到「<精灵名> + 日期 + 条数」可省「第」，如「叙白12月14号115条」）、`_reference_day`（「10月30」这种省「号/日」的写法也认；日期写了却认不出来时不再退回当日）、日期缺省补全 `_normalize_day_text`（缺年→今年、缺月→本月、缺日→当日；**补出来的日子还没到就往前退一格**：缺年退去年、只缺月退上个月，见 `_prefer_past`，写明年月的不退）。叙白（`spirit`）提醒语不算对话：`chronicle/models.py::visible_turns` 默认滤掉 `system` 与 `spirit`，否则当天第 N 条会指到「这一段像值得记进日记的时刻」这种提示上（2026-12-29 修） |
| 「我说过…吗」的检索默认值 | `__init__.py::tool_look` 与 `_look_*` 系列薄壳、`chronicle/look.py`（口播拼装）、配置 `search_default_*` |
| 模型端点/密钥/重试/超时/探测 | `chronicle/llm.py`、`__init__.py::_refresh_llm` / `_probe_llm` / `_record_llm_call`、`routers/config.py` |
| 配置项（新增/改名/校验） | `chronicle/config.py`（解析，非法值回落 + warnings；会把宿主写的根级 `chronicle.*` 扁平键合并进配置段，见 §8 配置持久化的坑）、`config.schema.json`（浏览页表单）、`plugin.toml` + `config.example.toml`（默认值）—— 四处要同步 |
| 多角色档案（宿主切换角色卡后各记各的、不串档） | `chronicle/archive.py`（`ArchiveRegistry`：角色→目录、惰性建档、`safe_name`、`detect_default_character` 按 raw 里的 `host.store:<角色>` 反推默认档案）、`__init__.py::store`（属性：按当前档案解析 store）、`_store_for` / `_turn_archive` / `_current_archive` / `_sync_archive` / `_append_grouped`（入库按角色分流）、`_harvest_from_bus_locked`（每个宿主角色库各一份签名，轮巡增量）、`_target_lanlan`（推送优先当前档案名）；默认档案沿用 data 根目录（历史零迁移），其它角色在 `data/characters/<安全名>/`；运行态水位/备忘录触发线按角色存 `dict` |
| 采集不到对话/角色错乱 | `chronicle/harvest.py`、`chronicle/host_store.py`、`__init__.py::_harvest_from_bus` / `_probe_bus` |
| 定时器频率/开关 | `__init__.py` 里 `@timer_interval(id=...)`：`route_tick` 1s（L0 路由；按低功耗状态退避：醒着 1s / 打盹 3s / 睡觉 5s）、`harvest_tick` 60s、`finalize_tick` 600s（只在 18:00–21:00 动模型，`FINALIZE_WINDOW_HOURS`，带 `_finalize_lock` 防重叠）、`memo_tick` 60s（只抓宿主快照，不调模型；宿主存储签名变了 → 满 20 条新对话 → 距上次抓取满 `memo_fetch_seconds`(默认 1800s) 兜底，三条线任一满足就抓，抓完条数与时间一起归零；前情提要一天最多一次，其余内容首次抓取时就整段补进当天记录）、`capsule_tick` 3600s、`backfill_tick` 3600s（5 天一个周期、18-21 点补、一次最多 5 天） |
| 模型用量 / token 花费（时间、次数、缓存命中、耗时、按单价估算） | 记录 `__init__.py::_record_llm_call`（`data/llm_calls.jsonl`：`ms` / `cache_miss_tokens` / `cost_cny`；日包收尾另打一行缓存命中率与花费）、单价 `chronicle/config.py::price_cache_hit/price_cache_miss/price_output`（元/百万 token）、估算 `_llm_cost_cny`；汇总入口 `routers/audit.py::entry_llm_usage`（`llm_usage`，按天/按任务/最近 20 条）；浏览页「⚙️ 模型配置」弹窗内的「📊 模型用量」区块（按天记费用：今日花费 + 每日调用/输入/输出/约花费表格；不再单设页签，打开弹窗自动刷新，`static/index.html::openModels` / `loadUsage`） |
| 模型调用总闸 / 探活 / 手动放行 | `__init__.py::_llm_gate`（18-21 点或手动放行期内才放行；**女儿不在此列**，见 §8）、`_allow_manual_llm`（各手动入口开 1 小时放行：`routers/chronicle.py` 的 build_day/today/all、generate_diary、tidy_memo；`routers/config.py` check_llm；`routers/memories.py` cards_generate；`routers/screening.py` 观后感；`routers/daughter.py` 记忆整理）、`_ensure_model_alive`（整理前发一句「只回复在」探活：**一天一次成功探活**——按「日期 + 模型」缓存并写进 `state.json::model_probe`，重载后 `_restore_model_probe` 直接沿用；失败只缓存 120 秒；端点地址/模型变了 `_refresh_llm` 会作废当天的确认）；`_in_boot_quiet`（启动/重载后 300 秒内 `finalize_tick` / `memo_tick` / `backfill_tick` 一律跳过，避免反复重载就反复烧请求；手动入口不受影响） |
| 句尾符号收藏（「这句留着/」「那句/3」→ 进回忆录） | 符号可在插件配置里改（`favorite_prev_mark` / `favorite_self_mark`，各一个非英文字母数字的字符，中文也认）：`chronicle/models.py::FavoriteMarks / resolve_favorite_marks / clean_favorite_mark / configure_favorite_marks`、`split_favorite_marker`（返回 `FavoriteCue(kind, body, count)`，句尾数字 = 从下往上第几条，全角数字也认，上限 `FAVORITE_MAX_COUNT`；`D:/` 路径与 `**加粗**` 收尾不算口令）、`is_favorite_marker_only` / `strip_favorite_marker`；`__init__.py::_handle_quick_favorite / _favorite_row`（L0，与档位无关，静默只写回忆录、重复收藏幂等；`_favorite_row` 按时间戳 + `count` 取倒数第 N 条，`*` 没有正文时直接跳过）、`__init__.py::_ingest`（整句只有口令时不入库，`@message` 与总线轮询都拦）、启动与 `_apply_config` 里 `configure_favorite_marks(...)` 热更新；显示层去口令：`chronicle/reader.py::turn_row`、`chronicle/chapter.py::_render_turn`、`chronicle/diary.py::build_transcript` |
| 浏览页 UI / 样式 / 弹窗 | `static/index.html`（单文件：CSS 1–639、HTML 从 626、JS 从约 1120 起按 `// ──` 分段）；10 个页签在 `.tabs`，顺序：对话记录 / 放映厅 / 章节 / 备忘录 / 日记 / 猫娘日记 / 记忆卡 / 回忆录 / 时间胶囊 / 心愿单；「对话记录」顶部快捷按钮：立即补录 / 整理备忘录（选中日期）/ 生成日记 / 生成记忆卡（选中日期）；未选日期先提示，已有结果（整理记录/日记/记忆卡）先弹窗确认，生成时按钮显示进行中状态并在完成后提示；章节不再设手动按钮，打开章节页按需自动排版；顶栏是搜索·相册合集·礼物·叙白·模型配置·插件配置 |
| 用户看不懂/要补教程（导出、上传照片、放映、拾光、记忆卡怎么用） | `docs/quickstart.md`（宿主「使用说明」面板就是它；改文案只改这里） |
| 插件描述 / 使用说明（「描述改一下」「教程按新功能更新」） | 描述只在 `plugin.toml` 的 `description`（中文）/ `short_description`（英文）；教程是 `docs/quickstart.md`（同时是宿主「使用说明」面板），改完 `python tools/check_plugin.py` 验资源 |
| 打包/清单/自检 | `tools/check_plugin.py`、`tools/package_plugin.py`、`tools/check_i18n.py` |

## 4. 文件地图

| 路径 | 规模 | 职责 | 读法 |
| --- | --- | --- | --- |
| `__init__.py` | ~8.57k 行 | 插件类本体：生命周期、采集、多角色档案、定时器、日记/章节生成、叙白 L0 直出、图片与只读工具薄壳、胶囊、拾光、模型探测 | **禁整读**。Grep 方法名后局部读 |
| `chronicle/text_parse.py` | ~660 行 | 文本解析纯函数：日期/序号/照片口令/模糊回忆关键词、日记与备忘录正文裁剪；`__init__.py` 按原名再导出 | 改口语解析读这里 |
| `chronicle/audit_hook.py` | ~190 行 | 入口审计：给 `plugin_entry` 套调用记录（`_audit_*` / `_install_entry_audit` / `_AUDIT_CTX`） | 改审计规则读这里 |
| `chronicle/imaging.py` | ~460 行 | 图片纯逻辑：目录/缩略图/base64/data-url/推送 part、图片记忆 sidecar；`_image_*` 薄壳转调它 | 改图片处理读这里 |
| `chronicle/look.py` | ~250 行 | 只读检索口播：胶囊/图片/章节/日记统计/往年今日/记忆卡/读日记的 spoken 拼装 | 改 `look` 文案读这里 |
| `routers/*.py` | 33–786 行 | 每个文件一组 `@plugin_entry`，只做参数校验与转发，状态在主类 | 按功能域整读，单文件不大 |
| `chronicle/*.py` | 19–1670 行 | 纯逻辑，**不 import `plugin.sdk`**，可脱宿主机单测 | 改算法读这里 |
| `chronicle/archive.py` | ~285 行 | 多角色档案注册表：角色名→目录、惰性建档、默认档案探测 | 改档案规则读这里 |
| `static/index.html` | ~4.66k 行 | 浏览页（内联 CSS+JS 单文件，10 个页签） | **禁整读**。CSS 段不读；JS 按 `// ──` 段名跳读 |
| `static/screening_mini.html` | 491 行 | 放映厅小窗 | 改小窗才读 |
| `tests/*.py` | 共 ~8.35k 行（464 条） | `unittest`；`test_entry_smoke.py` 用替身 SDK 跑整条链路 | 改入口先看对应的 test |
| `tools/*.py` | 59–710 行 | check_plugin / check_i18n / package_plugin / make_demo / **symbols（符号定位）** | 需要时读 |
| `plugin.toml` | 224 行 | 清单、面板/说明声明、`[chronicle]` 出厂默认值 | 改配置项必读 |
| `config.schema.json` | ~996 行 | 浏览页配置表单的描述与分组 | 只按字段名 Grep |
| `config.example.toml` | ~153 行 | 首次运行复制给用户的示例（注释版） | 跟 `plugin.toml` 同步（键必须一一对应） |
| `DEVELOPER.md` / `README.md` | 71KB / 27KB | 面向人和历史背景的文档（含 CHANGELOG、§11 宿主上下文核对） | **不要为定位功能而读** |
| `docs/quickstart.md` | 236 行 | 给用户的使用说明，也是宿主「使用说明」面板（按现功能写的教程） | 改用户可见文案才读 |
| `docs/双开实测记录与桌面双猫娘方案.md` | 8.6 KB | **历史调研**：双开可行性实测与「桌面两只猫娘」方案，不参与运行、不被代码引用 | 只在问双开/多开时读 |
| `examples/` | 3 个小文件 | README 引用的示例章节/日记，`tools/make_demo.py` 可重新生成 | 不用读 |

**拆分决策（2026-12-31，前两步已做完，第三步暂不做）**：`text_parse.py` / `audit_hook.py` / `imaging.py` / `look.py`
已经把纯逻辑与口播层搬出入口，入口只剩「类本体 + 薄壳 + 同名再导出」。**按域拆 mixin 暂缓**，理由：

- 主类还有 264 个方法、22 个注册装饰器（`@llm_tool` 2 / `@timer_interval` 7 / `@lifecycle` 3 / `@message` 10），
  全部在**模块导入期**执行注册；拆成 mixin 后注册时机提前到审计安装与 `routers` 导入之前，必须回宿主实机验证。
- `__init__` 有 195 行跨域状态初始化（`_daughter_*` / `_images_dirs` / `_memo_*` / `_archives` / `store` property），
  mixin 拆不掉它，只搬方法——「改一处要读多少代码」并不会明显下降。
- 域间互调密集（daughter ↔ `_push_to_catgirl` / `_xubai_say` / `_ingest`），边界争议成本高；
  daughter 域还带异步线程与锁，搬走后调试栈更深。
- 拆分没有功能收益，每一步都要跑全量单测 + 一次宿主加载（热重载有 ZeroMQ 残留坑，见 §9）。

**哪天真要继续拆，优先这两个替代项（风险都比 mixin 低）**：

1. `_run_day_pack`（约 300 行的单函数）→ 拆成 `chronicle/daypack.py` 的编排函数（同 `imaging.py` 的做法：纯参数 + 主类薄壳）。
2. `__init__` 的 195 行 → 按域拆成 `_init_archive()` / `_init_images()` / `_init_daughter()` 等私有块（同一个类里，零结构变更）。
| `vendor/` | 2.4MB | Tcl/Tk 运行时兜底 + `neko_window_host`（**别手改**，用 `tools/sync_window_host.py` 同步） | **禁读**，也不要删 |
| `i18n/*.json` | 各 239 行 | 入口名/描述/字段名的中英文 | 只按 key 改 |

## 5. 入口 id 全表（对外契约，改 id 要同步 i18n 与前端）

`routers/` 下的 `@plugin_entry(id=...)`：

- **chronicle.py**：`harvest_now` `build_day` `build_today` `build_all` `generate_diary` `toggle_memory` `memories` `fetch_memo_now` `save_memo` `save_title` `save_diary` `memo_state` `tidy_memo` `list_days` `read_chapter` `read_diary` `select_day` `backfill_start` `backfill_stop` `backfill_status`
- **search.py**：`recent` `read_day` `search_chat` `search` `capture` `inspect_capture`
- **cat_diary.py**：`cat_write_diary` `cat_read_diary` `cat_list_days` `list_cat_diaries` `cat_search_diary` `cat_diary_stats` `cat_diary_throwback` `cat_update_diary_entry` `cat_delete_diary_entry`
- **memories.py**（记忆卡）：`cards_list` `cards_save` `cards_generate` `cards_status` `cards_stop`
- **screening.py**：`screening_state` `screening_read` `screening_open` `screening_control` `screening_comment` `screening_invite` `screening_reflection` `screening_set_cover`
- **capsule.py**：`capsule_write` `capsule_list` `capsule_nudge` `capsule_read`
- **wishes.py**（心愿单）：`wish_list` `wish_nudge` `wish_add` `wish_edit`
- **gifts.py**（礼物册）：`gift_list` `gift_nudge` `gift_add` `gift_edit` `gift_hide`
- **images.py**：`list_images` `get_image_data` `get_image_thumb` `upload_image` `delete_image` `save_image_memory` `send_image_to_catgirl`
- **config.py**：`status` `dashboard_state` `check_llm` `list_models` `save_models` `fetch_models` `get_config` `save_config`
- **catalog.py**：`catalog_open`（打开拾光窗口，供桌面时钟等其他插件跨插件调用）
- **audit.py**：`tool_calls` `llm_usage`（模型用量汇总：按天/任务/最近调用 + 费用估算）
- **daughter.py**（女儿，可整段摘除）：`daughter_page` `daughter_save` `daughter_exit` `daughter_memory_list` `daughter_memory_tidy` `daughter_memory_delete`
- **audit.py**：`tool_calls`

实现在 `entry_<id 名>` 方法（如 `entry_cards_list`），可用 `python tools/symbols.py entry_cards` 定位。

## 6. LLM 工具

只注册 **1 个**：`chronicle`，按 `action` 分发 —— `look`（帮她找）、`read_diary`、`write_diary`、`write_capsule`、`read_capsule`、`get_turn`、`memory_card`（`index` 序号或 `text` 名称模糊匹配，返回 `spoken`）、`send_image`（`date` + `index`，把照片发进聊天）、`read_wish` / `write_wish` / `achieve_wish`（看心愿单 / 写心愿 / 给实现的心愿打钩）、`read_gift` / `write_gift`（看礼物册：先给清单、挑序号再出那一件的小故事；`write_gift` 记礼物，`op=redeem` 兑现券）。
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
| `capsules/<id>.json` | 时间胶囊，一枚一个；生日 / 纪念日那几枚带 `repeat_yearly` / `repeat_from` | 否 |
| `wishes.json` | 猫娘的心愿单：未达成 ≤12 条，已达成永久保留（打钩不删） | 否（含她写的内容） |
| `gifts.jsonl` | 礼物册：一行一件（同 id 取最大 version），`draft/confirmed/hidden` 三态；隐藏项也参与序号，收起不会让别的序号漂移 | 是（主人亲手发的东西） |
| `screenings/<日期>.json` | 放映进度与手记 | 否（手记是用户写的） |
| `neko_diary/` | 旧版猫娘日记 Markdown，只在首次打开时迁入 `store.db`；现在读时渲染、不再落盘 | 迁移后即可丢 |
| `images/<日期>/` | 章节图集、`thumbs/` 缩略图与 `<文件名>.memory.json` 图片记忆；非默认档案在 `images/characters/<角色>/<日期>/` | 否 |
| `material/<日期>.txt` | 当天素材包缓存（**逐字节稳定，永不重建**；删了会重算并让当天前缀缓存失效） | 是（但别删） |
| `capsule_notified.json` | 已提醒过的胶囊 id，避免重复催 | 是 |
| `capsule_opened.json` | 已由叙白打开过正文的胶囊 id；到期胶囊一次只开一枚，开过记这里 | 是 |
| `catalog_ui.json` | 拾光窗口上次的检索词/开关/窗口尺寸 | 是 |
| `archives.json` | 多角色档案注册表：`default`（默认档案=历史数据归属的角色）+ `characters`（已建档角色与显示名） | 是（丢了按目录与 raw 里的 `host.store:` 反推） |
| `characters/<角色>/` | 第二个及以后角色的完整档案：结构与 data 根目录一致（raw/chapters/diary/store.db/state.json/capsules/screenings/neko_diary/memories.jsonl/material）；默认档案不在此目录 | 否（含手写内容） |
| `tool_calls/<日期>.jsonl` | 工具/入口调用审计 | 是 |
| `daughter/` | 「女儿」的全部数据：`card.json` 人设卡、`memory.txt` 手写记忆、`state.json` 运行态、`recent.json` 最近台词、`facts.json` 事实、`reflections.json` 反思、`persona.json` 人格、`archive.json` 归档 | 否（人设/手写记忆/整理结果） |

- **旧版本升级不需要搬数据**：默认档案就是 data 根目录本身，`raw/ chapters/ diary/ store.db/` 原地沿用；`archives.json` 缺失时按 raw 里的 `host.store:<角色>` 自动推断（2026-12-28 实测：149 天 / 40895 条 / 134 章节 / 147 日记升级前后完全一致，store.db 字节数不变，无 error 日志）。

### 7.1 「女儿」模块整段摘除清单

设计上女儿功能可以整体删掉，不影响插件其余部分。按顺序：

1. 删文件：`chronicle/daughter.py`、`chronicle/daughter_memory.py`、`routers/daughter.py`、`tests/test_daughter.py`；
2. 删 `__init__.py` 里的女儿挂点：import、`self._daughter_*` 初始化、`_daughter_startup` / `_daughter_sync_config` / `_daughter_tick` / `_daughter_on_turn` / `_daughter_worker` / `_push_daughter_line` / `_record_daughter_line` / `daughter_page_payload` / `daughter_save_page` / `daughter_force_exit` / `daughter_memory_*` 整段，以及 `startup` / `on_config_change` / `route_tick` / `_route_chat_turn` 里的调用；
3. 删 `chronicle/models.py` 的 `ROLE_DAUGHTER` 与相关 `display_speaker` 分支、`routers/__init__.py` 的 `DaughterRouter` 注册；
4. 删浏览页：`static/index.html` 的「👧 女儿」按钮、`daughter-overlay` 整个弹窗、`daughter-*` CSS 与 JS 段；`routers/config.py::_status_payload` 的 `daughter_enabled`；
5. 删配置：`config.schema.json` / `plugin.toml` / `config.example.toml` / `chronicle/config.py` 里的 `daughter_enabled`，以及 `i18n/*.json` 的 `entries.daughter*` / `fields.daughter*`；
6. 数据：删 `<data>/daughter/` 整个目录；`raw/` 里历史女儿台词按「只追加」不回收（要彻底消失只能重算章节/日记）。

### 7.2 「礼物册」模块整段摘除清单

礼物册同样是可整段摘掉的独立模块（默认关闭，`gift_enabled=false` 时零开销）。按顺序：

1. 删文件：`chronicle/gifts.py`、`routers/gifts.py`、`tests/test_gifts.py`；
2. 删 `routers/__init__.py` 的 `GiftsRouter` 导入、`__all__` 条目与 `__init__.py::__routers__` 里的注册；
3. 删 `__init__.py` 的礼物挂点：import 的 `gifts_mod` 与 `format_clock`、`_scan_gifts` 及其在 `_append_grouped` 的调用、`_handle_gift_call` 及其在 `_route_chat_turn` 的调用、`_save_gift_blocks`、`_run_day_pack` 第 6 步、`CHRONICLE_TOOL_PARAMS` 的 `read_gift` / `write_gift` / `op`、`CATGIRL_OWN_ACTIONS` 的 `write_gift`、`_run_chronicle_action` 两个分支、`tool_read_gift` / `tool_write_gift`；
4. 删 `chronicle/text_parse.py` 的 `parse_gift_request` 与 `GIFT_CALL_NOUNS` 等三个正则；
5. 删 `chronicle/tasks.py` 的 `gifts_task` / `parse_gifts`（`【礼物】` 分段识别）；
6. 删浏览页：`static/index.html` 的 `btn-gifts`、`gifts-overlay`、`gift-*` CSS 与 JS 段、`applyGiftEnabled` 及其调用；`routers/config.py::_status_payload` 的 `gift_enabled`；
7. 删配置：`config.schema.json` / `plugin.toml` / `config.example.toml` / `chronicle/config.py` 的 `gift_enabled` / `gift_chat_scan`，以及 `i18n/*.json` 的 `entries.gift*` / `fields.gift*`；
8. 数据：删 `<data>/gifts.jsonl`（或 `characters/<角色>/gifts.jsonl`）；`raw/` 只追加不回收。

摘除后插件其余部分零依赖 —— 这是「独立模块」的验收标准。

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
- **宿主记忆位置不写死**：用户数据根由插件 data 目录反推（`<根>\plugins\neko_daily_chronicle\data` → 上三级），记忆根默认 `<用户数据根>\memory`；宿主换了位置或目录名不叫 `memory` 时，配置 `memory_store_root` 填那一层（绝对路径，或相对用户数据根），`memory_store_character` 指定角色目录。所有读取都经 `host_store.memory_root/find_character_stores/select_store/read_system_memo/read_active_store` 的 `memory_dir` 参数走，别再在调用方拼 `memory` 字符串。
- **找不到记忆目录要出声**：`host_store.memory_dir_status()` 返回实际找过的路径 + `reason`（`not_found` / `no_character_store` / `no_user_data_root`）+ 可照做的 `hint`；`_capture_status()` 的 `host_memory` / `host_memory_hint` 给诊断页，`_fetch_memo_once` 与 `_harvest_from_bus_locked` 用 `_warn_throttled` 写同一条提示到日志（浏览页读 `status` 时也会弹这一句）。
- **模型整理的时间与次数是硬约束（2026-12-24 定）**：`finalize_tick` 只在 18:00–21:00 动模型（白天/深夜都不跑），并用 `_finalize_lock` 防上下两拍重叠；备忘录自动整理对同一日期每天只允许调一次模型（`memo_tidy_attempt`，失败也不当天重试）；历史补漏按 5 天一个周期、一次最多 5 天、同样只在窗口内跑，`state.backfill_job.runs` 留最近 20 次运行记录，漏跑的周期用 `last_check_day` 一起补。改这些节奏先看 §3「定时器频率/开关」。
- **重载不等于重新开工（2026-12-25 定）**：插件会被反复 reload，所以 `startup` 后 300 秒内 `finalize_tick` / `memo_tick` / `backfill_tick` 一律返回 `skipped: just_booted`（`_in_boot_quiet`），不会一重载就探活、烧模型、刷 429；探活成功结果按「日期 + 模型」写进 `state.json::model_probe`，重载后 `_restore_model_probe` 直接沿用，**一天只探一次**（失败仍只缓存 120 秒）。手动入口（生成日记/整理备忘录等）不受静默期限制。别把这两处改回"每次整理都探、启动即跑"。
- **模型总闸在 `_llm_gate`，不要绕过（女儿例外）**：非 18-21 点只有 `_allow_manual_llm()` 放行（手动入口开 1 小时），备忘录整理、日包会被拦；**女儿接话与女儿记忆整理不受时间窗限制**（主人点名在场就该随时能开口，`_daughter_worker` / `_daughter_memory_call` 只判端点）。新加后台模型调用时要么走 `_llm_task`，要么自己先问 `_llm_gate`；直连请求还要排进 `self._llm_pacer` 单闸（含浏览页「测试模型」的手动探活，冷场期直接返回 `cooldown`），别绕过它自己发。
- **429 是「按分钟限流」，不能用短重试硬撞（2026-12-31 修）**：日包串行连发 7 刀（备忘录 → 标题 → 卡片 → 骨架 → 3 段日记），每刀占几秒到十几秒，免费端点（当前 `llm_base_url` 是 AMD Radeon 免费档）必然打空；旧逻辑 `retry_delay * attempt` 固定 2/4 秒，每次都落在同一个限流窗口里，于是 `diary_single` 16/16 全挂、12-25 整批 6 连 429。现在：`llm.RateLimiter`（`self._llm_pacer`）是所有模型调用共用的单闸——两次请求最小间隔 2 秒、撞一次 429 就把间隔收紧一档并整段冷场 60 秒（连着再撞就翻倍 120/240，封顶 300 秒；`note_ok()` 成功一次后清零重来，有 `Retry-After` 就按它来），冷场期内 `acquire()` 直接返回 False、**不发请求**；`achat_completion_with_retry` 遇 429 **不再在本次调用里重试**，只返回 `http_error:429` 交给日包下一拍续跑。日包四个节点（memo/title/cards/diary）遇冷场记 `skipped:rate_limited`，**且不吃当天配额**（备忘录撤 `memo_tidy_attempt` 印记、卡片不划 `pack_cards_days`；整包被截断时置 `result["rate_limited"]`，`_finalize_once` 把这次 attempt 退回去，免得 60 秒冷场烧掉当天的 3 次机会）。实测根因见 `data/llm_calls.jsonl` 的 `reason=http_error:429` 聚类。别把它改回"失败就立刻重发"，也别在冷场里再发探活请求。
- **整理类模型输出必须封顶（2026-12-31）**：输出单价是缓存输入价的 24 倍（`price_output=12` vs `price_cache_hit=0.5`），而旧 `memo` 实测输入 1,695 token、输出 1,420 token —— 整理比原文还长，占插件总输出六成。`llm.estimate_output_tokens(text, ratio=…)` 按「中文 1 字 ≈ 0.75 token」给 `max_tokens` 封顶（下限 256、上限 4096，宁宽不窄），已在 `memo`（ratio=1.0）和 `memo_records`（ratio=0.6）上生效。`llm.chat_completion` 一直支持 `max_tokens`，但 `achat_completion_with_retry` / `_llm_task` 以前没透传，新任务要封顶就传这个参数。
- **单测里的「10月10日」样例日期必须跟着当前年份走（2027-01-01 跨年实测 10 条一起挂）**：`_normalize_day_text` 对「M月D日」按「年缺省=今年」补全，`test_xubai_l0` 以前把 `DAY = "2026-10-10"` 写死，跨年后解析结果变成 `2027-10-10`，L0 索引查不到、叙白退化成「我没查到呢」，一口气挂 10 条。现在 `DAY = time.strftime("%Y-10-10")`。同类坑：`tests/__init__.py` 退出时会 `rmtree(.tmp-tests)`，**两个测试套件并行跑必然互相删掉对方的数据目录**（表现为 `FileNotFoundError: ...\.tmp-tests\case-xxxx\...` 或 `build_all` 只数到 1 天），要验证就单跑，别并行。
- **备忘录整理 = 本地聚类 + 只让模型合并重复簇（2026-12-31，替代整篇重写）**：`_tidy_memo_records` 先在本地切行、判相似（`memo.plan_clusters`，阈值 0.55、一簇最多 3 句、一次最多 12 簇），把**疑似重复的几簇**交给 `tasks.memo_cluster_task`，要求「每组只输出一句、覆盖该组全部信息」；`tasks.parse_cluster_merges` 按「组号. 句子」解析，**缺组/重号/空句一律返回 None**，此时原备忘录一字不动（不写回半成品）。拼回用 `memo.apply_clusters`：簇内其余句被合并句取代，位置取簇内第一句，独一份的句子原样保留。模型输出从「整篇 1,400 token」降到「几行合并句」，本地没找到重复时**根本不调模型**（记 `ok:no_duplicate` 并写 tidy_mark，避免每天重复扫）。整篇重写的老提示词 `tasks.memo_task` 已删除，别再往回加。
- **`state.json` 只许按键更新，不许整份覆盖（2026-12-25 修）**：`ChronicleStore.update_state(mutator)` 在进程内锁里做「读 → 改 → 写」；探活结果、备忘录游标/宿主快照、`auto_tidy_days`、`pack_cards_days`、`memo_rebuild_pending`、`backfill_job`、`last_finalize`、`finalize_schedule` 全部走它。原因：`_finalize_once` 先读一份 state，再 `await` 日包十几分钟，最后整份写回，会把这段时间里 `memo_tick` / `backfill_tick` 写进去的键一起回滚（症状：重载后当天又探活一次、补漏重复跑、备忘录重复追加）。新加状态键照这个写法，不要回到 `load_state()` + 改 + `save_state()`。
- **同一天只准备一份素材包**：`_run_day_pack` 里标题/记忆卡/日记共用 `material`（`_material_for` 只算一次，前缀逐字节稳定），这样 DeepSeek 前缀缓存才命中；备忘录整理故意不带整份素材（省 token）。收尾日志里的「日包缓存：x/y prompt token 命中」就是核对缓存效果的地方。
- **叙白不再催她写日记，改成「只纠正漏调用」（2026-12-31 改）**：`_handle_diary_moment`（约定/誓言时刻催一句）整条删除，`_handle_wish_intent` 也不再 whisper——「什么时候该写」全部搬进 `chronicle_tool_description()`（2/3 档都写了「说到约定、纪念日、生日、以后想一起做的事，或你想留住这一刻——不用先问，当场就写」），常驻在缓存前缀里，比每轮往对话尾部塞提醒便宜且不会累积。只保留两处**漏调用纠正**：她说「要记进日记」却没调用 → 「刚才说要记下的那段，还没落到日记里」；主人说「写吧」而心愿没落库 → 「刚才答应的那条心愿，还没写进心愿单」。两处都只说事实、不提 action 名、不给「叫我代笔」的选项——教用法会把提示变成上下文里的永久噪声。`_handle_catgirl_diary_record` 的代笔判定也从「叙白刚催过的 900 秒窗口」改成只看 `CATGIRL_RECORD_CUES` 本身，否则删了催促这条路径就永远不触发。
- **跨来源重复的时间漂移是十几分钟（2026-12-29 修）**：同一条回复会从 `bus.conversations` 与 `host.store:<角色>` 各来一次，宿主写库比总线晚 10–13 分钟，`CROSS_SOURCE_WINDOW_SECONDS`（`chronicle/models.py`）原是 600 秒会漏，症状是当天对话里同一句话出现两遍、后面序号整体后移。现为 1800 秒，`harvest.merge_duplicates` 与 `store._seen_same_content_elsewhere` 共用；只合并"来源不同 + 角色相容"的副本，同一来源真的连说两次仍然保留。改窗口后已落盘的旧章节要重算才会换新序号。
- **测试跑法**：只能 `python -m unittest discover -s tests -t .`；直接用 `pytest` 会在收集阶段因缺宿主 SDK 失败。
- **`tools/check_i18n.py` 必须保持全绿**：它同时查"代码引用了但 json 里没有"和"json 里有但没人用"。新增入口时 key 命名规则是 `entries.<camelCase(id)>.name` / `.description`，字段是 `fields.<name>`；2026-12 已补齐 backfill / cards 两组的欠账。
- **`.tmp-tests/` 是测试临时目录**，测试自己创建；残留可以随手删，不进 git。
- **`static/index.html` 是单文件**：CSS 1–471 行与业务无关，JS 从约 996 行起按 `// ── 段名` 分段，用段名跳读比读全文快一个数量级。
- **配置持久化的坑：宿主把配置页保存写成「根级扁平键」（2026-12-29 修）**：`config.update({"chronicle.xxx": v})` 落盘是 `config/plugin.toml` 根级的 `"chronicle.xxx" = v`，而文件里的 `[chronicle]` 段落只是安装时的旧快照。`ChronicleConfig.from_mapping` 现在会把根级 `chronicle.*` 扁平键合并进配置段（**扁平键优先**，它才是配置页最近一次真正保存的值），否则冷启动/重载后段落里没有的新键（`daughter_enabled`、`spirit_tier`、`screening_*`、`catalog_*`、`cards_*`、`price_*` 等）会全部回落默认值——症状就是「配置页保存后生效，重载插件又自己关掉」。`routers/config.py::entry_save_config` 也把本次改动的键同步写进 `merged` 的扁平键，保证刚保存的值不会被上一次的旧扁平键盖回去。新加配置键沿用这套即可，别再指望只写段落。
- **配置热更新会重建 store**：`_apply_config` 换新 `ChronicleStore` 前必须先 `self.store.meta.close()`，否则每保存一次配置泄漏一个 sqlite 连接（Windows 上还会一直占着 store.db）。
- **补录入口是并发的**：`route_tick`（1s）与 `harvest_tick`（60s）都会调 `_harvest_from_bus`，靠 `_harvest_busy_lock` 保证同一时刻只跑一个；新增调用方也走这个入口即可，不要绕过锁直接调 `_harvest_from_bus_locked`。
- **称呼不许写死**：工具描述（`chronicle_tool_description(..., master_name=...)`）、叙白文案（`voice.tease_line(..., master_name=...)`）都按 `cfg.master_name` / `cfg.spirit_name` 传入；新增文案一律用参数，不写「主人」「哥哥」。
- **分段写日记必须给边界和前文**：`_llm_diary` 的每段调用共享整份素材前缀，若任务尾巴只给一行 hint，模型会把当天最抓人的场景在相邻两段各写一遍（12-10、12-17 都踩过）。现在 `parse_outline` 严格要求解析出 N 行时间线（不够就退回整篇生成），`build_segment_task` 尾巴带全部时间线 + 已写好的前文；改这段时别把这两样去掉，也别把素材前缀顺序动掉（缓存靠它）。
- **前情提要固定约 100 字，纯本地截取不调模型（12-24 改）**：当天第一次抓到宿主 system 备忘录时，`_summarize_preface` 直接交给 `_tail_preface_text`——去掉前缀后从原文**末尾**取约 100 字，起点往前退到最近断句点（。！？…；换行），取整句区间；向前最多找 200 字，找不到才尾部硬截加「…」。不再调用 `preface_task`（提示词留着没用）。别再把宿主整段 800 字摘要原样塞进去（12-19 实测前情提要比当天记录还长）。
- **备忘录可直接抄宿主 system 记录，别再拿对话概括重抄（12-23 起）**：对话原文已经存在别处，再用对话生成【当天记录】等于重抄一遍，还会把叙白耳语一起概括进来。现行：当天第一条宿主快照 → 压成约 100 字【前情提要】；之后每次读宿主「先前对话的备忘录」，由 `memo.append_host_snapshot` 按**小句**（，、；。切开）与备忘录已有内容 + 上一次快照（`state["memo_host_seen"]`）比对（相似度阈值 0.5），只把真正新增的小句拼一条追加。别用整句比（`append_deduped` 的粒度）：宿主滚动摘要是一整句长段且每次重写，整句永远对不上，会反复堆积。`tidy_memo` / 自动整理只整理已有备忘录、不改来源；日包不再生成 memo_records。
- **备忘录不许再有对话原文**：旧版 `memo_dialogue_task` 写成「时间 谁：做了什么」且没用 `SYSTEM`，模型直接把 `14:36 黄豆粉：原话……` 一行行抄进【当天记录】（12-19～12-22 实测）。现在提示词明确要求第三人称概括、禁止「HH:MM 说话人：」格式和整句引用，并在 `_generate_memo_from_turns` 里用 `tasks_mod.filter_memo_echo` 兜底过滤（全被过滤时判 `echoed_raw`、不推进游标）。**另外喂模型的对话必须先滤掉 `role=spirit/daughter/system`**：叙白耳语本身带「素材我替你收好了：HH:MM 哥哥：……」，不滤就会把耳语连同原文引用概括进备忘录（12-23 实测出了「叙白建议黄豆粉写日记」这类条目）；游标按扫过的轮次数推进，全是被滤轮次也要记过。整理备忘录的提示词（`memo_cluster_task` / `_tidy_memo_content`）只做轻整理：只合并重复条目、在原句上理顺，禁止换人称重写/删信息/补内容；日包的自动整理已改为「本地聚类 + 只让模型合并重复簇」（见 §9）。
- **日记 400 字上限要三处一起管**：只写 `diary_word_limit = 400` 不够——分段任务尾巴原来没有全篇上限、也没被告知每段预算，模型每段写 700 字，12-19 日记正文超过 2000 字。现在 `diary_segment_budget` 把全篇上限按段数平分（400÷3≈133，且不超过 `diary_segment_chars`），骨架任务/分段任务/整篇任务都写明全篇上限，`compose_diary` 再用 `clamp_diary_body` 在句末硬截断到 `diary_word_limit`，保证落盘正文不超限。
- **日级模型任务一律「同一 SYSTEM + 同一素材包 + 各自尾巴」**：`_run_day_pack` 先落盘素材包，再按「备忘录补充 → 备忘录整理 → 标题 → 记忆卡 → 日记」串行调用 `_llm_task`；`_generate_memo_from_turns`（日包内）、`_llm_diary`（含整篇/回退分支）都不能再自己拼一套提示词去调 `achat_completion`，否则前缀缓存只命中一半。今天的临时素材用 `_material_text`（不落盘，免得把半天素材冻住）；只有女儿实时插话、放映厅观后感是独立场景，不走日素材。
- **`diary_source` 两条路线互斥（素材包 v2）**：`chronicle/material.py::build` 只拼统计+当天对话原话（不再夹备忘录）；`build_memo_pack` 只拼统计+当天备忘录（不附原话）。`_llm_diary` 里 `memor`/`auto` 且有当天备忘录时改用 `build_memo_pack`，`transcript` 或没有备忘录时用原话素材。已落盘的旧素材包仍按规则永不重建（新日期才用新格式）。
- **整理结果「差异过大」阈值别用 0.5**：`_text_overlap` 按实义字符集合算重合率，把对话原文概括改写成第三人称后大量原字会被换掉，0.5 会把正常整理判成跑偏（12-22 整理 19 号实测报「差异太大」）。现在统一用 `MEMO_MIN_OVERLAP = 0.2`，两处（日包 memo 步骤、`_tidy_memo_content`）共用。
- **手动「整理备忘录」是轻整理，按对话重构只在日包的对话分支里跑（2026-12-25 核对）**：入口 `tidy_memo` → `_tidy_memo_content`，一次调用同时要【备忘录】/【章节标题】/【记忆卡】三段（单次 90s、最多 2 次；入口 `timeout=600`），只合并重复条目、理顺语句，`_text_overlap` 低于 `MEMO_MIN_OVERLAP=0.2` 判「差异过大」放弃写回；【前情提要】原样保留，只把「当天记录」交给模型。`_regenerate_memo_from_dialogue`（保留前情提要 → 清空当天记录 → 每批约 4500 字概括追加；全部失败 `restore_archived` 恢复并记 `memo_rebuild_pending`）现在**只**被 `_run_day_pack` 的 transcript 分支调用，别把它当成手动整理。旧的 `_auto_tidy_memo` / `_mark_tidy_failure` 已在 2026-12-25 连同对应单测一并删除（自动整理只由日包负责），别再照旧名字找。自动日包的备忘录整理走 `memo_task`（基于共享素材），日期在 `state["memo_tidy_pause_days"]` 里则跳过（`skipped:paused`）；手动整理不受影响。
- **「10月30 第156条」不能退回当日**：`_reference_day` 原来只认「10月30号/日」，省了「号」就解析不出日期；句子又带「念」→ `parse_turn_reference` 返回 `("", "第156条")`，`_handle_exact_reference` 把空日期当今天，念出的是今天第 156 条（12-19 用户实测报「取出来的内容不对」）。现在 `_reference_day` 补了 `\d{1,2}月\d{1,2}(?!数字)` 规则，且句子里明显写了日期（`_DAY_HINT_RE`）却解析失败时返回 `None`，不再静默退回当日取错条目。
- **`parse_memo` 去序号不能把年份/时间吃掉**：删掉「- 」后只能用正则剥 `12.` / `12、` / `12)` 这类序号，不能用 `lstrip(数字)` 或带冒号的规则（`2026年…`、`12:10 …` 会被削成 `年…` / `10 …`）。
- **递给猫娘的 inline 图片有硬上限（~391KB 原图）**：宿主 `push_message` 实测 limit=524061B payload，图片走 base64（约 1.33 倍）→ 原图超过 ~391KB 就会 `payload_too_large` 拒收（2026-12-19 12-18 的三张 3~4MB PNG 发图整条 L0/L1 都失败，猫娘只回「照片呢」）。`PUSH_IMAGE_MAX_BYTES` 现为 260KB，超过走 `_ensure_thumb`（480px JPEG 约 30KB），仍超再做 `_shrink_image_bytes`；改发图相关逻辑别再把阈值调大。`_emit_photo` 只有推送成功才 `_mark_l0_delivered`，失败会允许重试。
- **推给猫娘的可见消息会被宿主包成「======[系统通知]」回声再喂回来**：回声在 bus.conversations 里是 unknown 角色，以前会被当成用户消息再跑一遍 L0（12-19 实测叙白发一次照片被自己回声又触发一次，猫娘回复两遍）。现在 `harvest.HOST_PROMPT_MARKERS` 收了 `======[系统通知]`，`_route_chat_turn` 的 active 也滤掉 `looks_like_host_prompt` 文本；`parse_photo_request` 同样拒绝这类文本。
- **L1 工具发图不要再触发一轮回应**：猫娘自己调 `chronicle(action=send_image)` 时 `_emit_photo(..., speak=False)`（whisper → ai_behavior=read），只把图显示在聊天里；L0 口令才 `speak=True`（当前走 respond，宿主会当成新消息要求猫娘再回应一次，这正是「一条消息多条回复」的来源之一；改成 blind 后只显示、不再叫她开口，见下面「宿主推送选型」）。否则宿主把推送当成新消息要求猫娘再回应一次，同一件事答两遍还前后矛盾。
- **`send_image_to_catgirl` 别给模型当工具用**：它是浏览页右键菜单入口（date+filename），模型看到会拿 `filename="第2张照片"` 乱调，成功后宿主还会发「任务已完成，请YUI汇报」→多出一句「插件任务完成啦」。只改 `tr(..., default=...)` 没用：**i18n/zh-CN.json、en.json 里的 `entries.sendImageToCatgirl.*` 会覆盖默认值**，两处都要改成「【浏览页专用】…助手不要调用」。`chronicle` 工具小抄也写了「别调 send_image_to_catgirl 入口」（tier2 描述 636/640，加字要同步删字）。
- **推送目标别再用配置里的猫娘称呼名**：宿主是按真实会话角色名（用户消息 `meta.lanlan`，例如 `YUI`）认归属的，配置里的「黄豆粉」只是称呼；拿它当 `target_lanlan` 每次都会被宿主 `rerouted ... missing, fallback_session=YUI`，耳语/图片会被排进待办 `enqueued callback (passive); next user turn will carry it`，当轮模型看不到、下一轮才补送（12-19 实测：15:46 的图到 15:59 才随消息送进多模态）。现在 `_route_chat_turn` 从用户消息 `meta.lanlan` 学到 `_host_lanlan`，`_target_lanlan` 优先级：宿主当前角色钩子 → 学到的真实名 → 配置称呼名。
- **猫娘先调工具、L0 后到被抑制时，入口也要拦**：12-19 16:40 实测——宿主总线轮询较慢，猫娘 2 秒后先用 `chronicle(get_turn)` 拿到第 71 条，L0 4 秒后才判定「猫娘先一步拿到，叙白不重复开口」而没记 `_spirit_answered`；后台代理 16:40:32 再调 `entry_get_turn` 就不受 `_spirit_answer_for` 约束，又取了一遍原文并发「任务已完成」。现在 `entry_get_turn` 对非 `_from_tool` 调用还检查 `_l1_was_delivered(key)`（猫娘本轮已用工具拿到过）也只回短句；`tool_get_turn` 调入口时带 `_from_tool=True` 绕过入口拦截，由工具自己判重。
- **入口拦截别只认轮次号**：12-19 16:35 实测——叙白当轮可见回答后，中间混进一条被误判为 user 的猫娘消息（`src=bus.conversations`，如「喵呜！（脸瞬间红…）」）把 `_turn_seq` 顶掉，宿主后台代理 16:35:08 再调 `entry_get_turn` 就没被拦住，又取了一遍原文并发「任务已完成」通知。现在 `_spirit_answered[key]` 同时记 `seq`、请求原文和叙白原话：入口用 `_ctx.latest_user_request` 按请求原文比对（去空白标点），猫娘工具没带请求就用轮次号，并把叙白原话交回给她（否则她只拿到短句会说「又已经给过啦？」）。
- **`read` 型推送永远是待办，改目标名也不救当轮**：12-19 16:24 实测——推送目标改成真实角色名 `lanlan=YUI` 后 `rerouted` 警告消失，但日志仍是 `enqueued callback (passive); next user turn will carry it`；上輪 15:59 排队的耳语到 16:24 才补送，猫娘第一句把旧轮当当前说「又问一遍呀」。所以点名叙白的直出不能靠 read 求当轮送达：要猫娘当轮接话只能 `respond`，只要「显示在聊天里、别叫她再开口」用 `blind`（两者都是 `visibility=["chat"]`），见下面「宿主推送选型」。
- **点名口令改可见直出 + 同轮拦截（入口层也要拦）**：精确引用、记忆卡、关键词回忆、叫叙白拿照片的 L0 直出当前走 `speak + visible=True`（`ai_behavior=respond`；12-19 晚建议把可见直出改 blind，见下），并 `_mark_spirit_answered(key)`；同一轮里 `tool_get_turn` / `tool_memory_card` / `entry_get_turn` 查到 `_spirit_answered_this_turn(key)` 只回短句（`tool_get_turn` / `tool_memory_card` 另有 `_turn_seq` + `_llm_turn_delivered` 兜底，同轮第二次再取也回短句）。宿主后台代理会直接以「入口」身份调 `entry_get_turn`（tool_calls 记录 `source=entry`，参数带 `_ctx` 含 `lanlan_name/latest_user_request/run_id`，随后宿主发「任务已完成」系统通知），它绕过 `tool_chronicle` 的 llm 路径，所以入口层必须一起拦。
- **旧坑留档：L0 耳语直出不能让工具回「已经给过」了事**：耳语 `visible=False` 时聊天窗里主人什么都看不到，猫娘工具再拿到短句就会对主人说「叙白说已经给过了」；这也是现在点名口令改可见直出的原因。
- **提醒句只报事，不教参数（2026-12-31 改）**：`chronicle` 的「什么时候用」写在 `chronicle_tool_description` 的人设末句（聊到约定 / 纪念 / 以后想做的事 → 当场就写），**推送里不再出现 `action=…`、`date=…`、`text=…`、`id=…` 这类参数小抄**。原因：这类句子一天能推 3 次（12-31 日志 19:40 / 19:42 / 20:56 同一句），第一次还常常不生效；常驻前缀里的描述每轮命中，比尾部一次性提醒便宜且可靠。日记两路提醒已合并冷却（见 §3 猫娘日记那行），胶囊到期提醒不再带 `id=`、不再教口令。要改提醒文案，先问「这是结果还是用法」：结果可以推，用法进描述。
- **档位合并成 `spirit_tier` 后旧配置怎么算**：用户配置里若还是旧的 `spirit_mode`，按 spirit_only→1、mixed→2、catgirl_only→3 自动换算；旧的 `tool_description_tier` 不再单独生效，一律落回默认 2 档。三档描述长度必须 1 档 < 2 档 < 3 档（测试 `test_tool_description_token_budget` 锁着），2 档不带动作清单（动作说明只在 `CHRONICLE_TOOL_PARAMS` 的字段 description 里），3 档文案不能出现「叙白」。
- **猫娘「变成猫 → 被叫回前台」的那句话不进备忘录素材（12-24 加）**：宿主变猫回归时会先塞一条系统环境提示（模板 `CAT_GREETING_*`，固定含「变成猫咪 / 变成猫」+「把你叫回来 / 把你叫醒、叫回来了」，已多语言收录在 `harvest.CAT_SWITCH_PROMPT_MARKERS` / `CAT_SWITCH_BACK_MARKERS`），紧随其后的那条 assistant 开场白（模型自由发挥，如「你终于忙完啦」）不是真实对话。`_generate_memo_from_turns` 遇到这种系统提示就置 `switch_pending`，跳过下一条 assistant/unknown；没有环境提示时再用 `harvest.is_cat_switch_reply` 按文本兜底。
- **递交猫娘的日记只给正文**：`diary_body()` 去掉 `# 标题`、`> 心情/关键词/生成声明`、`---`、`### 当天数据` 统计；`_handle_love_diary_trigger`、`tool_love_diary`、`tool_read_diary`（猫娘日记只拼条目正文）已统一。`_day_narrative` / `_happened_note` 用的 `diary_paragraphs` 本来就是正文段。
- **插件入口要标 `metadata` Agent 隐藏，不能只摘一个入口**：12-19 16:45 实测——宿主后台代理在 turn_end 后做 BM25+LLM 筛选（`UserPlugin Stage 1`），扫到 `get_turn` 入口就会自己去调（`source=entry`，带 `_ctx.latest_user_request`），无论入口返回什么，宿主都会发「任务已完成，请YUI汇报」`task_result` 通知并把猫娘再叫起来多回一句；16:58 把 `get_turn` 摘成普通方法后，代理立刻改选 `read_day` 入口，问题照旧。宿主 `DirectTaskExecutor._is_plugin_entry_agent_hidden` 认入口 `metadata` 里的 `agent_hidden=True`（以及 `agent_exposed` / `llm_exposed` / `agent_auto`），标了之后入口只对浏览页 `action:call` 和内部调用生效，不进自动 Agent 路由（`Pre-filtered plugin(s) with no visible entries` 后整插件被跳过）。现在所有 `@plugin_entry` 都带 `metadata={"agent_hidden": True, "agent_exposed": False, "llm_exposed": False}`；`entry_get_turn` 仍不挂入口（只给猫娘工具 `tool_chronicle(action="get_turn")` 和 L0 直出用）。新增入口记得照抄这行 metadata。宿主文档 `docs/zh-CN/plugins/entries.md`「Agent 能看到哪些入口」与此一致：`agent_hidden=true` 或 `agent_auto` / `agent_exposed` / `llm_exposed` 任一为 false 即不参与，只影响 Agent，浏览页 `action:call` 和内部调用照常。
- **宿主推送选型：respond / read / blind 与「一条消息多条回复」**（2026-12-19 晚据宿主 `main` 分支源码核对：`docs/zh-CN/plugins/push-message.md`、`plugin/server/messaging/proactive_bridge.py`、`app/main_server/character_runtime.py`）：
  - `visibility` 只管**给用户看在哪**：`["chat"]` → `render_chat_blocks` 渲染为带插件来源的聊天气泡（不是猫娘头像/名字）；`[]` 不直接显示。
  - `ai_behavior` 管**模型怎么处理**：`respond` = 进上下文 **且立即起一个新回合**（`proactive_bridge` 映射 `delivery_mode=proactive` → `submit_proactive_callback`）；`read` = 进上下文、不打断（文本会话走 `enqueue_agent_callback` 队列，下一次用户开口才带上）；`blind` = **不进模型上下文、不起回合**（`character_runtime.py` 看到 `blind` 会把 `delivery_mode` 强制改成 `silent`，silent 不入队也不提交主动回调）。
  - 结论：想让叙白直出「只显示在聊天里、不再叫猫娘开口」→ `visibility=["chat"]` + `ai_behavior="blind"`；想保留「她接叙白的话」就得 `respond`，并接受多一条。`result_kind="event"` / `meta.agent.delivery` 只改汇报措辞或直达调用的投递，不改会不会被唤醒；`finish(delivery="silent")` 是不汇报。
  - 12-19 16:58 实机对账：一条用户消息 3 个回合——① 猫娘对用户原话的正常回复（唯一合理的一条）；② 叙白 `speak`→`respond`→ 主日志 `submitting proactive callback` → 16:58:26/28 猫娘回叙白（多出来）；③ Agent 16:58:30 `TRIGGER entry=read_day` → `task_result` 通知「来自插件「对话编年史」的任务已完成，请YUI…汇报」→ 16:58:34～37 又一个回合（多出来）。
  - **现状（2026-12-25 定稿，别再建议改）**：① `[plugin] passive = true` 已加（`plugin.toml` 第 25 行附近），整插件退出 Agent 分派；② `_push_to_catgirl` 保持 `ai_behavior="respond" if respond else "read"`（`__init__.py` 约 2540 行），**可见直出就走 `respond`，这是实测最优的技术分支**——改 `blind` 虽然能少一个回合，但猫娘会不知道叙白刚说了什么，体验反而变差；以后别再提「改成 blind」这个改法。要压重复回复，只在 `_spirit_answered` / `_l1_was_delivered` 这一层拦截，不动投递方式。
  - 取舍：`blind` 不进模型上下文，猫娘不知道叙白刚说了什么；她若自己调 `chronicle` 工具拿到同一条，`_spirit_answered` / `_l1_was_delivered` 仍会拦成短句。文本会话下没有「让她知道但不开口」的干净选项（`read` 会排队到下一轮）。
- **整插件退出 Agent 分派：`[plugin] passive = true`**：宿主 `docs/zh-CN/plugins/plugin-toml.md` 写明「纯监听/集成插件可设置 `passive = true`，使其完全不参与 Agent 分派」，`plugin/core/registry.py` 读的就是 `[plugin]` 表的 `passive`（默认 false）。编年史给猫娘的检索已由 `@llm_tool chronicle` 覆盖，不靠喵能力 Agent 自动路由，这比逐个入口 `agent_hidden` 更彻底：整插件不是候选，不跑 BM25+LLM 精选，关键词也不会再把这一轮送进事后检查。它只影响 Agent，浏览页 `action:call`、其他插件调用、工具调用照常。
- **插件 `keywords` 是正则、而且会触发事后检查**：宿主文档 `docs/zh-CN/architecture/agent-system.md`「事后检查」写：用户发起的一轮结束后，若她没调会动手的工具，主服会发 `turn_check_request`；「用户原话命中任一插件关键词」是进入检查的信号之一。插件 `keywords` 里的「对话」「记录」「日记」「备忘录」「回忆」都是日常词，只要插件仍参与 Agent 分派，普通聊天也可能被挑中入口 → `task_result` → 多一句「任务已完成」。设 `passive = true` 或全部入口 `agent_hidden` 后才不进候选。`result_kind="event"` 只能把「任务已完成，请汇报」换成「新消息，请回应」，仍会起一个回合。
- **宿主怎么拼模型请求（要改注入/推送/摘要逻辑先看这条）**：`DEVELOPER.md` §11 记录了 2026-11-02 构建的拼装顺序——L0 稳定前缀（角色扮演总则 + 角色卡 + 长期记忆 + `先前对话的备忘录: `）→ L1 `recent.json` 历史（首条固定是备忘录 system，AI 消息自带 `[20261231 Thu 21:13]`）→ L2 每回合注入块（`======以下为参考知识/本轮参考/表达素材/相关往事======` + 各自"这不是用户说的话"NOTE + 收尾句，作为合成消息挂在 anchor 之后，不进 system）→ L3 用户这句话；插件推送走 `======[系统通知]…======`。要点：易变内容绝不进前缀（宿主主模型 prompt 缓存命中 69%，插中间会全废）、超预算**整块丢弃不截半**、摘要失败保留原文、单条超长保头保尾。同一份里的"不要重复宿主记忆职责"边界也适用于新功能设计。

## 10. 验证与交付

日常改动只做轻量验证（见 §11 约定）：`python -m py_compile <改过的文件>` + 相关单测（`python -m unittest tests.test_xxx`）。
下面这套是全量，留给发布/上架流程（§12.2）和改了清单/入口/资源的时候。

```powershell
python tools/check_plugin.py                              # 清单/入口/资源/全部文件可编译 + 文档数字一致性
python tools/check_i18n.py                                # 入口名/字段名中英文是否对齐（必须全绿）
python -m unittest discover -s tests -t .                 # 464 条：单元 + 入口冒烟（约 8 分钟）
python -m py_compile __init__.py                          # 单文件语法
python -m ruff check . --select F,B                       # 只看真问题；vendor/ 的告警是同步副本，别手改
python tools/symbols.py <关键词>                           # 新对话里重新定位用
```

改完源码必须让宿主 reload 才生效（插件管理器重载，或 `POST /plugin/neko_daily_chronicle/reload`）。需要交付安装包时用 `python tools/package_plugin.py`（N.E.K.O 必须在运行）。

## 11. 这个目录的维护约定

- 改了功能，**同步 §3 对应行**（关键词要写用户会说的话）和 §4 的规模/职责；改入口 id 必须同步 §5、`i18n/*.json` 和 `static/index.html` 的调用点。
- **规范：非上架流程只跑简单测试，不跑全流程**（这个项目改得非常频繁；每次跑 464 条单测 + i18n + 打包只留给发布）：默认只做
  `python -m py_compile <改过的文件>`（或 `python -m unittest tests.<相关测试>`）确认没写坏；
  只有改到 `plugin.toml` / 入口注册 / i18n / 静态资源时，才补 `python tools/check_plugin.py`。
  全量单测（464 条）、`check_i18n.py`、`package_plugin.py`、官方 check 只在上架/发布流程（§12.2）跑。
  给小改动跑全量会被判定为过度验证——用户已经明确要求过这一点。
- **优化方向默认只调「宿主侧」**（2026-12-31 定）：日常优化与调整指插件对宿主那边的影响——工具描述 / schema、推送次数与文案、回合数、注入位置；**内置模型（插件自己直连的免费模型，`_run_day_pack` / `memo` / `title` / `cards` / 日记分段）不动**，除非用户明确说「改内置模型」。看到日包的低命中率、429、输出超长也不要顺手改，先记下来等明确指令。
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
| 4 | `python -m unittest discover -s tests -t .` | 末尾 `OK`（当前 464 条，约 8 分钟） |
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
