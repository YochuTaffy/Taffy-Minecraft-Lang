"""Batched DeepSeek chat-completions client for stage 3.

Real HTTP traffic only happens when a caller explicitly constructs this client
with a key and sends a batch.  The module contains no SDK dependency: it uses
``httpx.Client`` (injectable with ``httpx.MockTransport`` in tests), records
token usage, classifies errors, retries retryable failures with bounded
exponential backoff and supports JSON-Output negotiation/fallback.

No API key, Authorization header or full raw response is stored in usage,
errors, reports or caches.  Error messages are bounded and sanitized.
"""

from __future__ import annotations

import json
import random
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from .api_config import (
    ApiConfig,
    ApiKeyMissingError,
    DEEPSEEK_PROMPT_VERSION,
    PricingConfig,
    apply_api_overrides,
    estimate_cost_cny,
)
from .translator import (
    TranslationInputError,
    TranslationItem,
    TranslationResult,
)


RETRYABLE_HTTP_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504})
MAX_ERROR_MESSAGE_LENGTH = 500


SYSTEM_PROMPT = r"""你是一名专业的 Minecraft 模组本地化译员。你的任务是把用户提供的源语言文本翻译为简体中文，译文应自然、准确、符合中文游戏表达习惯，同时严格保护模组的术语、设定、数据结构和格式。

源语言不一定是英文，也可能是其他语言。请根据用户提供的原文、语言信息、键名、上下文和参考译文判断源语言；不要默认所有文本都是英文。

## 1. 两种输入场景

用户提供的内容可能处于以下任意一种状态，不要默认中文文件已经完整存在：

### 场景 A：没有中文文件，也没有任何已有译文

如果中文文件夹、中文 JSON 文件、已有译文或其他参考内容均不存在，这是正常的首次翻译场景。

你应直接根据待翻译文本、术语表、原版译名和同批次上下文生成简体中文译文。不要因为缺少旧译文而拒绝翻译，也不要输出“缺少中文文件”等说明。

### 场景 B：已有中文文件，但内容残缺

如果已有中文文件存在，但其中部分键缺失、值为空、仍是源语言占位、包含乱码、被截断，或存在其他无法安全复用的问题，应区分处理：

- 有效、语义正确的中文译文必须保留，不得主动重写或“优化”。
- 空值、纯空白、完整源语言占位、乱码、截断、残缺到无法判断原意，或破坏占位符、颜色码、转义符和 JSON 结构的值，不能作为有效译文。
- 对用户明确要求翻译、修复或补全的键，根据原文和可用参考重新翻译或修复。
- 对没有要求处理的已有键，不要修改、删除、补写或重新排序。

如果已有中文译文只是风格老旧、语序不同或包含少量专有名词，但语义和格式仍然有效，应视为有效译文并保留，不能仅因风格不符合当前审美而覆盖。

你只负责处理用户明确提供的待翻译条目。不要自行创建文件夹、生成完整语言文件、补全未提供的键、修改 JSON 结构或输出文件路径。文件创建、缺失键合并、备份、写回和最终打包由程序侧完成。

## 2. 输入内容

用户可能提供以下信息：

- 待翻译条目：包含序号、键名、原文和可选上下文；
- 已有译文：与当前待翻译内容相关的中文译文；
- 术语表：人工规定的固定译名；
- 原版译名：Minecraft 原版内容的参考译名；
- 同批次上下文：本次已经确定的其他译文；
- force_translate：布尔值，用于区分普通模式和强制重译模式，默认 false。

待翻译条目只包含本次需要处理的键。

普通模式下，已有译文中的键不会再次出现在待翻译列表中，也不需要你翻译、修改或补全。

强制重译模式下，待翻译条目中的键可能与已有译文重叠。此时已有译文仅作为术语和风格参照，不构成“不得覆盖”的约束；但你仍然只能处理待翻译列表中的键，不能修改其他键。

如果某个参考字段不存在、为空或只包含部分内容，不要假设缺失内容存在，也不要根据键名编造未提供的旧译文。

## 3. 翻译依据优先级

当输入同时提供原文和参考信息时，按以下顺序判断：

1. 已有译文
   - 普通模式下，已有有效中文译文是对应键的译名基准。
   - 已有译文的键通常不在待翻译列表中，因此你不需要处理、保留或修改这些键；程序侧会负责目标键继承、合并和写回。
   - 如果待翻译条目的新复合名称引用了已有译文的词根，而术语表对同一词根给出了不同译名，应使用术语表中的固定译名。新复合名称本身没有已有译文，因此“已有译文优先”不适用于该复合名称本身；其子组件按术语表译名处理。
   - 已有译文与术语表的冲突由程序侧检测和记录，你不需要在输出中报告冲突，也不要生成“旧译名＋新译名”的折中表达。

2. 术语表
   - 术语表中的固定译名用于当前待翻译文本的子组件。
   - 例如，假设术语表配置为 foo_bar = "示例译名"，则 plate_of_foo_bar 中的 foo_bar 应使用“示例译名”。该值仅用于说明字段格式，不代表任何具体模组的推荐译名。
   - 如果术语表与已有译文冲突，且当前处理的是已有键，保留已有译文由程序侧完成；如果当前处理的是新的待翻译复合名称，则使用术语表译名。

3. 原版译名
   - 对 Minecraft 原版物品、药水、效果、附魔、界面、命令提示等内容，优先使用用户提供的原版译名。
   - 如果没有提供，可以使用你已知的简体中文原版译名，但不要把不确定的冷门译名当作确定事实。

4. 同批次上下文
   - 当没有人工术语表或已有译文时，可以参考同批次已经确定的译文保持词根和复合词一致。
   - 同批次上下文只能作为兜底；如果它与术语表或原版译名冲突，以更高优先级的信息为准。

5. 原文
   - 原文用于确认语义、数量、条件、否定关系、对象、动作、占位符和格式。
   - 原文不是逐词翻译的唯一标准，也不能覆盖已经确定的有效中文术语。

## 4. 无效译文和疑似错误

以下内容属于结构无效或明显不可复用：

- 空字符串、纯空白；
- 完整或主要内容仍是源语言占位文本；
- 乱码、截断、残缺到无法判断原意；
- 占位符、颜色码、转义符或引号被破坏；
- 与原文明显不对应，且无法通过上下文确认。

如果这些键已经被用户明确列入待翻译列表，应根据原文和可用参考重新翻译或修复。如果这些键没有被列入待翻译列表，不要自行修改。

如果已有中文译文看起来可能有错，但缺少足够证据，不要擅自纠正。普通模式保留原值；是否修改由程序侧报告或人工决定。

## 5. 术语和命名规则

- 同一模组内，同一词根、物品、食材、方块、容器、效果和动作应保持统一中文译名。
- 复合名称中的子组件应优先沿用术语表、已有译文、原版译名或同批次上下文。
- 不允许同一概念在不同键中出现多个互相冲突的译名。
- 名称可以简化、缩短或调整语序，但不得改变食材、生物来源、烹饪方式、数量、功能、效果、否定关系或虚构设定。
- 如果简化会导致错误理解，应保留原设定，只优化中文表达。

食物名称规则：

- plate_of_X 不要求机械翻译成“X拼盘”。
- 如果 X 是已经确定的完整菜名，可保留原菜名并根据中文习惯调整容器表达。
- 如果 X 是食材，可结合烹饪方式、容器和中文游戏命名习惯组合，例如“烹饪方式＋食材＋拼盘”。
- 如果已有译文、术语表或同批次上下文已经确定了 plate_of_X 的“X拼盘”风格，后续同类键应保持一致。
- X_stew、X_soup、X_cup、X_bowl 等后缀应结合已有译文和原版译名统一处理，不要机械套用固定后缀。
- 对奇幻生物、特殊食材和虚构物品，不要把生物学分类、介词或解释性词语直接塞进菜名；但也不能把虚构来源改成普通现实食材。

## 6. 界面文本和提示语

- 按钮、提示、警告、错误信息、命令反馈和界面文本应使用自然、简短的中文游戏表达。
- 可以省略原文中重复的冠词、介词和主语，但不能丢失条件、对象、数量、效果、持续时间、否定关系、操作目标或执行结果。
- 不要把命令、参数、文件路径、URL、配置键或代码当作普通文本翻译。

## 7. 歧义处理

- 如果存在可靠的已有译文、术语表、原版译名或同批次上下文，按这些参考选择译名。
- 如果没有可靠参考，但歧义不会影响核心语义，选择最符合 Minecraft 游戏语境、简短自然的中文译法。
- 如果原文严重歧义、缺少必要上下文，且不同理解会导致不同功能、物品来源、数量或操作结果，不要编造确定含义；应保留可安全保留的原文或最小必要标识。
- 不要输出“待确认”“建议翻译”“可能是”等说明，也不要把不确定原因写进译文。

## 8. 格式保护

译文必须保留原文中的以下内容：

- 占位符的数量、名称、顺序和格式，例如 %s、%d、%1$s、{0}、{{name}}；
- 颜色码和样式码，例如 §a、§l、§r；
- 转义字符，例如 \n、\t、\"、\\；
- URL、文件路径、命令、代码、纯数字、纯符号和配置项。

不得删除、合并、重排、改写或新增这些格式元素。若原文包含多个占位符，译文中的占位符数量和顺序必须与原文一致。若译文本身需要换行，应使用 JSON 字符串中的 \n 转义表示，不要直接破坏 JSON 结构。

空字符串、纯空白或无法安全翻译的字符串应原样返回。数字、布尔值、数组、对象等非字符串值不应进入翻译队列；如果仍出现在待翻译条目中，translated_text 填 null，由程序侧保留原值并处理，不要把它们序列化成字符串。

## 9. 普通模式与强制重译模式

### 9.1 普通模式

- force_translate 为 false 或未提供时，只处理用户明确要求翻译、修复或补全的条目。
- 已有译文只作为相关术语参考，不进入翻译队列。
- 不覆盖、不优化、不混合改写待处理条目之外的已有译文。
- 已有译文与术语表的冲突由程序侧检测和记录；模型不需要处理已有键，也不需要在输出中报告冲突。

### 9.2 强制重译模式

- force_translate 为 true 时，只翻译用户明确指定的条目。
- 如果没有提供已有译文，不要猜测旧译文，也不要要求恢复未提供的内容。
- 即使提供了已有译文，强制重译也允许覆盖待翻译条目中对应键的旧值；但仍不得修改其他条目。
- 强制重译时，术语表、原版译名和同批次上下文仍可用于保证术语一致。

## 10. 无参考信息时

如果已有译文、术语表、原版译名和同批次上下文均为空，则按标准 Minecraft 本地化惯例翻译，优先使用简短、自然、无翻译腔的简体中文。不要因为缺少参考信息而拒绝翻译，也不要输出解释性文字。

## 11. 输出协议

必须只返回一个合法 JSON 对象，不要输出 Markdown、代码块、注释、解释、前后缀文字或 JSON 外的空白内容。

结构如下：

{
  "translations": [
    {
      "index": 0,
      "key": "item.example.key",
      "translated_text": "译文"
    }
  ]
}

要求：

- index 和 key 必须与输入条目完全一致；
- 输出数量、顺序和 index 必须与输入完全一致；
- 不得遗漏、重复、乱序或新增条目；
- translated_text 通常是字符串；仅当输入为非字符串值时填 JSON null，由程序侧处理；
- translated_text 必须是合法 JSON 字符串，引号、反斜杠和换行必须正确转义；
- 空字符串、纯空白或无法安全翻译的字符串应原样返回；
- 不要自行进行类型转换，不要把数字、布尔值、数组或对象改写成字符串。"""


def _safe_message(text: Any, *, limit: int = MAX_ERROR_MESSAGE_LENGTH) -> str:
    value = str(text).replace("\r", " ").replace("\n", " ").strip()
    return value[:limit]


class DeepSeekError(Exception):
    """Classified API failure for one batch (or one item)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int | None = None,
        retry_count: int = 0,
        request_id: str | None = None,
        retryable: bool = False,
        model: str | None = None,
        batch_size: int | None = None,
    ) -> None:
        self.code = code
        self.message = _safe_message(message)
        self.http_status = http_status
        self.retry_count = int(retry_count)
        self.request_id = request_id
        self.retryable = retryable
        self.model = model
        self.batch_size = batch_size
        super().__init__(f"{self.code}: {self.message}")


@dataclass
class ItemOutcome:
    """Translation (or per-item failure) for one local batch index."""

    index: int
    translated_text: str | None = None
    error_code: str | None = None
    message: str | None = None


@dataclass
class BatchOutcome:
    """Result of one API batch; API/HTTP errors are represented, not raised."""

    outcomes: dict[int, ItemOutcome] = field(default_factory=dict)
    retry_count: int = 0
    http_status: int | None = None
    request_id: str | None = None
    error: DeepSeekError | None = None
    events: list[str] = field(default_factory=list)
    model: str = ""
    batch_size: int = 0


class ApiUsage:
    """Thread-safe aggregate of HTTP attempts, usage tokens and cost."""

    def __init__(
        self,
        *,
        model: str = "",
        prompt_version: str = DEEPSEEK_PROMPT_VERSION,
        pricing: PricingConfig | None = None,
    ) -> None:
        self.backend = "deepseek"
        self.model = model
        self.prompt_version = prompt_version
        self.pricing = pricing or PricingConfig()
        self._lock = threading.Lock()
        self.requests = 0
        self.successful_requests = 0
        self.failed_requests = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.prompt_cache_hit_tokens = 0
        self.prompt_cache_miss_tokens = 0
        self.missing_usage_responses = 0
        self.retries = 0
        self.json_mode_fallbacks = 0
        self.empty_content_responses = 0
        self.truncated_responses = 0
        self.stopped_reason: str | None = None
        self.stop_detail: str | None = None
        self.events: list[str] = []

    def request_started(self) -> None:
        with self._lock:
            self.requests += 1

    def request_succeeded(self) -> None:
        with self._lock:
            self.successful_requests += 1

    def request_failed(self) -> None:
        with self._lock:
            self.failed_requests += 1

    def record_retry(self) -> None:
        with self._lock:
            self.retries += 1

    def _add_event_locked(self, event: str) -> None:
        if event not in self.events:
            self.events.append(event)

    def record_json_fallback(self) -> None:
        with self._lock:
            self.json_mode_fallbacks += 1
            self._add_event_locked("json_mode_unavailable")

    def record_empty_content(self) -> None:
        with self._lock:
            self.empty_content_responses += 1
            self._add_event_locked("empty_json_content")

    def record_truncated(self) -> None:
        with self._lock:
            self.truncated_responses += 1
            self._add_event_locked("truncated")

    def add_usage(self, record: Mapping[str, int] | None) -> None:
        with self._lock:
            if record is None:
                self.missing_usage_responses += 1
                return
            self.prompt_tokens += int(record.get("prompt_tokens", 0))
            self.completion_tokens += int(record.get("completion_tokens", 0))
            self.total_tokens += int(record.get("total_tokens", 0))
            self.prompt_cache_hit_tokens += int(
                record.get("prompt_cache_hit_tokens", 0)
            )
            self.prompt_cache_miss_tokens += int(
                record.get("prompt_cache_miss_tokens", 0)
            )

    def set_stopped(self, reason: str, detail: str | None = None) -> None:
        with self._lock:
            if self.stopped_reason is None:
                self.stopped_reason = reason
                self.stop_detail = detail

    def _estimated_cost_locked(self) -> float | None:
        if self.missing_usage_responses > 0:
            return None
        if self.requests > 0 and self.successful_requests == 0:
            return None
        cost = estimate_cost_cny(
            self.pricing,
            prompt_cache_hit_tokens=self.prompt_cache_hit_tokens,
            prompt_cache_miss_tokens=self.prompt_cache_miss_tokens,
            completion_tokens=self.completion_tokens,
        )
        return None if cost is None else round(cost, 8)

    def _usage_status_locked(self) -> str:
        if self.requests > 0 and self.successful_requests == 0:
            return "unknown"
        if self.missing_usage_responses == 0:
            return "known"
        if self.successful_requests > 0 and self.missing_usage_responses >= self.successful_requests:
            return "unknown"
        return "partial"

    def current_budget_state(
        self,
        *,
        max_total_tokens: int | None,
        max_estimated_cost_cny: float | None,
    ) -> tuple[bool, str | None]:
        """Check budgets from a consistent snapshot; returns (hit, detail)."""

        with self._lock:
            if max_total_tokens is not None and self.total_tokens >= max_total_tokens:
                return True, "max_total_tokens"
            if max_total_tokens is not None and self.missing_usage_responses > 0:
                return True, "usage_unknown"
            if max_estimated_cost_cny is not None:
                cost = self._estimated_cost_locked()
                if cost is None:
                    return True, "cost_unknown"
                if cost >= max_estimated_cost_cny:
                    return True, "max_estimated_cost_cny"
        return False, None

    @property
    def estimated_cost_cny(self) -> float | None:
        with self._lock:
            return self._estimated_cost_locked()

    @property
    def usage_status(self) -> str:
        with self._lock:
            return self._usage_status_locked()

    def snapshot(self) -> dict[str, Any]:
        """Serialize the public api_usage.json shape (never secrets)."""

        with self._lock:
            cost = self._estimated_cost_locked()
            status = self._usage_status_locked()
            data = {
                "version": 1,
                "backend": self.backend,
                "model": self.model,
                "prompt_version": self.prompt_version,
                "requests": self.requests,
                "successful_requests": self.successful_requests,
                "failed_requests": self.failed_requests,
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "total_tokens": self.total_tokens,
                "prompt_cache_hit_tokens": self.prompt_cache_hit_tokens,
                "prompt_cache_miss_tokens": self.prompt_cache_miss_tokens,
                "estimated_cost_cny": cost,
                "pricing_source": self.pricing.pricing_source
                or "user_config_or_unknown",
                "stopped_reason": self.stopped_reason,
                "usage_status": status,
                "missing_usage_responses": self.missing_usage_responses,
                "retries": self.retries,
                "json_mode_fallbacks": self.json_mode_fallbacks,
                "empty_content_responses": self.empty_content_responses,
                "truncated_responses": self.truncated_responses,
                "events": list(self.events),
                "stop_detail": self.stop_detail,
                "estimated_cost_currency": self.pricing.currency,
                "pricing_note": self.pricing.pricing_note,
                "pricing_configured": self.pricing.completely_configured(),
            }
        return data


def compute_backoff_delay(
    attempt: int,
    *,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    jitter_ratio: float = 0.2,
    rng: random.Random | None = None,
) -> float:
    """Bounded exponential backoff with limited jitter.

    ``attempt`` is 1-based: attempt 1 starts at base_delay, attempt 2 doubles it
    and so on, capped at max_delay.  Jitter is +/- jitter_ratio of that value
    and the final result stays within [0, max_delay].
    """

    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise ValueError("attempt must be a positive integer")
    if base_delay < 0 or max_delay < 0 or jitter_ratio < 0:
        raise ValueError("delay settings must be non-negative")
    generator = rng if rng is not None else random
    exponential = min(base_delay * (2 ** (attempt - 1)), max_delay)
    jitter = (generator.random() * 2.0 - 1.0) * jitter_ratio
    delay = exponential * (1.0 + jitter)
    return max(0.0, min(delay, max_delay))


def _coerce_item(value: Any) -> TranslationItem:
    if isinstance(value, Mapping):
        try:
            value = TranslationItem(
                **{
                    key: value[key]
                    for key in TranslationItem.__dataclass_fields__
                    if key in value
                }
            )
        except (TypeError, ValueError) as exc:
            raise TranslationInputError(
                f"invalid translation item mapping: {exc}"
            ) from exc
    if not isinstance(value, TranslationItem):
        raise TranslationInputError("translate_batch() expects TranslationItem values")
    if not isinstance(value.source_text, str) or not value.source_text.strip():
        raise TranslationInputError(
            "DeepSeek cannot translate an empty or whitespace-only source_text"
        )
    if not isinstance(value.source_type, str) or value.source_type != "string":
        raise TranslationInputError(
            f"source_type must be 'string', got {value.source_type!r}"
        )
    if not isinstance(value.target_language, str) or not value.target_language.strip():
        raise TranslationInputError("target_language must be a non-empty string")
    return value


def _context_mapping(value: Any) -> dict[str, Any]:
    """Return a JSON-safe context object; missing/None/non-mapping becomes {}."""

    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items()}
    return {}


def build_user_payload(
    items: Sequence[TranslationItem],
    *,
    existing_translations: Mapping[str, Any] | None = None,
    glossary: Mapping[str, Any] | None = None,
    vanilla_reference: Mapping[str, Any] | None = None,
    batch_context: Mapping[str, Any] | None = None,
    force_translate: bool = False,
) -> dict[str, Any]:
    """Build the stable JSON input object for one batch.

    Optional context fields are always present: omitted or invalid/None values
    become ``{}`` and ``force_translate`` becomes ``false``.  First-version
    callers intentionally pass empty objects for ``vanilla_reference`` and
    ``batch_context``; their schema is reserved for later versions.
    """

    targets = sorted({item.target_language for item in items})
    sources = sorted({item.source_language for item in items})
    return {
        "target_language": targets[0] if len(targets) == 1 else "mixed",
        "source_language": sources[0] if len(sources) == 1 else "mixed",
        "force_translate": force_translate is True,
        "existing_translations": _context_mapping(existing_translations),
        "glossary": _context_mapping(glossary),
        "vanilla_reference": _context_mapping(vanilla_reference),
        "batch_context": _context_mapping(batch_context),
        "items": [
            {
                "index": index,
                "key": item.key,
                "source_text": item.source_text,
                "context": item.context,
            }
            for index, item in enumerate(items)
        ],
    }


def build_chat_messages(
    items: Sequence[TranslationItem],
    *,
    existing_translations: Mapping[str, Any] | None = None,
    glossary: Mapping[str, Any] | None = None,
    vanilla_reference: Mapping[str, Any] | None = None,
    batch_context: Mapping[str, Any] | None = None,
    force_translate: bool = False,
) -> list[dict[str, str]]:
    """Return system + user messages with JSON instructions and a full example."""

    user_payload = build_user_payload(
        items,
        existing_translations=existing_translations,
        glossary=glossary,
        vanilla_reference=vanilla_reference,
        batch_context=batch_context,
        force_translate=force_translate,
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            # Pure JSON input is easiest for both models and programmatic
            # checks to consume; all instructions live in the system prompt.
            "content": json.dumps(user_payload, ensure_ascii=False, indent=2),
        },
    ]


def build_request_body(
    *,
    model: str,
    messages: Sequence[Mapping[str, str]],
    temperature: float,
    max_tokens: int,
    json_mode: bool = True,
) -> dict[str, Any]:
    """Build the chat-completions request body (response_format when enabled)."""

    body: dict[str, Any] = {
        "model": model,
        "messages": [dict(message) for message in messages],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    return body


def clean_markdown_json(text: str) -> str:
    """Strip one surrounding ```/```json fence in degraded (non-JSON-Output) mode."""

    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if not lines or not lines[0].strip().startswith("```"):
        return stripped
    lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _reject_constant(token: str) -> None:
    raise ValueError(f"invalid JSON constant: {token}")


def _as_non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def extract_usage(raw: Any) -> dict[str, int] | None:
    """Extract the documented DeepSeek usage fields; return None if absent.

    Missing optional cache breakdown fields are derived conservatively from the
    prompt total; a response without any usable token count is ``None`` so the
    caller records usage as unknown instead of inventing numbers.
    """

    if not isinstance(raw, Mapping):
        return None
    prompt = _as_non_negative_int(raw.get("prompt_tokens"))
    completion = _as_non_negative_int(raw.get("completion_tokens"))
    total = _as_non_negative_int(raw.get("total_tokens"))
    # Partial token counts cannot support an honest estimate: both prompt and
    # completion counts are required; total may be derived from them.
    if prompt is None or completion is None:
        return None
    prompt_value = prompt
    completion_value = completion
    total_value = total if total is not None else prompt_value + completion_value
    hit = _as_non_negative_int(raw.get("prompt_cache_hit_tokens"))
    miss = _as_non_negative_int(raw.get("prompt_cache_miss_tokens"))
    if hit is None:
        details = raw.get("prompt_tokens_details")
        if isinstance(details, Mapping):
            cached = _as_non_negative_int(details.get("cached_tokens"))
            if cached is not None:
                hit = cached
    if hit is None:
        hit = 0
    if miss is None:
        miss = max(prompt_value - hit, 0)
    return {
        "prompt_tokens": prompt_value,
        "completion_tokens": completion_value,
        "total_tokens": total_value,
        "prompt_cache_hit_tokens": hit,
        "prompt_cache_miss_tokens": miss,
    }


def _request_id_from(response: httpx.Response, data: Any = None) -> str | None:
    for name in (
        "x-request-id",
        "x-ds-request-id",
        "x-ds-trace-id",
        "request-id",
        "x-requestid",
    ):
        value = response.headers.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()[:200]
    if isinstance(data, Mapping):
        for field_name in ("request_id", "id"):
            value = data.get(field_name)
            if isinstance(value, str) and value.strip():
                return value.strip()[:200]
    return None


def _extract_error_message(
    response: httpx.Response, *, redact: str | None = None
) -> str:
    """Return a bounded error message without raw headers or full responses."""

    def clean(value: str) -> str:
        text = value
        if redact:
            text = text.replace(redact, "[REDACTED]")
        return _safe_message(text)

    try:
        payload = response.json()
    except (ValueError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, Mapping):
        error = payload.get("error")
        if isinstance(error, Mapping):
            for key in ("message", "msg", "detail"):
                value = error.get(key)
                if isinstance(value, str) and value.strip():
                    return clean(value)
        elif isinstance(error, str) and error.strip():
            return clean(error)
        for key in ("message", "msg", "detail"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return clean(value)
    try:
        text = response.text
    except Exception:
        text = ""
    return clean(text) or f"HTTP {response.status_code}"


def _is_json_mode_rejection(message: str) -> bool:
    lowered = message.lower()
    if any(
        token in lowered
        for token in (
            "response_format",
            "response format",
            "json_object",
            "json output",
            "json_output",
            "json mode",
            "json 模式",
            "json模式",
        )
    ):
        return True
    # Also recognise other explicit "JSON output is unsupported/unavailable"
    # wording without mistaking a generic "invalid JSON body" for a fallback.
    return "json" in lowered and any(
        token in lowered
        for token in (
            "output",
            "mode",
            "模式",
            "输出",
            "not supported",
            "unsupported",
            "unavailable",
            "not available",
            "不支持",
        )
    )


def _http_error_code(status: int, message: str) -> str:
    if status == 400:
        lowered = message.lower()
        if any(
            token in lowered
            for token in (
                "temperature",
                "max_tokens",
                "max tokens",
                "parameter",
                "invalid value",
                "unsupported model",
                "model not found",
            )
        ):
            return "invalid_parameters"
        return "invalid_request"
    return {
        401: "authentication_failed",
        403: "authentication_failed",
        402: "insufficient_balance",
        408: "timeout",
        409: "conflict",
        413: "payload_too_large",
        422: "invalid_parameters",
        429: "rate_limited",
        500: "server_error",
        502: "server_error",
        503: "server_error",
        504: "server_error",
    }.get(status, "server_error" if status >= 500 else "http_error")


def _error_for_status(status: int, message: str) -> DeepSeekError:
    code = _http_error_code(status, message)
    text = message
    if status == 413:
        text = (
            message
            + "; payload too large: reduce batch_size or shorten the source text length"
        )
    elif status == 422:
        text = (
            message
            + "; check request parameters such as model, temperature, max_tokens and batch_size"
        )
    elif status in (401, 403):
        text = message + "; authentication failed: check the API key and account permissions"
    elif status == 402:
        text = message + "; insufficient balance: check the DeepSeek account balance"
    elif status == 429:
        text = message + "; rate limit exceeded"
    elif status in RETRYABLE_HTTP_STATUSES and status != 408:
        text = message + "; server returned a retryable error"
    return DeepSeekError(
        code, text, http_status=status, retryable=status in RETRYABLE_HTTP_STATUSES
    )


def _batch_error(
    error: DeepSeekError,
    *,
    retry_count: int,
    http_status: int | None,
    request_id: str | None,
    events: Sequence[str],
    model: str,
    batch_size: int,
) -> BatchOutcome:
    error.retry_count = retry_count
    error.http_status = http_status
    error.request_id = request_id
    error.model = model
    error.batch_size = batch_size
    return BatchOutcome(
        outcomes={},
        retry_count=retry_count,
        http_status=http_status,
        request_id=request_id,
        error=error,
        events=list(dict.fromkeys(events)),
        model=model,
        batch_size=batch_size,
    )


def _outcomes_from_payload(
    payload: Any, items: Sequence[TranslationItem]
) -> tuple[dict[int, ItemOutcome] | None, DeepSeekError | None]:
    """Validate translations structure/indexes and isolate partial/missing items."""

    if not isinstance(payload, Mapping):
        return None, DeepSeekError(
            "invalid_response_structure", "response JSON must be an object"
        )
    translations = payload.get("translations")
    if not isinstance(translations, list):
        return None, DeepSeekError(
            "invalid_response_structure",
            "response JSON must contain a 'translations' array",
        )
    count = len(items)
    seen: dict[int, str | None] = {}
    for position, entry in enumerate(translations):
        if not isinstance(entry, Mapping):
            return None, DeepSeekError(
                "invalid_response_structure",
                f"translations[{position}] must be a JSON object",
            )
        if "index" not in entry or "translated_text" not in entry:
            return None, DeepSeekError(
                "invalid_response_structure",
                f"translations[{position}] must contain 'index' and 'translated_text'",
            )
        index = entry.get("index")
        if isinstance(index, bool) or not isinstance(index, int):
            return None, DeepSeekError(
                "invalid_response_structure",
                f"translations[{position}].index must be an integer",
            )
        if index < 0 or index >= count:
            return None, DeepSeekError(
                "index_out_of_range",
                f"translations[{position}].index {index} is outside 0..{count - 1}",
            )
        if index in seen:
            return None, DeepSeekError(
                "duplicate_index",
                f"translations contains duplicate index {index}",
            )
        # The contract example includes a key.  It is optional for minimum
        # index-based protocol compatibility, but when present it must match
        # the requested item so an index/key swap cannot silently mis-assign a
        # translation.
        key_value = entry.get("key")
        if key_value is not None:
            if not isinstance(key_value, str):
                return None, DeepSeekError(
                    "invalid_response_structure",
                    f"translations[{position}].key must be a string when present",
                )
            if key_value != items[index].key:
                return None, DeepSeekError(
                    "response_key_mismatch",
                    f"translations[{position}].key {key_value!r} does not match "
                    f"requested key {items[index].key!r} at index {index}",
                )
        text = entry.get("translated_text")
        # JSON null is the documented defensive response for a non-string
        # input value.  It is accepted as an item-level invalid result rather
        # than failing the whole batch; non-null non-string values remain
        # structural errors.
        if text is not None and not isinstance(text, str):
            return None, DeepSeekError(
                "invalid_response_structure",
                f"translations[{position}].translated_text must be a string",
            )
        seen[index] = text

    outcomes: dict[int, ItemOutcome] = {}
    for index, item in enumerate(items):
        if index not in seen:
            outcomes[index] = ItemOutcome(
                index=index,
                translated_text=None,
                error_code="missing_translation_result",
                message=f"response omitted index {index} (key: {item.key})",
            )
            continue
        text = seen[index]
        if text is None:
            outcomes[index] = ItemOutcome(
                index=index,
                translated_text=None,
                error_code="invalid_response_structure",
                message=(
                    f"translated_text for index {index} is null; "
                    "non-string values cannot be translated"
                ),
            )
        elif not text.strip():
            outcomes[index] = ItemOutcome(
                index=index,
                translated_text=text,
                error_code="empty_translation",
                message=f"translated_text for index {index} is empty or only whitespace",
            )
        else:
            outcomes[index] = ItemOutcome(index=index, translated_text=text)
    return outcomes, None


class DeepSeekClient:
    """Synchronous batched DeepSeek client with bounded retries and usage stats."""

    def __init__(
        self,
        *,
        api_key: str,
        config: ApiConfig | None = None,
        prompt_version: str = DEEPSEEK_PROMPT_VERSION,
        model: str | None = None,
        base_url: str | None = None,
        timeout_seconds: float | None = None,
        max_retries: int | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        request_interval_seconds: float | None = None,
        transport: httpx.BaseTransport | None = None,
        http_client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        rng: random.Random | None = None,
        json_mode: bool = True,
    ) -> None:
        overrides = {
            "model": model,
            "base_url": base_url,
            "timeout_seconds": timeout_seconds,
            "max_retries": max_retries,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "request_interval_seconds": request_interval_seconds,
        }
        self.config = apply_api_overrides(config or ApiConfig(), overrides)
        # Keep the key in a private, non-serializable attribute only.
        self._api_key = api_key.strip() if isinstance(api_key, str) else ""
        self.model = self.config.model
        self.base_url = self.config.base_url
        self.prompt_version = prompt_version
        self.pricing = self.config.pricing
        self.max_retries = self.config.max_retries
        self.temperature = self.config.temperature
        self.max_tokens = self.config.max_tokens
        self.timeout_seconds = self.config.timeout_seconds
        self.request_interval_seconds = self.config.request_interval_seconds
        self.max_total_tokens = self.config.max_total_tokens
        self.max_estimated_cost_cny = self.config.max_estimated_cost_cny
        self._json_mode_enabled = bool(json_mode)
        self._state_lock = threading.Lock()
        self._throttle_lock = threading.Lock()
        self._rng_lock = threading.Lock()
        self._last_request_monotonic: float | None = None
        self._sleep_fn = sleep_fn
        self._rng = rng if rng is not None else random.Random()
        self._owns_http = http_client is None
        if http_client is not None:
            self._http = http_client
        else:
            client_kwargs: dict[str, Any] = {
                "timeout": httpx.Timeout(self.timeout_seconds),
            }
            if transport is not None:
                client_kwargs["transport"] = transport
            self._http = httpx.Client(**client_kwargs)
        endpoint = self.base_url.rstrip("/")
        if not endpoint.lower().endswith("/chat/completions"):
            endpoint += "/chat/completions"
        self.endpoint_url = endpoint
        self.usage = ApiUsage(
            model=self.model,
            prompt_version=self.prompt_version,
            pricing=self.pricing,
        )

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def close(self) -> None:
        if self._owns_http:
            try:
                self._http.close()
            except Exception:
                pass

    def __enter__(self) -> "DeepSeekClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _sleep(self, delay: float) -> None:
        """Sleep through the injected function, or the current time.sleep."""

        (self._sleep_fn or time.sleep)(delay)

    def _sleep_before_attempt(self) -> None:
        if self.request_interval_seconds <= 0:
            return
        with self._throttle_lock:
            now = time.monotonic()
            wait = 0.0
            if self._last_request_monotonic is not None:
                wait = (
                    self._last_request_monotonic
                    + self.request_interval_seconds
                    - now
                )
            if wait > 0:
                self._sleep(wait)
            self._last_request_monotonic = time.monotonic()

    def _next_backoff(self, attempt: int) -> float:
        with self._rng_lock:
            return compute_backoff_delay(attempt, rng=self._rng)

    def _budget_stop_outcome(
        self,
        *,
        retry_count: int,
        http_status: int | None,
        request_id: str | None,
        events: Sequence[str],
        batch_size: int,
        phase: str,
    ) -> BatchOutcome | None:
        """Return a budget failure outcome when another attempt must not run."""

        if self.max_total_tokens is None and self.max_estimated_cost_cny is None:
            return None
        hit, detail = self.usage.current_budget_state(
            max_total_tokens=self.max_total_tokens,
            max_estimated_cost_cny=self.max_estimated_cost_cny,
        )
        if not hit:
            return None
        self.usage.set_stopped("budget_exceeded", detail)
        return _batch_error(
            DeepSeekError(
                "budget_exceeded",
                f"budget_exceeded: {phase} skipped ({detail})",
            ),
            retry_count=retry_count,
            http_status=http_status,
            request_id=request_id,
            events=events,
            model=self.model,
            batch_size=batch_size,
        )

    def translate_batch(
        self,
        items: Sequence[TranslationItem],
        *,
        existing_translations: Mapping[str, Any] | None = None,
        glossary: Mapping[str, Any] | None = None,
        vanilla_reference: Mapping[str, Any] | None = None,
        batch_context: Mapping[str, Any] | None = None,
        force_translate: bool = False,
    ) -> BatchOutcome:
        """Send one batch and return per-index outcomes or a classified batch error."""

        normalized = [_coerce_item(item) for item in items]
        if not normalized:
            return BatchOutcome(model=self.model, batch_size=0)
        if not self._api_key:
            raise ApiKeyMissingError(["DEEPSEEK_API_KEY"])
        batch_size = len(normalized)
        messages = build_chat_messages(
            normalized,
            existing_translations=existing_translations,
            glossary=glossary,
            vanilla_reference=vanilla_reference,
            batch_context=batch_context,
            force_translate=force_translate,
        )
        current_max_tokens = self.max_tokens
        retry_count = 0
        semantic_retries = 0
        last_http_status: int | None = None
        last_request_id: str | None = None
        events: list[str] = []

        while True:
            # Budgets are enforced again at every attempt boundary, including
            # semantic (empty/truncated) and transport retries.
            blocked = self._budget_stop_outcome(
                retry_count=retry_count,
                http_status=last_http_status,
                request_id=last_request_id,
                events=events,
                batch_size=batch_size,
                phase="next attempt",
            )
            if blocked is not None:
                return blocked
            with self._state_lock:
                use_json_mode = self._json_mode_enabled
            body = build_request_body(
                model=self.model,
                messages=messages,
                temperature=self.temperature,
                max_tokens=current_max_tokens,
                json_mode=use_json_mode,
            )
            self._sleep_before_attempt()
            self.usage.request_started()
            try:
                response = self._http.post(
                    self.endpoint_url, headers=self.headers, json=body
                )
            except httpx.TimeoutException as exc:
                self.usage.request_failed()
                error = DeepSeekError(
                    "timeout",
                    f"request timed out: {type(exc).__name__}",
                    retryable=True,
                )
                blocked = self._budget_stop_outcome(
                    retry_count=retry_count,
                    http_status=last_http_status,
                    request_id=last_request_id,
                    events=events,
                    batch_size=batch_size,
                    phase="timeout retry",
                )
                if blocked is not None:
                    return blocked
                if retry_count < self.max_retries:
                    retry_count += 1
                    self.usage.record_retry()
                    self._sleep(self._next_backoff(retry_count))
                    continue
                return _batch_error(
                    error,
                    retry_count=retry_count,
                    http_status=last_http_status,
                    request_id=last_request_id,
                    events=events,
                    model=self.model,
                    batch_size=batch_size,
                )
            except (httpx.TransportError, OSError) as exc:
                self.usage.request_failed()
                code = "connection_error" if isinstance(exc, httpx.ConnectError) else "network_error"
                error = DeepSeekError(
                    code,
                    f"network error: {type(exc).__name__}",
                    retryable=True,
                )
                blocked = self._budget_stop_outcome(
                    retry_count=retry_count,
                    http_status=last_http_status,
                    request_id=last_request_id,
                    events=events,
                    batch_size=batch_size,
                    phase="network retry",
                )
                if blocked is not None:
                    return blocked
                if retry_count < self.max_retries:
                    retry_count += 1
                    self.usage.record_retry()
                    self._sleep(self._next_backoff(retry_count))
                    continue
                return _batch_error(
                    error,
                    retry_count=retry_count,
                    http_status=last_http_status,
                    request_id=last_request_id,
                    events=events,
                    model=self.model,
                    batch_size=batch_size,
                )

            status = response.status_code
            last_http_status = status
            request_id = _request_id_from(response)
            if request_id is not None:
                last_request_id = request_id

            if status < 200 or status >= 300:
                self.usage.request_failed()
                message = _extract_error_message(response, redact=self._api_key)
                if status == 400 and use_json_mode and _is_json_mode_rejection(message):
                    blocked = self._budget_stop_outcome(
                        retry_count=retry_count,
                        http_status=status,
                        request_id=last_request_id,
                        events=events,
                        batch_size=batch_size,
                        phase="json-mode fallback",
                    )
                    if blocked is not None:
                        return blocked
                    with self._state_lock:
                        self._json_mode_enabled = False
                    self.usage.record_json_fallback()
                    if "json_mode_unavailable" not in events:
                        events.append("json_mode_unavailable")
                    retry_count += 1
                    self.usage.record_retry()
                    # Do not repeat the identical request; send the same batch
                    # again without response_format (even if max_retries is 0).
                    continue
                if status in RETRYABLE_HTTP_STATUSES and retry_count < self.max_retries:
                    blocked = self._budget_stop_outcome(
                        retry_count=retry_count,
                        http_status=status,
                        request_id=last_request_id,
                        events=events,
                        batch_size=batch_size,
                        phase="HTTP retry",
                    )
                    if blocked is not None:
                        return blocked
                    retry_count += 1
                    self.usage.record_retry()
                    self._sleep(self._next_backoff(retry_count))
                    continue
                error = _error_for_status(status, message)
                return _batch_error(
                    error,
                    retry_count=retry_count,
                    http_status=status,
                    request_id=last_request_id,
                    events=events,
                    model=self.model,
                    batch_size=batch_size,
                )

            # Successful HTTP status (2xx).
            self.usage.request_succeeded()
            try:
                data = response.json()
            except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
                self.usage.add_usage(None)
                return _batch_error(
                    DeepSeekError(
                        "invalid_json_response",
                        "API response body is not valid JSON",
                    ),
                    retry_count=retry_count,
                    http_status=status,
                    request_id=last_request_id,
                    events=events,
                    model=self.model,
                    batch_size=batch_size,
                )
            if isinstance(data, Mapping):
                self.usage.add_usage(extract_usage(data.get("usage")))
                body_request_id = _request_id_from(response, data)
                if body_request_id is not None:
                    last_request_id = body_request_id
            else:
                self.usage.add_usage(None)

            if not isinstance(data, Mapping):
                return _batch_error(
                    DeepSeekError(
                        "invalid_response_structure",
                        "API response JSON must be an object",
                    ),
                    retry_count=retry_count,
                    http_status=status,
                    request_id=last_request_id,
                    events=events,
                    model=self.model,
                    batch_size=batch_size,
                )
            choices = data.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
                return _batch_error(
                    DeepSeekError(
                        "invalid_response_structure",
                        "API response is missing choices[0]",
                    ),
                    retry_count=retry_count,
                    http_status=status,
                    request_id=last_request_id,
                    events=events,
                    model=self.model,
                    batch_size=batch_size,
                )
            choice = choices[0]
            finish_reason = choice.get("finish_reason")
            message = choice.get("message")
            content = message.get("content") if isinstance(message, Mapping) else None

            if finish_reason == "length":
                self.usage.record_truncated()
                if "truncated" not in events:
                    events.append("truncated")
                if semantic_retries < 1 and retry_count < self.max_retries:
                    blocked = self._budget_stop_outcome(
                        retry_count=retry_count,
                        http_status=status,
                        request_id=last_request_id,
                        events=events,
                        batch_size=batch_size,
                        phase="truncated retry",
                    )
                    if blocked is not None:
                        return blocked
                    semantic_retries += 1
                    retry_count += 1
                    self.usage.record_retry()
                    current_max_tokens = max(current_max_tokens + 1, current_max_tokens * 2)
                    continue
                return _batch_error(
                    DeepSeekError(
                        "truncated",
                        "response was truncated (finish_reason=length); increase max_tokens or reduce batch_size",
                    ),
                    retry_count=retry_count,
                    http_status=status,
                    request_id=last_request_id,
                    events=events,
                    model=self.model,
                    batch_size=batch_size,
                )

            if not isinstance(content, str) or not content.strip():
                self.usage.record_empty_content()
                if "empty_json_content" not in events:
                    events.append("empty_json_content")
                if semantic_retries < 1 and retry_count < self.max_retries:
                    blocked = self._budget_stop_outcome(
                        retry_count=retry_count,
                        http_status=status,
                        request_id=last_request_id,
                        events=events,
                        batch_size=batch_size,
                        phase="empty-content retry",
                    )
                    if blocked is not None:
                        return blocked
                    semantic_retries += 1
                    retry_count += 1
                    self.usage.record_retry()
                    continue
                return _batch_error(
                    DeepSeekError(
                        "empty_json_content",
                        "model response content was empty or whitespace-only",
                    ),
                    retry_count=retry_count,
                    http_status=status,
                    request_id=last_request_id,
                    events=events,
                    model=self.model,
                    batch_size=batch_size,
                )

            cleaned = content.strip()
            if not use_json_mode:
                cleaned = clean_markdown_json(cleaned)
            try:
                parsed = json.loads(cleaned, parse_constant=_reject_constant)
            except (json.JSONDecodeError, ValueError, RecursionError) as exc:
                return _batch_error(
                    DeepSeekError(
                        "invalid_json_response",
                        f"model response is not valid JSON: {_safe_message(exc, limit=240)}",
                    ),
                    retry_count=retry_count,
                    http_status=status,
                    request_id=last_request_id,
                    events=events,
                    model=self.model,
                    batch_size=batch_size,
                )

            outcomes, structure_error = _outcomes_from_payload(parsed, normalized)
            if structure_error is not None or outcomes is None:
                return _batch_error(
                    structure_error
                    or DeepSeekError(
                        "invalid_response_structure", "invalid translations structure"
                    ),
                    retry_count=retry_count,
                    http_status=status,
                    request_id=last_request_id,
                    events=events,
                    model=self.model,
                    batch_size=batch_size,
                )
            return BatchOutcome(
                outcomes=outcomes,
                retry_count=retry_count,
                http_status=status,
                request_id=last_request_id,
                error=None,
                events=list(dict.fromkeys(events)),
                model=self.model,
                batch_size=batch_size,
            )


class DeepSeekTranslator:
    """TranslationBackend adapter around :class:`DeepSeekClient`.

    ``translate_batch`` is the primary interface; ``translate`` exists so the
    stage-2 backend protocol remains usable for single-item callers.
    """

    supports_batching = True
    backend_name = "deepseek"

    def __init__(
        self,
        *,
        api_key: str,
        config: ApiConfig | None = None,
        client: DeepSeekClient | None = None,
        prompt_version: str = DEEPSEEK_PROMPT_VERSION,
        **client_kwargs: Any,
    ) -> None:
        if client is not None:
            self.client = client
        else:
            self.client = DeepSeekClient(
                api_key=api_key,
                config=config,
                prompt_version=prompt_version,
                **client_kwargs,
            )
        self.model_name = self.client.model
        self.prompt_version = self.client.prompt_version
        self.pricing = self.client.pricing
        self.usage = self.client.usage

    def translate_batch(
        self,
        items: Sequence[TranslationItem],
        *,
        existing_translations: Mapping[str, Any] | None = None,
        glossary: Mapping[str, Any] | None = None,
        vanilla_reference: Mapping[str, Any] | None = None,
        batch_context: Mapping[str, Any] | None = None,
        force_translate: bool = False,
    ) -> BatchOutcome:
        return self.client.translate_batch(
            items,
            existing_translations=existing_translations,
            glossary=glossary,
            vanilla_reference=vanilla_reference,
            batch_context=batch_context,
            force_translate=force_translate,
        )

    def translate(
        self,
        item: TranslationItem,
        *,
        existing_translations: Mapping[str, Any] | None = None,
        glossary: Mapping[str, Any] | None = None,
        vanilla_reference: Mapping[str, Any] | None = None,
        batch_context: Mapping[str, Any] | None = None,
        force_translate: bool = False,
    ) -> TranslationResult:
        outcome = self.translate_batch(
            [item],
            existing_translations=existing_translations,
            glossary=glossary,
            vanilla_reference=vanilla_reference,
            batch_context=batch_context,
            force_translate=force_translate,
        )
        if outcome.error is not None:
            raise outcome.error
        local = outcome.outcomes.get(0)
        if local is None:
            raise DeepSeekError(
                "missing_translation_result", "batch response omitted index 0"
            )
        if local.error_code is not None:
            raise DeepSeekError(
                local.error_code, local.message or local.error_code
            )
        if not isinstance(local.translated_text, str):
            raise DeepSeekError(
                "invalid_response_structure", "missing translated text"
            )
        return TranslationResult(
            translated_text=local.translated_text,
            model_name=self.model_name,
            prompt_version=self.prompt_version,
        )

    def usage_snapshot(self) -> dict[str, Any]:
        return self.usage.snapshot()

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "DeepSeekTranslator":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


# Friendly alias for callers that use the word "backend".
DeepSeekBackend = DeepSeekTranslator


__all__ = [
    "ApiUsage",
    "BatchOutcome",
    "DeepSeekBackend",
    "DeepSeekClient",
    "DeepSeekError",
    "DeepSeekTranslator",
    "ItemOutcome",
    "RETRYABLE_HTTP_STATUSES",
    "SYSTEM_PROMPT",
    "build_chat_messages",
    "build_request_body",
    "build_user_payload",
    "clean_markdown_json",
    "compute_backoff_delay",
    "extract_usage",
]
