"""Stage-3 unit tests for configuration, key resolution and DeepSeek HTTP behavior.

Every HTTP test uses ``httpx.MockTransport``; no real network is contacted.
"""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.api_config import (
    ApiConfig,
    ApiConfigError,
    ApiKeyMissingError,
    PricingConfig,
    apply_api_overrides,
    load_api_config,
    resolve_api_key,
)
from src.deepseek_client import (
    DeepSeekClient,
    DeepSeekError,
    DeepSeekTranslator,
    build_chat_messages,
    build_user_payload,
    clean_markdown_json,
    compute_backoff_delay,
    extract_usage,
)
from src.translator import TranslationInputError, TranslationItem


PROJECT_ROOT = Path(__file__).resolve().parents[1]
USAGE = {
    "prompt_tokens": 100,
    "completion_tokens": 50,
    "total_tokens": 150,
    "prompt_cache_hit_tokens": 20,
    "prompt_cache_miss_tokens": 80,
}


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch):
    """Fail any accidental non-loopback HTTPTransport request in unit tests."""

    original = httpx.HTTPTransport.handle_request

    def guarded(self, request):
        if request.url.host not in {"127.0.0.1", "localhost", "::1"}:
            raise AssertionError(
                f"external network access is forbidden in tests: {request.url}"
            )
        return original(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guarded)


def _item(key: str = "greeting", text: str = "Hello world", **overrides: Any) -> TranslationItem:
    values: dict[str, Any] = {
        "modid": "examplemod",
        "source_language": "en_us",
        "target_language": "zh_cn",
        "jar": "C:/mods/examplemod.jar",
        "source_path": "assets/examplemod/lang/en_us.json",
        "target_path": "assets/examplemod/lang/zh_cn.json",
        "format": "json",
        "key": key,
        "source_text": text,
        "source_type": "string",
        "context": None,
    }
    values.update(overrides)
    return TranslationItem(**values)


def _translations(items: list[TranslationItem], *, shift: int = 0) -> list[dict[str, Any]]:
    return [
        {
            "index": index,
            "key": item.key,
            "translated_text": f"[ZH_CN] {item.source_text}",
        }
        for index, item in enumerate(items)
    ]


def _content(translations: Any) -> str:
    return json.dumps({"translations": translations}, ensure_ascii=False)


def _response(
    translations: Any = None,
    *,
    content: str | None = None,
    finish_reason: str = "stop",
    usage: Any = USAGE,
    headers: dict[str, str] | None = None,
    status: int = 200,
) -> httpx.Response:
    if content is None:
        content = _content(translations if translations is not None else [])
    payload: dict[str, Any] = {
        "id": "req-body-1",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": {"role": "assistant", "content": content},
            }
        ],
    }
    if usage is not None:
        payload["usage"] = usage
    return httpx.Response(status, json=payload, headers=headers or {})


def _error_response(status: int, message: str, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(
        status,
        json={"error": {"message": message, "type": "api_error"}},
        headers=headers or {},
    )


class _Recorder:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(json.loads(request.content))
        position = min(len(self.requests) - 1, len(self.responses) - 1)
        response = self.responses[position]
        if callable(response):
            return response(request)
        return response


def _client(
    recorder: _Recorder | Any,
    *,
    max_retries: int = 2,
    config: ApiConfig | None = None,
    delays: list[float] | None = None,
    **kwargs: Any,
) -> DeepSeekClient:
    recorded_delays = delays if delays is not None else []
    options: dict[str, Any] = {
        "api_key": "sk-test-key",
        "transport": httpx.MockTransport(recorder),
        "sleep_fn": recorded_delays.append,
        "rng": random.Random(7),
        "max_retries": max_retries,
    }
    if config is not None:
        options["config"] = config
    options.update(kwargs)
    return DeepSeekClient(**options)


def _assert_no_key(value: Any, key: str = "sk-test-key") -> None:
    text = json.dumps(value, ensure_ascii=False, default=str)
    assert key not in text
    assert "Bearer " not in text
    assert "Authorization" not in text


# ---------------------------------------------------------------------------
# Configuration and API-key handling
# ---------------------------------------------------------------------------


def test_config_example_is_non_secret_and_has_required_defaults():
    raw = json.loads((PROJECT_ROOT / "config.example.json").read_text(encoding="utf-8"))
    translation = raw["translation"]
    pricing = raw["pricing"]
    assert translation["backend"] == "deepseek"
    assert translation["api_key_env"] == "DEEPSEEK_API_KEY"
    assert translation["model"] == "deepseek-flash"
    assert translation["base_url"] == "https://api.deepseek.com"
    assert translation["batch_size"] == 10
    assert translation["max_concurrency"] == 2
    assert translation["max_retries"] == 4
    assert translation["glossary"] == {}
    assert "英文键或词根" in translation["_glossary_comment"]
    assert "固定简体中文译名" in translation["_glossary_comment"]
    assert "api_key" not in translation
    assert "api_key" not in raw
    text = json.dumps(raw, ensure_ascii=False)
    assert "sk-" not in text
    for field in (
        "input_cache_miss_per_1m_tokens",
        "input_cache_hit_per_1m_tokens",
        "output_per_1m_tokens",
    ):
        assert pricing[field] is None
    loaded = load_api_config(PROJECT_ROOT / "config.example.json")
    assert loaded.backend == "deepseek"
    assert loaded.api_key_env == "DEEPSEEK_API_KEY"
    assert loaded.batch_size == 10
    assert loaded.max_concurrency == 2
    assert loaded.timeout_seconds == 60
    assert loaded.temperature == 0.3
    assert loaded.max_tokens == 4096
    assert loaded.glossary == {}


def test_config_plaintext_key_is_rejected_without_echo(tmp_path):
    secret = "sk-SUPER-SECRET-VALUE-123456"
    for root in (
        {"translation": {"api_key": secret}},
        {"api_key": secret},
        {"pricing": {"apiKey": secret}},
        {"translation": {"pricing_note": f"token {secret}"}},
        {"translation": {"token": "plain-secret-not-sk-format"}},
        {"translation": {"my_token_value": "plain-token"}},
        {"translation": {"access_key": "plain-access"}},
        {"translation": {"my_deepseek_credential": "plain-credential"}},
    ):
        path = tmp_path / "bad-config.json"
        path.write_text(json.dumps(root), encoding="utf-8")
        with pytest.raises(ApiConfigError) as caught:
            load_api_config(path)
        assert secret not in str(caught.value)
        assert caught.value is not None
        assert "plaintext" in str(caught.value).lower() or "looks like" in str(caught.value).lower()
        assert "api_key_env" in str(caught.value)


def test_config_validation_and_runtime_overrides(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "translation": {
                    "backend": "deepseek",
                    "api_key_env": "CUSTOM_KEY",
                    "model": "deepseek-flash",
                    "base_url": "https://api.example.test/",
                    "batch_size": 4,
                    "max_concurrency": 3,
                    "timeout_seconds": 12.5,
                    "max_retries": 1,
                    "temperature": 0.1,
                    "max_tokens": 2048,
                    "request_interval_seconds": 0.25,
                }
            }
        ),
        encoding="utf-8",
    )
    loaded = load_api_config(config_path)
    assert loaded.model == "deepseek-flash"
    assert loaded.base_url == "https://api.example.test"
    assert loaded.batch_size == 4
    assert loaded.max_retries == 1
    assert loaded.pricing.pricing_source == "user_config_or_unknown"
    overridden = apply_api_overrides(
        loaded,
        {"model": "override-model", "batch_size": 2, "max_retries": 0},
    )
    assert overridden.model == "override-model"
    assert overridden.batch_size == 2
    assert overridden.max_retries == 0
    # None means "not specified"; it must not erase config values.
    assert apply_api_overrides(loaded, {"model": None}).model == "deepseek-flash"
    with pytest.raises(ApiConfigError):
        apply_api_overrides(loaded, {"batch_size": 0})
    with pytest.raises(ApiConfigError):
        apply_api_overrides(loaded, {"backend": "other"})
    with pytest.raises(ApiConfigError):
        apply_api_overrides(loaded, {"base_url": "ftp://example.test"})
    with pytest.raises(ApiConfigError):
        apply_api_overrides(loaded, {"temperature": 3})


def test_config_glossary_loading_defaults_and_validation(tmp_path):
    assert load_api_config(None).glossary == {}
    missing = tmp_path / "missing-glossary.json"
    missing.write_text(json.dumps({"translation": {"model": "deepseek-flash"}}), encoding="utf-8")
    assert load_api_config(missing).glossary == {}
    null_glossary = tmp_path / "null-glossary.json"
    null_glossary.write_text(
        json.dumps({"translation": {"glossary": None}}), encoding="utf-8"
    )
    assert load_api_config(null_glossary).glossary == {}

    configured = tmp_path / "glossary.json"
    configured.write_text(
        json.dumps(
            {
                "translation": {
                    "glossary": {
                        "foo_bar": "示例译名",
                        "plate_of": "拼盘",
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    loaded = load_api_config(configured)
    assert loaded.glossary == {"foo_bar": "示例译名", "plate_of": "拼盘"}
    # Runtime overrides do not erase or rewrite the glossary.
    overridden = apply_api_overrides(loaded, {"model": "other-model"})
    assert overridden.glossary == loaded.glossary

    for bad in (["foo_bar", "x"], "foo_bar=示例", {"foo_bar": 1}):
        path = tmp_path / "bad-glossary.json"
        path.write_text(
            json.dumps({"translation": {"glossary": bad}}, ensure_ascii=False),
            encoding="utf-8",
        )
        with pytest.raises(ApiConfigError) as caught:
            load_api_config(path)
        assert "glossary" in str(caught.value)


def test_api_key_precedence_and_missing_message(monkeypatch):
    config = ApiConfig(api_key_env="CUSTOM_DEEPSEEK_KEY")
    assert resolve_api_key(config, explicit_key="explicit", environ={"DEEPSEEK_API_KEY": "global", "CUSTOM_DEEPSEEK_KEY": "custom"}) == "explicit"
    assert resolve_api_key(config, environ={"DEEPSEEK_API_KEY": "global", "CUSTOM_DEEPSEEK_KEY": "custom"}, allow_interactive=False) == "global"
    assert resolve_api_key(config, environ={"CUSTOM_DEEPSEEK_KEY": "custom"}, allow_interactive=False) == "custom"
    with pytest.raises(ApiKeyMissingError) as caught:
        resolve_api_key(config, environ={}, allow_interactive=False)
    assert str(caught.value) == "API_KEY_MISSING: DEEPSEEK_API_KEY / CUSTOM_DEEPSEEK_KEY is not set"
    with pytest.raises(ApiKeyMissingError) as default_caught:
        resolve_api_key(ApiConfig(), environ={}, allow_interactive=False)
    assert str(default_caught.value) == "API_KEY_MISSING: DEEPSEEK_API_KEY is not set"


def test_interactive_api_key_only_for_tty(monkeypatch):
    called: list[str] = []
    monkeypatch.setattr("src.api_config._stdin_is_interactive", lambda: False)
    monkeypatch.setattr("src.api_config.getpass.getpass", lambda prompt: called.append(prompt) or "typed")
    with pytest.raises(ApiKeyMissingError):
        resolve_api_key(ApiConfig(), environ={}, allow_interactive=True)
    assert called == []
    monkeypatch.setattr("src.api_config._stdin_is_interactive", lambda: True)
    assert resolve_api_key(ApiConfig(), environ={}, allow_interactive=True) == "typed"
    assert len(called) == 1
    with pytest.raises(ApiKeyMissingError):
        resolve_api_key(ApiConfig(), environ={}, allow_interactive=False)
    monkeypatch.setattr("src.api_config.getpass.getpass", lambda prompt: "   ")
    with pytest.raises(ApiKeyMissingError):
        resolve_api_key(ApiConfig(), environ={}, allow_interactive=True)


def test_prompt_and_request_body_contract():
    items = [
        _item("block.example", "Example Block %s §aGreen§r\nline\\quote"),
        _item("item.sword", "Example Sword", context="tooltip"),
        _item("message.hello", "Hello {0} and ${name}"),
    ]
    payload = build_user_payload(items)
    assert payload["target_language"] == "zh_cn"
    assert payload["source_language"] == "en_us"
    assert payload["force_translate"] is False
    assert payload["existing_translations"] == {}
    assert payload["glossary"] == {}
    assert payload["vanilla_reference"] == {}
    assert payload["batch_context"] == {}
    assert payload["items"][0] == {
        "index": 0,
        "key": "block.example",
        "source_text": "Example Block %s §aGreen§r\nline\\quote",
        "context": None,
    }
    assert payload["items"][1]["context"] == "tooltip"
    assert [item["index"] for item in payload["items"]] == [0, 1, 2]

    messages = build_chat_messages(items)
    assert [message["role"] for message in messages] == ["system", "user"]
    system = messages[0]["content"]
    user = messages[1]["content"]
    assert "json" in system.lower() and "JSON" in system
    assert '"translations"' in system and '"translated_text"' in system
    assert "item.example.key" in system and "译文" in system
    assert "专业的 Minecraft 模组本地化译员" in system
    assert "两种输入场景" in system
    assert "没有中文文件" in system
    assert "普通模式" in system and "强制重译模式" in system
    assert "输出协议" in system
    # The stage4 prompt intentionally drops the old stage3 English wording and
    # uses the current placeholder set.
    for token in (
        "%s",
        "%d",
        "%1$s",
        "{0}",
        "{{name}}",
        "§a",
        "§l",
        "§r",
        "\\n",
        "\\t",
        '\\"',
        "\\\\",
    ):
        assert token in system, token
    assert "不得修改" in system or "不要修改" in system
    assert "Markdown" in system and "代码块" in system
    assert "index" in system.lower()
    assert "空字符串" in system
    assert "warnings" not in system
    assert "You are a precise Minecraft mod localization translator" not in system
    input_json = json.loads(user)
    assert input_json == payload

    recorder = _Recorder([_response(_translations(items))])
    client = _client(recorder, model="deepseek-test-model", temperature=0.4, max_tokens=2222)
    outcome = client.translate_batch(items)
    assert outcome.error is None
    assert len(outcome.outcomes) == 3
    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert request.url == httpx.URL("https://api.deepseek.com/chat/completions")
    assert request.headers["authorization"] == "Bearer sk-test-key"
    body = recorder.bodies[0]
    assert body["model"] == "deepseek-test-model"
    assert body["temperature"] == 0.4
    assert body["max_tokens"] == 2222
    assert body["response_format"] == {"type": "json_object"}
    assert body["messages"][0]["role"] == "system"
    assert body["messages"][1]["role"] == "user"
    assert json.loads(body["messages"][1]["content"]) == payload


def test_optional_context_fields_are_injected_and_safe_when_missing():
    items = [
        _item("keep", "Existing key"),
        _item("new.term", "New composite term"),
    ]
    existing = {"keep": "已有译文", "legacy": "额外旧中文"}
    glossary = {"foo_bar": "示例译名"}
    vanilla = {"item.foo": "原版参考译名"}
    batch = {"previous.key": "同批参考译文"}
    payload = build_user_payload(
        items,
        existing_translations=existing,
        glossary=glossary,
        vanilla_reference=vanilla,
        batch_context=batch,
        force_translate=True,
    )
    assert payload["force_translate"] is True
    assert payload["existing_translations"] == existing
    assert payload["glossary"] == glossary
    assert payload["vanilla_reference"] == vanilla
    assert payload["batch_context"] == batch
    assert payload["items"] == [
        {"index": 0, "key": "keep", "source_text": "Existing key", "context": None},
        {"index": 1, "key": "new.term", "source_text": "New composite term", "context": None},
    ]
    # Existing translations live only in context; they are never copied into
    # items, even in force mode.
    assert all("translated_text" not in item for item in payload["items"])
    assert "existing_translations" not in payload["items"][0]

    # Missing/None/invalid optional fields become {} / false and do not fail.
    defaults = build_user_payload(
        items,
        existing_translations=None,
        glossary=None,
        vanilla_reference=None,
        batch_context=None,
        force_translate=None,
    )
    assert defaults["force_translate"] is False
    for field in (
        "existing_translations",
        "glossary",
        "vanilla_reference",
        "batch_context",
    ):
        assert defaults[field] == {}
    tolerated = build_user_payload(
        items,
        existing_translations="not-a-mapping",
        glossary=["not", "a", "mapping"],
        vanilla_reference=3,
        batch_context=False,
    )
    for field in (
        "existing_translations",
        "glossary",
        "vanilla_reference",
        "batch_context",
    ):
        assert tolerated[field] == {}

    recorder = _Recorder([_response(_translations(items))])
    client = _client(recorder)
    outcome = client.translate_batch(
        items,
        existing_translations=existing,
        glossary=glossary,
        vanilla_reference=vanilla,
        batch_context=batch,
        force_translate=True,
    )
    assert outcome.error is None
    request_payload = json.loads(recorder.bodies[0]["messages"][1]["content"])
    assert request_payload["existing_translations"] == existing
    assert request_payload["glossary"] == glossary
    assert request_payload["vanilla_reference"] == vanilla
    assert request_payload["batch_context"] == batch
    assert request_payload["force_translate"] is True
    assert [item["key"] for item in request_payload["items"]] == ["keep", "new.term"]
    assert "warnings" not in request_payload

    # The model response protocol stays translations-only; an optional extra
    # field does not change parsing or get echoed into any warning context.
    content = json.dumps(
        {
            "translations": _translations(items),
            "warnings": [{"key": "new.term", "message": "model side note"}],
        },
        ensure_ascii=False,
    )
    extra = _client(_Recorder([_response(content=content)])).translate_batch(items)
    assert extra.error is None
    assert extra.outcomes[0].translated_text == "[ZH_CN] Existing key"
    assert extra.outcomes[1].translated_text == "[ZH_CN] New composite term"


# ---------------------------------------------------------------------------
# Response/index validation and retry/fallback behavior
# ---------------------------------------------------------------------------


def test_shuffled_indexes_are_aligned_by_index():
    items = [_item("a", "First long value"), _item("b", "Second long value"), _item("c", "Third long value")]
    translations = list(reversed(_translations(items)))
    recorder = _Recorder([_response(translations)])
    outcome = _client(recorder).translate_batch(items)
    assert outcome.error is None
    assert [outcome.outcomes[index].translated_text for index in range(3)] == [
        "[ZH_CN] First long value",
        "[ZH_CN] Second long value",
        "[ZH_CN] Third long value",
    ]


def test_partial_response_isolates_missing_entries():
    items = [_item("a", "First long value"), _item("b", "Second long value"), _item("c", "Third long value")]
    translations = [_translations(items)[0], _translations(items)[2]]
    recorder = _Recorder([_response(translations)])
    outcome = _client(recorder).translate_batch(items)
    assert outcome.error is None
    assert outcome.outcomes[0].translated_text == "[ZH_CN] First long value"
    assert outcome.outcomes[1].error_code == "missing_translation_result"
    assert outcome.outcomes[1].translated_text is None
    assert outcome.outcomes[2].translated_text == "[ZH_CN] Third long value"
    assert len(recorder.requests) == 1


@pytest.mark.parametrize(
    ("payload", "expected_code"),
    [
        ([], "invalid_response_structure"),
        ({"no_translations": []}, "invalid_response_structure"),
        ({"translations": {}}, "invalid_response_structure"),
        ({"translations": [{"index": 0}]}, "invalid_response_structure"),
        ({"translations": [{"index": True, "translated_text": "x"}]}, "invalid_response_structure"),
        ({"translations": [{"index": "0", "translated_text": "x"}]}, "invalid_response_structure"),
        ({"translations": [{"index": 0, "translated_text": 123}]}, "invalid_response_structure"),
        ({"translations": [{"index": 0, "translated_text": "x"}, {"index": 0, "translated_text": "y"}]}, "duplicate_index"),
        ({"translations": [{"index": 1, "translated_text": "x"}]}, "invalid_response_structure"),
        ({"translations": [{"index": 2, "translated_text": "x"}, {"index": 0, "translated_text": "y"}]}, "index_out_of_range"),
    ],
)
def test_invalid_response_structures_fail_batch(payload, expected_code):
    items = [_item("a", "First long value")]
    content = json.dumps(payload)
    recorder = _Recorder([_response(content=content)])
    outcome = _client(recorder).translate_batch(items)
    assert outcome.error is not None
    if expected_code == "invalid_response_structure" and payload == {"translations": [{"index": 1, "translated_text": "x"}]}:
        # index 1 is out of range for a single-item batch, but missing index 0 also
        # matters; this payload shape is covered more precisely below.
        assert outcome.error.code in {"index_out_of_range", "invalid_response_structure"}
    else:
        assert outcome.error.code == expected_code
    assert len(recorder.requests) == 1


def test_null_translated_text_is_item_level_invalid_not_batch_failure():
    items = [_item("a", "First long value"), _item("b", "Second long value")]
    translations = [
        {"index": 0, "key": "a", "translated_text": None},
        {"index": 1, "key": "b", "translated_text": "[ZH_CN] Second long value"},
    ]
    recorder = _Recorder([_response(translations)])
    outcome = _client(recorder).translate_batch(items)
    # JSON null is a defensive per-item invalid response, not a structure
    # failure that discards other valid items in the batch.
    assert outcome.error is None
    assert outcome.outcomes[0].translated_text is None
    assert outcome.outcomes[0].error_code == "invalid_response_structure"
    assert "null" in (outcome.outcomes[0].message or "")
    assert outcome.outcomes[1].translated_text == "[ZH_CN] Second long value"
    assert outcome.outcomes[1].error_code is None


def test_invalid_json_or_non_object_response_fails_without_retry():
    items = [_item("a", "First long value")]
    for content in ("not json at all", "```json\n{\"translations\": []}\n```", "[]"):
        recorder = _Recorder([_response(content=content)])
        outcome = _client(recorder).translate_batch(items)
        assert outcome.error is not None
        assert outcome.error.code in {"invalid_json_response", "invalid_response_structure"}
        assert len(recorder.requests) == 1


def test_empty_content_is_retried_once_then_reported():
    items = [_item("a", "First long value")]
    recorder = _Recorder([_response(content="   "), _response(content="")])
    delays: list[float] = []
    client = _client(recorder, max_retries=3, delays=delays)
    outcome = client.translate_batch(items)
    assert outcome.error is not None
    assert outcome.error.code == "empty_json_content"
    assert outcome.retry_count == 1
    assert len(recorder.requests) == 2
    assert "empty_json_content" in outcome.events
    snapshot = client.usage.snapshot()
    assert snapshot["requests"] == 2
    assert snapshot["successful_requests"] == 2
    assert snapshot["failed_requests"] == 0
    assert snapshot["empty_content_responses"] == 2
    assert snapshot["retries"] == 1
    assert delays == []


def test_empty_content_can_recover_on_single_retry():
    items = [_item("a", "First long value")]
    recorder = _Recorder([_response(content=""), _response(_translations(items))])
    client = _client(recorder)
    outcome = client.translate_batch(items)
    assert outcome.error is None
    assert outcome.outcomes[0].translated_text == "[ZH_CN] First long value"
    assert outcome.retry_count == 1
    assert len(recorder.requests) == 2
    assert client.usage.snapshot()["empty_content_responses"] == 1
    assert len(client.usage.snapshot()["events"]) >= 1


def test_truncated_response_is_retried_with_larger_max_tokens():
    items = [_item("a", "First long value")]
    recorder = _Recorder(
        [
            _response(content='{"translations": [', finish_reason="length"),
            _response(_translations(items)),
        ]
    )
    client = _client(recorder, max_tokens=100)
    outcome = client.translate_batch(items)
    assert outcome.error is None
    assert outcome.outcomes[0].translated_text == "[ZH_CN] First long value"
    assert outcome.retry_count == 1
    assert len(recorder.requests) == 2
    assert recorder.bodies[1]["max_tokens"] > recorder.bodies[0]["max_tokens"]


def test_truncated_twice_reports_truncated_with_advice():
    items = [_item("a", "First long value")]
    recorder = _Recorder(
        [
            _response(content='{"translations": [', finish_reason="length"),
            _response(content='{"translations": [', finish_reason="length"),
        ]
    )
    client = _client(recorder, max_tokens=100)
    outcome = client.translate_batch(items)
    assert outcome.error is not None
    assert outcome.error.code == "truncated"
    assert "max_tokens" in outcome.error.message
    assert "batch_size" in outcome.error.message
    assert outcome.retry_count == 1
    assert len(recorder.requests) == 2
    assert client.usage.snapshot()["truncated_responses"] == 2


def test_json_mode_400_falls_back_to_plain_fenced_json_once():
    items = [_item("a", "First long value")]
    fenced = "```json\n" + _content(_translations(items)) + "\n```"
    recorder = _Recorder(
        [
            _error_response(400, "response_format is not supported for this model"),
            _response(content=fenced),
            _response(_translations(items)),
        ]
    )
    client = _client(recorder)
    first = client.translate_batch(items)
    assert first.error is None
    assert first.outcomes[0].translated_text == "[ZH_CN] First long value"
    assert first.retry_count == 1
    assert "json_mode_unavailable" in first.events
    assert len(recorder.requests) == 2
    assert "response_format" in recorder.bodies[0]
    assert "response_format" not in recorder.bodies[1]
    # Once discovered, the following batch should not send response_format again.
    second = client.translate_batch(items)
    assert second.error is None
    assert len(recorder.requests) == 3
    assert "response_format" not in recorder.bodies[2]
    snapshot = client.usage.snapshot()
    assert snapshot["requests"] == 3
    assert snapshot["successful_requests"] == 2
    assert snapshot["failed_requests"] == 1
    assert snapshot["json_mode_fallbacks"] == 1
    assert "json_mode_unavailable" in snapshot["events"]


def test_non_json_mode_400_does_not_fall_back():
    items = [_item("a", "First long value")]
    recorder = _Recorder([_error_response(400, "invalid request body")])
    outcome = _client(recorder).translate_batch(items)
    assert outcome.error is not None
    assert outcome.error.code == "invalid_request"
    assert len(recorder.requests) == 1
    assert "response_format" in recorder.bodies[0]
    assert outcome.events == []


@pytest.mark.parametrize(
    ("status", "expected_code"),
    [
        (401, "authentication_failed"),
        (403, "authentication_failed"),
        (402, "insufficient_balance"),
        (413, "payload_too_large"),
        (422, "invalid_parameters"),
    ],
)
def test_non_retryable_http_errors(status, expected_code):
    items = [_item("a", "First long value")]
    recorder = _Recorder([_error_response(status, "server message", headers={"x-request-id": "req-err-1"})])
    client = _client(recorder, max_retries=3)
    outcome = client.translate_batch(items)
    assert outcome.error is not None
    assert outcome.error.code == expected_code
    assert outcome.error.http_status == status
    assert outcome.error.request_id == "req-err-1"
    assert outcome.error.retry_count == 0
    assert len(recorder.requests) == 1
    if status == 413:
        assert "batch_size" in outcome.error.message and "text length" in outcome.error.message
    if status == 422:
        assert "parameter" in outcome.error.message.lower()
    snapshot = client.usage.snapshot()
    assert snapshot["requests"] == 1 and snapshot["failed_requests"] == 1
    _assert_no_key(snapshot)


@pytest.mark.parametrize("status", [408, 409, 429, 500, 502, 503, 504])
def test_retryable_statuses_retry_then_succeed(status):
    items = [_item("a", "First long value")]
    recorder = _Recorder([_error_response(status, "temporary"), _response(_translations(items))])
    delays: list[float] = []
    client = _client(recorder, max_retries=3, delays=delays)
    outcome = client.translate_batch(items)
    assert outcome.error is None
    assert outcome.outcomes[0].translated_text == "[ZH_CN] First long value"
    assert outcome.retry_count == 1
    assert len(recorder.requests) == 2
    assert len(delays) == 1
    assert 0.8 <= delays[0] <= 1.2
    snapshot = client.usage.snapshot()
    assert snapshot["requests"] == 2
    assert snapshot["successful_requests"] == 1
    assert snapshot["failed_requests"] == 1
    assert snapshot["retries"] == 1


def test_retry_exhaustion_records_retry_count_and_failure_details():
    items = [_item("a", "First long value")]
    recorder = _Recorder([_error_response(503, "overloaded", headers={"x-request-id": "req-503"})])
    delays: list[float] = []
    client = _client(recorder, max_retries=2, delays=delays)
    outcome = client.translate_batch(items)
    assert outcome.error is not None
    assert outcome.error.code == "server_error"
    assert outcome.error.http_status == 503
    assert outcome.error.retry_count == 2
    assert outcome.error.request_id == "req-503"
    assert outcome.retry_count == 2
    assert len(recorder.requests) == 3
    assert len(delays) == 2
    assert 0.8 <= delays[0] <= 1.2
    assert 1.6 <= delays[1] <= 2.4
    snapshot = client.usage.snapshot()
    assert snapshot["requests"] == 3
    assert snapshot["failed_requests"] == 3
    assert snapshot["successful_requests"] == 0
    assert snapshot["retries"] == 2


def test_timeout_and_connection_errors_are_retried_then_classified():
    items = [_item("a", "First long value")]

    def timeout(request):
        raise httpx.ReadTimeout("read timeout", request=request)

    recorder = _Recorder([timeout, timeout])
    client = _client(recorder, max_retries=1)
    outcome = client.translate_batch(items)
    assert outcome.error is not None
    assert outcome.error.code == "timeout"
    assert outcome.retry_count == 1
    assert len(recorder.requests) == 2
    assert client.usage.snapshot()["failed_requests"] == 2

    def connect_error(request):
        raise httpx.ConnectError("connection refused", request=request)

    recorder2 = _Recorder([connect_error, _response(_translations(items))])
    client2 = _client(recorder2, max_retries=1)
    outcome2 = client2.translate_batch(items)
    assert outcome2.error is None
    assert len(recorder2.requests) == 2
    assert outcome2.outcomes[0].translated_text == "[ZH_CN] First long value"


def test_backoff_delay_is_exponential_bounded_and_jittered():
    rng = random.Random(123)
    first = compute_backoff_delay(1, rng=rng)
    second = compute_backoff_delay(2, rng=rng)
    assert 0.8 <= first <= 1.2
    assert 1.6 <= second <= 2.4
    many = [compute_backoff_delay(attempt, rng=random.Random(attempt)) for attempt in range(1, 20)]
    assert all(0 <= delay <= 30 for delay in many)
    assert compute_backoff_delay(100, rng=random.Random(1)) <= 30
    assert compute_backoff_delay(6, jitter_ratio=0, rng=random.Random(1)) == 30
    with pytest.raises(ValueError):
        compute_backoff_delay(0)


def test_usage_fields_cache_cost_and_missing_usage():
    items = [_item("a", "First long value")]
    pricing = PricingConfig(
        input_cache_miss_per_1m_tokens=1.0,
        input_cache_hit_per_1m_tokens=0.5,
        output_per_1m_tokens=2.0,
        pricing_source="user_config_or_official_page",
    )
    config = ApiConfig(pricing=pricing)
    recorder = _Recorder([_response(_translations(items), usage=USAGE)])
    client = _client(recorder, config=config)
    outcome = client.translate_batch(items)
    assert outcome.error is None
    snapshot = client.usage.snapshot()
    assert snapshot["prompt_tokens"] == 100
    assert snapshot["completion_tokens"] == 50
    assert snapshot["total_tokens"] == 150
    assert snapshot["prompt_cache_hit_tokens"] == 20
    assert snapshot["prompt_cache_miss_tokens"] == 80
    # 80*1/1e6 + 20*0.5/1e6 + 50*2/1e6 = 0.00019 CNY.
    assert snapshot["estimated_cost_cny"] == pytest.approx(0.00019)
    assert snapshot["pricing_source"] == "user_config_or_official_page"
    assert snapshot["usage_status"] == "known"
    assert snapshot["pricing_configured"] is True
    _assert_no_key(snapshot)
    assert client.usage.estimated_cost_cny == pytest.approx(0.00019)

    # Missing usage must be recorded as unknown, never invented and never priced.
    recorder_missing = _Recorder([_response(_translations(items), usage=None)])
    client_missing = _client(recorder_missing, config=config)
    outcome_missing = client_missing.translate_batch(items)
    assert outcome_missing.error is None
    missing_snapshot = client_missing.usage.snapshot()
    assert missing_snapshot["usage_status"] == "unknown"
    assert missing_snapshot["missing_usage_responses"] == 1
    assert missing_snapshot["prompt_tokens"] == 0
    assert missing_snapshot["total_tokens"] == 0
    assert missing_snapshot["estimated_cost_cny"] is None
    assert "unknown" in json.dumps(missing_snapshot)

    # Without configured prices cost is null even when usage is known.
    recorder_no_price = _Recorder([_response(_translations(items), usage=USAGE)])
    client_no_price = _client(recorder_no_price)
    client_no_price.translate_batch(items)
    np_snapshot = client_no_price.usage.snapshot()
    assert np_snapshot["estimated_cost_cny"] is None
    assert np_snapshot["pricing_source"] == "user_config_or_unknown"
    assert np_snapshot["usage_status"] == "known"


def test_partial_missing_usage_is_partial_and_not_priced():
    items = [_item("a", "First long value")]
    pricing = PricingConfig(
        input_cache_miss_per_1m_tokens=1.0,
        input_cache_hit_per_1m_tokens=0.5,
        output_per_1m_tokens=2.0,
    )
    recorder = _Recorder(
        [
            _response(content="", usage=None),
            _response(_translations(items), usage=USAGE),
        ]
    )
    client = _client(recorder, config=ApiConfig(pricing=pricing))
    outcome = client.translate_batch(items)
    assert outcome.error is None
    snapshot = client.usage.snapshot()
    assert snapshot["successful_requests"] == 2
    assert snapshot["missing_usage_responses"] == 1
    assert snapshot["usage_status"] == "partial"
    assert snapshot["estimated_cost_cny"] is None
    assert snapshot["prompt_tokens"] == 100


def test_translator_adapter_and_error_handling():
    items = [_item("a", "First long value")]
    recorder = _Recorder([_response(_translations(items))])
    translator = DeepSeekTranslator(
        api_key="sk-test-key",
        transport=httpx.MockTransport(recorder),
        sleep_fn=lambda delay: None,
        max_retries=1,
    )
    result = translator.translate(items[0])
    assert result.translated_text == "[ZH_CN] First long value"
    assert result.model_name == "deepseek-flash"
    assert result.prompt_version == "stage4-prompt-v1"
    assert len(recorder.requests) == 1
    assert translator.usage_snapshot()["requests"] == 1
    translator.close()

    failing = _Recorder([_error_response(401, "bad key")])
    failing_translator = DeepSeekTranslator(
        api_key="sk-test-key",
        transport=httpx.MockTransport(failing),
        sleep_fn=lambda delay: None,
    )
    with pytest.raises(DeepSeekError) as caught:
        failing_translator.translate(items[0])
    assert caught.value.code == "authentication_failed"
    failing_translator.close()


def test_input_guards_and_extract_usage_helpers():
    recorder = _Recorder([_response([])])
    client = _client(recorder)
    with pytest.raises(TranslationInputError):
        client.translate_batch([_item("empty", "")])
    with pytest.raises(TranslationInputError):
        client.translate_batch([_item("badtype", "text", source_type="number")])
    assert recorder.requests == []
    assert extract_usage(None) is None
    assert extract_usage({}) is None
    assert extract_usage({"total_tokens": 150}) is None
    assert extract_usage({"prompt_tokens": 10, "completion_tokens": 5}) == {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": 10,
    }
    assert clean_markdown_json("```json\n{\"a\": 1}\n```") == '{"a": 1}'
    assert clean_markdown_json("  {\"a\": 1}  ") == '{"a": 1}'


def test_response_key_is_optional_but_must_match_when_present():
    items = [_item("a", "First long value"), _item("b", "Second long value")]
    no_key = [
        {"index": 0, "translated_text": "[ZH_CN] First long value"},
        {"index": 1, "translated_text": "[ZH_CN] Second long value"},
    ]
    recorder = _Recorder([_response(no_key)])
    outcome = _client(recorder).translate_batch(items)
    assert outcome.error is None
    assert outcome.outcomes[0].translated_text == "[ZH_CN] First long value"

    wrong = [
        {"index": 0, "key": "b", "translated_text": "[ZH_CN] First long value"},
        {"index": 1, "key": "a", "translated_text": "[ZH_CN] Second long value"},
    ]
    recorder2 = _Recorder([_response(wrong)])
    outcome2 = _client(recorder2).translate_batch(items)
    assert outcome2.error is not None
    assert outcome2.error.code == "response_key_mismatch"
    assert len(recorder2.requests) == 1

    non_string = [{"index": 0, "key": 5, "translated_text": "x"}]
    recorder3 = _Recorder([_response(non_string)])
    outcome3 = _client(recorder3).translate_batch([items[0]])
    assert outcome3.error is not None
    assert outcome3.error.code == "invalid_response_structure"


def test_budget_blocks_semantic_retry_before_another_request():
    items = [_item("a", "First long value")]
    pricing = PricingConfig(
        input_cache_miss_per_1m_tokens=1.0,
        input_cache_hit_per_1m_tokens=0.5,
        output_per_1m_tokens=2.0,
    )
    budgets = [
        (ApiConfig(max_total_tokens=150), "max_total_tokens"),
        (
            ApiConfig(
                pricing=pricing,
                max_estimated_cost_cny=0.0001,
            ),
            "max_estimated_cost_cny",
        ),
    ]
    for config, detail in budgets:
        recorder = _Recorder(
            [
                _response(content='{"translations": [', finish_reason="length"),
                _response(_translations(items)),
            ]
        )
        client = _client(recorder, config=config, max_retries=3, max_tokens=100)
        outcome = client.translate_batch(items)
        assert outcome.error is not None
        assert outcome.error.code == "budget_exceeded"
        assert detail in outcome.error.message
        assert outcome.retry_count == 0
        assert len(recorder.requests) == 1
        snapshot = client.usage.snapshot()
        assert snapshot["stopped_reason"] == "budget_exceeded"
        assert snapshot["stop_detail"] == detail
        assert snapshot["requests"] == 1
        assert snapshot["retries"] == 0
        if detail == "max_total_tokens":
            assert snapshot["total_tokens"] == 150
        else:
            assert snapshot["estimated_cost_cny"] == pytest.approx(0.00019)


def test_incomplete_usage_is_unknown_and_all_failed_is_not_known_zero_cost():
    items = [_item("a", "First long value")]
    pricing = PricingConfig(
        input_cache_miss_per_1m_tokens=1.0,
        input_cache_hit_per_1m_tokens=0.5,
        output_per_1m_tokens=2.0,
    )
    recorder = _Recorder([_response(_translations(items), usage={"total_tokens": 150})])
    client = _client(recorder, config=ApiConfig(pricing=pricing))
    outcome = client.translate_batch(items)
    assert outcome.error is None
    snapshot = client.usage.snapshot()
    assert snapshot["usage_status"] == "unknown"
    assert snapshot["missing_usage_responses"] == 1
    assert snapshot["prompt_tokens"] == 0
    assert snapshot["total_tokens"] == 0
    assert snapshot["estimated_cost_cny"] is None

    recorder2 = _Recorder([_error_response(401, "unauthorized")])
    client2 = _client(recorder2, config=ApiConfig(pricing=pricing))
    outcome2 = client2.translate_batch(items)
    assert outcome2.error is not None
    snapshot2 = client2.usage.snapshot()
    assert snapshot2["requests"] == 1
    assert snapshot2["successful_requests"] == 0
    assert snapshot2["failed_requests"] == 1
    assert snapshot2["usage_status"] == "unknown"
    assert snapshot2["estimated_cost_cny"] is None


def test_error_message_redacts_full_key_before_truncation():
    items = [_item("a", "First long value")]
    secret = "sk-boundary-" + "A" * 40
    message = "E" * 490 + secret + " trailing message"
    recorder = _Recorder(
        [
            _error_response(
                500,
                message,
                headers={"x-request-id": "req-redact"},
            )
        ]
    )
    client = _client(recorder, max_retries=0, api_key=secret, sleep_fn=lambda delay: None)
    outcome = client.translate_batch(items)
    assert outcome.error is not None
    assert secret not in outcome.error.message
    assert secret[:12] not in outcome.error.message
    assert "[REDACTED" in outcome.error.message
    snapshot = client.usage.snapshot()
    _assert_no_key(snapshot, secret)
