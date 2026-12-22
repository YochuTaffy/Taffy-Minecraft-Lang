"""Real connection test used by the v5 GUI's "测试连接" button.

The module is deliberately pure Python (httpx + existing config helpers) so
the request/response logic can be tested with ``httpx.MockTransport`` and
never needs a real API key in automated tests.

Resolution mirrors the translation path:

* Base URL/model come from the same effective config (GUI fields override the
  existing ``config.json`` values).
* The test key is taken from the GUI input first, then a live saved
  credential, then the existing environment resolution order
  (``DEEPSEEK_API_KEY`` before the configured ``api_key_env``).

No key value, masked fragment or Authorization header is ever put into the
result object; only the key *source* label and HTTP outcome are returned.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from typing import Any, Mapping

import httpx

from .api_config import ApiConfig, ApiKeyMissingError, resolve_api_key

SOURCE_INPUT = "输入框中的 Key"
SOURCE_SAVED = "已保存的本机 Key"
SOURCE_ENV = "电脑环境配置"

TEST_NO_KEY_MESSAGE = "请先在输入框粘贴 API Key，或保存本机 Key。"
TRANSLATION_NO_KEY_MESSAGE = (
    "还没有填写 API Key。请先粘贴 Key，或选择已保存的本机 Key。"
)
MOCK_MESSAGE = "当前是演示模式，不需要测试真实 API 连接。"
SUCCESS_MESSAGE = "连接成功，API Key 有效。现在可以点击“开始翻译”了。"

MSG_401 = (
    "API Key 不正确或已失效。请重新从 DeepSeek 平台复制完整 Key，"
    "粘贴时不要带空格、换行或多余字符。"
)
MSG_403 = (
    "Key 已通过验证，但当前账户没有访问权限。请检查 DeepSeek 后台的账户状态、"
    "API 权限或接口开通情况。"
)
MSG_402 = "API 账户余额不足。请在 DeepSeek 后台充值或检查计费设置后重试。"
MSG_429 = "请求过于频繁。请等待一段时间后重试，或降低并发数、批次大小。"
MSG_NETWORK = (
    "无法连接 API 服务。请检查网络、代理、防火墙和 API 地址是否填写正确。"
    "API 地址通常只填写 https://api.deepseek.com，"
    "不要填写 /v1/chat/completions 这样的完整接口路径。"
)
MSG_PATH = (
    "API 地址可能不正确，或服务端不支持测试接口。请检查 API 地址："
    "通常只填写 https://api.deepseek.com，不要填写 /v1/chat/completions "
    "这样的完整接口路径；使用第三方网关时请按其文档核对地址。"
)
MSG_BAD_REQUEST = (
    "API 请求参数或模型不被服务端接受。请检查模型名称和 API 地址是否填写正确；"
    "模型需使用服务商提供的准确名称。"
)
MSG_PAYLOAD_TOO_LARGE = (
    "请求内容过大。请检查模型和请求设置；测试连接只发送极小请求，"
    "若仍失败请核对 API 地址和模型。"
)
MSG_SERVER_ERROR = (
    "API 服务暂时不可用。请稍后重试；如果持续失败，请检查服务商状态页和 API 地址。"
)


class NoApiKeyError(RuntimeError):
    """No key is available from input, saved credential or environment."""


@dataclass(frozen=True)
class ApiEndpoints:
    """Normalised endpoints; ``/models`` follows the same base normalisation."""

    root: str
    models_url: str
    chat_url: str


@dataclass
class ConnectionTestResult:
    ok: bool
    code: str
    message: str
    key_source: str = ""
    http_status: int | None = None
    models_status: int | None = None
    method: str = ""
    request_path: str = ""
    fallback: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def api_endpoints(base_url: str) -> ApiEndpoints:
    """Normalise a base URL/chat endpoint for both test request forms.

    The chat endpoint uses the same rule as ``DeepSeekClient``: strip trailing
    ``/``; keep an existing ``/chat/completions`` suffix; otherwise append it.
    The models endpoint strips that suffix (if present) and appends ``/models``.
    """

    raw = str(base_url or "").strip()
    endpoint = raw.rstrip("/")
    suffix = "/chat/completions"
    if endpoint.lower().endswith(suffix):
        root = endpoint[: -len(suffix)].rstrip("/")
        chat_url = endpoint
    else:
        root = endpoint.rstrip("/")
        chat_url = endpoint + suffix
    models_url = root + "/models"
    return ApiEndpoints(root=root, models_url=models_url, chat_url=chat_url)


def _clean(value: str | None) -> str:
    return value.strip() if isinstance(value, str) else ""


def resolve_test_key(
    config: ApiConfig,
    *,
    input_key: str | None = None,
    saved_key: str | None = None,
    environ: Mapping[str, str] | None = None,
    allow_interactive: bool = False,
) -> tuple[str, str]:
    """Resolve a test key with the same precedence as a translation child.

    Order: GUI input (injected as ``DEEPSEEK_API_KEY``) > live saved key >
    inherited ``DEEPSEEK_API_KEY`` > configured ``api_key_env``.  Saved keys
    are only used when the input is empty; the caller reads them live.
    """

    env = dict(os.environ if environ is None else environ)
    cleaned_input = _clean(input_key)
    cleaned_saved = _clean(saved_key)
    if cleaned_input:
        env["DEEPSEEK_API_KEY"] = cleaned_input
        source: str | None = SOURCE_INPUT
    elif cleaned_saved:
        env["DEEPSEEK_API_KEY"] = cleaned_saved
        source = SOURCE_SAVED
    else:
        source = None
    try:
        resolved = resolve_api_key(
            config,
            environ=env,
            allow_interactive=allow_interactive,
        )
    except ApiKeyMissingError as exc:
        raise NoApiKeyError(
            "No API key from input, saved credential or environment"
        ) from exc
    if source is None:
        source = SOURCE_ENV
    return resolved, source


def _failure(
    code: str,
    message: str,
    *,
    source: str,
    method: str,
    http_status: int | None = None,
    models_status: int | None = None,
    fallback: bool = False,
) -> ConnectionTestResult:
    return ConnectionTestResult(
        ok=False,
        code=code,
        message=message,
        key_source=source,
        http_status=http_status,
        models_status=models_status,
        method=method,
        request_path=f"GET /models" if method == "models" else "POST /chat/completions",
        fallback=fallback,
    )


def _status_failure(
    status: int,
    *,
    source: str,
    method: str,
    models_status: int | None,
    fallback: bool,
) -> ConnectionTestResult:
    if status == 401:
        return _failure(
            "authentication_failed",
            MSG_401,
            source=source,
            method=method,
            http_status=status,
            models_status=models_status,
            fallback=fallback,
        )
    if status == 403:
        return _failure(
            "forbidden",
            MSG_403,
            source=source,
            method=method,
            http_status=status,
            models_status=models_status,
            fallback=fallback,
        )
    if status == 402:
        return _failure(
            "insufficient_balance",
            MSG_402,
            source=source,
            method=method,
            http_status=status,
            models_status=models_status,
            fallback=fallback,
        )
    if status == 429:
        return _failure(
            "rate_limited",
            MSG_429,
            source=source,
            method=method,
            http_status=status,
            models_status=models_status,
            fallback=fallback,
        )
    if status in (404, 405):
        return _failure(
            "endpoint_not_found",
            MSG_PATH,
            source=source,
            method=method,
            http_status=status,
            models_status=models_status,
            fallback=fallback,
        )
    if status in (400, 422):
        return _failure(
            "invalid_parameters",
            MSG_BAD_REQUEST,
            source=source,
            method=method,
            http_status=status,
            models_status=models_status,
            fallback=fallback,
        )
    if status == 413:
        return _failure(
            "payload_too_large",
            MSG_PAYLOAD_TOO_LARGE,
            source=source,
            method=method,
            http_status=status,
            models_status=models_status,
            fallback=fallback,
        )
    if status >= 500:
        return _failure(
            "server_error",
            MSG_SERVER_ERROR,
            source=source,
            method=method,
            http_status=status,
            models_status=models_status,
            fallback=fallback,
        )
    return _failure(
        "http_error",
        f"API 返回 HTTP {status}。请检查 API 地址、模型和账户状态；"
        "如果仍然失败，请查看运行日志里的错误类型。",
        source=source,
        method=method,
        http_status=status,
        models_status=models_status,
        fallback=fallback,
    )


def run_connection_test(
    *,
    backend: str,
    base_url: str,
    model: str,
    api_key: str,
    key_source: str,
    timeout_seconds: float = 60.0,
    transport: httpx.BaseTransport | None = None,
) -> ConnectionTestResult:
    """Perform a real HTTP connection test (GET /models, fallback mini chat).

    ``transport`` exists so automated tests can inject ``httpx.MockTransport``;
    production callers leave it ``None``.  No API key is included in the
    returned result, and error messages never echo response request headers.
    """

    source = key_source or SOURCE_INPUT
    if backend != "deepseek":
        return ConnectionTestResult(
            ok=False,
            code="mock",
            message=MOCK_MESSAGE,
            key_source=source,
        )
    cleaned_key = _clean(api_key)
    if not cleaned_key:
        return ConnectionTestResult(
            ok=False,
            code="no_key",
            message=TEST_NO_KEY_MESSAGE,
            key_source=source,
        )
    endpoints = api_endpoints(base_url)
    try:
        timeout = float(timeout_seconds)
    except (TypeError, ValueError):
        timeout = 60.0
    if timeout <= 0:
        timeout = 60.0
    headers = {
        "Authorization": f"Bearer {cleaned_key}",
        "Accept": "application/json",
    }
    method = "models"
    models_status: int | None = None
    try:
        with httpx.Client(
            timeout=httpx.Timeout(timeout),
            transport=transport,
        ) as client:
            first = client.get(endpoints.models_url, headers=headers)
            models_status = int(first.status_code)
            if 200 <= first.status_code < 300:
                return ConnectionTestResult(
                    ok=True,
                    code="success",
                    message=SUCCESS_MESSAGE,
                    key_source=source,
                    http_status=models_status,
                    models_status=models_status,
                    method="models",
                    request_path="GET /models",
                    fallback=False,
                )
            if first.status_code not in (404, 405):
                return _status_failure(
                    first.status_code,
                    source=source,
                    method="models",
                    models_status=models_status,
                    fallback=False,
                )
            # Only 404/405/unsupported-endpoint responses trigger the tiny
            # fallback.  Auth, billing, rate-limit and network errors never do.
            method = "chat_completions"
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 5,
            }
            fallback_headers = dict(headers)
            fallback_headers["Content-Type"] = "application/json"
            second = client.post(
                endpoints.chat_url,
                headers=fallback_headers,
                json=payload,
            )
            if 200 <= second.status_code < 300:
                return ConnectionTestResult(
                    ok=True,
                    code="success_fallback",
                    message=SUCCESS_MESSAGE,
                    key_source=source,
                    http_status=int(second.status_code),
                    models_status=models_status,
                    method="chat_completions",
                    request_path="POST /chat/completions",
                    fallback=True,
                )
            return _status_failure(
                second.status_code,
                source=source,
                method="chat_completions",
                models_status=models_status,
                fallback=True,
            )
    except httpx.TimeoutException:
        return _failure(
            "timeout",
            MSG_NETWORK,
            source=source,
            method=method,
            http_status=None,
            models_status=models_status,
            fallback=method == "chat_completions",
        )
    except (httpx.TransportError, OSError, httpx.HTTPError):
        return _failure(
            "network_error",
            MSG_NETWORK,
            source=source,
            method=method,
            http_status=None,
            models_status=models_status,
            fallback=method == "chat_completions",
        )


__all__ = [
    "ApiEndpoints",
    "ConnectionTestResult",
    "MOCK_MESSAGE",
    "NoApiKeyError",
    "SOURCE_ENV",
    "SOURCE_INPUT",
    "SOURCE_SAVED",
    "SUCCESS_MESSAGE",
    "TEST_NO_KEY_MESSAGE",
    "TRANSLATION_NO_KEY_MESSAGE",
    "api_endpoints",
    "resolve_test_key",
    "run_connection_test",
]
