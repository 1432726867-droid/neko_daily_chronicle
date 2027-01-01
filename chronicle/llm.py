"""语言模型直连：复用 N.E.K.O 已配置的模型，或使用插件自己填的端点。

为什么需要这一层：官方文档里插件**没有**"让宿主模型帮我写一段话"的 API，
``@llm_tool`` 只是把插件能力注册给模型调用，方向是反的。因此想写日记只有
两条路——本地统计（``diary`` 模块）或由插件自己直连一个模型。

本模块沿用 ``forever_companion`` 验证过的做法：读宿主 ``core_config.json``
的模型槽位，用标准库 ``urllib`` 直连 OpenAI 兼容的 ``/chat/completions``，
零第三方依赖。需要注意的边界：

* 宿主走 ``coreApi = "free"``（lanlan.tech 免费代理）时，服务端会校验客户端，
  第三方直连必被拒（返回 400 "not using Lanlan"），因此这里**明确拒绝**
  复用该路由，而不是让它默默失败；
* 任何失败都不抛异常，返回原因字符串，由调用方降级成本地摘要；
* 日志与 UI 快照里绝不出现 api_key，只报告是否已配置。
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _urllib():
    """惰性导入 urllib：只有真的调模型时才加载 ssl/http/email 那一串模块。"""

    import urllib.error as urlerror
    import urllib.request as urlrequest

    return urlrequest, urlerror

#: 免费代理的域名标记：出现即视为不可由插件直连。
FREE_ROUTE_MARKERS = ("lanlan.tech",)

#: 按优先级尝试的模型槽位。宿主 core_config.json 里每个槽位是一族字段：
#: ``{stem}ModelProvider`` / ``{stem}ModelUrl`` / ``{stem}ModelId`` /
#: ``{stem}ModelApiKey``（例如 summaryModelProvider … summaryModelApiKey）。
SLOT_STEMS = (
    "summary",
    "agent",
    "conversation",
    "emotion",
    "correction",
)


def slot_field(stem: str, field: str) -> str:
    """槽位字段名：``slot_field("summary", "ModelId")`` → ``summaryModelId``。"""

    return f"{stem}Model{field}"

#: provider → 宿主保存该家 key 的字段名。
ASSIST_KEY_FIELDS = {
    "qwen": "assistApiKeyQwen",
    "qwen_intl": "assistApiKeyQwenIntl",
    "deepseek": "assistApiKeyDeepseek",
    "glm": "assistApiKeyGlm",
    "zhipu": "assistApiKeyGlm",
    "step": "assistApiKeyStep",
    "silicon": "assistApiKeySilicon",
    "siliconflow": "assistApiKeySilicon",
    "kimi": "assistApiKeyKimi",
    "moonshot": "assistApiKeyKimi",
    "doubao": "assistApiKeyDoubao",
    "minimax": "assistApiKeyMinimax",
    "mimo": "assistApiKeyMimo",
    "openai": "assistApiKeyOpenai",
    "gemini": "assistApiKeyGemini",
    "grok": "assistApiKeyGrok",
    "claude": "assistApiKeyClaude",
    "anthropic": "assistApiKeyClaude",
    "openrouter": "assistApiKeyOpenrouter",
}

#: 已知服务商的 OpenAI 兼容端点，仅在宿主没有保存 URL 时兜底。
DEFAULT_PROVIDER_URLS = {
    "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "qwen_intl": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "glm": "https://open.bigmodel.cn/api/paas/v4",
    "zhipu": "https://open.bigmodel.cn/api/paas/v4",
    "step": "https://api.stepfun.com/v1",
    "silicon": "https://api.siliconflow.cn/v1",
    "siliconflow": "https://api.siliconflow.cn/v1",
    "kimi": "https://api.moonshot.cn/v1",
    "moonshot": "https://api.moonshot.cn/v1",
    "doubao": "https://ark.cn-beijing.volces.com/api/v3",
    "minimax": "https://api.minimax.chat/v1",
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "grok": "https://api.x.ai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}

REASON_TEXT = {
    "explicit": "使用插件配置里填写的端点",
    "host_slot": "复用宿主配置的模型槽位",
    "free_route": "宿主当前走 lanlan.tech 免费路由，插件直连会被服务端拒绝；"
                  "请在 N.E.K.O 里配置自己的 API，或在插件配置里填写 llm_base_url/llm_model",
    "no_slot": "宿主 core_config.json 里没有可直连的模型槽位",
    "no_model": "模型槽位缺少 URL 或模型名，无法直连",
    "no_config": "找不到宿主 core_config.json",
    "plugin_only": "配置要求只用插件自己的端点，但没有填写 llm_base_url/llm_model",
    "disabled": "日记引擎被配置为仅本地摘要",
    "http_error": "请求模型失败",
    "timeout": "请求模型超时",
    "empty": "模型返回了空内容",
    "ssl_error": "连接模型时 TLS 失败",
    "cooldown": "刚被限流，冷却期内暂不请求模型",
}


@dataclass
class LlmEndpoint:
    """一次可直连的端点描述（``api_key`` 不参与任何日志输出）。"""

    base_url: str
    model: str
    api_key: str = ""
    provider: str = ""
    source: str = "host_slot"

    def describe(self) -> dict:
        return {
            "base_url": self.base_url,
            "model": self.model,
            "provider": self.provider,
            "source": self.source,
            "has_key": bool(self.api_key),
        }

    def __repr__(self) -> str:  # pragma: no cover - 只为避免密钥进日志
        return (
            f"LlmEndpoint(base_url={self.base_url!r}, model={self.model!r}, "
            f"provider={self.provider!r}, source={self.source!r}, has_key={bool(self.api_key)})"
        )


# ── 宿主配置定位 ────────────────────────────────────────────────────


def candidate_config_paths(user_data_root: Path | str | None = None) -> list[Path]:
    """按可能性排序的 core_config.json 候选路径。"""

    candidates: list[Path] = []
    if user_data_root:
        candidates.append(Path(user_data_root) / "config" / "core_config.json")
    for env_name in ("NEKO_DATA_DIR", "NEKO_USER_DATA_DIR"):
        value = os.environ.get(env_name)
        if value:
            candidates.append(Path(value) / "config" / "core_config.json")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "N.E.K.O" / "config" / "core_config.json")
    roaming = os.environ.get("APPDATA")
    if roaming:
        candidates.append(Path(roaming) / "N.E.K.O" / "config" / "core_config.json")
    candidates.append(Path.home() / ".local" / "share" / "N.E.K.O" / "config" / "core_config.json")
    candidates.append(Path.home() / "Library" / "Application Support" / "N.E.K.O" / "config" / "core_config.json")
    return candidates


def locate_core_config(user_data_root: Path | str | None = None) -> tuple[Path | None, dict]:
    """找到并读取宿主配置，返回 ``(路径, 内容)``。"""

    for path in candidate_config_paths(user_data_root):
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return path, data
    return None, {}


# ── 槽位解析 ────────────────────────────────────────────────────────


def _resolved_provider_url(core_cfg: Mapping[str, Any], book: str, provider: str) -> str:
    urls = core_cfg.get("resolvedProviderUrls")
    if isinstance(urls, Mapping):
        group = urls.get(book)
        if isinstance(group, Mapping):
            value = group.get(provider)
            if value:
                return str(value).strip()
    return ""


def _is_free_route(url: str) -> bool:
    lowered = (url or "").lower()
    return any(marker in lowered for marker in FREE_ROUTE_MARKERS)


def _provider_base_url(core_cfg: Mapping[str, Any], provider: str, book: str = "assist") -> str:
    saved = _resolved_provider_url(core_cfg, book, provider) or _resolved_provider_url(core_cfg, "core", provider)
    if saved:
        return saved
    return DEFAULT_PROVIDER_URLS.get(provider, "")


def _resolve_slot(core_cfg: Mapping[str, Any], stem: str) -> tuple[LlmEndpoint | None, str]:
    """解析一个模型槽位；返回 ``(endpoint, reason)``。"""

    provider = str(core_cfg.get(slot_field(stem, "Provider")) or "").strip()
    model = str(core_cfg.get(slot_field(stem, "Id")) or "").strip()
    slot_url = str(core_cfg.get(slot_field(stem, "Url")) or "").strip()
    slot_key = str(core_cfg.get(slot_field(stem, "ApiKey")) or "").strip()

    # 1) 槽位自带 URL + 模型名：直接可连（本地端点常常没有 key）
    if slot_url and model:
        if provider in ("follow_core", "follow_assist", "", "custom"):
            # custom / 跟随：槽位自己的 URL 已经够用
            if provider != "custom" and _is_free_route(slot_url):
                return None, "free_route"
            key = slot_key
            if not key and provider not in ("custom", ""):
                field = ASSIST_KEY_FIELDS.get(provider)
                if field:
                    key = str(core_cfg.get(field) or "").strip()
            return (
                LlmEndpoint(
                    base_url=slot_url,
                    model=model,
                    api_key=key,
                    provider=provider or "custom",
                    source="host_slot",
                ),
                "host_slot",
            )
        key = slot_key or str(core_cfg.get(ASSIST_KEY_FIELDS.get(provider, ""), "") or "").strip()
        return (
            LlmEndpoint(base_url=slot_url, model=model, api_key=key, provider=provider, source="host_slot"),
            "host_slot",
        )

    # 2) 跟随核心 / 辅助 API：借用宿主的 provider 与 key
    if provider in ("", "follow_core", "follow_assist"):
        if not model:
            return None, "no_model"
        book = "core" if provider == "follow_core" else "assist"
        route_provider = str(core_cfg.get("coreApi" if book == "core" else "assistApi") or "").strip()
        if not route_provider:
            route_provider = "free" if str(core_cfg.get("coreApi") or "").strip() == "free" else "qwen"
        if route_provider == "free":
            return None, "free_route"
        base_url = _provider_base_url(core_cfg, route_provider, book)
        if _is_free_route(base_url):
            return None, "free_route"
        if not base_url:
            return None, "no_model"
        key = ""
        if book == "core":
            key = str(core_cfg.get("coreApiKey") or "").strip()
        else:
            field = ASSIST_KEY_FIELDS.get(route_provider)
            if field:
                key = str(core_cfg.get(field) or "").strip()
        key = key or slot_key
        return (
            LlmEndpoint(
                base_url=base_url,
                model=model,
                api_key=key,
                provider=route_provider,
                source="host_slot",
            ),
            "host_slot",
        )

    # 3) 具名服务商：需要模型名 + 已知/已保存的 URL
    if not model:
        return None, "no_model"
    base_url = _provider_base_url(core_cfg, provider)
    if _is_free_route(base_url):
        return None, "free_route"
    if not base_url:
        return None, "no_model"
    field = ASSIST_KEY_FIELDS.get(provider)
    key = slot_key or (str(core_cfg.get(field) or "").strip() if field else "")
    return (
        LlmEndpoint(base_url=base_url, model=model, api_key=key, provider=provider, source="host_slot"),
        "host_slot",
    )


def resolve_endpoint(config: Any, core_cfg: Mapping[str, Any] | None) -> tuple[LlmEndpoint | None, str]:
    """决定这次能不能直连模型，返回 ``(endpoint, reason)``。"""

    provider_mode = str(getattr(config, "llm_provider", "auto") or "auto")
    engine = str(getattr(config, "diary_engine", "auto") or "auto")
    if engine == "local":
        return None, "disabled"

    explicit_url = str(getattr(config, "llm_base_url", "") or "").strip()
    explicit_model = str(getattr(config, "llm_model", "") or "").strip()
    if explicit_url and explicit_model:
        return (
            LlmEndpoint(
                base_url=explicit_url,
                model=explicit_model,
                api_key=str(getattr(config, "llm_api_key", "") or "").strip(),
                provider="plugin",
                source="explicit",
            ),
            "explicit",
        )

    if provider_mode == "plugin":
        return None, "plugin_only"
    if not isinstance(core_cfg, Mapping) or not core_cfg:
        return None, "no_config"

    last_reason = "no_slot"
    for stem in SLOT_STEMS:
        endpoint, reason = _resolve_slot(core_cfg, stem)
        if endpoint is not None:
            return endpoint, reason
        if reason == "free_route":
            last_reason = "free_route"
        elif reason == "no_model" and last_reason == "no_slot":
            last_reason = "no_model"
    return None, last_reason


def reason_text(reason: str) -> str:
    return REASON_TEXT.get(reason, reason or "")


# ── 直连 ────────────────────────────────────────────────────────────


def _completion_url(base_url: str) -> str:
    base = (base_url or "").rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def chat_completion(
    endpoint: LlmEndpoint,
    prompt: str,
    *,
    timeout: float = 60.0,
    temperature: float = 0.4,
    logger: Any = None,
    system: str | None = None,
    meta: dict | None = None,
    max_tokens: int | None = None,
) -> tuple[str | None, str]:
    """同步直连 OpenAI 兼容接口，返回 ``(文本, 原因)``；失败时文本为 None。

    ``system`` / ``prompt`` 的顺序就是请求里的前缀顺序：把**固定不变**的
    人设、格式要求和当天素材放在前面，把**每次不同**的指令放在 ``prompt``
    末尾，DeepSeek 的自动前缀缓存才能命中（命中部分按缓存价计费）。

    ``max_tokens`` 给了就写进请求体：像「女儿一句话」这种短输出，
    不封顶时模型偶尔会写一大段，本地再怎么截断也已经付过输出费了。
    """


    url = _completion_url(endpoint.base_url)
    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    request_payload: dict[str, Any] = {
        "model": endpoint.model,
        "messages": messages,
        "temperature": temperature,
        "stream": False,
    }
    if max_tokens and int(max_tokens) > 0:
        request_payload["max_tokens"] = int(max_tokens)
    body = json.dumps(request_payload).encode("utf-8")

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if endpoint.api_key:
        headers["Authorization"] = f"Bearer {endpoint.api_key}"

    urlrequest, urlerror = _urllib()
    request = urlrequest.Request(url, data=body, method="POST", headers=headers)
    try:
        with urlrequest.urlopen(request, timeout=float(timeout)) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except urlerror.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:  # noqa: BLE001 - 读取错误体失败不影响降级
            detail = ""
        if logger is not None:
            logger.warning("chat completion HTTP {}: {}", exc.code, detail)
        wait = _retry_after_seconds(getattr(exc, "headers", None))
        if wait and isinstance(meta, dict):
            # 服务端给了明确的等待时间，交给重试层决定是等还是收手
            meta["retry_after"] = wait
        return None, f"http_error:{exc.code}"
    except TimeoutError:
        return None, "timeout"
    except urlerror.URLError as exc:
        reason = str(getattr(exc, "reason", exc))
        if logger is not None:
            logger.warning("chat completion URLError: {}", reason)
        return None, "timeout" if "timed out" in reason.lower() else "http_error"
    except Exception as exc:  # noqa: BLE001 - 任何异常都降级，不打断记录
        if logger is not None:
            logger.warning("chat completion failed: {}", exc)
        return None, "http_error"

    try:
        choices = payload.get("choices") if isinstance(payload, Mapping) else None
        usage = payload.get("usage") if isinstance(payload, Mapping) else None
        if isinstance(usage, Mapping):
            detail = usage.get("prompt_tokens_details") or {}
            cached = detail.get("cached_tokens") if isinstance(detail, Mapping) else None
            if meta is not None:
                meta["prompt_tokens"] = usage.get("prompt_tokens")
                meta["completion_tokens"] = usage.get("completion_tokens")
                meta["cached_tokens"] = cached or 0
            if logger is not None and cached:
                logger.debug(
                    "模型前缀缓存命中：cached={}/{} prompt", cached, usage.get("prompt_tokens")
                )
        if isinstance(choices, list) and choices:
            message = choices[0].get("message") if isinstance(choices[0], Mapping) else None
            if isinstance(message, Mapping):
                content = message.get("content")
                if isinstance(content, str) and content.strip():
                    return content, ""
                if isinstance(content, list):
                    text = "".join(
                        str(part.get("text", ""))
                        for part in content
                        if isinstance(part, Mapping)
                    )
                    if text.strip():
                        return text, ""
        # 少数服务商把结果放在 text/completion
        for key in ("text", "completion", "output_text"):
            value = payload.get(key) if isinstance(payload, Mapping) else None
            if isinstance(value, str) and value.strip():
                return value, ""
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.warning("chat completion parse failed: {}", exc)
        return None, "empty"
    return None, "empty"


async def achat_completion(
    endpoint: LlmEndpoint,
    prompt: str,
    *,
    timeout: float = 60.0,
    temperature: float = 0.4,
    logger: Any = None,
    system: str | None = None,
    meta: dict | None = None,
    max_tokens: int | None = None,
) -> tuple[str | None, str]:
    """异步包装：把阻塞的 urllib 调用丢到工作线程，不卡住事件循环。"""

    import asyncio

    return await asyncio.to_thread(
        chat_completion,
        endpoint,
        prompt,
        timeout=timeout,
        temperature=temperature,
        logger=logger,
        system=system,
        meta=meta,
        max_tokens=max_tokens,
    )


#: 这些原因重试也不会成功（鉴权/参数/配置问题），直接返回避免浪费时间和额度。
NON_RETRYABLE_REASONS = frozenset(
    {
        "http_error:400",
        "http_error:401",
        "http_error:403",
        "http_error:404",
        "disabled",
        "free_route",
        "no_config",
        "no_model",
        "no_slot",
        "plugin_only",
    }
)

#: 429 且没有 ``Retry-After`` 时的兜底冷却（秒）。免费/共享端点按**分钟**限流，
#: 原来固定 2 秒的重试必然还落在同一个窗口里，等于白等还多撞一次。
RATE_LIMIT_COOLDOWN_SECONDS = 60.0
#: 单闸的初始最小间隔与上限（秒）：撞一次限流就把闸门收紧一档，不靠重试硬撞。
RATE_LIMIT_MIN_INTERVAL = 2.0
RATE_LIMIT_MAX_INTERVAL = 15.0
#: ``Retry-After`` 的取值上限（秒），防止服务端给一个夸张数字把任务锁死。
MAX_RETRY_AFTER_SECONDS = 300.0
#: 连续撞 429 时冷场按 60 → 120 → 240 → 300 秒递增，封顶 5 分钟。
COOLDOWN_MAX_SECONDS = 300.0
#: 中文 1 字约 0.7 token；给输出封顶时按 0.75 反算，宁宽不窄。
TOKENS_PER_CHAR = 0.75


def is_rate_limit(reason: str) -> bool:
    """是不是被限流（429）。冷却期内不该再发请求。"""

    return str(reason or "").startswith("http_error:429")


def estimate_output_tokens(
    text: str, *, ratio: float = 1.0, floor: int = 256, ceil: int = 4096
) -> int:
    """按输入长度给输出封顶，用来拦住模型的「扩写」。

    只做防跑飞的粗估，不追求精确：正常情况撞不到上限，异常时（整理任务开始
    越写越长）能立刻截住，省下的是按输出价计费、且最占生成时间的那部分。
    ``ratio`` 表示「输出相对输入的长度比例」，改写类任务传 0.6 之类更紧的值。
    """

    chars = len(str(text or ""))
    value = int(chars * TOKENS_PER_CHAR * float(ratio)) + 32
    return max(int(floor), min(int(ceil), value))


def _retry_after_seconds(headers: Any) -> float:
    """从 429 响应头里取服务端建议的等待秒数；取不到（含 HTTP-date 形式）返回 0。"""

    try:
        raw = headers.get("Retry-After") if headers is not None else None
    except Exception:  # noqa: BLE001 - 头部格式千奇百怪，取不到就当没有
        return 0.0
    if not raw:
        return 0.0
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(value, MAX_RETRY_AFTER_SECONDS))


class RateLimiter:
    """所有模型调用共用的单闸：错峰发请求 + 429 冷场。

    为什么需要：端点按分钟限流，而日包是「备忘录 → 标题 → 记忆卡 → 日记骨架 →
    三段日记」连发七八刀，每刀还要占几秒到十几秒，不发疯也会打空。本类只做三件事：

    - ``acquire()``：同步预留一个发送时刻，两次请求之间至少隔 ``min_interval`` 秒；
    - ``note_rate_limited()``：撞到 429 就整段冷场，冷场期内 ``acquire()`` 直接
      返回 False —— **不发请求、不空转、不重试硬撞**；
    - 冷场时长与收紧后的间隔只存内存，重载后从宽开始，不写盘。

    刻意不用 ``asyncio.Lock``：插件里既有主事件循环的调用，也有后台线程
    ``asyncio.run`` 起的临时循环，跨 loop 共享 asyncio 对象会报「attached to a
    different loop」。这里用普通 ``threading.Lock`` 只保护几行算术，等待交给
    ``asyncio.sleep``。
    """

    def __init__(
        self,
        *,
        min_interval: float = RATE_LIMIT_MIN_INTERVAL,
        max_interval: float = RATE_LIMIT_MAX_INTERVAL,
        cooldown: float = RATE_LIMIT_COOLDOWN_SECONDS,
    ) -> None:
        self.min_interval = float(min_interval)
        self.max_interval = float(max_interval)
        self.cooldown_seconds = float(cooldown)
        self._guard = threading.Lock()
        self._next_at = 0.0
        self._cool_until = 0.0
        #: 连续被限流的次数：连着撞说明窗口比预想的更挤，冷场要一档档往上加。
        self._strikes = 0

    def in_cooldown(self) -> bool:
        return time.monotonic() < self._cool_until

    def remaining(self) -> float:
        """冷场还剩多少秒（日志用）。"""

        return max(0.0, self._cool_until - time.monotonic())

    def note_ok(self) -> None:
        """这次通了：解除冷场（学到的间隔保留，避免一天里反复撞墙）。"""

        self._cool_until = 0.0
        self._strikes = 0

    def note_rate_limited(self, retry_after: float = 0.0) -> None:
        """记一次 429：整段冷场（连续撞就翻倍冷场），并把最小间隔收紧一档。"""

        with self._guard:
            self._strikes = min(int(self._strikes) + 1, 8)
            base = self.cooldown_seconds * (2 ** (self._strikes - 1))
            wait = max(float(retry_after or 0.0), base, self.cooldown_seconds)
            wait = min(wait, COOLDOWN_MAX_SECONDS)
            self._cool_until = max(self._cool_until, time.monotonic() + wait)
            self.min_interval = min(self.max_interval, max(self.min_interval, 1.0) * 2)

    async def acquire(self) -> bool:
        """拿一个发送名额；冷场期内返回 False（不等待、不发请求）。"""

        import asyncio

        with self._guard:
            now = time.monotonic()
            if now < self._cool_until:
                return False
            slot = max(now, self._next_at)
            self._next_at = slot + self.min_interval
        wait = slot - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        return True


async def achat_completion_with_retry(
    endpoint: LlmEndpoint,
    prompt: str,
    *,
    attempts: int = 3,
    timeout: float = 60.0,
    temperature: float = 0.4,
    logger: Any = None,
    retry_delay: float = 1.0,
    system: str | None = None,
    meta: dict | None = None,
    max_tokens: int | None = None,
    pacer: RateLimiter | None = None,
) -> tuple[str | None, str, int]:
    """带重试的模型请求，返回 ``(文本, 原因, 实际尝试次数)``。

    只对超时、5xx、空响应等瞬时失败重试；鉴权/参数类错误立即返回。

    **429 不在这里重试**：限流按窗口算，短重试必然还在窗口内，白等还多撞一次。
    这里只把冷场记到 ``pacer`` 上就收手，由上层（日包）等下一拍续跑。
    调用方应保证 ``attempts * timeout`` 小于入口自身的超时预算。
    """

    import asyncio

    total = max(1, int(attempts or 1))
    reason = ""
    for attempt in range(1, total + 1):
        if pacer is not None and not await pacer.acquire():
            return None, "cooldown", max(0, attempt - 1)
        text, reason = await achat_completion(
            endpoint,
            prompt,
            timeout=timeout,
            temperature=temperature,
            logger=logger,
            system=system,
            meta=meta,
            max_tokens=max_tokens,
        )
        if text:
            if pacer is not None:
                pacer.note_ok()
            return text, "", attempt
        retry_after = 0.0
        if isinstance(meta, dict):
            try:
                retry_after = float(meta.pop("retry_after", 0) or 0.0)
            except (TypeError, ValueError):
                retry_after = 0.0
        if is_rate_limit(reason):
            if pacer is not None:
                pacer.note_rate_limited(retry_after)
            return None, reason, attempt
        if reason in NON_RETRYABLE_REASONS:
            return None, reason, attempt
        if attempt < total:
            wait = max(0.0, float(retry_delay) * attempt)
            if logger is not None:
                logger.warning(
                    "模型请求失败（{}），{:.0f} 秒后重试（{}/{}）",
                    reason,
                    wait,
                    attempt + 1,
                    total,
                )
            await asyncio.sleep(wait)
    return None, reason, total


def list_available_models(endpoint: LlmEndpoint) -> tuple[list[str] | None, str]:
    """请求 OpenAI 兼容端点的 ``GET /models``，返回模型 ID 列表。

    返回 ``(模型列表, 原因)``；失败时列表为 ``None``，原因是可展示的错误码。
    """


    base = (endpoint.base_url or "").rstrip("/")
    if base.endswith("/chat/completions"):
        url = base[: -len("/chat/completions")] + "/models"
    elif base.endswith("/v1"):
        url = base + "/models"
    else:
        url = base + "/models"

    headers = {"Accept": "application/json"}
    if endpoint.api_key:
        headers["Authorization"] = f"Bearer {endpoint.api_key}"

    urlrequest, urlerror = _urllib()
    request = urlrequest.Request(url, headers=headers, method="GET")
    try:
        with urlrequest.urlopen(request, timeout=20.0) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except urlerror.HTTPError as exc:
        return None, f"http_error:{exc.code}"
    except TimeoutError:
        return None, "timeout"
    except urlerror.URLError:
        return None, "http_error"
    except Exception:  # noqa: BLE001 - 任何异常都降级
        return None, "http_error"

    items = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(items, list):
        return None, "empty"
    names = []
    for item in items:
        if isinstance(item, Mapping):
            mid = item.get("id")
            if isinstance(mid, str) and mid.strip():
                names.append(mid.strip())
    return sorted(set(names)), ""


__all__ = [
    "ASSIST_KEY_FIELDS",
    "DEFAULT_PROVIDER_URLS",
    "LlmEndpoint",
    "NON_RETRYABLE_REASONS",
    "REASON_TEXT",
    "RateLimiter",
    "SLOT_STEMS",
    "achat_completion",
    "achat_completion_with_retry",
    "candidate_config_paths",
    "chat_completion",
    "estimate_output_tokens",
    "is_rate_limit",
    "list_available_models",
    "locate_core_config",
    "reason_text",
    "resolve_endpoint",
    "slot_field",
]
