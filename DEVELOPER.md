# 对话编年史 · 开发文档（DEVELOPER.md）

> 面向**接续开发**本插件的开发者。本文档是开发者的单一入口：
> 功能、用法、全部调用接口、代码结构、开发流程、以及**变更记录**。
>
> **强制约定：每次修改本插件，都必须在本文件末尾「变更记录」追加一行**，
> 写明改了什么、为什么、影响哪些文件。别人靠这份记录才能接得上手。

- 插件 ID / 目录名 / entry 包名：`neko_daily_chronicle`（三者必须一致）
- 版本：`0.3.3`（改功能/改接口时递增）
- 宿主：N.E.K.O（Electron 外壳 + 冻结的 Python 服务 `projectneko_server.exe`）
- 插件服务器：默认 `http://127.0.0.1:48916`
- 运行数据目录：`<用户数据根>/plugins/neko_daily_chronicle/data/`
- 运行配置：`<用户数据根>/plugins/neko_daily_chronicle/config/plugin.toml`

---

## 1. 这个插件做什么

把每天你和猫娘/角色在 N.E.K.O 里的对话**完整留下来**，并整理成几样东西：

| 产出 | 位置 | 说明 |
| --- | --- | --- |
| 原始记录 | `data/raw/YYYY-MM-DD.jsonl` | 每条对话一行 JSON，**只追加、不覆盖**，是唯一事实来源 |
| 章节 | `data/chapters/YYYY-MM-DD.md` | 小说式排版：分场景、标时间、标说话人，**原话不改写** |
| 自动日记 | `data/diary/YYYY-MM-DD.md` | 每章一篇，优先由模型写，否则本地第一人称摘要 |
| 每日备忘录 | `data/chapters/备忘录-*.md` | 抓宿主 recent.json 的「先前对话的备忘录」，只追加新增段 |
| 猫娘日记 | `data/neko_diary/YYYY-MM-DD.md` | 猫娘**自己**写，单独存放、只追加、不覆盖，绝不改自动日记 |

核心设计取向：**原始记录先行**。章节、日记都是原始记录的派生，删掉可随时重算；
换模型、改排版、修 bug 都不会丢已记下的对话。

---

## 2. 技术栈与 SDK

- 基于 `NekoPluginBase`，用装饰器：`@neko_plugin`、`@lifecycle`、`@message`、
  `@timer_interval`、`@plugin_entry`、`@ui.context` / `@ui.action`、`@llm_tool`。
- 界面只有静态浏览页：`static/index.html`（单文件内联 CSS + JS），地址 `/plugin/neko_daily_chronicle/ui/`。
  0.2.0 起已移除 Hosted UI 的 `ui/panel.tsx`，不要再往里加 TSX。
- **零第三方依赖**：模型直连用标准库 `urllib`；数据库是 SQLite（宿主 `self.db` 或用文件）。
- 采集依赖宿主：`bus.memory`（用户消息）、`bus.conversations`、
  `host.store`（`<用户数据根>/memory/<角色>/time_indexed.db`，双方对话都在这里）。
- SDK 源码被冻结在 `projectneko_server.exe` 里，API 靠官方文档 + 真实插件源码核对，
  不要凭记忆猜接口。

---

## 3. 数据流

```
@message(source="chat")  ─┐
                          ├─→ 归一化 + 指纹去重 ─→ raw/YYYY-MM-DD.jsonl（只追加）
@timer_interval(60s) 轮询 ─┘
   bus.memory / bus.conversations / host.store        │
                                                       ▼
                              章节生成（纯函数，可随时重算）→ chapters/*.md
                                                        │
                                                        ▼
                   模型可用？ ──是──→ 提示词 → /chat/completions → 自动日记
                              └─否──→ 本地统计摘要（关键词/心情/片段）→ 自动日记
```

- 两条采集来源按"精确指纹 + 时间桶指纹"去重，既不漏也不重。
- 角色回复只在宿主对话存储里，总线只给用户一半；插件按"一问一答交替"推断角色。
- 宿主会把环境提示（`======以下为环境提示======`）塞进流，按系统消息滤掉。
- 所有落盘走同一把锁，写文件先写 `.tmp` 再 `os.replace`，避免半截文件。

---

## 4. 使用方式（给用户的速览）

- 启动后每 60s 补录、每 5min 刷新"今天"章节、每 30min 抓一次备忘录、跨零点结算昨天。
- 面板：生成今天 / 生成所选日期 / 立即生成日记 / 重算全部日期 / 立即补录 / 立即抓取备忘录。
- 浏览页：`/plugin/neko_daily_chronicle/ui/`，按日期翻看带序号的完整对话、看章节/日记、
  搜索原文、收藏回忆录、**点某行复制序号短语**。
- 让猫娘调取记录靠**序号**（`#12` = 当天第 12 条）：`把 10月7号第13条念给我听`。

---

## 5. 调用接口（全部入口）

### 5.1 运行时入口（Agent / 插件管理器 / 浏览页可调）

> **完整 id 清单以 `KNOWLEDGE.md` §5 为准**（含记忆卡 `cards_*`、放映厅 `screening_*`、
> 图集 `*_image*`、配置 `*_config`/`*_models`、审计 `tool_calls`、补录 `backfill_*`）。
> 下表只记参数较多的常用入口，新增入口时不必两处都写，改 KNOWLEDGE 那一份即可。

| 入口 | 作用 | 关键参数 |
| --- | --- | --- |
| `status` | 天数/章节/日记/今天句数/模型状态/数据目录/复制短语配置 | — |
| `harvest_now` | 立即从总线补录一次 | — |
| `inspect_capture` | 排障：打印总线字段名与角色识别结果（不写入） | `sample` |
| `build_day` | 生成指定日期的章节与日记 | `date`,`force`,`with_llm`,`with_diary` |
| `build_today` | 生成今天的章节（可选带日记） | `with_diary` |
| `generate_diary` | 立即生成某天的自动日记 | `date` |
| `build_all` | 按原始记录重算全部日期 | `with_diary`,`limit` |
| `list_days` | 列出有记录的日期及章节/日记/猫娘日记状态 | `limit` |
| `read_chapter` / `read_diary` | 读某天正文（默认只回元信息） | `date` |
| `read_day` | 读某天的对话原文（带序号，分页） | `date`,`start`,`count` |
| `get_turn` | 按序号取一条原文 | `index`,`date` |
| `recent` | 最近几条原文 | `count`,`date` |
| `search_chat` | 在对话原文里检索 | `query`,`limit`,`days` |
| `search` | 在章节与日记里全文检索 | `query`,`limit` |
| `cat_write_diary` | 猫娘自己写一篇日记（追加、不覆盖；可带心情/标签/可见性） | `date`,`text`,`mood`,`tags`,`visibility` |
| `cat_read_diary` | 读猫娘自己的日记（含「仅自己可见」的私密内容） | `date` |
| `cat_list_days` | 列出猫娘写过日记的日期 | — |
| `list_cat_diaries` | 一次返回猫娘自己写的全部日记（含私密），供浏览页「猫娘日记」 | `limit` |
| `capture` | 手动补记一句话 | `text`,`role`,`speaker` |
| `toggle_memory` | 按日期+序号收藏/取消收藏 | `date`,`index`,`on` |
| `memories` | 列出收藏（回忆录） | — |
| `save_memo` / `save_title` / `save_diary` | 保存某天的备忘录/章节标题/自动日记 | `date`,`text` |
| `fetch_memo_now` | 立即抓取备忘录 | — |
| `memo_state` | 读某天备忘录+标题+自动日记 | `date` |
| `select_day` | 面板切换到指定日期 | `date` |
| `capsule_write` | 封存一枚时间胶囊 | `text`,`unlock_date` |
| `capsule_list` | 列出时间胶囊（未到期只回日期/字数；带 `master_count` / `catgirl_count`） | `limit`,`include_locked`,`author` |
| `capsule_nudge` | 把「再写一枚时间胶囊」的提醒递给她（`respond`）；已写过也照催，默认换新的解锁日 | `unlock_date` |
| `capsule_read` | 打开已到期胶囊（按 id 或日期） | `id`,`date` |

> 日期参数 `date` 接受 `YYYY-MM-DD` / `YYYY/MM/DD` / `YYYY.MM.DD` / `YYYYMMDD`，
> 也接受自然中文：`今天/昨天/前天/明天/后天`、`10月7号`、`十月七日`、`2026年10月7日`、
> `二〇二六年十月七日`（年份月日里的中文数字也认）。
> 序号 `index` 接受阿拉伯或中文数字（`13` / `第十三` / `13条`）。

### 5.2 LLM 工具（让角色自己能翻记录）

只有一个注入对话的工具，按 `action` 分发（每轮约百 token）：

| `action` | 作用 |
| --- | --- |
| `read_diary` / `write_diary` | 读/写猫娘自己的日记（写默认追加） |
| `write_capsule` | 以猫娘口吻封存时间胶囊（`date` = 解锁日） |
| `read_capsule` | 带日期打开那天到期的胶囊；不带日期列出全部 |
| `get_turn` | 按日期+序号取一条对话原文（`date` + `index`） |

具体实现仍是 `tool_*` 方法（不再逐个注册为 LLM 工具）；检索、统计、拾光、放映厅等改由 `@plugin_entry` 供面板/宿主 Agent 调用。

### 5.3 生命周期 / 定时器 / 消息

| 类型 | id | 触发 | 说明 |
| --- | --- | --- | --- |
| `@lifecycle` | `startup` / `shutdown` / `config_change` | 生命周期 | 读配置、建 store、补录、结算 |
| `@timer_interval` | `harvest_tick` (60s) | 定时 | 从总线补录 + 刷新今天章节 |
| `@timer_interval` | `finalize_tick` (600s) | 定时 | 结算已结束日期的章节+日记+提示 |
| `@timer_interval` | `memo_tick` (1800s) | 定时 | 抓宿主 system 备忘录 |
| `@timer_interval` | `capsule_tick` (3600s) | 定时 | 每天设定时刻后检查到期胶囊，只提醒猫娘一次 |
| `@timer_interval` | `backfill_tick` | 定时 | 历史补录：一个心跳整理一天，带日配额，失败不扣额度 |
| `@message` | `capture_chat` (source=chat) | 聊天消息 | 实时接住每条消息（同步、不抛异常） |

> 定时器间隔在**装饰器求值时固定**，因此是写死常量，不做配置；配置只控制
> "要不要做"（如 `finalize_enabled`）与节奏阈值。

### 5.4 界面

- 只有一个界面：静态浏览页 `static/index.html`（`/plugin/neko_daily_chronicle/ui/`），
  它通过 `/runs` 直接调 §5.1 的运行时入口，**不依赖** `@ui.context` / `@ui.action`
  （这两个装饰器 0.2.0 起已不再使用，不要照着旧文档新增）。
- `plugin.toml` 里 `[[plugin.ui.panel]]` 的 `id` 必须固定为 `main`，否则宿主会额外补一个
  空的 legacy `main` 入口（见 `KNOWLEDGE.md` §9）。
- 浏览页的模型状态**以真实探测结果为准**：`probed=true` → 绿「可用」；
  `probed=false` → 红「不可用（原因）」；未探测 → 橙「待检查」。不要用
  `available`（那只代表"配置了端点"）当"真能用"。

---

## 6. 配置（`[chronicle]` 段）

完整清单见 `config.example.toml` 与 `config.schema.json`。常用项：

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `diary_engine` | `auto` | `auto`/`llm` 用模型；`local` 只本地摘要 |
| `diary_style` / `diary_language` | `first_person` / `zh-CN` | 日记风格与语言 |
| `diary_source` | `memor` | 日记正文来源：`memor` / `transcript` |
| `memo_append_mode` | `tail` | 备忘录抓取：`tail` / `line` / `append` |
| 模型端点 / API Key | — | 统一在浏览页「模型配置」按钮维护，不再作为插件配置项 |
| `llm_timeout_seconds` / `llm_temperature` | `60` / `0.4` | 模型请求超时与温度（保留为配置项） |
| `cat_diary_enabled` / `cat_diary_dir` / `cat_diary_word_limit` | `true` / `neko_diary` / `500` | 猫娘日记 |
| `cat_diary_default_visibility` / `cat_diary_default_mood` | `public` / `neutral` | 猫娘日记默认可见性与心情（`private`=仅自己可见，猫娘自己仍读得到） |
| `copy_phrase_prefix` | `把` | 浏览页复制短语里**日期前**的词 |
| `copy_phrase_mid` | `的第` | 日期与序号之间的词 |
| `copy_phrase_index_unit` | `条` | 序号后的单位 |
| `copy_phrase_suffix` | `念给我听` | 复制短语末尾 |
| `scene_gap_minutes` | `30` | 间隔超过则另起场景；`0` 整天不切分 |
| `master_name` / `catgirl_name` | `主人` / `猫娘` | 章节/日记里的显示名 |
| `redact` | `[]` | 写盘前替换成 `＊＊＊` 的字符串 |
| `search_default_days` / `search_default_limit` / `search_snippet_limit` | `7`/`20`/`120` | 检索默认 |
| `capture_all_sources` | `false` | 是否连系统/工具消息一起收 |
| `read_host_memory_store` | `true` | 是否读宿主对话存储（双方对话） |

复制短语拼法：`{copy_phrase_prefix} {日期} {copy_phrase_mid} {序号} {copy_phrase_index_unit} {copy_phrase_suffix}`
默认 → `把 2026-10-07 的第 13 条念给我听`。四段都可在运行配置里自定义。

非法配置不会让插件失效：解析失败回落到默认值，并在日志与 `status` 的
`config_warnings` 里列出。

---

## 7. 代码结构

目录树、"改某个功能该看哪个文件"、入口 id 全表、落盘布局都维护在 **`KNOWLEDGE.md`**（唯一事实来源：
两张表写在一起必然逐渐失真，所以这里不再重复一份）。接手改动前先读那一页，本节只留几条不变的约定。

**接续开发提示**：
- 业务逻辑尽量放 `chronicle/` 纯函数模块，`__init__.py` 只做装配和装饰器绑定。
- 新入口按功能域加在 `routers/*.py`：入口里用 `self.main_plugin.xxx` 访问插件状态与内部方法，入口 id 全插件唯一。
- 序号（`#编号`）由 `reader.numbered_turns` 统一定，章节/浏览页/工具用同一套，
  改编号逻辑会影响所有展示，务必跑 `tests/`。
- 配置默认值、解析、`as_public_dict` 三处要一起改（`chronicle/config.py`）。
- 面板新增 i18n key 要在 `i18n/zh-CN.json` 和 `en.json` 都加（`check_i18n.py` 会查）。

---

## 8. 开发流程（每次改完必走）

```bash
# 1. 静态自检（清单/入口/资源/语法，等价于宿主「校验」）
python tools/check_plugin.py

# 2. i18n key 对齐
python tools/check_i18n.py

# 3. 单元测试 + 入口冒烟（254 个，纯标准库）
python -m unittest discover -s tests -t . -v

# 4. 在真机里重载（改完源码必须 reload 才生效）
python <skill>/scripts/host_api.py reload neko_daily_chronicle
python <skill>/scripts/host_api.py logs neko_daily_chronicle      # 看日志排障
python <skill>/scripts/host_api.py surfaces neko_daily_chronicle  # 看面板 warnings
python <skill>/scripts/host_api.py entries neko_daily_chronicle   # 看收集到的入口/工具
python <skill>/scripts/host_api.py trigger neko_daily_chronicle <entry> --args-file args.json

# 5. 需要交付时打 .neko-plugin 包（N.E.K.O 必须在运行）
python tools/package_plugin.py    # 同步源码 → 调宿主打包 → 校验哈希 → 复制到 dist/
```

> 打包只有一条正路：让宿主自己打包（`/plugin-cli/build` 只认宿主自己的插件根）。
> `.neko-plugin` 里的 `payload_hash` 只有宿主能算对，不要手搓 zip。
> 目录名 / 插件 ID / entry 包名必须一致。

**改完代码后，别忘了在本文件「变更记录」追加一行**——这是硬性约定。

---

## 9. 已知边界与注意事项（接续开发必读）

- **消息总线只给"用户那一半"**：`bus.memory` 只有 `user_message`；`bus.conversations`
  只回一份快照；角色回复要读宿主 `time_indexed.db`（`read_host_memory_store`）。
- **解包要反复剥**：`SdkRecord → .raw={"value": MemoryRecord} → MemoryRecord`，
  停在任何一层都会把 `content`/`type` 吞掉。对象转 dict 时合并内层 `.raw`。
- **宿主把环境提示塞进对话流**：按系统消息过滤，别当"角色说的话"。
- **模型 401 / 网络不通时不抛异常**：`llm.chat_completion` 返回 `(None, reason)`，
  调用方降级成本地摘要。`_build_day` 会把 `skipped=no_model` 和 `reason` 带进返回，
  UI 据此提示"日记未生成"。
- **模型状态显示要看 `probed` / `usable`**，不要只看 `available`（配置了端点≠真能用）。
- **定时器各自跑在独立线程**，落盘必须加锁；`@message` 处理器是同步的，异常不能冒泡。
- **`@plugin_entry` 处理器必须 `async def`**，返回 `Ok(...)` / `Err(SdkError(...))`，
  不要抛异常。`@llm_tool` 返回普通 dict，用 `*,` 强制 keyword-only。
- **配置只控制"要不要做"**，定时器间隔是写死常量。
- 沙箱里 `tempfile.mkdtemp()` 建不了目录（WinError 5），测试用普通 `mkdir`。

---

## 10. 变更记录（CHANGELOG）

> **规则：每改一次插件，都必须在此表顶部追加一行。**
> 格式：`日期 | 版本 | 改动摘要 | 涉及文件`。这能让后来者快速看出每个版本改了什么。

| 日期 | 版本 | 改动摘要 | 涉及文件 |
| --- | --- | --- | --- |
| 2027-01-01 | 0.3.3 | **发布 stable**：版本号 `0.3.2` → `0.3.3`，把 0.3.2 发布后（12-29 起）的改动收口为稳定版：礼物册、心愿单、句尾收藏符号、生日/纪念日胶囊续封、模型限流与成本治理（全局闸 + 429 冷场 + `max_tokens` 透传 + 备忘录本地聚类 + 日包随机开工 20 秒错峰 + 用量按请求发生日记账）、纯函数与只读层外迁；464 条单测、`check_plugin.py`、i18n 与 CI 同参数 Ruff 全过 | `plugin.toml`、`pyproject.toml`、`DEVELOPER.md`、`README.md`、`KNOWLEDGE.md` |
| 2027-01-01 | 0.3.2（发布后） | **功能**：礼物册——`gift_enabled` 默认关，开启后猫娘能把主人给的东西记成一本册子。数据 `data/gifts.jsonl` 单文件追加、同 id 取最大 `version`（照 `memories.py`），三态 `draft`（本地扫出的草稿）/`confirmed`（主人手写或猫娘主动记）/`hidden`（软删，不参与朗读但占序号）；序号按 `(day, at, id)` 从早到晚固定编号，隐藏不让别的序号漂移。入口 `gift_list` / `gift_nudge` / `gift_add` / `gift_edit` / `gift_hide`，工具侧走 `chronicle` 的 `read_gift` / `write_gift`（`op=redeem` 兑现撒娇券）；日包在记忆卡之后加第 6 刀 `gifts_task` / `parse_gifts`（只加尾巴、不动 `SYSTEM` 与素材顺序，单日最多新增 3 件、每天只试一次）；`gift_chat_scan` 打开时由 `_scan_gifts` 在入库路径上用本地窄规则（给予动词 + 双人指向 + 可洗出的物件名）静默产草稿，不推送、不调模型；浏览页顶栏「相册合集」旁加「礼物」弹窗 | `chronicle/gifts.py`（新增）、`routers/gifts.py`（新增）、`chronicle/tasks.py`、`chronicle/text_parse.py`、`__init__.py`、`routers/config.py`、`static/index.html`、`config.schema.json`、`plugin.toml`、`config.example.toml`、`i18n/*.json`、`tests/test_gifts.py`（新增）、`KNOWLEDGE.md` |
| 2027-01-01 | 0.3.2（发布后） | **功能**：心愿单——猫娘自己记下想和主人一起完成的大事，`data/wishes.json` 按档案各存一份（原子写盘复用 `store._atomic_write` / `_lock`）。只收「大一点的事」（日常亲昵和吃的直接拒绝），未达成上限 12 条、已达成打钩永久保留不删除；入口 `wish_list` / `wish_nudge` / `wish_add` / `wish_edit`，工具侧 `read_wish` / `write_wish` / `achieve_wish`；达成判定两条路——对话里出现「完成词 + 心愿关键词」由 `_scan_wishes` 本地自动打钩（关键词按连接词/标点切段，整串出现或覆盖 7 成即算），或猫娘自己调 `achieve` 补漏，全程不调模型；主人添加/修改不受每日一条与黑名单限制，只保留字数、去重与未达成上限约束 | `chronicle/wishes.py`（新增）、`routers/wishes.py`（新增）、`__init__.py`、`static/index.html`、`i18n/*.json`、`tests/test_wishes.py`（新增）、`KNOWLEDGE.md` |
| 2027-01-01 | 0.3.2（发布后） | **功能**：句尾收藏符号——`/` 收猫娘上一句、`*` 收自己这一句，后面跟数字表示从下往上第几条（`/3`），全角数字也认；字符可在插件配置里改（`favorite_prev_mark` / `favorite_self_mark`）。解析在 `chronicle/models.py::FavoriteMarks / resolve_favorite_marks / clean_favorite_mark / split_favorite_marker / is_favorite_marker_only`（`D:/` 路径与 `**加粗**` 收尾不算口令），入口 `__init__.py::_handle_quick_favorite / _favorite_row` 是 L0、与档位无关，静默只写回忆录且重复收藏幂等；整句只有口令时 `_ingest` 拦下不入库；显示层（`reader.turn_row` / `chapter._render_turn` / `diary.build_transcript`）统一去掉口令 | `chronicle/models.py`、`chronicle/reader.py`、`chronicle/chapter.py`、`chronicle/diary.py`、`__init__.py`、`config.schema.json`、`plugin.toml`、`config.example.toml`、`static/index.html`、`tests/*` |
| 2027-01-01 | 0.3.2（发布后） | **功能**：生日 / 纪念日胶囊每年续封——写入时带 `repeat_yearly`（浏览页勾「每年这一天」、工具 `repeat=true`），到期提醒成功后 `chronicle/capsule.py::roll_next_year` **本地**续封下一年一枚（正文/作者照抄，旧的那枚不改写，`repeat_from` 保证同一枚只续一次，2 月 29 日回落 2 月 28 日）；受 `capsule_repeat_enabled` 控制（默认关，关掉只当普通胶囊提醒一次） | `chronicle/capsule.py`、`__init__.py`、`static/index.html`、`config.schema.json`、`plugin.toml`、`config.example.toml`、`tests/test_capsule.py` |
| 2027-01-01 | 0.3.2（发布后） | **成本/调度**：①`chronicle/llm.py` 加全局单闸——两次请求最小间隔 `RATE_LIMIT_MIN_INTERVAL` 2 秒，429 触发 `RATE_LIMIT_COOLDOWN_SECONDS` 60 秒冷场并按 `Retry-After` 与连续撞限流次数递增（60→120→240→300，封顶 5 分钟），冷场期内直接拒绝发送；②所有模型入口透传 `max_tokens`，整理类任务用 `estimate_output_tokens` 按输入长度动态给上限；③备忘录整理改「本地切句 + 重复聚类」——`plan_clusters` / `apply_clusters` 只在存在疑似重复簇时才提交模型合并，没重复不调模型，解析失败保留原备忘录；④日包开工时刻改 `_finalize_target_ts` 在 18 点后随机挑一刻（写进 `state.json`，当天不重掷），各刀之间按 `PACK_REQUEST_GAP_SECONDS` 20 秒错峰；⑤`llm_calls.jsonl` 记账口径改「按请求实际发生日」(`day`) + `target_day`，整理昨天数据的调用算今天 | `chronicle/llm.py`、`chronicle/memo.py`、`__init__.py`、`routers/audit.py`、`routers/config.py`、`static/index.html`、`tests/test_memo_sections.py`、`tests/test_store_and_llm.py`、`KNOWLEDGE.md` |
| 2027-01-01 | 0.3.2（发布后） | **重构**：`__init__.py` 瘦身两步走——①纯函数外迁：口语解析/日期归一/日记与备忘录正文裁剪到 `chronicle/text_parse.py`，入口审计到 `chronicle/audit_hook.py`（安装点仍留在 `__init__.py` 且必须在 routers 导入之前）；②只读层外迁：图片目录/缩略图/base64/data-url/推送 part 到 `chronicle/imaging.py`，只读检索口播到 `chronicle/look.py`；`__init__.py` 保留同名再导出与 `_image_*` / `_look_*` 薄壳，`routers/` 与测试调用点不动；按域拆 mixin（第 3 步）评估后暂缓，决策写进 `KNOWLEDGE.md` §4 | `chronicle/text_parse.py`（新增）、`chronicle/audit_hook.py`（新增）、`chronicle/imaging.py`（新增）、`chronicle/look.py`（新增）、`__init__.py`、`routers/*`、`tests/*`、`KNOWLEDGE.md`、`AGENTS.md` |
| 2027-01-01 | 0.3.2（发布后） | **功能**：调取记录时的日期补全改成「取最近一次」——`chronicle/text_parse.py::_prefer_past`。没写全的日期补出来后如果还在今天之后（今年/本月那次还没到、自然没有记录），就按缺省的层级往前退一格：缺年退一年（1 月说「10月13号」→ 去年 10 月 13 号）、只缺月退一个月（1 号说「13号」→ 上个月 13 号），退到的月份没有那天就取当月最后一天；写明年月的（「2026年10月13日」「今年12月」）不倒退。`_normalize_day_text` 的四个补全分支（「13号」「12月」「10月13号」「10-13」）全部改走它，`_reference_day` / `parse_love_diary_request` / 照片与引用口令随之生效；测试里的样例日期改为跟着"最近一次"走，跨年不再红 | `chronicle/text_parse.py`、`tests/test_xubai_l0.py`、`tests/test_entry_smoke.py`、`KNOWLEDGE.md`、`DEVELOPER.md` |
| 2026-12-31 | 0.3.2（发布后） | **文档**：新增 §11「宿主模型请求上下文拼接（2026-11-02 构建核对）」——从 `projectneko_server.exe`（Nuitka 编译）抽文本常量还原宿主拼 prompt 的顺序（L0 稳定前缀 / L1 recent 历史 / L2 每回合注入块 / L3 用户句 + 工具 + 系统通知），记录注入块围栏与 NOTE 原文、记忆渲染预算（整段丢弃策略）、`CompressedRecentHistoryManager` 压缩规则（失败保留原文 / 硬上限丢最旧 / 分段 map-reduce）、插件推送与 `context_append` 通道，并给出本机实测缓存命中（主模型 69%）；末尾列 11 条对齐结论（前缀稳定、元说明、整块丢弃、保头保尾等）与"不要重复宿主记忆职责"的边界 | `DEVELOPER.md`、`KNOWLEDGE.md` |
| 2026-12-31 | 0.3.2（发布后） | **文案/引导**：写日记的两条耳语提醒（`_handle_diary_intent` / `_handle_diary_moment`）从「想自己写就直接调用」的建议语气改成带可抄参数的指令——`action=write_diary、date=<当天>、text=<你写在纸上的正文>`，并把工具包装成「把这页纸塞进日记本」；提醒仍是 `whisper`（不额外催她答一轮），只在对话尾部多 30~60 token，不动工具描述、不破坏前缀缓存；代笔口令「<精灵名>帮我记」保留 | `__init__.py`、`DEVELOPER.md` |
| 2026-12-31 | 0.3.2（发布后） | **功能/修复**：猫娘把日记写在对话里也会落盘。①新增 `_handle_catgirl_self_diary`——叙白提醒后（或主人吩咐动笔后）她自己写出正文时，只要出现动笔描写（`SELF_DIARY_PEN_HINTS`：笔尖/纸上/歪歪扭扭…）且正文以日期或「今天」开头（`SELF_DIARY_LEAD_RE`），就剥掉动作括号、按原样存成 `author=catgirl` 条目；当天已有同样内容则跳过，收录成功后关窗口，避免再被「叙白帮我记」代笔一次。②新增 `_handle_diary_pen_cue`——主人说「拿出纸笔写下这一刻」这类指令（`DIARY_PEN_CUES`）直接开 `DIARY_PEN_WINDOW`(300s) 收录窗口、同时打开代笔窗口，不再额外推提醒。排查结论：12-31 的日记没落盘是因为她只在聊天里写了正文（既没调 `chronicle` 工具、也没说「叙白帮我记」），旧逻辑没有第三条路径；缺失的那条已手动补进 `store.db` | `__init__.py`、`tests/test_xubai_l0.py`、`KNOWLEDGE.md`、`DEVELOPER.md` |
| 2026-12-29 | 0.3.2（发布后） | **文案**：拾光「缺 Python」引导讲清楚三件事——①为什么不能复用猫娘自己的 Python（内核冻结解释器是精简版，画不了 Tk 窗口）；②装完再发一次 `#拾光` 即可、不用重启（每次都重新探测解释器）；③点「否」不影响使用，文字拾光兜底。`_catalog_reason_text` 与 `MessageBoxW` 文案同步，quickstart 补上自动探测顺序（`NEKO_WINDOW_PYTHON` → 官方安装 → PATH → 自带 `bandd`） | `__init__.py`、`docs/quickstart.md`、`KNOWLEDGE.md`、`DEVELOPER.md` |
| 2026-12-29 | 0.3.2（发布后） | **文档/工具**：①`tools/check_plugin.py` 新增 `check_docs`——核对版本号（`plugin.toml` / `pyproject.toml` / `DEVELOPER.md` / `README.md`）、测试条数（README / KNOWLEDGE 六处声明，实际值用 `unittest` 收集，与 discover 同口径）、文件规模数字（`__init__.py`、`static/index.html`、`tests/*.py`、`plugin.toml`、`config.schema.json`、`chronicle/archive.py`、CSS 行号、`routers` / `chronicle` / `tools` 行数区间），不一致会在自检末尾报出来；②`AGENTS.md` 给「不要读 DEVELOPER/README」补上例外（走发布流程、改用户文案时允许读），并写明数字只改一处真相源；③`KNOWLEDGE.md` §4 登记 `docs/双开实测记录与桌面双猫娘方案.md` 为历史调研（不参与运行），并刷新各文件规模数字；④删除过期 `.codegraph/` 索引（11-27 生成，可重建） | `tools/check_plugin.py`、`AGENTS.md`、`KNOWLEDGE.md`、`DEVELOPER.md` |
| 2026-12-29 | 0.3.2 | **发布 stable**：版本号 `0.3.1` → `0.3.2`，把 0.3.1 之后（12-23 起）的改动收口为稳定版：多角色档案、模型总闸与用量统计、备忘录抓取改造、女儿与叙白交互打磨、拾光开窗兜底；12-23 已记录的「女儿五维记忆」「日记来源统一」「发布指南重写」三条同属本次发布 | `plugin.toml`、`pyproject.toml`、`DEVELOPER.md`、`README.md`、`KNOWLEDGE.md` |
| 2026-12-29 | 0.3.2 | **功能**：多角色档案——宿主切角色卡后各记各的、不串档。新增 `ArchiveRegistry`（角色名→目录、惰性建档、`safe_name`；默认档案＝插件 `data` 根目录，历史零迁移，缺 `archives.json` 时按 raw 里的 `host.store:<角色>` 反推），其它角色落在 `data/characters/<安全名>/`；`self.store` 改为按当前档案解析的属性，入库按 `turn.character` → `host.store:<角色>` → `meta.lanlan` → 当前角色 的顺序判定归属；水位、备忘录触发线、宿主签名等运行态按角色存 dict；图片按档案分层（`images/characters/<角色>/<日期>/`）；2026-12-28 升级演练（149 天 / 40895 条 / 134 章节 / 147 日记、store.db 字节数不变）前后完全一致 | `chronicle/archive.py`（新增）、`chronicle/store.py`、`chronicle/harvest.py`、`__init__.py`、`routers/*`、`static/index.html`、`tests/test_archive.py`（新增）、`tests/test_entry_smoke.py`、`KNOWLEDGE.md` |
| 2026-12-29 | 0.3.2 | **成本/调度**：①新增模型总闸 `_llm_gate`（只在 18:00–21:00 动模型，手动入口 `_allow_manual_llm` 放行 1 小时，女儿不受限）；②启动/重载后 300 秒静默期 `_in_boot_quiet` 跳过 finalize / memo / backfill；③探活按「日期 + 模型」缓存，一天一次成功探活写进 `state.json::model_probe`，重载沿用、换端点/模型作废；④`data/llm_calls.jsonl` 增记 `ms` / `cache_miss_tokens` / `cost_cny`，浏览页「模型配置」弹窗内加「📊 模型用量」（按天花费，入口 `llm_usage`）；⑤历史补漏改 5 天一个周期、18–21 点补、一次最多补 5 天，`state.backfill_job.runs` 留最近 20 次 | `__init__.py`、`chronicle/config.py`、`routers/audit.py`、`routers/config.py`、`static/index.html`、`config.schema.json`、`plugin.toml`、`config.example.toml`、`tests/*` |
| 2026-12-29 | 0.3.2 | **调整**：①备忘录抓取改单 60 秒心跳双触发（当天新对话满 20 条 **或** 距上次抓取满 30 分钟，抓完两条线一起归零）；②当天【前情提要】改成纯本地从宿主摘要末尾取约 100 字（不调模型），之后直接抄宿主 system 记录并按小句去重追加，不再用对话重写【当天记录】；③猫娘日记：写日记提醒只说一句、不再附最近原话，她回「帮我记 / 替我记」时在 900 秒窗口内自动代笔（不调模型、防重复写）；④`visible_turns` 默认滤掉 `system` / `spirit`，当天「第 N 条」不再指到叙白提示上 | `__init__.py`、`chronicle/memo.py`、`chronicle/models.py`、`chronicle/tasks.py`、`tests/test_memo_sections.py`、`tests/test_xubai_l0.py`、`tests/test_entry_smoke.py`、`KNOWLEDGE.md` |
| 2026-12-29 | 0.3.2 | **体验**：①女儿上场当众说一句招呼、上场发一条不可见「上场说明」（`visibility=[] + read`）约定先等猫娘说完再接话，提示词按「稳定 → 追加 → 变化」排序以吃前缀缓存，接话与记忆整理不受 18–21 点窗口限制，没可用模型时提示先添加模型（浏览页同提示）；②叙白支持「打开时间胶囊」直出到期正文（一次一枚，开过的记 `capsule_opened.json`）；③拾光开窗改用带完整 Tk 的外部 Python（`NEKO_WINDOW_PYTHON` / 上溯探测，不再写死开发机路径），缺 Python 时弹一次下载提示、失败退回文字拾光；命令只认 `#拾光` / 「打开拾光」 / 「叙白打开拾光」 | `chronicle/daughter.py`、`chronicle/capsule.py`、`chronicle/catalog.py`、`chronicle/catalog_window.py`、`__init__.py`、`docs/quickstart.md`、`tests/test_daughter.py`、`tests/test_catalog.py` |
| 2026-12-23 | 0.3.1 | **修复**：统一「同一天素材跟着 `diary_source` 走」——新增 `_day_branch_material` 作为单日任务统一取素材入口；手动「生成记忆卡」改用 `tasks_mod.cards_task` + 分支素材（校验也用分支素材），不再固定挂对话素材、也不再用备忘录侧输出覆盖章节标题；`transcript` 分支下备忘录整理（手动/自动）不再顺带补卡或写标题，交给日包从对话生成；`_material_for` 遇到 v1 混合素材包时按对话原话临时重建但不覆盖旧文件；新增备忘录兜底判断：选 memor/auto 但备忘录为空、只有前情提要、或长度撑不起当天对话（30 句 120 字、60 句 240 字、120 句 480 字，按 4 字/句、上限 1500）时，`_memo_branch_decision` 统一切到 transcript，并在日志/日包结果里给出原因 | `__init__.py`、`routers/memories.py`、`routers/chronicle.py`、`tests/test_entry_smoke.py`、`KNOWLEDGE.md`、`DEVELOPER.md` |
| 2026-12-23 | 0.3.1 | **功能**：给「女儿」加上五维记忆迷你版（近期/事实/反思/人格 + 工作上下文），参考宿主 `recent.json` → `facts.json` → `reflections.json` → `persona.json` 的分层，但砍掉证据仲裁、嵌入与每周自省；只有浏览页「一键整理」会调用模型（事实 1 次 + 反思 1 次短调用），平时召回走本地 BM25，0 模型调用；反思按「≥3 条事实且跨 3 天 / 被重复看到 3 次」规则晋升人格，不调合并 LLM；插话与整理共用 `_daughter_llm_lock`，慢模型下插话优先、整理让步；数据全在 `data/daughter/`，删除目录即清数据；`KNOWLEDGE.md` 补 §7.1 整段摘除清单 | `chronicle/daughter_memory.py`（新增）、`chronicle/daughter.py`、`routers/daughter.py`、`__init__.py`、`static/index.html`、`i18n/zh-CN.json`、`i18n/en.json`、`tests/test_daughter.py`、`KNOWLEDGE.md`、`DEVELOPER.md` |
| 2026-12-23 | 0.3.1 | **文档**：把 `KNOWLEDGE.md` §12 重写为「新窗口只说发布即可执行」的 SOP：固定仓库/目录信息、版本号同步 5 处、发布前测试硬门槛（清单/i18n/Ruff CI 参数/全量单测/官方 check）、提交推送与网络重试、打标签、CI 验收清单、失败处理表、官方检查本地复现、权限声明与投稿表单填法 | `KNOWLEDGE.md`、`DEVELOPER.md` |
| 2026-12-22 | 0.3.1 | **功能/调整**：①新增「女儿」小实验（`chronicle/daughter.py` + `routers/daughter.py`：启动词进入三人对话、每轮最多插一句、超时/变猫自动离场，资料卡与记忆存 `daughter/`）；②移除语义检索（删 `chronicle/semantic.py`、`semantic_*` 配置与 `system.process:spawn` 权限声明）；③日记来源说明与分段字数调整（`diary_segment_chars` 220→130）、放映厅默认关闭；④浏览页、i18n 与文档同步；⑤修复 `from_mapping` 中被误删的 23 项数值/字符串配置解析（`catalog_*`、`copy_phrase_*`、`screening_*`、`capsule_notify_hour` 等），并让放映厅相关测试显式开启开关 | `__init__.py`、`chronicle/daughter.py`、`chronicle/material.py`、`chronicle/tasks.py`、`routers/daughter.py`、`routers/__init__.py`、`plugin.toml`、`config.example.toml`、`config.schema.json`、`static/index.html`、`i18n/*.json`、`docs/*`、`tests/test_daughter.py` |
| 2026-11-08 | 0.3.0 | **完善发布合规**：`plugin.toml` 新增顶层 `[permissions.require]` / `[permissions.ask]`，声明 `system.fs:read`、`system.fs:write`、`system.env:read`、`plugin_sdk.main_agent.messages:push`、`system.process:spawn`、`system.network:connect` 并逐条写 reason，消除官方检查的 permissions warning；`KNOWLEDGE.md` 新增 §12 发布指南（版本号一致性、CI 专用 Ruff 参数、字面量 `seconds`、`id-token`/`attestations` 权限、缓存目录导致打包哈希校验失败、标签重指与本地复现方法） | `plugin.toml`、`KNOWLEDGE.md`、`DEVELOPER.md` |
| 2026-11-08 | 0.3.0 | **修复发布检查**：`backfill_tick` 的 `@timer_interval(seconds=BACKFILL_TICK_SECONDS)` 用常量传值，`neko-plugin check --release` 要求字面量 `seconds > 0`，CI 因此报 `must declare seconds > 0`；改为字面量 `300` 并删除常量 | `__init__.py` |
| 2026-11-08 | 0.3.0 | **修复 CI**：`release.yml` / `verify.yml` 调用官方市场 reusable workflow 时缺少 `id-token: write` 与 `attestations: write`，GitHub 在启动阶段直接 `startup_failure`（0 个 job），验签/发布任务无法执行；按官方 `templates/generator.py` 当前模板补齐权限 | `.github/workflows/release.yml`、`.github/workflows/verify.yml` |
| 2026-11-08 | 0.3.0 | **发布 stable**：版本号 `0.2.0` → `0.3.0`，把 0.2.0 以来累积的改动（拾光对话目录、记忆卡与时间胶囊、放映厅、叙白分层与低功耗轮询、Tk 窗口宿主等）正式收口为稳定版；本次只改版本号与文档，运行逻辑无改动 | `plugin.toml`、`pyproject.toml`、`DEVELOPER.md`、`README.md` |
| 2026-12-19 | 0.2.0 | **文案/清理**：①插件描述改为「赋予猫娘一只记录精灵……」；②`docs/quickstart.md` 按现有功能重写（浏览页 9 个页签、叙白三档与 L0 口令、照片/记忆卡、放映厅、拾光、时间胶囊、后台任务与落盘目录）；③清掉 `voice.shy_line` 的重复定义、`memo_task` 的空参数、`build_material_block` / 爱妻日记里未使用的变量、未用导入；④`parse_love_diary_request` 改用正则剥「的/看看/念念/给我」尾巴（`strip` 多字符集合语义不清）；⑤`role` 推断的 `zip` 加 `strict=True`；⑥KNOWLEDGE/AGENTS 的规模数字与入口表同步（补 `catalog_open`、删已移除的 `get_turn`） | `plugin.toml`、`docs/quickstart.md`、`KNOWLEDGE.md`、`AGENTS.md`、`DEVELOPER.md`、`__init__.py`、`chronicle/voice.py`、`chronicle/tasks.py`、`chronicle/diary.py`、`chronicle/harvest.py`、`tests/test_memo_sections.py` |
| 2026-12-18 | 0.2.0 | **功能**：①`chronicle` 工具描述三档（配置 `tool_description_tier`=1/2/3，默认 2；1 身份原文、2 +人设小抄与记忆句、3 +完整「调皮但可靠」人设与调用规则）；②叙白台词以 `（动作）台词` 写入当天 raw（`role=spirit`、`speaker=叙白`、`source=spirit`，不改旧记录），章节/日记/序号自然纳入；推给猫娘格式 `叙白（动作）台词`；③开场动作池 `voice.OPENERS`（≤10 汉字，按 exact/fuzzy/card/love_diary/diary_write/capsule/wake/empty/nudge 随机），避开最近用过与猫娘最近发言的括号动作；④L1 先调用判重：猫娘本轮先 `chronicle` 拿到同一条/同一张卡/同一天日记（180s 内）或她已说出原文，则叙白 L0 不再开口 | `__init__.py`、`chronicle/models.py`、`chronicle/voice.py`、`chronicle/config.py`、`config.schema.json`、`plugin.toml`、`config.example.toml`、`KNOWLEDGE.md`、`tests/test_xubai_l0.py`、`tests/test_entry_smoke.py` |
| 2026-12-17 | 0.2.0 | **功能**：①叙白统一口吻「叙白开口道：」取代 `【叙白】`；精确条改为「{说话人}那天说过：「原文」」，模糊回忆改为「翻到啦——…说过」，心情调侃 `voice.tease_line` 统一最多一句；②新增配置 `spirit_auto_reply`（默认 false）：开启后叙白耳语用 `respond` 让猫娘主动接话；③叙白写日记 `_handle_spirit_diary_write`（叫叙白「记一下」→ 写进当天猫娘日记，条目带 `author=spirit/author_name`，Markdown 显示「✍ 叙白代笔」）；④插件描述更新为店主指定文案（小精灵设定/往事/代笔说明），保留完整动作清单；⑤低功耗三档：醒着 1s、打盹 3s（>5 分钟无对话）、睡觉 5s（变猫或 >30 分钟无对话），新消息/叫叙白立刻唤醒 | `__init__.py`、`chronicle/voice.py`、`chronicle/config.py`、`chronicle/store.py`、`config.schema.json`、`plugin.toml`、`config.example.toml`、`KNOWLEDGE.md`、`tests/test_xubai_l0.py`、`tests/test_entry_smoke.py` |
| 2026-12-17 | 0.2.0 | **功能**：①点名调用支持省略「第」——句中提到精灵名（`spirit_name`，可改）+ 条数（日期可省）即走精确引用，如「叙白12月14号115条」；②日期缺省补全：缺年→今年、缺月→本月（「14号」）、缺日→当日（「12月」），`_normalize_day_text`/`_reference_day` 同步支持；③浏览页时间胶囊解锁日期改为年/月/日三框，年份输满 4 位自动跳月份、月份输满 2 位跳日 | `__init__.py`、`static/index.html`、`tests/test_xubai_l0.py`、`KNOWLEDGE.md` |
| 2026-12-16 | 0.2.0 | **功能/优化**：①内存：拾光 Tk 仍在独立子进程运行，插件进程不开窗不加载 tkinter（`catalog_window.py` 改惰性 `_LazyModule`），`llm.py` 惰性 urllib、`meta_db.py` 惰性 zipfile、轮次缓存 16→8 天、关窗 `gc.collect()`；②审计升级：`tool_calls` 新增 `result` 摘要（命中/条数/序号/标题/口播预览）与全量参数摘要（查找类记 `query`，正文仍不落盘），浏览页展示参数与结果两行明细；③新增配置 `spirit_name`（默认「叙白」，1–12 字）：说话前缀、点名触发、记忆卡口令、`chronicle` 工具描述同步更新（`_sync_tool_description`），浏览页按钮/弹窗标题跟随；④记忆卡加稳定序号（按日期从早到晚 `#1..N`，卡片墙显示），支持「<精灵名> 记忆卡 序号/名称」口令与 `action=memory_card`（`index`/`text` 模糊：标题/别名→相似度→正文），`look` 也能翻记忆卡 | `chronicle/catalog_window.py`、`chronicle/llm.py`、`chronicle/meta_db.py`、`chronicle/reader.py`、`chronicle/store.py`、`chronicle/voice.py`、`chronicle/config.py`、`chronicle/memories.py`、`__init__.py`、`routers/config.py`、`routers/capsule.py`、`static/index.html`、`plugin.toml`、`config.example.toml`、`config.schema.json`、`KNOWLEDGE.md`、`tests/*` |
| 2026-12-04 | 0.2.0 | **修复**：管理器里多出来的 `main` 入口——宿主会给带 `static/index.html` 的插件自动补 `id="main"` 的 legacy 静态入口（`surfaces` 里 `legacy_static_compat:true`），删 panel 也去不掉；把浏览页 panel 的 id 改为 `main` 后按 id 去重，只剩「对话编年史 · 浏览」。**调整**：记忆卡一轮最多落库 5 张（到量即停），每日整理昨日备忘录时自动生成 1~2 张；新增 `cards_run_limit` / `cards_daily_min` / `cards_daily_max` | `plugin.toml`、`config.example.toml`、`config.schema.json`、`chronicle/config.py`、`routers/memories.py`、`__init__.py`、`static/index.html`、`i18n/*.json`、`tests/*`、`AGENTS.md` |
| 2026-11-29 | 0.2.0 | **精简**：删除 9 个未注册的 `tool_*` 包装（`tool_search_diary` / `tool_diary_stats` / `tool_diary_throwback` / 7 个 `tool_screening_*`）、只被它们使用的 `_compact_screening_payload`，以及 2 个未引用的 store 方法（`read_screening_review` / `has_cat_diary`）；清理 `.tmp-tests` 等缓存产物；新增 `AGENTS.md` 改动导航、`.gitignore` 补缓存目录 | `__init__.py`、`chronicle/store.py`、`routers/screening.py`、`tests/test_entry_smoke.py`、`.gitignore`、`AGENTS.md` |
| 2026-12-01 | 0.2.0 | **修复**：宿主说「记录精灵连不上了」——其实是 Agent 把"记录精灵"当成 MCP 服务器名去 `mcp_adapter.call_tool`（该适配器 0 个服务器连接），同时她拿 `read_capsule` + `index=75` 查"第75条"导致 NOT_FOUND。插件侧：工具描述加「不是 MCP 服务」；`read_capsule` 带 `index` 时自动转成取对话原文第 N 条并附 `note`；带日期查不到胶囊时在 reason 里指路 `get_turn` / `look` | `__init__.py`、`tests/test_entry_smoke.py` |
| 2026-12-01 | 0.2.0 | **体验**：日记改成「她想写就直接写」——新增 `_handle_diary_moment`，对话里出现约定/承诺/永远/第一次/纪念/生日/最喜欢这类时刻时，只耳语一句「想写就直接调用 write_diary，不用先问主人、也不必先宣告」并附最近 4 条原文（半小时一次）；`_handle_diary_intent` 文案同步改成"不用先问、写完想告诉再说"；`chronicle` 描述改成「想写就直接写，不必先问」 | `__init__.py`、`tests/test_entry_smoke.py` |
| 2026-12-01 | 0.2.0 | **修复**：猫娘说「要记进日记」却不动笔时，插件现在会接住——`_handle_diary_intent` 识别「记进日记/记到日记/写日记/记日记/日记里记」，用 whisper 递一句「现在调用 chronicle（action=write_diary）」并把最近 4 条原话当素材；十分钟内只催一次。之前这句话对插件等于普通聊天，日记提醒里教的「说『记进日记』就行」完全落空 | `__init__.py`、`tests/test_entry_smoke.py` |
| 2026-11-29 | 0.2.0 | **修复**：入口审计真的生效了——宿主持有的是"装饰那一刻"登记的函数对象，事后改类属性盖不到（重启后 `read_day` 没留记录，`data/tool_calls` 一直不存在）。改为在导入路由前把 `plugin_entry` 换成带审计的版本，注册时就包好；`_wrap_entry_audit` 删除；新增 `test_entry_calls_are_audited` | `__init__.py`、`tests/test_entry_smoke.py` |
| 2026-11-29 | 0.2.0 | **体验**：叙白升级为「唯一说话人」——新增 `chronicle/voice.py`（文案池 + `stamp/spoken/merge`）与 `_xubai_say(text, level=silent/whisper/speak)`；所有递进猫娘上下文的内容统一走它，`speak` 每回合最多一次（`_xubai_claim_speak`），多余自动降级成 `read`，从结构上消除双回复；引用原文/回忆线索/每日日记/胶囊/日记提醒全部改成叙白口吻 | `chronicle/voice.py`、`__init__.py`、`routers/search.py`、`routers/capsule.py`、`routers/screening.py`、`routers/images.py`、`tests/test_entry_smoke.py` |
| 2026-11-29 | 0.2.0 | **功能**：`chronicle` 新增 `action=look`——把主人口语问题（找记录/日记/照片/胶囊/章节/统计/回顾/忙不忙）在插件内拆成一次检索，用一句 `spoken` 回给她；常驻工具仍只有一个，多花约 10 tokens；「叙白」点名或出现「找找/有没有 + 记录/日记/照片…」时补一条兜底提示（两分钟节流）；放映厅结束与拾光开窗失败时叙白各报一句，拾光无 Tk 时退回文本检索 | `__init__.py`、`routers/screening.py` |
| 2026-11-29 | 0.2.0 | **体验**：叙白查不到记录时不再返回 `Err`（宿主会弹「任务执行失败」），改为 `Ok` + 随机一句呆萌回复（`NOT_FOUND_REPLIES`）并带 `note`（当天共几条）；查到原文时附带 `spoken`——哥哥说的念作「哥哥说过「原文」」，猫娘自己说的念作「你说过「原文」」，她直接念一次即可 | `routers/search.py`、`tests/test_entry_smoke.py` |
| 2026-11-29 | 0.2.0 | **修复**：主人点名「叙白」时的提示改回 `read`（原来 `respond=True` 会额外起一轮，出现「问叙白 → 再回一条」的双回复）；现在只注入一次，她在同一回合里调用工具作答 | `__init__.py` |
| 2026-11-29 | 0.2.0 | **性能**：备忘录自动整理加失败熔断——`state["auto_tidy_fail"]` 按天记失败次数，同一天失败 2 次后整天跳过，避免每次重启都重烧 3 次超时；成功时清零 | `__init__.py` |
| 2026-11-29 | 0.2.0 | **性能**：浏览页首屏三次请求合并为一次——新增只读入口 `dashboard_state`（返回 `days` + `memories` + `status`），前端首屏改成一次调用（聚合入口不可用时自动退回三连），并把 `status` 的返回体抽成 `_status_payload()` 复用；该入口不进审计 | `routers/config.py`、`__init__.py`、`static/index.html`、`i18n/*.json` |
| 2026-11-29 | 0.2.0 | **修复**：猫娘调用时把年份写成 2024，导致「11月26号第9条」查成 2024-11-26（0 条）。新增 `_day_with_data`：解析出的日期没有记录时，优先按今年、再按前后年找同月同日有数据的年份；`get_turn`/`read_day`/`recent` 都走这个纠正；叙白提示里补上「今天是 YYYY-MM-DD」 | `__init__.py`、`routers/search.py`、`tests/test_entry_smoke.py` |
| 2026-11-29 | 0.2.0 | **功能**：审计覆盖宿主 Agent 与前端调用——路由入口统一包一层记录（`source=entry`），`chronicle` 工具内部用 contextvar 避免重复记录；弹窗按来源显示「叙白 / 宿主」；纯刷新类入口（status/list_days/tool_calls 等）不记，避免淹没真实调用 | `__init__.py`、`static/index.html` |
| 2026-11-29 | 0.2.0 | **功能**：叙白主动出现——胶囊到期提醒改为叙白口吻；新增「三天没写日记」提醒（每进程每天最多一次、`read` 不触发回复）；浏览页弹窗加统计行（今日次数 / 成功数 / 最近动作） | `__init__.py`、`static/index.html`、`tests/test_entry_smoke.py` |
| 2026-11-28 | 0.2.0 | **文案**：记录官拟人化为「叙白」——常驻工具描述改为「猫娘身边的记录精灵」，胶囊催写改为叙白的口吻，浏览页按钮与弹窗改为「🧚 叙白 / 工作记录」；`enum` 动作名保持不变以保证模型选择准确率 | `__init__.py`、`routers/capsule.py`、`static/index.html`、`i18n/*.json`、`README.md` |
| 2026-11-28 | 0.2.0 | **功能**：新增工具调用审计——`chronicle` 每次被调用都写一条 `data/tool_calls/<日期>.jsonl`（只记动作、参数摘要、成败、耗时，不记正文），保留 30 天；新增只读入口 `tool_calls`，浏览页加了「📜 工具调用」弹窗；`chronicle` 的 schema 再压到约 78 tokens | `__init__.py`、`routers/audit.py`、`routers/__init__.py`、`static/index.html`、`i18n/*.json`、`tests/test_entry_smoke.py`、`DEVELOPER.md` |
| 2026-11-26 | 0.2.0 | **性能**：把 23 个 `@llm_tool` 合并为 1 个 `chronicle`（`action` 分发：读/写日记、封存/打开胶囊、按序号取原文），每轮对话工具定义从约 2.7k tokens 降到约 100 tokens；其余 `tool_*` 方法保留为内部实现，检索/统计/拾光/放映厅改由 `@plugin_entry` 供面板与宿主 Agent 调用 | `__init__.py`、`routers/capsule.py`、`docs/quickstart.md`、`tests/test_entry_smoke.py`、`DEVELOPER.md` |
| 2026-11-26 | 0.2.0 | **精简**：其余 22 个 `@llm_tool` 的 `description` 统一压到 1–2 句，保留触发词与「不要先翻自己的记忆」等关键约束，减少工具描述占用 | `__init__.py`、`DEVELOPER.md` |
| 2026-11-26 | 0.2.0 | **修复**：`capsule_nudge` 不再因为「她已经有一枚」就静默——只要主人催，就把「再写一枚」的带解锁日提醒递给她（默认一个月后，并自动避开她已用的解锁日）；`chronicle_write_capsule` 的工具描述补上「时间胶囊 / 写胶囊 / 写给未来 / 圣诞节打开 / 再写一份」等触发说法，并明确「不要只说写好了却不调用」 | `routers/capsule.py`、`__init__.py`、`i18n/*.json`、`tests/test_entry_smoke.py`、`DEVELOPER.md` |
| 2026-11-02 | 0.2.0 | **新增**：`capsule_nudge`（面板按钮「提醒猫娘补写」）——检查 `catgirl_count`，为 0 时把补写提醒用 `_push_to_catgirl(..., respond=True)` 递给她并让她开口回应，已写过则不打扰；`_push_to_catgirl` 新增 `respond` 参数（`ai_behavior="respond"`）。注意：宿主 Agent 的插件任务闸门只认**主人消息**，插件推送的系统通知 `external_intent=0` 不会触发她执行插件任务，所以推送只能让她「知道」，真正落盘仍需主人的指令触发 | `routers/capsule.py`、`__init__.py`、`i18n/*.json`、`tests/test_entry_smoke.py` |
| 2026-11-02 | 0.2.0 | **修复**：区分「主人写的」和「猫娘写的」胶囊——`capsule_list` 与 `chronicle_list_capsules` 新增 `author` 过滤与 `master_count` / `catgirl_count`（并把 `catgirl_count` 放在 `llm_result_fields` 首位，避免宿主摘要只报总数被误读成「她写好了」）；面板与浏览页按作者分组显示；工具描述明确「主人问『你写了吗』只能看 catgirl 的条目」 | `chronicle/capsule.py`、`routers/capsule.py`、`__init__.py`、`ui/panel.tsx`、`static/index.html`、`i18n/*.json`、`tests/test_capsule.py`、`tests/test_entry_smoke.py` |
| 2026-11-02 | 0.2.0 | **新增**：时间胶囊（`capsule_write` / `capsule_list` / `capsule_read`）——一枚一个 JSON，到期前只返回日期与字数、正文绝不下发；到期后主人在面板/浏览页、猫娘经 `chronicle_write_capsule` / `chronicle_list_capsules` / `chronicle_read_capsule` 可读写；新增 `capsule_tick` 到期提醒（每小时检查、默认 9 点后、每枚只提醒猫娘一次），配置 `capsule_dir` / `capsule_notify_enabled` / `capsule_notify_hour` | `chronicle/capsule.py`、`routers/capsule.py`、`__init__.py`、`chronicle/config.py`、`chronicle/store.py`、`ui/panel.tsx`、`static/index.html`、`plugin.toml`、`config.example.toml`、`config.schema.json`、`i18n/*.json`、`tests/test_capsule.py`、`tests/test_entry_smoke.py` |
| 2026-11-02 | 0.2.0 | **重构**：47 个 `@plugin_entry` 从 `__init__.py` 拆进 `routers/`（config/chronicle/cat_diary/images/search），主类只保留生命周期、采集、定时器、LLM 工具与 Hosted UI；入口 id 与返回结构不变。**修复**：浏览页与面板的日期列表不再限制 90/60 天，7 月等旧记录重新可见；删除 9 个未引用的 panel i18n key；`_day_cards` 对面板跳过图片计数与心情解析，图片数量按目录 mtime 缓存 | `__init__.py`、`routers/*`、`static/index.html`、`i18n/*.json`、`tools/check_i18n.py`、`tests/test_entry_smoke.py`、`README.md`、`DEVELOPER.md` |
| 2026-10-16 | 0.2.0 | **安全清理**：把硬编码在 `profiles/default.toml` 里的模型端点/API Key 迁到用户运行配置 `<数据根>/plugins/neko_daily_chronicle/config/plugin.toml`（不再随 .neko-plugin 打包分发明文密钥）；**修 i18n**：补 `listModels`/`saveModels`/`fetchModels` 六个缺失 key、删 `panel.actions.unavailable`/`panel.llm.available`/`panel.llm.unavailable` 三个未用 key；**修 config 一致性**：`str_field` 对非法值也记入 `warnings`；**修 docstring**：`chronicle/diary.py` 模块说明改为如实描述"模型不可用时日记留空、不降级" | `profiles/default.toml`、`<数据根>/plugins/neko_daily_chronicle/config/plugin.toml`、`i18n/zh-CN.json`、`i18n/en.json`、`chronicle/config.py`、`chronicle/diary.py` |
| 2026-10-16 | 0.2.0 | **改进**：浏览页「📚 全部日记」标签页改为「🐱 猫娘日记」——入口由 `list_diaries` 改名为 `list_cat_diaries` 且**只返回猫娘自己写的日记**（与「📔 日记」里的自动日记区分开）；页签 emoji 修正为 🐱，`静态/index.html` 去掉自动日记的 `.badge.auto` | `__init__.py`、`static/index.html`、`i18n/*.json`、`DEVELOPER.md` |
| 2026-10-16 | 0.2.0 | **新增**：浏览页加入「📚 全部日记」标签页——新增 `list_diaries` 入口一次返回全部日记（自动日记 + 猫娘日记，含私密），页面按日期倒序渲染成卡片并支持**上下滚动**（`.diary-scroll`，max-height 72vh + overflow 滚动） | `__init__.py`、`static/index.html`、`i18n/*.json` |
| 2026-10-16 | 0.2.0 | **改进**：借 neko_diary 的写法给猫娘日记加上 **心情 / 标签 / 可见性**——`cat_write_diary` 入口与 `chronicle_cat_write_diary` 工具新增 `mood` / `tags` / `visibility` 参数（`private`=「仅自己可见」，但猫娘自己**仍读得到**，`chronicle_cat_read_diary` 不隐藏）；元信息以 `> ✎ HH:MM ｜ …` 追加进当天文件；新增配置 `cat_diary_default_visibility` / `cat_diary_default_mood` | `__init__.py`、`chronicle/diary.py`、`chronicle/store.py`、`chronicle/config.py`、`plugin.toml`、`config.example.toml`、`i18n/*.json`、`docs/quickstart.md` |
| 2026-10-16 | 0.2.0 | **改进**：把猫娘写日记的**口吻**写进功能——`cat_write_diary` 入口与 `chronicle_cat_write_diary` 工具的描述、`text` 字段说明均要求以猫娘第一人称、软萌口吻（自然地用「喵～」「的说」「哦～」等语气词，写给主人看）书写；`docs/quickstart.md` 同步 | `__init__.py`、`i18n/*.json`、`docs/quickstart.md` |
| 2026-10-14 | 0.2.0 | **改进**：让宿主 LLM 优先调用插件记录——强化 `chronicle_get_turn` / `chronicle_recent` / `chronicle_read_day` / `chronicle_search_chat` / `chronicle_read_diary` 的工具 `description`，明确"这是对话记录的权威来源，主人问第N条/念给我听/最近聊了什么/我说过吗时直接调用本工具，不要先查自己的记忆或宿主数据库" | `__init__.py` |
| 2026-10-14 | 0.2.0 | **新增**：复制短语四段可配置（`copy_phrase_*`），`status` 暴露 `copy_phrase`，浏览页复制处理器用配置片段拼短语；**修复**：`chronicle_read_diary` 无日记时退化为章节并返回 `kind` 区分（避免猫娘把章节当日记） | `chronicle/config.py`、`__init__.py`、`plugin.toml`、`config.example.toml`、`<用户数据根>/.../config/plugin.toml`、`static/index.html` |
| 2026-10-14 | 0.2.0 | **修复**：浏览页「点内容可复制序号」改用 `copyText()`（`navigator.clipboard` + `execCommand` 回退，iframe 也能复制），复制含日期+序号的完整短语并给「已复制」反馈 | `static/index.html` |
| 2026-10-14 | 0.2.0 | **修复**：模型状态诚实化——新增 `llm_probed` / `usable` / `probe_detail`，`_probe_llm` 记录真实探测结果；`generate_diary` 失败返回 `skipped=no_model` + `reason`；面板/浏览页按 `probed` 显示 绿「可用」/红「不可用」/橙「待检查」 | `__init__.py`、`ui/panel.tsx`、`static/index.html`、`i18n/*.json` |
| 2026-10-13 | 0.2.0 | **修复**：`get_turn`/`recent`/`read_day` 等入口支持自然中文日期（今天/昨天/前天、10月7号、十月七日、2026年10月7日、中文数字）与中文序号（第十三/13条）；新增 `_normalize_day_text` / `_chinese_to_int` | `__init__.py`、`i18n/*.json` |
| 2026-10-13 | 0.2.0 | **界面**：面板改造——动作按钮缩小为横排、新增「自动日记/猫娘日记」切换按钮、`_day_cards` 增加 `cat_diary` 标记、检查模型按钮旁加状态徽标 | `ui/panel.tsx`、`__init__.py`、`i18n/*.json` |
| 2026-10-13 | 0.2.0 | 整理并验证（续） | 全插件 |

> 注：以上为近期整理记录，更早的演进见 `README.md` 的「验证状态与已知限制」。
> **每次修改务必在此表顶部追加新行**，不要只改代码不记录。

---

## 11. 附录：宿主模型请求上下文拼接（2026-11-02 构建核对）

> 为什么放在这里：插件每天要替猫娘写备忘录、章节、日记，还要往她的上下文里推东西。这些行为的好坏取决于宿主怎么拼 prompt，所以把宿主的拼装规则固定成可查的结论。
>
> 取证对象：`D:\SteamLibrary\steamapps\common\n.e.k.o`（`app.asar` / `projectneko_server.exe` 均为 2026-11-02，Nuitka 单文件编译，无 `.py` 源码）。
> 运行期样本：`D:\N.E.K.O\memory\YUI\*`、`config\token_usage.json`（截至 2026-12-31）。
>
> 方法：从二进制抽取全部可读文本常量（约 31.6 万条），用模块路径串（`main_logic\turn_context.py` 等）与 `<module …>` 标记切出每个模块的常量区，还原"模板原文 + 函数名 + 文档字符串"，再与落盘数据交叉验证。
>
> 可信度：模板原文、注入块名称与顺序、模块职责、函数名 = **逐字确认**；各预算常量的**具体数值** = 未知（编译期字面量，文本抽取拿不到），下称 `(值未知)`。

### 11.1 一次请求的拼装顺序（结论先行）

```text
[system]  L0 稳定前缀
          角色扮演总则（{name}/{master}/{capabilities}）
          + 角色卡字段
          + 「======{name}的长期记忆======」（persona / reflections 渲染）
          + 改名记录等常驻小节
          + 「先前对话的备忘录: {summary}」

[system]  L1 历史（memory 服务的 recent.json，逐条原样搬入）
          第 1 条固定是 system：「先前对话的备忘录: …」
          之后是 ai / human 原始消息，AI 消息正文自带 [20261231 Thu 21:13] 时间戳

[synthetic] L2 本回合注入块（turn context）
          每块自带「======以下为X======」围栏 + 一条"这不是用户说的话"的 NOTE
          顺序：参考知识 → 本轮参考 → 表达素材 → 相关往事 → 收尾「请直接回复用户的上一条消息。」
          这些块不是塞进 system，而是作为合成消息挂在各自 anchor 消息之后

[user]    L3 用户这一句

附带：工具定义（@llm_tool 与宿主内建 recall_memory 等）
      插件/任务通知 → 「======[系统通知] 来自{source}…======」（system 通道）
```

两条决定性设计：

1. **易变内容绝不进 system 前缀**。每回合都变的检索结果被做成独立合成消息，锚定在触发它的那条用户消息之后（`main_logic/omni_offline_client/_turn_context.py::_with_resident_context` 文档串：*"``messages`` with each resident block right after its anchor"*）。这样 L0/L1 字节不变，前缀缓存才有效。
2. **每块注入都自带元说明**。宿主从不把注入文本裸放进上下文，一定附一句"这不是用户说的话、不要提及这段参考本身"。插件推送省掉这句，猫娘就会把插件文本当主人原话。

### 11.2 L0 系统提示（`config/prompts/prompts_sys.py`）

```text
你是一个角色扮演大师，并且能够{capabilities}。请按要求扮演以下角色（{name}）。当用户要求你执行对话外的实际操作（例如控制游戏、插件、设备、浏览器或电脑）时，除非本轮上下文已经给出系统/工具执行结果，否则只能简短说明会尝试…（抽取时被行宽截断）
```

- `{capabilities}` 动态拼接，三个候选：`operate a computer (mouse/keyboard control, opening apps, etc.)` / `perform browser automation (web search, form filling, etc.)` / `use installed plugins to complete specific tasks`。**宿主的 `user_plugin_enabled` 关掉时，"你能用插件"这句话根本不会出现在系统提示里**——插件能否被想到，取决于这个闸。
- 长期记忆小节标题：`======{name}的长期记忆======`；另有 `我的改名记录` / `改名记录`（`{old_name}` → `{new_name}`）。
- 会话续接收尾（语音 / 文字 / 群聊三态）：`======以上为前情概要。现在请{name}准备，即将开始用文字与{master}继续对话。======`
- 语义记忆在本构建里是关的，占位文案 `（语义记忆已下线，暂无相关记忆片段。）`（`MEMORY_UNAVAILABLE_NOTICE`）——与本插件 0.3.1 删掉语义检索的方向一致。

### 11.3 记忆渲染预算（`memory_server`，写进 L0）

这段文档字符串是最重要的发现之一，原文：

> `subjects` ORDER IS THE BUDGET PRIORITY. The renderer allocates the overall scoped gate (`SCOPED_RENDER_TOTAL_MAX_TOKENS`) strictly first-come-first-served down this list, and a subject that arrives after the gate has dropped below `SCOPED_RENDER_SUBJECT_MIN_TOKENS` loses its whole section — not a shortened version, the whole thing, **because half a persona reads to the model as a complete one**.

| 常量 `(值未知)` | 作用 |
| --- | --- |
| `PERSONA_RENDER_MAX_TOKENS` | 单个 persona 实体渲染上限 |
| `REFLECTION_RENDER_MAX_TOKENS` | 单条 impression / reflection 渲染上限 |
| `SCOPED_RENDER_TOTAL_MAX_TOKENS` | 一次渲染的总闸 |
| `SCOPED_RENDER_SUBJECT_MIN_TOKENS` | 剩余额度低于此值时，后续 subject **整段丢弃** |
| `PERSONA_RENDER_PROTECTED_MAX_ENTRIES` / `PERSONA_RENDER_SUPPRESSED_MAX_ENTRIES` | 受保护条目 / "不要提"条目，**预算豁免**，额度用完也照渲染 |
| `RECALL_RENDER_ENTRY_MAX_TOKENS` / `RECALL_RENDER_LINE_OVERHEAD_TOKENS` / `RECALL_RENDER_TOTAL_MAX_TOKENS` | 单条记忆 / 行开销 / 总闸 |

另有一条不对称规则（外部 Markdown 导入注释）：**facts 池不设系统提示硬上限**（按需召回）；**persona 有硬上限**，必须先过一遍 LLM 融合再落盘，融合失败**不降级成逐条追加**（会撑爆池子），而是保留用户素材返回 `external_import_partial` 让前端重试。

### 11.4 L1 历史与压缩（`CompressedRecentHistoryManager`）

| 常量 `(值未知)` | 含义 |
| --- | --- |
| `RECENT_HISTORY_MAX_ITEMS` | recent 条数上限 |
| `RECENT_COMPRESS_THRESHOLD_ITEMS` | 超过多少条触发压缩 |
| `RECENT_SUMMARY_MAX_TOKENS` | 摘要本身上限 |
| `RECENT_SUMMARY_STALE_HOURS` | 摘要多久后算过期需重压 |
| `RECENT_PER_MESSAGE_MAX_TOKENS` | 单条消息进摘要前的上限 |
| `RECENT_COMPRESS_INPUT_BUDGET_TOKENS` | 分段压缩时每段输入预算 |
| `MEMORY_LLM_HARD_TIMEOUT_SECONDS` | 记忆类 LLM 硬超时 |
| `MEMORY_THINKING_OUTPUT_MAX_TOKENS` | 整理输出额度（撞上限则本轮暂停解析） |

行为要点（均有二进制日志文案佐证）：

1. **分段 map-reduce**：`分段压缩：%d 条原始消息 → %d 段中间摘要`；按渲染后累计 token 切段（*"Split messages by rendered cumulative tokens, each ≤ RECENT_COMPRESS_INPUT_BUDGET_TOKENS"*），中间摘要再反复合并。
2. **失败保留原文**：`摘要失败，跳过本轮压缩以保留原始历史`、`分段压缩失败，跳过本轮压缩`、`摘要连续失败，跳过本轮压缩`。**宁可没有摘要，也不破坏原始历史。**
3. **硬上限兜底**：`历史超硬上限 %s token，丢弃最旧 %s 条未压缩原文以保证有界`（`enforce_hard_cap`）——唯一会真丢内容的路径，且只丢最旧的未压缩原文。
4. **单条超长保头保尾**：`truncate_head_tail_tokens` + `_render_message_content`（*"head/tail-preserving truncation and role prefixes"*）。
5. **锚点校验**：`压缩锚点失配，丢弃本轮摘要`、`压缩期间历史已被清空，丢弃本轮摘要`——并发冲突一律弃用摘要，不覆盖。
6. **重试**：3 次 + 网络/429 指数退避（`⚠️ 遇到网络或429错误，等待 %s 秒后重试`）。
7. **记忆整理（`review_history`）**：另一条 LLM 把历史整体重写并 splice 回去；`review 完成但 cutoff 失配` / `review 输出为空` 直接放弃，同样不破坏原文。

真实 `recent.json`（本机 2026-12-31，18 条 / 6.4 KB）：

```json
[
  {"type":"system","data":{"content":"先前对话的备忘录: 2026年12月31日晚，哥哥与猫娘YUI拼新家模型：…（约 1100 字）"}},
  {"type":"ai","data":{"content":"[20261231 Thu 21:13]（被你抱得腰都软了…）那、那哥哥要给本喵好多好多小鱼干当奖励！"}},
  {"type":"human","data":{"content":"（轻轻弹下你的额头）不要太贪心啦，写最重要的哦"}}
]
```

注意：**AI 消息正文自带 `[20261231 Thu 21:13]`，human 消息不带**；备忘录是**独立 system 消息**排在历史最前，不混进 L0。

### 11.5 L2 本回合注入（`config/prompts/prompts_turn_context.py` + `main_logic/turn_context.py`）

| 块 | 围栏 | NOTE 原文（简体） |
| --- | --- | --- |
| 参考知识 | `======以下为参考知识======` | `系统根据用户上面这句话自动附上的参考，用户看不到，也不是用户说的话。它是按字面匹配找来的，可能和当前话题无关：无关的直接忽略，不要提起，也不要转述。不要提到这段参考本身。` |
| 本轮参考 | `======以下为本轮参考======` | `系统根据用户上面这句话附上的参考，仅供参考；用户看不到，也不是用户说的话。不要提到这段参考本身。` |
| 表达素材 | `======以下为表达素材======` | `可以参考的说法。用之前先看上下文合不合适；严禁复读：这段对话里你已经说过的话、用过的说法，不要再说一遍。` |
| 相关往事 | `======以下为相关往事======` | `可能和这句话有关的往事，仅供参考。不要照搬下面的原文。` |
| 收尾 | — | `请直接回复用户的上一条消息。` |

管线常量（`config/turn_context_settings.py`，均 `(值未知)`）：

```text
TURN_CONTEXT_BUDGET_SECONDS                 整轮检索 deadline
TURN_CONTEXT_MIN_REMAINING_SECONDS           剩余时间不足就不发起新 provider
TURN_CONTEXT_QUERY_MAX_CHARS                 用哪段文本检索（用户这句话）
TURN_CONTEXT_MAX_ITEMS_PER_KIND              每类条目数上限
TURN_CONTEXT_ITEM_MAX_TOKENS                 单条上限
TURN_CONTEXT_RESIDENT_KNOWLEDGE_MAX_TOKENS   常驻块总量上限
TURN_CONTEXT_NAME_MIN_CJK_CHARS / _LATIN_CHARS   人名类术语最短长度（过短不检索）
TURN_CONTEXT_RARE_TERM_MIN_CJK_CHARS / _MAX_DOCS 稀有词判定
TURN_CONTEXT_DUAL_STEPS / _SEMANTIC_STEPS / _MEMORY_EXTRA_STEPS / _LEAD_STEPS  检索轮次
TURN_CONTEXT_KNOWLEDGE_FLOOR / _MEMORY_FLOOR  两类最低保留额
TURN_CONTEXT_CALIBRATION_PROBES / _MIN_SAMPLES / _BATCH  检索质量校准探针
RECALL_MEMORY_TOOL_TIMEOUT_SECONDS / _BUDGET_MS  模型主动回忆工具的预算
```

调度语义：所有 provider 跑在**同一个 deadline** 下并行（*"Provider calls of one text turn, all under one deadline"*）；超时或被新回合顶掉就整块丢弃（`[%s] turn context dropped: turn superseded after %dms`）；常驻块超额丢最旧（`OmniOfflineClient: resident turn context over budget, dropped %d oldest block(s)`）。**宁可少给上下文，也不让回复迟到。**

### 11.6 插件内容怎么进上下文

1. **通知/推送**（`plugin/server/messaging/plane_bridge.py` → `proactive_bridge.py` → agent push），落系统通知模板：

   ```text
   ======[系统通知] 来自{source}的任务{status_phrase}，请{name}先用自然、简洁的口吻向{master}{action_phrase}，再恢复正常对话======
   ======[系统通知] 来自{source}的新消息，请{name}先用自然、简洁的口吻根据内容回应{master}，再恢复正常对话======
   ======[系统通知] 一条临时通知（内容已省略）======
   ```

2. **跨会话追加**（`main_logic/core/context_append.py`）：`_CONTEXT_APPEND_DEDUP_TTL_SECONDS`、`_CONTEXT_APPEND_DEDUP_MAX_ENTRIES`、`_CONTEXT_APPEND_SOURCE_MAX_TOKENS`、`_CONTEXT_APPEND_BARE_PRIME_SOURCES`；未投递的追加由 `_mark_pending_context_appends_delivered_in_start_prompt` 挂在 start prompt 里下次补投。

### 11.7 工具面

宿主内建 `recall_memory`（`RECALL_MEMORY_TOOL_*`），描述只有两句：

```text
回忆与当前对话相关的过往记忆。当你需要查阅之前的对话内容、用户偏好、过去发生的事情，或对当前话题缺少必要背景时调用此工具。
query: 要回忆的关键词、问题或话题。用一两句话简洁概括…query 和 time 至少提供一个…
time:  可选。把检索限定在某个时间段。只填 time（不填 query）就返回离那段时间最近的若干条记忆…
```

即"短描述 + 明确触发条件 + 参数二选一"，与本插件"工具描述只留触发词"的约定一致。工具结果里的图片只当轮可见，之后替换成占位符：`[工具 {tool_name} 返回的画面已从上下文移除；图片只在产生它的那一轮可见{recall_suffix}]`（`TOOL_IMAGE_HISTORY_PLACEHOLDER` + `TOOL_IMAGE_RECALL_HANDLE`、`TOOL_IMAGE_TURN_MAX_COUNT` / `_MAX_B64_BYTES`）。

### 11.8 本机实测数据

`config/token_usage.json`，2026-12-31：

| 模型 | prompt tokens | 缓存命中 | 调用数 | 平均每次 prompt |
| --- | --- | --- | --- | --- |
| `doubao-seed-character-260628`（主对话） | 597,680 | 414,409（**69%**） | 204 | ≈ 2,930 |
| `doubao-seed-2-0-mini-260428`（辅助） | 127,298 | 0（0%） | 183 | ≈ 695 |
| `tts:free` | 0 | 0 | 820 | — |

近 6 天主模型缓存命中率：63.8% / 58.7% / 54.1% / 53.9% / 57.2%。**宿主一半以上 prompt token 是复用前缀换来的**；任何插到前缀中间的内容（哪怕 100 字）都会让该点之后的缓存全废。

记忆库规模（`D:\N.E.K.O\memory\YUI`）：`facts.json` 1,105 条 / 1.15 MB；`reflections.json` 2,492 条 / 9.35 MB；`persona.json` 6 个 subject / 64 KB；`recent.json` 18 条 / 6.4 KB；`events.ndjson` 5.8 MB。**真正进请求的记忆是预算裁剪后的极小一部分**，全量池子只在检索端。

### 11.9 对本插件的结论（对齐项 / 不要做的事）

对齐：

1. **素材包前缀稳定**（已在做，建议升级为不变量）：同一天同一份 `raw/` 素材任意两次拼接的 SHA256 必须相同。任何"补一条旧素材""重排顺序"都会打断缓存。
2. **推送自带元说明**：复用"这不是主人说的话"句式并放 `======以下为…======` 围栏内，否则猫娘会当主人原话复述。
3. **超预算整块丢弃，不截半**：依据 11.3 的"half a persona reads to the model as a complete one"；预算不足就整块不出并注明"（本轮未提供）"。
4. **单条超长保头保尾**（对齐 `truncate_head_tail_tokens`）：章节渲染、备忘录输入超单条上限时保头 + 保尾，不从中间硬切。
5. **摘要失败保留原文**（现实现已符合）：与宿主"摘要失败，跳过本轮压缩以保留原始历史"同义，写在这里是为了防止后来人"优化"成覆盖写。
6. **超长输入分段 map-reduce**：照 `RECENT_COMPRESS_INPUT_BUDGET_TOKENS` 分段整理再合并，而不是截断丢后半段。
7. **时间戳格式对齐**：宿主给 AI 消息写 `[20261231 Thu 21:13]`，插件章节/日记里的时间标记用同一格式。
8. **备忘录形态对齐**：单条、固定前缀 `先前对话的备忘录: `、可改写不可删除（宿主 review 提示里的硬约束），不要散成多条 system。

不要做：

9. **不要重复宿主的记忆职责**。宿主已覆盖 facts 抽取（importance 1–10、entity=master/neko/relationship、event_when 相对时间）、reflections 晋升、persona 渲染、recent 压缩、`recall_memory`、记忆整理。插件只做宿主没有的产物：当日章节、猫娘日记、时间胶囊、心愿单、放映厅。
10. **插件图片不进模型上下文**：宿主对历史图片用占位符 + 召回 handle 控 token；插件图片只落盘 + 浏览页展示。
11. **工具描述继续"短 + 触发词"**：与 `recall_memory` 写法一致；常驻只留 1 个 `chronicle`（action 分发），不要往回加工具。

### 11.10 未解与后续验证

1. **预算数值未知**：反推方式——设置页（`templates/model_manager.html`、`memory_browser.html`）若暴露滑杆默认值可直接抄；或观察 `recent.json` 条数的锯齿（涨到 N 触发压缩后回落）反推阈值。
2. **L0 内部段落确切顺序未 100% 确认**：常量可达，拼接顺序在编译后的代码里。要钉死，把 provider base_url 临时指向本地代理跑一轮，落一份完整 payload。
3. **版本漂移**：本附录对应 2026-11-02 构建；模板可能改，但模块划分（`turn_context` / `context_append` / `CompressedRecentHistoryManager`）是结构性的，宿主升级后重跑一次文本抽取即可核对。

### 11.11 复核用原文（二进制偏移 → 文本）

```text
1d676a14  你是一个角色扮演大师。请按要求扮演以下角色（{name}）。
1d677e5e  你是一个角色扮演大师，并且能够{capabilities}。请按要求扮演以下角色（{name}）。当用户要求你执行对话外的实际操作…
1d68187c  先前对话的备忘录: {summary}
1d681a18  先前对话的备忘录: 无。
1d6853e7  系统根据用户上面这句话自动附上的参考，用户看不到，也不是用户说的话。它是按字面匹配找来的…
1d6862a7  系统根据用户上面这句话附上的参考，仅供参考；用户看不到，也不是用户说的话。不要提到这段参考本身。
1d686c3b  可以参考的说法。用之前先看上下文合不合适；严禁复读：这段对话里你已经说过的话、用过的说法，不要再说一遍。
1d6876f3  可能和这句话有关的往事，仅供参考。不要照搬下面的原文。
1d687b27  请直接回复用户的上一条消息。
1d67ce52  ======[系统通知] 来自{source}的新消息，请{name}先用自然、简洁的口吻根据内容回应{master}，再恢复正常对话======
1d684b6f  ======[系统通知] 一条临时通知（内容已省略）======
1d68466c  [工具 {tool_name} 返回的画面已从上下文移除；图片只在产生它的那一轮可见{recall_suffix}]
1d59ff74  （语义记忆已下线，暂无相关记忆片段。）
1d5a051d  ======{name}的长期记忆======
1d5cea8c  回忆与当前对话相关的过往记忆。当你需要查阅之前的对话内容…时调用此工具。
1e33e39e  Render messages for summary LLM with head/tail-preserving truncation and role prefixes.
1e33ed04  Split messages by rendered cumulative tokens, each ≤ RECENT_COMPRESS_INPUT_BUDGET_TOKENS.
1e33fb27  token，丢弃最旧 %s 条未压缩原文以保证有界
1deb482a  ``messages`` with each resident block right after its anchor
1deb4497  OmniOfflineClient: resident turn context over budget, dropped %d oldest block(s)
1d12c27c  Render only explicitly authorized persona/reflection subjects.（含 subjects 顺序即预算优先级说明）
```

相关模块索引：

```text
config/prompts/prompts_sys.py            系统提示总则、前情概要收尾、系统通知模板、截图描述
config/prompts/prompts_turn_context.py   L2 四类块的围栏与 NOTE（TURN_CONTEXT_*）
config/prompts/prompts_memory.py         记忆整理 / 压缩 / 事实抽取 / 回忆重排提示词
config/prompts/prompts_tool.py           工具图片说明与占位符
config/turn_context_settings.py          L2 管线全部预算与步数
config/session_settings.py               会话级预算（含 SESSION_ARCHIVE_TRIGGER_TOKENS）
main_logic/turn_context.py               一轮文本回合的 provider 并行 + 同一 deadline
main_logic/core/turn_context.py          TurnContextMixin._collect_turn_context
main_logic/core/turn.py                  回合管线、SESSION_ARCHIVE_TRIGGER_TOKENS
main_logic/core/context_append.py        跨会话上下文追加（去重 TTL / 水位 / start prompt 补投）
main_logic/omni_offline_client/_turn_context.py   常驻块挂 anchor、_with_resident_context、超预算丢最旧
memory_server/*                          recent 压缩、facts、persona、reflections、review、渲染预算
plugin/server/messaging/plane_bridge.py  插件 frame → 消息平面
plugin/server/messaging/proactive_bridge.py  消息平面 → agent push（进系统通知）
plugin/server/messaging/llm_tool_registry.py 插件 @llm_tool 注册表
```

---

## 12. 许可

MIT