# AGENTS.md · 30 秒入口

给 AI / 协作者：**详细索引在 `KNOWLEDGE.md`，这一页只放不能忘的规矩。**

新对话里被要求改功能时，按这个顺序走，别整文件读：

1. 打开 `KNOWLEDGE.md` §3「需求 → 位置」，找到文件与符号名；
2. `python tools/symbols.py <符号或中文关键词>` 拿 `文件:行号`（`--file routers/` 限定目录，`--tests` 连测试）；
3. `Read` 那一小段，改完跑下面的验证。

## 不要读

| 路径 | 原因 |
| --- | --- |
| `__init__.py`（约 8.57k 行） | 先 Grep/`symbols.py` 定位方法，再按行号局部读，禁止整文件加载 |
| `static/index.html`（约 4.66k 行） | 单文件内联 CSS+JS；CSS 1–639 行与业务无关，JS 按 `// ── 段名` 跳读 |
| `DEVELOPER.md` / `README.md` | 面向人的说明与 CHANGELOG，定位代码时不需要读 |
| `config.schema.json` | 只按字段名 Grep，不要通读 |
| `vendor/` `.codegraph/` `__pycache__/` `.tmp-tests/` `.pytest_cache/` | 运行时兜底与可重建产物 |

**例外**（否则会和 `KNOWLEDGE.md` §12 打架）：走发布流程、或改用户可见文案时，允许读
`DEVELOPER.md` 的变更记录表、`README.md` 的「验证状态」和 `docs/quickstart.md` 的对应段落；
**定位代码时仍然不读**。

## 改完必须做的事

插件还在频繁迭代：**日常改动只做简单测试，不跑全流程**。默认 `python -m py_compile <改过的文件>`，
或跑相关单测 `python -m unittest tests.test_xxx`；只有在**上架/发布流程**里才跑下面这套全量。

```powershell
python tools/check_plugin.py             # 清单/入口/资源/可编译 + 文档数字一致性（改了 plugin.toml/入口/资源/规模数字时跑）
python -m unittest discover -s tests -t .  # 全量单测（发布前跑；只能用 unittest，pytest 会因缺宿主 SDK 失败）
```

- 改了功能：同步 `KNOWLEDGE.md` §3（用用户会说的话当关键词）与该文件的规模描述。
- 版本号/测试条数/文件行数这类数字只改 `plugin.toml` 与 `KNOWLEDGE.md` §4 的声明位，
  README / AGENTS 里的同款数字跟着抄；`python tools/check_plugin.py` 末尾会核对，不一致直接报警。
- 改了入口 `id`：同步 `KNOWLEDGE.md` §5、`i18n/zh-CN.json`、`i18n/en.json` 和 `static/index.html` 的调用点。
- 新增缓存/日志/临时目录：立刻加进 `.gitignore`。
- 新增入口：key 命名 `entries.<camelCase(id)>.name/.description`（字段用 `fields.<name>`），
  中英文两份都要加，`python tools/check_i18n.py` 必须全绿。

## 优化方向（默认只动宿主侧）

「优化 / 省 token / 调体验」默认只改**插件对宿主那边**：工具描述与 schema、推送次数和文案、回合数、注入位置。
内置模型（插件直连的免费模型：日包 / 备忘录整理 / 标题 / 记忆卡 / 日记分段）**不动**——
只有用户明确说「改内置模型」才碰它。看到日包命中率低、429、输出超长，记下来等指令，别顺手改。

## 三条硬约束

1. `raw/` 只追加，永不回写；要"修正"就重算章节与日记。
2. 同一天的素材包只生成一次、逐字节稳定（DeepSeek 前缀缓存靠它），别改拼接顺序。
3. 模型任务只跑在 `day < today`；胶囊到期前不下发正文。

坑与细节（`main` 入口去重、消息总线只给用户那一半、落盘布局等）见 `KNOWLEDGE.md` §7–§9。
