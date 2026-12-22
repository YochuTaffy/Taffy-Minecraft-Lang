"""Offline tests for the real connection test (MockTransport only)."""

from __future__ import annotations

import json
from typing import Any, Callable

import httpx
import pytest

from src import connection_test as ct
from src.api_config import ApiConfig


@pytest.fixture(autouse=True)
def block_real_network(monkeypatch):
    """Any accidental non-MockTransport request fails the test."""

    def guarded(self, request):
        raise AssertionError(f"unexpected real network in test: {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guarded)


def _json_response(status: int, payload: Any) -> httpx.Response:
    return httpx.Response(status, json=payload)


def _recording_transport(
    handler: Callable[[httpx.Request], httpx.Response],
) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    return httpx.MockTransport(wrapped), requests


def _run(handler: Callable[[httpx.Request], httpx.Response], **overrides):
    transport, requests = _recording_transport(handler)
    params = {
        "backend": "deepseek",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",
        "api_key": "sk-test-1234567890ef3a",
        "key_source": ct.SOURCE_INPUT,
        "timeout_seconds": 5.0,
        "transport": transport,
    }
    params.update(overrides)
    return ct.run_connection_test(**params), requests


def test_api_endpoints_match_chat_normalisation_and_fallback():
    default = ct.api_endpoints("https://api.deepseek.com")
    assert default.models_url == "https://api.deepseek.com/models"
    assert default.chat_url == "https://api.deepseek.com/chat/completions"
    assert ct.api_endpoints("https://api.deepseek.com/").models_url == default.models_url
    v1 = ct.api_endpoints("https://api.deepseek.com/v1")
    assert v1.models_url == "https://api.deepseek.com/v1/models"
    assert v1.chat_url == "https://api.deepseek.com/v1/chat/completions"
    full = ct.api_endpoints("https://api.deepseek.com/v1/chat/completions")
    assert full.models_url == "https://api.deepseek.com/v1/models"
    assert full.chat_url == "https://api.deepseek.com/v1/chat/completions"
    prefix = ct.api_endpoints("https://gateway.example/openai/")
    assert prefix.models_url == "https://gateway.example/openai/models"
    assert prefix.chat_url == "https://gateway.example/openai/chat/completions"


def test_resolve_test_key_precedence_matches_translation_env_rules():
    config = ApiConfig(api_key_env="MY_CUSTOM_KEY")
    env = {"DEEPSEEK_API_KEY": "sk-global", "MY_CUSTOM_KEY": "sk-custom"}
    key, source = ct.resolve_test_key(
        config, input_key="sk-input", saved_key="sk-saved", environ=env
    )
    assert (key, source) == ("sk-input", ct.SOURCE_INPUT)
    # The test-only live saved key is next; it is injected exactly like an
    # environment DEEPSEEK_API_KEY for the formal translation child.
    key, source = ct.resolve_test_key(
        config, input_key="  ", saved_key="sk-saved", environ=env
    )
    assert (key, source) == ("sk-saved", ct.SOURCE_SAVED)
    # Without GUI/saved keys the existing resolution order is unchanged:
    # DEEPSEEK_API_KEY before the configured api_key_env.
    key, source = ct.resolve_test_key(config, environ=env)
    assert (key, source) == ("sk-global", ct.SOURCE_ENV)
    key, source = ct.resolve_test_key(
        config, environ={"MY_CUSTOM_KEY": "sk-custom"}
    )
    assert (key, source) == ("sk-custom", ct.SOURCE_ENV)
    with pytest.raises(ct.NoApiKeyError):
        ct.resolve_test_key(config, environ={})


def test_mock_backend_never_sends_http_and_returns_exact_message():
    def handler(request):  # pragma: no cover - must not be called
        raise AssertionError("mock test must not send HTTP")

    result, requests = _run(handler, backend="mock", api_key="")
    assert requests == []
    assert not result.ok
    assert result.code == "mock"
    assert result.message == "当前是演示模式，不需要测试真实 API 连接。"
    assert "sk-test" not in json.dumps(result.to_dict(), ensure_ascii=False)


def test_missing_key_never_sends_http_and_returns_actionable_message():
    def handler(request):  # pragma: no cover - must not be called
        raise AssertionError("no-key test must not send HTTP")

    result, requests = _run(handler, api_key="   ")
    assert requests == []
    assert result.code == "no_key"
    assert result.message == "请先在输入框粘贴 API Key，或保存本机 Key。"


def test_models_200_success_uses_get_models_and_leaks_no_key_in_result():
    def handler(request):
        assert request.method == "GET"
        assert str(request.url) == "https://api.deepseek.com/models"
        assert request.headers["Authorization"] == "Bearer sk-test-1234567890ef3a"
        assert request.headers["Accept"] == "application/json"
        return _json_response(200, {"data": [{"id": "deepseek-flash"}]})

    result, requests = _run(handler)
    assert len(requests) == 1
    assert result.ok is True
    assert result.code == "success"
    assert result.method == "models"
    assert result.http_status == 200
    assert result.message == "连接成功，API Key 有效。现在可以点击“开始翻译”了。"
    assert result.key_source == ct.SOURCE_INPUT
    dumped = json.dumps(result.to_dict(), ensure_ascii=False)
    assert "sk-test-1234567890ef3a" not in dumped
    assert "Authorization" not in dumped
    assert "****" not in dumped  # no mask fragment either


@pytest.mark.parametrize("first_status", [404, 405])
def test_models_404_or_405_falls_back_to_minimal_chat_request(first_status):
    def handler(request):
        if request.method == "GET":
            return _json_response(first_status, {"error": {"message": "not found"}})
        assert request.method == "POST"
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        body = json.loads(request.content)
        assert body["messages"] == [{"role": "user", "content": "hi"}]
        assert body["max_tokens"] == 5
        assert body["model"] == "deepseek-flash"
        assert request.headers["Authorization"] == "Bearer sk-test-1234567890ef3a"
        assert request.headers["Content-Type"].startswith("application/json")
        return _json_response(200, {"choices": [{"message": {"content": "hi"}}]})

    result, requests = _run(handler)
    assert [r.method for r in requests] == ["GET", "POST"]
    assert result.ok is True
    assert result.code == "success_fallback"
    assert result.method == "chat_completions"
    assert result.fallback is True
    assert result.models_status == first_status
    assert result.http_status == 200
    assert result.message == ct.SUCCESS_MESSAGE


def test_fallback_uses_v1_paths_when_base_url_has_v1():
    def handler(request):
        if request.method == "GET":
            assert str(request.url) == "https://api.deepseek.com/v1/models"
            return _json_response(404, {})
        assert str(request.url) == "https://api.deepseek.com/v1/chat/completions"
        return _json_response(200, {"choices": []})

    result, requests = _run(
        handler, base_url="https://api.deepseek.com/v1/"
    )
    assert result.ok is True
    assert result.fallback is True
    assert [r.method for r in requests] == ["GET", "POST"]


@pytest.mark.parametrize(
    ("status", "message", "code"),
    [
        (401, ct.MSG_401, "authentication_failed"),
        (403, ct.MSG_403, "forbidden"),
        (402, ct.MSG_402, "insufficient_balance"),
        (429, ct.MSG_429, "rate_limited"),
    ],
)
def test_auth_billing_and_rate_errors_do_not_fall_back(status, message, code):
    def handler(request):
        assert request.method == "GET"  # no chat fallback for explicit errors
        return _json_response(status, {"error": {"message": "server error text"}})

    result, requests = _run(handler)
    assert len(requests) == 1
    assert result.ok is False
    assert result.code == code
    assert result.http_status == status
    assert result.message == message
    assert result.fallback is False
    assert "sk-test" not in result.message


def test_401_after_fallback_is_reported_without_retry():
    def handler(request):
        if request.method == "GET":
            return _json_response(404, {})
        return _json_response(401, {"error": {"message": "bad key"}})

    result, requests = _run(handler)
    assert [r.method for r in requests] == ["GET", "POST"]
    assert result.code == "authentication_failed"
    assert result.message == ct.MSG_401
    assert result.fallback is True
    assert result.models_status == 404
    assert result.http_status == 401


@pytest.mark.parametrize(
    ("exception", "code"),
    [
        (httpx.ConnectError("connection refused"), "network_error"),
        (httpx.ReadTimeout("read timed out"), "timeout"),
        (httpx.ConnectTimeout("connect timeout"), "timeout"),
        (httpx.RemoteProtocolError("bad protocol"), "network_error"),
    ],
)
def test_network_failures_return_actionable_message(exception, code):
    def handler(request):
        raise exception

    result, requests = _run(handler)
    assert len(requests) == 1
    assert result.ok is False
    assert result.code == code
    assert result.message == ct.MSG_NETWORK
    assert "https://api.deepseek.com" in result.message
    assert "完整接口路径" in result.message
    assert "sk-test" not in result.message


def test_bad_request_server_error_and_double_404_have_next_steps():
    def bad_request(request):
        return _json_response(400, {"error": {"message": "invalid model"}})

    result, requests = _run(bad_request)
    assert len(requests) == 1  # 400 is not treated as unsupported endpoint
    assert result.code == "invalid_parameters"
    assert result.message == ct.MSG_BAD_REQUEST
    assert "模型" in result.message

    def server_error(request):
        return _json_response(503, {"error": {"message": "busy"}})

    result, requests = _run(server_error)
    assert result.code == "server_error"
    assert result.message == ct.MSG_SERVER_ERROR
    assert "请稍后重试" in result.message

    def both_missing(request):
        return _json_response(404, {})

    result, requests = _run(both_missing)
    assert [r.method for r in requests] == ["GET", "POST"]
    assert result.code == "endpoint_not_found"
    assert result.message == ct.MSG_PATH
    assert "https://api.deepseek.com" in result.message
    assert "完整接口路径" in result.message
