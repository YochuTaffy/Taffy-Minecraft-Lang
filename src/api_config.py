"""Stage-3 API configuration, pricing metadata and API-key resolution.

Nothing in this module sends network requests.  Configuration files must not
contain API keys; only the *name* of an environment variable is stored.
"""

from __future__ import annotations

import getpass
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit


DEFAULT_API_KEY_ENV = "DEEPSEEK_API_KEY"
DEFAULT_DEEPSEEK_MODEL = "deepseek-flash"
DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_PROMPT_VERSION = "stage4-prompt-v1"
DEFAULT_BATCH_SIZE = 10
DEFAULT_MAX_CONCURRENCY = 2
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_RETRIES = 4
DEFAULT_TEMPERATURE = 0.3
DEFAULT_MAX_TOKENS = 4096
DEFAULT_REQUEST_INTERVAL_SECONDS = 0.0

DEFAULT_CONFIG_FILENAME = "config.json"


class ApiConfigError(ValueError):
    """Invalid or unsafe API configuration (exit code 1, never a traceback)."""

    code = "API_CONFIG_ERROR"


class ApiKeyMissingError(ApiConfigError):
    """No API key was supplied and no interactive input was available."""

    code = "API_KEY_MISSING"

    def __init__(self, env_names: list[str]) -> None:
        self.env_names = list(env_names)
        names = " / ".join(self.env_names)
        super().__init__(f"API_KEY_MISSING: {names} is not set")


@dataclass(frozen=True)
class PricingConfig:
    """User-supplied estimates.  Rates are per one million tokens."""

    currency: str = "CNY"
    input_cache_miss_per_1m_tokens: float | None = None
    input_cache_hit_per_1m_tokens: float | None = None
    output_per_1m_tokens: float | None = None
    pricing_source: str = "user_config_or_unknown"
    pricing_note: str = ""

    def missing_fields(self, *, prompt_cache_hit_tokens: int = 0) -> list[str]:
        missing: list[str] = []
        if self.input_cache_miss_per_1m_tokens is None:
            missing.append("input_cache_miss_per_1m_tokens")
        if self.output_per_1m_tokens is None:
            missing.append("output_per_1m_tokens")
        if prompt_cache_hit_tokens > 0 and self.input_cache_hit_per_1m_tokens is None:
            missing.append("input_cache_hit_per_1m_tokens")
        return missing

    def completely_configured(self) -> bool:
        return (
            self.input_cache_miss_per_1m_tokens is not None
            and self.input_cache_hit_per_1m_tokens is not None
            and self.output_per_1m_tokens is not None
        )


@dataclass(frozen=True)
class ApiConfig:
    """Effective DeepSeek/API settings; never contains a secret value."""

    backend: str | None = None
    api_key_env: str = DEFAULT_API_KEY_ENV
    model: str = DEFAULT_DEEPSEEK_MODEL
    base_url: str = DEFAULT_DEEPSEEK_BASE_URL
    batch_size: int = DEFAULT_BATCH_SIZE
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES
    temperature: float = DEFAULT_TEMPERATURE
    max_tokens: int = DEFAULT_MAX_TOKENS
    request_interval_seconds: float = DEFAULT_REQUEST_INTERVAL_SECONDS
    max_total_tokens: int | None = None
    max_estimated_cost_cny: float | None = None
    glossary: dict[str, str] = field(default_factory=dict)
    pricing: PricingConfig = field(default_factory=PricingConfig)


_FORBIDDEN_PLAINTEXT_KEYS = frozenset(
    {
        "apikey",
        "apikeyvalue",
        "apikeysecret",
        "accesskey",
        "accesstoken",
        "authtoken",
        "authorization",
        "authorizationheader",
        "bearertoken",
        "credential",
        "credentials",
        "clientsecret",
        "deepseekapikey",
        "idtoken",
        "openaiapikey",
        "password",
        "privatekey",
        "refreshtoken",
        "secret",
        "secretkey",
        "token",
    }
)
_SECRET_VALUE_PATTERN = re.compile(
    r"(?:sk-|sk_)[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._~+/=-]{8,}"
)


def _normalise_key_name(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _is_plaintext_key_field(key: str) -> bool:
    normalised = _normalise_key_name(key)
    if normalised in _FORBIDDEN_PLAINTEXT_KEYS:
        return True
    if normalised.endswith("env"):
        return False
    if "apikey" in normalised:
        return True
    if "token" in normalised and not normalised.endswith("tokens"):
        return True
    return any(
        token in normalised
        for token in ("secret", "credential", "password", "privatekey")
    )


def _reject_plaintext_secrets(payload: Any, *, path: tuple[str, ...] = ()) -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            key_text = str(key)
            location = ".".join((*path, key_text))
            if _is_plaintext_key_field(key_text) and value is not None:
                raise ApiConfigError(
                    "API_CONFIG_ERROR: plaintext API key field "
                    f"'{location}' is not allowed; use api_key_env and an environment variable"
                )
            _reject_plaintext_secrets(value, path=(*path, key_text))
    elif isinstance(payload, list):
        for index, value in enumerate(payload):
            _reject_plaintext_secrets(value, path=(*path, f"[{index}]"))
    elif isinstance(payload, str) and _SECRET_VALUE_PATTERN.search(payload):
        location = ".".join(path) or "<root>"
        raise ApiConfigError(
            "API_CONFIG_ERROR: a value that looks like a plaintext API key was found at "
            f"'{location}'; use api_key_env and an environment variable"
        )


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_bool_number(
    value: Any, name: str, *, minimum: float = 0.0, maximum: float | None = None
) -> float:
    if not _is_number(value) or not math.isfinite(float(value)):
        raise ApiConfigError(f"API_CONFIG_ERROR: {name} must be a number")
    number = float(value)
    if number < minimum or (maximum is not None and number > maximum):
        if maximum is None:
            raise ApiConfigError(f"API_CONFIG_ERROR: {name} must be >= {minimum:g}")
        raise ApiConfigError(
            f"API_CONFIG_ERROR: {name} must be between {minimum:g} and {maximum:g}"
        )
    return number


def _require_int_value(
    value: Any, name: str, *, minimum: int = 0, maximum: int | None = None
) -> int:
    if not _is_int(value):
        raise ApiConfigError(f"API_CONFIG_ERROR: {name} must be an integer")
    number = int(value)
    if number < minimum or (maximum is not None and number > maximum):
        if maximum is None:
            raise ApiConfigError(f"API_CONFIG_ERROR: {name} must be >= {minimum}")
        raise ApiConfigError(
            f"API_CONFIG_ERROR: {name} must be between {minimum} and {maximum}"
        )
    return number


def _validate_base_url(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ApiConfigError("API_CONFIG_ERROR: base_url must be a non-empty URL")
    text = value.strip().rstrip("/")
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ApiConfigError(
            "API_CONFIG_ERROR: base_url must be an absolute http:// or https:// URL"
        )
    return text


def _validate_pricing(raw: Mapping[str, Any]) -> PricingConfig:
    defaults = PricingConfig()
    currency = raw.get("currency", defaults.currency)
    if not isinstance(currency, str) or not currency.strip():
        raise ApiConfigError("API_CONFIG_ERROR: pricing.currency must be a non-empty string")
    rates: dict[str, float | None] = {}
    for name in (
        "input_cache_miss_per_1m_tokens",
        "input_cache_hit_per_1m_tokens",
        "output_per_1m_tokens",
    ):
        value = raw.get(name)
        if value is None:
            rates[name] = None
        else:
            rates[name] = _require_bool_number(value, f"pricing.{name}")
    pricing_source = raw.get("pricing_source", defaults.pricing_source)
    if not isinstance(pricing_source, str) or not pricing_source.strip():
        raise ApiConfigError("API_CONFIG_ERROR: pricing.pricing_source must be a string")
    pricing_note = raw.get("pricing_note", defaults.pricing_note)
    if not isinstance(pricing_note, str):
        raise ApiConfigError("API_CONFIG_ERROR: pricing.pricing_note must be a string")
    return PricingConfig(
        currency=currency.strip(),
        input_cache_miss_per_1m_tokens=rates["input_cache_miss_per_1m_tokens"],
        input_cache_hit_per_1m_tokens=rates["input_cache_hit_per_1m_tokens"],
        output_per_1m_tokens=rates["output_per_1m_tokens"],
        pricing_source=pricing_source.strip(),
        pricing_note=pricing_note,
    )


def _validate_glossary(raw: Any) -> dict[str, str]:
    """Validate ``translation.glossary`` (English key/root -> fixed Chinese)."""

    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ApiConfigError(
            "API_CONFIG_ERROR: translation.glossary must be an object mapping "
            "strings to strings"
        )
    glossary: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ApiConfigError(
                "API_CONFIG_ERROR: translation.glossary keys and values must be strings"
            )
        glossary[key] = value
    return glossary


def _validate_config(config: ApiConfig) -> ApiConfig:
    if config.backend is not None and config.backend not in {"mock", "deepseek"}:
        raise ApiConfigError(
            "API_CONFIG_ERROR: backend must be 'mock' or 'deepseek'"
        )
    if not isinstance(config.api_key_env, str) or not config.api_key_env.strip():
        raise ApiConfigError("API_CONFIG_ERROR: api_key_env must be a non-empty string")
    if not isinstance(config.model, str) or not config.model.strip():
        raise ApiConfigError("API_CONFIG_ERROR: model must be a non-empty string")
    timeout_seconds = _require_bool_number(
        config.timeout_seconds, "timeout_seconds"
    )
    if timeout_seconds <= 0:
        raise ApiConfigError("API_CONFIG_ERROR: timeout_seconds must be > 0")
    return replace(
        config,
        glossary=_validate_glossary(config.glossary),
        base_url=_validate_base_url(config.base_url),
        api_key_env=config.api_key_env.strip(),
        model=config.model.strip(),
        batch_size=_require_int_value(config.batch_size, "batch_size", minimum=1),
        max_concurrency=_require_int_value(
            config.max_concurrency, "max_concurrency", minimum=1
        ),
        timeout_seconds=timeout_seconds,
        max_retries=_require_int_value(config.max_retries, "max_retries", minimum=0),
        temperature=_require_bool_number(
            config.temperature, "temperature", minimum=0.0, maximum=2.0
        ),
        max_tokens=_require_int_value(config.max_tokens, "max_tokens", minimum=1),
        request_interval_seconds=_require_bool_number(
            config.request_interval_seconds, "request_interval_seconds"
        ),
        max_total_tokens=(
            None
            if config.max_total_tokens is None
            else _require_int_value(
                config.max_total_tokens, "max_total_tokens", minimum=0
            )
        ),
        max_estimated_cost_cny=(
            None
            if config.max_estimated_cost_cny is None
            else _require_bool_number(
                config.max_estimated_cost_cny, "max_estimated_cost_cny"
            )
        ),
    )


def _raw_config_to_api_config(
    translation: Mapping[str, Any],
    pricing: Mapping[str, Any],
    base: ApiConfig | None = None,
) -> ApiConfig:
    defaults = base or ApiConfig()
    backend = translation.get("backend", defaults.backend)
    if backend is not None and not isinstance(backend, str):
        raise ApiConfigError("API_CONFIG_ERROR: translation.backend must be a string")
    api_key_env = translation.get("api_key_env", defaults.api_key_env)
    model = translation.get("model", defaults.model)
    base_url = translation.get("base_url", defaults.base_url)
    batch_size = translation.get("batch_size", defaults.batch_size)
    max_concurrency = translation.get("max_concurrency", defaults.max_concurrency)
    timeout_seconds = translation.get("timeout_seconds", defaults.timeout_seconds)
    max_retries = translation.get("max_retries", defaults.max_retries)
    temperature = translation.get("temperature", defaults.temperature)
    max_tokens = translation.get("max_tokens", defaults.max_tokens)
    request_interval_seconds = translation.get(
        "request_interval_seconds", defaults.request_interval_seconds
    )
    max_total_tokens = translation.get(
        "max_total_tokens", defaults.max_total_tokens
    )
    max_estimated_cost_cny = translation.get(
        "max_estimated_cost_cny", defaults.max_estimated_cost_cny
    )
    glossary = translation.get("glossary", defaults.glossary)
    return _validate_config(
        ApiConfig(
            backend=backend.strip() if isinstance(backend, str) else backend,
            api_key_env=api_key_env,
            model=model,
            base_url=base_url,
            batch_size=batch_size,
            max_concurrency=max_concurrency,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            temperature=temperature,
            max_tokens=max_tokens,
            request_interval_seconds=request_interval_seconds,
            max_total_tokens=max_total_tokens,
            max_estimated_cost_cny=max_estimated_cost_cny,
            glossary=glossary,
            pricing=_validate_pricing(pricing),
        )
    )


def load_api_config(path: str | os.PathLike[str] | None = None) -> ApiConfig:
    """Load JSON configuration; no file means built-in DeepSeek defaults.

    The returned object only stores the API-key environment-variable *name*.
    Any plaintext key field/value is rejected without echoing the secret.
    """

    if path is None:
        return _validate_config(ApiConfig())
    config_path = Path(path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ApiConfigError(
            f"API_CONFIG_ERROR: config file not found: {config_path.as_posix()}"
        ) from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ApiConfigError(
            f"API_CONFIG_ERROR: cannot read config file {config_path.as_posix()}: {exc}"
        ) from exc
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ApiConfigError(
            f"API_CONFIG_ERROR: invalid config JSON: {exc.msg} "
            f"(line {exc.lineno}, column {exc.colno})"
        ) from exc
    if not isinstance(payload, dict):
        raise ApiConfigError("API_CONFIG_ERROR: config top-level value must be an object")
    _reject_plaintext_secrets(payload)
    translation = payload.get("translation", {})
    pricing = payload.get("pricing", {})
    if translation is None:
        translation = {}
    if pricing is None:
        pricing = {}
    if not isinstance(translation, dict):
        raise ApiConfigError("API_CONFIG_ERROR: 'translation' must be an object")
    if not isinstance(pricing, dict):
        raise ApiConfigError("API_CONFIG_ERROR: 'pricing' must be an object")
    return _raw_config_to_api_config(translation, pricing)


def apply_api_overrides(config: ApiConfig, overrides: Mapping[str, Any]) -> ApiConfig:
    """Return a validated copy with non-None runtime/CLI overrides applied."""

    allowed = {
        "backend",
        "api_key_env",
        "model",
        "base_url",
        "batch_size",
        "max_concurrency",
        "timeout_seconds",
        "max_retries",
        "temperature",
        "max_tokens",
        "request_interval_seconds",
        "max_total_tokens",
        "max_estimated_cost_cny",
    }
    values: dict[str, Any] = {}
    for key, value in overrides.items():
        if key in allowed and value is not None:
            values[key] = value
    return _validate_config(replace(config, **values))


def effective_backend(config: ApiConfig) -> str:
    return config.backend or "mock"


def estimate_cost_cny(
    pricing: PricingConfig,
    *,
    prompt_cache_hit_tokens: int,
    prompt_cache_miss_tokens: int,
    completion_tokens: int,
) -> float | None:
    """Estimate cost from user-configured rates; return None when incomplete."""

    missing = pricing.missing_fields(
        prompt_cache_hit_tokens=prompt_cache_hit_tokens
    )
    if missing:
        return None
    assert pricing.input_cache_miss_per_1m_tokens is not None
    assert pricing.output_per_1m_tokens is not None
    hit_rate = pricing.input_cache_hit_per_1m_tokens or 0.0
    cost = (
        prompt_cache_miss_tokens / 1_000_000.0
        * pricing.input_cache_miss_per_1m_tokens
        + prompt_cache_hit_tokens / 1_000_000.0 * hit_rate
        + completion_tokens / 1_000_000.0 * pricing.output_per_1m_tokens
    )
    return cost


def _stdin_is_interactive() -> bool:
    try:
        isatty = getattr(sys.stdin, "isatty", None)
        return bool(isatty and isatty())
    except Exception:
        return False


def resolve_api_key(
    config: ApiConfig,
    *,
    explicit_key: str | None = None,
    environ: Mapping[str, str] | None = None,
    allow_interactive: bool = True,
) -> str:
    """Resolve a key with the stage-3 precedence; never log or echo the value.

    Precedence: explicit runtime value -> DEEPSEEK_API_KEY -> configured
    api_key_env -> interactive getpass (only for a real terminal).
    """

    if isinstance(explicit_key, str) and explicit_key.strip():
        return explicit_key.strip()
    env = os.environ if environ is None else environ
    checked: list[str] = ["DEEPSEEK_API_KEY"]
    global_value = env.get("DEEPSEEK_API_KEY", "")
    if isinstance(global_value, str) and global_value.strip():
        return global_value.strip()
    configured_env = config.api_key_env or DEFAULT_API_KEY_ENV
    if configured_env not in checked:
        checked.append(configured_env)
    configured_value = env.get(configured_env, "")
    if isinstance(configured_value, str) and configured_value.strip():
        return configured_value.strip()
    if allow_interactive and _stdin_is_interactive():
        try:
            entered = getpass.getpass("DeepSeek API key: ")
        except (EOFError, KeyboardInterrupt):
            entered = ""
        if isinstance(entered, str) and entered.strip():
            return entered.strip()
    raise ApiKeyMissingError(checked)


__all__ = [
    "ApiConfig",
    "ApiConfigError",
    "ApiKeyMissingError",
    "DEFAULT_API_KEY_ENV",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_DEEPSEEK_BASE_URL",
    "DEFAULT_DEEPSEEK_MODEL",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_REQUEST_INTERVAL_SECONDS",
    "DEFAULT_TEMPERATURE",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEEPSEEK_PROMPT_VERSION",
    "PricingConfig",
    "apply_api_overrides",
    "effective_backend",
    "estimate_cost_cny",
    "load_api_config",
    "resolve_api_key",
]
