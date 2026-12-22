"""Stage-3 integration tests: CLI, batching, caching, budgets and reporting.

All HTTP interaction is local (``httpx.MockTransport`` or a loopback HTTP
server created per test).  An autouse guard blocks every non-loopback request.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from main import run_cli
from src.api_config import DEEPSEEK_PROMPT_VERSION, ApiConfig, PricingConfig
from src.cache import TranslationCache, make_backend_cache_key, make_cache_key
from src.deepseek_client import DeepSeekTranslator
from src.jar_scanner import scan_paths
from src.report import write_reports
from src.translation_report import TranslationOptions, run_translation_command
from src.translator import MockTranslator


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MAIN = PROJECT_ROOT / "main.py"
USAGE = {
    "prompt_tokens": 100,
    "completion_tokens": 50,
    "total_tokens": 150,
    "prompt_cache_hit_tokens": 20,
    "prompt_cache_miss_tokens": 80,
}
SECRET = "sk-e2e-secret-key-should-never-be-written"


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch):
    """Fail any accidental request that is not loopback; tests stay offline."""

    original = httpx.HTTPTransport.handle_request
    allowed_hosts = {"127.0.0.1", "localhost", "::1"}

    def guarded(self, request):
        if request.url.host not in allowed_hosts:
            raise AssertionError(f"external network access is forbidden in tests: {request.url}")
        return original(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guarded)


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _make_scan(jar_factory, tmp_path: Path, values: dict[str, Any]):
    jar = jar_factory(
        "examplemod.jar",
        {
            "META-INF/mods.toml": 'modId="examplemod"\n',
            "assets/examplemod/lang/en_us.json": _json_text(values),
        },
    )
    report = scan_paths([jar])
    scan_dir = tmp_path / "scan"
    write_reports(report, scan_dir)
    return jar, scan_dir / "scan_report.json"


def _values(count: int) -> dict[str, str]:
    return {f"key{i}": f"Translatable source value number {i}." for i in range(1, count + 1)}


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _results(out: Path) -> dict[str, Any]:
    return _read_json(out / "translation_results.json")


def _usage(out: Path) -> dict[str, Any]:
    return _read_json(out / "api_usage.json")


def _progress(out: Path) -> dict[str, Any]:
    return _read_json(out / "translation_progress.json")


def _draft(out: Path) -> Path:
    return out / "translated" / "examplemod" / "zh_cn.json"


def _fingerprint(path: Path) -> tuple[str, int, int]:
    info = path.stat()
    return hashlib.sha256(path.read_bytes()).hexdigest(), info.st_size, info.st_mtime_ns


def _guarded_subprocess_env(tmp_path: Path, api_key: str) -> dict[str, str]:
    """Environment whose sitecustomize also blocks non-loopback httpx requests."""

    guard_dir = tmp_path / "subprocess-guard"
    guard_dir.mkdir(exist_ok=True)
    sitecustomize = guard_dir / "sitecustomize.py"
    if not sitecustomize.exists():
        sitecustomize.write_text(
            "\n".join(
                [
                    "import httpx",
                    "_original = httpx.HTTPTransport.handle_request",
                    "def _guarded(self, request):",
                    "    if request.url.host not in {'127.0.0.1', 'localhost', '::1'}:",
                    "        raise RuntimeError('external network access blocked in test subprocess')",
                    "    return _original(self, request)",
                    "httpx.HTTPTransport.handle_request = _guarded",
                    "",
                ]
            ),
            encoding="utf-8",
        )
    env = os.environ.copy()
    env["DEEPSEEK_API_KEY"] = api_key
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        str(guard_dir) + (os.pathsep + existing if existing else "")
    )
    return env


def _payload_from_body(body: dict[str, Any]) -> dict[str, Any]:
    return json.loads(body["messages"][1]["content"])


def _echo_translations(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "index": item["index"],
            "key": item["key"],
            "translated_text": "[ZH_CN] " + item["source_text"],
        }
        for item in payload["items"]
    ]


def _chat_payload(
    translations: list[dict[str, Any]],
    *,
    usage: Any = USAGE,
    finish_reason: str = "stop",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "local-request",
        "choices": [
            {
                "finish_reason": finish_reason,
                "message": {
                    "role": "assistant",
                    "content": json.dumps({"translations": translations}, ensure_ascii=False),
                },
            }
        ],
    }
    if usage is not None:
        payload["usage"] = usage
    return payload


class _APIState:
    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []
        self.response_fn: Callable[[dict[str, Any], int, httpx.Request], httpx.Response] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(request)
        self.bodies.append(body)
        if self.response_fn is not None:
            return self.response_fn(body, len(self.bodies), request)
        return httpx.Response(200, json=_chat_payload(_echo_translations(_payload_from_body(body))))


def _echo_transport(state: _APIState | None = None) -> _APIState:
    return state if state is not None else _APIState()


def _make_translator(
    state: _APIState,
    *,
    pricing: PricingConfig | None = None,
    max_retries: int = 4,
    delays: list[float] | None = None,
    **kwargs: Any,
) -> DeepSeekTranslator:
    config = ApiConfig(pricing=pricing or PricingConfig())
    options: dict[str, Any] = {
        "api_key": SECRET,
        "config": config,
        "transport": httpx.MockTransport(state),
        "sleep_fn": (delays if delays is not None else []).append,
        "rng": random.Random(7),
        "max_retries": max_retries,
    }
    options.update(kwargs)
    return DeepSeekTranslator(**options)


def _run_injected(
    report_path: Path,
    output: Path,
    state: _APIState,
    **option_overrides: Any,
) -> int:
    options = dict(
        input_path=report_path,
        output_dir=output,
        backend="deepseek",
        batch_size=2,
        max_concurrency=1,
    )
    options.update(option_overrides)
    max_retries = options.pop("_max_retries", None)
    translator_kwargs: dict[str, Any] = {}
    if max_retries is not None:
        translator_kwargs["max_retries"] = max_retries
    return run_translation_command(
        TranslationOptions(**options),
        backend=_make_translator(state, **translator_kwargs),
    )


class _LocalAPIServer:
    """Loopback DeepSeek-compatible /chat/completions server for CLI tests."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.auth_headers: list[str] = []
        self.paths: list[str] = []
        self.response_fn: Callable[[dict[str, Any], int], tuple[int, dict[str, Any], dict[str, str]]] | None = None
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - stdlib callback name
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw)
                except Exception:
                    body = {}
                with owner._lock:
                    owner.bodies.append(body)
                    owner.auth_headers.append(self.headers.get("Authorization", ""))
                    owner.paths.append(self.path)
                    attempt = len(owner.bodies)
                try:
                    if owner.response_fn is not None:
                        status, payload, extra = owner.response_fn(body, attempt)
                    else:
                        status, payload, extra = (
                            200,
                            _chat_payload(_echo_translations(_payload_from_body(body))),
                            {},
                        )
                except Exception as exc:  # keep the server alive for failure tests
                    status, payload, extra = (
                        500,
                        {"error": {"message": f"test server error: {exc}"}},
                        {},
                    )
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                for key, value in extra.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, fmt, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def local_api():
    server = _LocalAPIServer()
    try:
        yield server
    finally:
        server.close()


# ---------------------------------------------------------------------------
# CLI guard rails: missing key, dry-run, real local API
# ---------------------------------------------------------------------------


def test_cli_missing_api_key_fails_before_any_request(jar_factory, tmp_path, local_api, monkeypatch, capsys):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(2))
    output = tmp_path / "no-key-out"
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    rc = run_cli(
        [
            "translate",
            str(report_path),
            "--output",
            str(output),
            "--backend",
            "deepseek",
            "--base-url",
            local_api.base_url,
            "--batch-size",
            "2",
        ]
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert "API_KEY_MISSING: DEEPSEEK_API_KEY is not set" in captured.err
    assert local_api.bodies == []
    assert not output.exists()


def test_cli_dry_run_prints_batches_and_sends_nothing(jar_factory, tmp_path, local_api, monkeypatch, capsys):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(5))
    output = tmp_path / "dry-run-out"
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    rc = run_cli(
        [
            "translate",
            str(report_path),
            "--output",
            str(output),
            "--backend",
            "deepseek",
            "--base-url",
            local_api.base_url,
            "--batch-size",
            "2",
            "--limit",
            "3",
            "--dry-run",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert local_api.bodies == []
    assert not output.exists()
    for fragment in (
        "Dry run: no requests sent; no files written.",
        "Backend: deepseek",
        "Total translatable items: 5",
        "Limit: 3",
        "Selected items: 3",
        "Planned items: 3",
        "Planned keys: 3",
        "Planned batches: 2",
        "Batch 1: 2 item(s)",
        "Batch 2: 1 item(s)",
        "examplemod:key1",
        "examplemod:key3",
    ):
        assert fragment in captured.out, fragment
    assert "examplemod:key4" not in captured.out


def test_cached_deepseek_run_without_api_key_needs_no_request(
    jar_factory, tmp_path, local_api, monkeypatch
):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(2))
    output = tmp_path / "cached-no-key"
    monkeypatch.setenv("DEEPSEEK_API_KEY", SECRET)
    command = [
        "translate",
        str(report_path),
        "--output",
        str(output),
        "--backend",
        "deepseek",
        "--base-url",
        local_api.base_url,
        "--batch-size",
        "2",
    ]
    assert run_cli(command) == 0
    assert len(local_api.bodies) == 1
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert run_cli(command) == 0
    assert len(local_api.bodies) == 1
    payload = _results(output)
    assert payload["summary"]["cached"] == 2
    assert payload["summary"]["translated"] == 0
    assert payload["api_usage"]["requests"] == 0


def test_cli_deepseek_end_to_end_cache_hit_force_and_reports(jar_factory, tmp_path, local_api, monkeypatch, capsys):
    jar, report_path = _make_scan(jar_factory, tmp_path, _values(4))
    jar_before = _fingerprint(jar)
    report_before = report_path.read_bytes()
    output = tmp_path / "deepseek-out"
    monkeypatch.setenv("DEEPSEEK_API_KEY", SECRET)
    command = [
        "translate",
        str(report_path),
        "--output",
        str(output),
        "--backend",
        "deepseek",
        "--base-url",
        local_api.base_url,
        "--batch-size",
        "2",
        "--max-concurrency",
        "1",
        "--max-retries",
        "1",
    ]
    assert run_cli(command) == 0
    first = _results(output)
    assert first["summary"]["translated"] == 4
    assert first["model_name"] == "deepseek-flash"
    assert first["prompt_version"] == "stage4-prompt-v1"
    assert first["backend"] == "deepseek"
    assert first["stopped_reason"] is None
    assert first["api_usage"]["requests"] == 2
    assert len(local_api.bodies) == 2
    assert all(body["model"] == "deepseek-flash" for body in local_api.bodies)
    assert all(body["response_format"] == {"type": "json_object"} for body in local_api.bodies)
    assert local_api.paths == ["/chat/completions", "/chat/completions"]
    assert local_api.auth_headers[0] == f"Bearer {SECRET}"
    assert all(len(_payload_from_body(body)["items"]) <= 2 for body in local_api.bodies)

    assert _draft(output).is_file()
    assert _draft(output).read_text(encoding="utf-8").count("[ZH_CN] ") == 4
    usage = _usage(output)
    for field in (
        "backend",
        "model",
        "prompt_version",
        "requests",
        "successful_requests",
        "failed_requests",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "prompt_cache_hit_tokens",
        "prompt_cache_miss_tokens",
        "estimated_cost_cny",
        "pricing_source",
        "stopped_reason",
    ):
        assert field in usage
    assert usage["requests"] == 2
    assert usage["successful_requests"] == 2
    assert usage["failed_requests"] == 0
    assert usage["prompt_tokens"] == 200
    assert usage["completion_tokens"] == 100
    assert usage["total_tokens"] == 300
    assert usage["prompt_cache_hit_tokens"] == 40
    assert usage["prompt_cache_miss_tokens"] == 160
    assert usage["estimated_cost_cny"] is None
    assert usage["pricing_source"] == "user_config_or_unknown"
    progress = _progress(output)
    assert progress["backend"] == "deepseek"
    assert progress["completed_keys"] == ["key1", "key2", "key3", "key4"]
    assert progress["failed_keys"] == []
    assert _read_json(output / "failed_translations.json")["items"] == []
    assert _read_json(output / "translation_jobs.json")["jobs"].__len__() == 4
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    for fragment in (
        "## API Usage",
        "- Backend: deepseek",
        "- Model: deepseek-flash",
        "- Prompt version: stage4-prompt-v1",
        "- Requests: 2",
        "- Successful requests: 2",
        "- Failed requests: 0",
        "- Prompt tokens: 200",
        "- Completion tokens: 100",
        "- Total tokens: 300",
        "- Cache hit tokens: 40",
        "- Cache miss tokens: 160",
        "- Estimated cost: unknown",
        "- Stopped reason: none",
        "## Failed Items",
        "无",
    ):
        assert fragment in markdown, fragment

    cache_payload = _read_json(output / "translation_cache.json")
    assert cache_payload["backend"] == "deepseek"
    assert cache_payload["model_name"] == "deepseek-flash"
    assert cache_payload["prompt_version"] == "stage4-prompt-v1"
    assert len(cache_payload["entries"]) == 4
    for key, entry in cache_payload["entries"].items():
        assert key == make_cache_key(
            entry["modid"],
            entry["language_key"],
            entry["source_text"],
            entry["target_language"],
            entry["model_name"],
            entry["prompt_version"],
            backend="deepseek",
        )
    created = {key: entry["created_at"] for key, entry in cache_payload["entries"].items()}

    # Second identical run: all cache hits, zero HTTP requests, no API key use.
    assert run_cli(command) == 0
    assert len(local_api.bodies) == 2
    second = _results(output)
    assert second["summary"]["cached"] == 4
    assert second["summary"]["translated"] == 0
    assert second["api_usage"]["requests"] == 0
    assert second["api_usage"]["successful_requests"] == 0
    assert second["api_usage"]["failed_requests"] == 0
    assert {
        key: entry["created_at"]
        for key, entry in _read_json(output / "translation_cache.json")["entries"].items()
    } == created
    assert _progress(output)["completed_keys"] == ["key1", "key2", "key3", "key4"]

    # --force-translate ignores successful cache entries and re-requests.
    assert run_cli(command + ["--force-translate"]) == 0
    assert len(local_api.bodies) == 4
    forced = _results(output)
    assert forced["summary"]["translated"] == 4
    assert forced["summary"]["cached"] == 0
    assert forced["api_usage"]["requests"] == 2
    assert _draft(output).read_text(encoding="utf-8").count("[ZH_CN] ") == 4

    # Safety: secret never appears in any output file, report, cache, usage or log.
    for path in output.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="ignore")
            assert SECRET not in text, path
            assert "Authorization" not in text, path
            assert "Bearer " not in text, path
    stdout = capsys.readouterr()
    assert SECRET not in stdout.out and SECRET not in stdout.err
    assert _fingerprint(jar) == jar_before
    assert report_path.read_bytes() == report_before


def test_limit_only_limits_new_items_and_cache_hits_still_reported(jar_factory, tmp_path, local_api, monkeypatch):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(5))
    monkeypatch.setenv("DEEPSEEK_API_KEY", SECRET)
    cache_file = tmp_path / "shared-cache" / "translation_cache.json"
    base = [
        "translate",
        str(report_path),
        "--backend",
        "deepseek",
        "--base-url",
        local_api.base_url,
        "--batch-size",
        "2",
        "--max-concurrency",
        "1",
        "--limit",
        "2",
        "--cache-file",
        str(cache_file),
    ]
    out1, out2, out3, out4 = (tmp_path / f"limit-{index}" for index in range(1, 5))
    assert run_cli(base + ["--output", str(out1)]) == 0
    assert _results(out1)["summary"]["translated"] == 2
    assert _results(out1)["summary"]["total_items"] == 2
    assert len(local_api.bodies) == 1
    assert _draft(out1).read_text(encoding="utf-8").count("[ZH_CN] ") == 2

    # Same limit after the first two are cached: cache hits are still reported
    # and do not consume the new-item budget, so key3/key4 are newly processed.
    assert run_cli(base + ["--output", str(out2)]) == 0
    second = _results(out2)
    assert second["summary"]["cached"] == 2
    assert second["summary"]["translated"] == 2
    assert second["summary"]["total_items"] == 4
    assert len(local_api.bodies) == 2

    # Now four cached hits are reported plus the last new item (key5) under the
    # same --limit 2 (the limit only bounds new work).
    assert run_cli(base + ["--output", str(out3)]) == 0
    third = _results(out3)
    assert third["summary"]["cached"] == 4
    assert third["summary"]["translated"] == 1
    assert third["summary"]["total_items"] == 5
    assert len(local_api.bodies) == 3
    draft3 = _read_json(_draft(out3))
    assert list(draft3) == ["key1", "key2", "key3", "key4", "key5"]
    assert draft3["key1"].startswith("[ZH_CN] ")
    assert draft3["key5"].startswith("[ZH_CN] ")

    # A fourth run sees only cache hits; the limit does not reduce their report.
    assert run_cli(base + ["--output", str(out4)]) == 0
    fourth = _results(out4)
    assert fourth["summary"]["cached"] == 5
    assert fourth["summary"]["translated"] == 0
    assert fourth["summary"]["total_items"] == 5
    assert len(local_api.bodies) == 3


def test_real_subprocess_cli_deepseek_and_partial_failure(jar_factory, tmp_path, local_api):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(4))
    env = _guarded_subprocess_env(tmp_path, SECRET)
    output = tmp_path / "subprocess-deepseek"
    completed = subprocess.run(
        [
            sys.executable,
            str(MAIN),
            "translate",
            str(report_path),
            "--output",
            str(output),
            "--backend",
            "deepseek",
            "--base-url",
            local_api.base_url,
            "--batch-size",
            "2",
            "--max-concurrency",
            "1",
            "--max-retries",
            "0",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert _results(output)["summary"]["translated"] == 4
    assert _usage(output)["requests"] == 2
    assert SECRET not in completed.stdout and SECRET not in completed.stderr

    # Partial failure with a real CLI exit code 0 (one batch succeeds, one 401).
    calls = {"n": 0}

    def partial(body, attempt):
        calls["n"] += 1
        if calls["n"] == 2:
            return (
                401,
                {"error": {"message": "bad key for second batch"}},
                {"x-request-id": "req-local-401"},
            )
        return 200, _chat_payload(_echo_translations(_payload_from_body(body))), {}

    local_api.response_fn = partial
    partial_out = tmp_path / "subprocess-partial"
    completed2 = subprocess.run(
        [
            sys.executable,
            str(MAIN),
            "translate",
            str(report_path),
            "--output",
            str(partial_out),
            "--backend",
            "deepseek",
            "--base-url",
            local_api.base_url,
            "--batch-size",
            "2",
            "--max-concurrency",
            "1",
            "--max-retries",
            "0",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert completed2.returncode == 0, completed2.stderr
    partial_payload = _results(partial_out)
    assert partial_payload["summary"]["translated"] == 2
    assert partial_payload["summary"]["failed"] == 2
    assert partial_payload["stopped_reason"] is None
    assert partial_payload["api_usage"]["requests"] == 2
    assert partial_payload["api_usage"]["successful_requests"] == 1
    assert partial_payload["api_usage"]["failed_requests"] == 1
    failed = [item for item in partial_payload["results"] if item["status"] == "failed"]
    assert len(failed) == 2
    assert {item["error_code"] for item in failed} == {"authentication_failed"}
    assert {item["http_status"] for item in failed} == {401}
    assert {item["retry_count"] for item in failed} == {0}
    assert {item["request_id"] for item in failed} == {"req-local-401"}
    assert {item["model"] for item in failed} == {"deepseek-flash"}
    assert {item["batch_size"] for item in failed} == {2}
    assert _progress(partial_out)["failed_keys"] == ["key3", "key4"]
    assert _progress(partial_out)["completed_keys"] == ["key1", "key2"]
    assert len(_read_json(partial_out / "failed_translations.json")["items"]) == 2
    markdown = (partial_out / "translation_summary.md").read_text(encoding="utf-8")
    assert "## Failed Items" in markdown
    assert "- error_code: authentication_failed" in markdown
    assert "- retry_count: 0" in markdown

    # All-failed run exits 1 and leaves no draft.
    local_api.response_fn = lambda body, attempt: (
        401,
        {"error": {"message": "all requests unauthorized"}},
        {},
    )
    all_fail_out = tmp_path / "subprocess-all-fail"
    completed3 = subprocess.run(
        [
            sys.executable,
            str(MAIN),
            "translate",
            str(report_path),
            "--output",
            str(all_fail_out),
            "--backend",
            "deepseek",
            "--base-url",
            local_api.base_url,
            "--batch-size",
            "2",
            "--max-concurrency",
            "1",
            "--max-retries",
            "0",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert completed3.returncode == 1, completed3.stderr
    assert _results(all_fail_out)["summary"]["failed"] == 4
    assert not _draft(all_fail_out).exists()
    assert _read_json(all_fail_out / "translation_cache.json")["entries"] == {}


def test_config_and_cli_overrides_use_configured_api_key_env(jar_factory, tmp_path, local_api, monkeypatch):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(2))
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "translation": {
                    "backend": "deepseek",
                    "api_key_env": "MY_CUSTOM_DS_KEY",
                    "model": "config-model",
                    "base_url": local_api.base_url,
                    "batch_size": 2,
                    "max_concurrency": 1,
                    "max_retries": 0,
                    "temperature": 0.2,
                    "max_tokens": 1234,
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("MY_CUSTOM_DS_KEY", SECRET)
    output = tmp_path / "config-out"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--config",
                str(config_path),
                "--model",
                "cli-model",
                "--batch-size",
                "1",
            ]
        )
        == 0
    )
    assert local_api.auth_headers == [f"Bearer {SECRET}"] * 2
    assert [body["model"] for body in local_api.bodies] == ["cli-model", "cli-model"]
    assert [body["max_tokens"] for body in local_api.bodies] == [1234, 1234]
    assert [body["temperature"] for body in local_api.bodies] == [0.2, 0.2]
    payload = _results(output)
    assert payload["model_name"] == "cli-model"
    assert payload["prompt_version"] == "stage4-prompt-v1"
    assert _read_json(output / "translation_cache.json")["model_name"] == "cli-model"


def test_cli_config_pricing_cost_budget_and_api_key_env_override(
    jar_factory, tmp_path, local_api, monkeypatch, capsys
):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(3))
    config_path = tmp_path / "priced-config.json"
    config_path.write_text(
        json.dumps(
            {
                "translation": {
                    "backend": "deepseek",
                    "api_key_env": "WRONG_KEY_NAME",
                    "model": "deepseek-flash",
                    "base_url": local_api.base_url,
                    "batch_size": 1,
                    "max_concurrency": 1,
                    "max_retries": 0,
                    "max_estimated_cost_cny": 0.0001,
                },
                "pricing": {
                    "currency": "CNY",
                    "input_cache_miss_per_1m_tokens": 1.0,
                    "input_cache_hit_per_1m_tokens": 0.5,
                    "output_per_1m_tokens": 2.0,
                    "pricing_source": "user_config_or_official_page",
                    "pricing_note": "test prices, not official",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("WRONG_KEY_NAME", raising=False)
    monkeypatch.setenv("CLI_KEY_NAME", SECRET)
    output = tmp_path / "priced-out"
    assert (
        run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--config",
                str(config_path),
                "--api-key-env",
                "CLI_KEY_NAME",
            ]
        )
        == 0
    )
    assert local_api.auth_headers == [f"Bearer {SECRET}"]
    assert len(local_api.bodies) == 1
    payload = _results(output)
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["failed"] == 2
    assert payload["stopped_reason"] == "budget_exceeded"
    usage = _usage(output)
    assert usage["estimated_cost_cny"] == pytest.approx(0.00019)
    assert usage["pricing_source"] == "user_config_or_official_page"
    assert usage["pricing_configured"] is True
    assert usage["requests"] == 1
    assert usage["stopped_reason"] == "budget_exceeded"
    assert "pricing_note" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# In-process orchestration: failures, budgets, fallback, progress, isolation
# ---------------------------------------------------------------------------


def test_batch_failure_isolation_and_report_details(jar_factory, tmp_path):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(4))
    state = _APIState()

    def response(body, attempt, request):
        if attempt == 2:
            return httpx.Response(
                401,
                json={"error": {"message": "bad key for second batch"}},
                headers={"x-request-id": "req-401-batch2"},
            )
        return httpx.Response(
            200, json=_chat_payload(_echo_translations(_payload_from_body(body)))
        )

    state.response_fn = response
    output = tmp_path / "batch-failure"
    assert _run_injected(report_path, output, state) == 0
    assert len(state.requests) == 2
    payload = _results(output)
    assert payload["summary"]["translated"] == 2
    assert payload["summary"]["failed"] == 2
    assert payload["summary"]["cached"] == 0
    assert payload["summary"]["validation_errors"] == 0
    failed = [item for item in payload["results"] if item["status"] == "failed"]
    assert {item["key"] for item in failed} == {"key3", "key4"}
    for item in failed:
        assert item["error_code"] == "authentication_failed"
        assert item["http_status"] == 401
        assert item["retry_count"] == 0
        assert item["request_id"] == "req-401-batch2"
        assert item["model"] == "deepseek-flash"
        assert item["batch_size"] == 2
        assert "authentication" in item["message"].lower()
        assert item["translated_text"] is None
        assert item["validation"]["passed"] is False
    draft = _read_json(_draft(output))
    assert draft["key1"].startswith("[ZH_CN] ")
    assert draft["key2"].startswith("[ZH_CN] ")
    assert draft["key3"] == "Translatable source value number 3."
    assert draft["key4"] == "Translatable source value number 4."
    assert len(_read_json(output / "translation_cache.json")["entries"]) == 2
    usage = _usage(output)
    assert usage["requests"] == 2
    assert usage["successful_requests"] == 1
    assert usage["failed_requests"] == 1
    assert usage["retries"] == 0
    progress = _progress(output)
    assert progress["completed_keys"] == ["key1", "key2"]
    assert progress["failed_keys"] == ["key3", "key4"]
    failed_payload = _read_json(output / "failed_translations.json")
    assert [item["key"] for item in failed_payload["items"]] == ["key3", "key4"]
    assert all(item["http_status"] == 401 for item in failed_payload["items"])
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    for fragment in (
        "## API Usage",
        "- Requests: 2",
        "- Successful requests: 1",
        "- Failed requests: 1",
        "## Failed Items",
        "- modid: examplemod",
        "- key: key3",
        "- error_code: authentication_failed",
        "- retry_count: 0",
    ):
        assert fragment in markdown, fragment


def test_missing_response_entries_end_to_end_preserve_successes(jar_factory, tmp_path):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(3))
    state = _APIState()

    def response(body, attempt, request):
        payload = _payload_from_body(body)
        translations = _echo_translations(payload)[:1]  # deliberately partial
        return httpx.Response(200, json=_chat_payload(translations))

    state.response_fn = response
    output = tmp_path / "partial-response"
    assert _run_injected(report_path, output, state, batch_size=3, max_concurrency=1) == 0
    payload = _results(output)
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["failed"] == 2
    by_key = {item["key"]: item for item in payload["results"]}
    assert by_key["key1"]["status"] == "translated"
    assert by_key["key2"]["error_code"] == "missing_translation_result"
    assert by_key["key3"]["error_code"] == "missing_translation_result"
    draft = _read_json(_draft(output))
    assert draft["key1"].startswith("[ZH_CN] ")
    assert draft["key2"] == "Translatable source value number 2."
    assert len(_read_json(output / "translation_cache.json")["entries"]) == 1


def test_deepseek_validation_failure_is_failed_and_not_drafted(jar_factory, tmp_path):
    """Req 12: real API text still goes through the stage-2 validator."""

    values = {
        "good": "A sufficiently long good source value.",
        "bad": "You have %s items in your inventory.",
    }
    _, report_path = _make_scan(jar_factory, tmp_path, values)
    state = _APIState()

    def bad_second_translation(body, attempt, request):
        payload = _payload_from_body(body)
        translations = _echo_translations(payload)
        for translation in translations:
            if translation["key"] == "bad":
                translation["translated_text"] = "[ZH_CN] You have items in your inventory."
        return httpx.Response(200, json=_chat_payload(translations))

    state.response_fn = bad_second_translation
    output = tmp_path / "validation-failure"
    assert _run_injected(report_path, output, state, batch_size=2) == 0
    payload = _results(output)
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["failed"] == 1
    assert payload["summary"]["validation_errors"] == 1
    by_key = {item["key"]: item for item in payload["results"]}
    assert by_key["good"]["status"] == "translated"
    assert by_key["bad"]["status"] == "failed"
    assert by_key["bad"]["error_code"] == "validation_failed"
    assert by_key["bad"]["validation"]["passed"] is False
    assert [error["code"] for error in by_key["bad"]["validation"]["errors"]] == [
        "placeholder_missing"
    ]
    assert by_key["bad"]["translated_text"] == "[ZH_CN] You have items in your inventory."
    draft = _read_json(_draft(output))
    assert draft["good"].startswith("[ZH_CN] ")
    assert draft["bad"] == values["bad"]
    assert len(_read_json(output / "translation_cache.json")["entries"]) == 1
    failed_items = _read_json(output / "failed_translations.json")["items"]
    assert len(failed_items) == 1
    assert failed_items[0]["key"] == "bad"
    assert failed_items[0]["translated_text"].startswith("[ZH_CN] ")
    assert failed_items[0]["error_code"] == "validation_failed"
    assert _progress(output)["failed_keys"] == ["bad"]
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    assert "- error_code: validation_failed" in markdown
    assert "- key: bad" in markdown


def test_json_mode_fallback_and_degraded_fence_end_to_end(jar_factory, tmp_path):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(4))
    state = _APIState()

    def response(body, attempt, request):
        if attempt == 1:
            assert "response_format" in body
            return httpx.Response(
                400,
                json={"error": {"message": "response_format json_object is not supported"}},
            )
        assert "response_format" not in body
        payload = _payload_from_body(body)
        fenced = "```json\n" + json.dumps(
            {"translations": _echo_translations(payload)}, ensure_ascii=False
        ) + "\n```"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": fenced}}
                ],
                "usage": USAGE,
            },
        )

    state.response_fn = response
    output = tmp_path / "fallback"
    assert _run_injected(report_path, output, state, batch_size=2, max_concurrency=1) == 0
    assert len(state.requests) == 3  # 400 + retry for batch1, then degraded batch2
    assert "response_format" in state.bodies[0]
    assert "response_format" not in state.bodies[1]
    assert "response_format" not in state.bodies[2]
    payload = _results(output)
    assert payload["summary"]["translated"] == 4
    usage = _usage(output)
    assert usage["requests"] == 3
    assert usage["successful_requests"] == 2
    assert usage["failed_requests"] == 1
    assert usage["json_mode_fallbacks"] == 1
    assert "json_mode_unavailable" in usage["events"]
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    assert "json_mode_unavailable" in markdown


def test_empty_content_and_truncated_end_to_end(jar_factory, tmp_path):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(2))
    state = _APIState()

    def empty_then_good(body, attempt, request):
        if attempt == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": "stop", "message": {"content": "   "}}],
                    "usage": USAGE,
                },
            )
        return httpx.Response(200, json=_chat_payload(_echo_translations(_payload_from_body(body))))

    state.response_fn = empty_then_good
    output = tmp_path / "empty-retry"
    assert _run_injected(report_path, output, state, batch_size=2) == 0
    assert len(state.requests) == 2
    assert _results(output)["summary"]["translated"] == 2
    usage = _usage(output)
    assert usage["empty_content_responses"] == 1
    assert "empty_json_content" in usage["events"]

    state2 = _APIState()

    def always_truncated(body, attempt, request):
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": '{"translations": ['},
                    }
                ],
                "usage": USAGE,
            },
        )

    state2.response_fn = always_truncated
    output2 = tmp_path / "truncated"
    assert _run_injected(report_path, output2, state2, batch_size=2) == 1
    assert len(state2.requests) == 2
    assert state2.bodies[1]["max_tokens"] > state2.bodies[0]["max_tokens"]
    payload = _results(output2)
    assert payload["summary"]["failed"] == 2
    for item in payload["results"]:
        assert item["error_code"] == "truncated"
        assert "max_tokens" in item["message"]
        assert "batch_size" in item["message"]
        assert item["http_status"] == 200
    assert _usage(output2)["truncated_responses"] == 2
    assert not _draft(output2).exists()


def test_token_budget_stops_following_batches_with_success_exit_zero(jar_factory, tmp_path):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(4))
    state = _APIState()
    output = tmp_path / "token-budget"
    assert (
        _run_injected(
            report_path,
            output,
            state,
            batch_size=1,
            max_concurrency=2,
            max_total_tokens=150,
        )
        == 0
    )
    assert len(state.requests) == 1
    payload = _results(output)
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["failed"] == 3
    assert payload["stopped_reason"] == "budget_exceeded"
    assert payload["api_usage"]["stopped_reason"] == "budget_exceeded"
    assert payload["api_usage"]["total_tokens"] == 150
    assert payload["api_usage"]["requests"] == 1
    failed = [item for item in payload["results"] if item["status"] == "failed"]
    assert {item["key"] for item in failed} == {"key2", "key3", "key4"}
    assert {item["error_code"] for item in failed} == {"budget_exceeded"}
    assert {item["http_status"] for item in failed} == {None}
    assert {item["retry_count"] for item in failed} == {0}
    assert {item["batch_size"] for item in failed} == {1}
    partial_draft = _read_json(_draft(output))
    assert partial_draft["key1"].startswith("[ZH_CN] ")
    assert partial_draft["key2"] == "Translatable source value number 2."
    progress = _progress(output)
    assert progress["completed_keys"] == ["key1"]
    assert progress["failed_keys"] == ["key2", "key3", "key4"]
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    assert "- Stopped reason: budget_exceeded" in markdown
    assert "- error_code: budget_exceeded" in markdown


@pytest.mark.parametrize("kind", ["tokens", "cost"])
def test_zero_budget_sends_nothing_and_exits_one(jar_factory, tmp_path, kind):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(2))
    state = _APIState()
    pricing = PricingConfig(
        input_cache_miss_per_1m_tokens=1.0,
        input_cache_hit_per_1m_tokens=1.0,
        output_per_1m_tokens=1.0,
    )
    output = tmp_path / f"zero-{kind}"
    overrides: dict[str, Any] = {"batch_size": 1, "max_concurrency": 1}
    if kind == "tokens":
        overrides["max_total_tokens"] = 0
    else:
        overrides["max_estimated_cost_cny"] = 0.0
    state_ref = state
    rc = run_translation_command(
        TranslationOptions(
            input_path=report_path,
            output_dir=output,
            backend="deepseek",
            **overrides,
        ),
        backend=_make_translator(state_ref, pricing=pricing),
    )
    assert rc == 1
    assert state.requests == []
    payload = _results(output)
    assert payload["summary"]["failed"] == 2
    assert payload["summary"]["translated"] == 0
    assert payload["stopped_reason"] == "budget_exceeded"
    assert payload["api_usage"]["requests"] == 0
    assert payload["api_usage"]["stopped_reason"] == "budget_exceeded"
    assert {item["error_code"] for item in payload["results"]} == {"budget_exceeded"}
    assert not _draft(output).exists()


def test_cost_budget_stops_following_batches_and_is_calculated(jar_factory, tmp_path):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(3))
    state = _APIState()
    pricing = PricingConfig(
        input_cache_miss_per_1m_tokens=1.0,
        input_cache_hit_per_1m_tokens=0.5,
        output_per_1m_tokens=2.0,
    )
    output = tmp_path / "cost-budget"
    rc = run_translation_command(
        TranslationOptions(
            input_path=report_path,
            output_dir=output,
            backend="deepseek",
            batch_size=1,
            max_concurrency=1,
            max_estimated_cost_cny=0.0001,
        ),
        backend=_make_translator(state, pricing=pricing),
    )
    assert rc == 0
    assert len(state.requests) == 1
    payload = _results(output)
    # USAGE: 80*1 + 20*0.5 + 50*2 per 1M = 0.00019; above 0.0001 after batch 1.
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["failed"] == 2
    assert payload["stopped_reason"] == "budget_exceeded"
    usage = _usage(output)
    assert usage["estimated_cost_cny"] == pytest.approx(0.00019)
    assert usage["pricing_source"] == "user_config_or_unknown"
    assert usage["requests"] == 1
    assert usage["stopped_reason"] == "budget_exceeded"
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    assert f"- Estimated cost: {usage['estimated_cost_cny']} CNY" in markdown


def test_resume_after_partial_failure_uses_cache_and_updates_progress(jar_factory, tmp_path):
    jar, report_path = _make_scan(jar_factory, tmp_path, _values(4))
    output = tmp_path / "resume"
    jar_before = _fingerprint(jar)
    report_before = report_path.read_bytes()
    first_state = _APIState()

    def first_response(body, attempt, request):
        if attempt == 2:
            return httpx.Response(
                503,
                json={"error": {"message": "temporary overload"}},
            )
        return httpx.Response(
            200, json=_chat_payload(_echo_translations(_payload_from_body(body)))
        )

    first_state.response_fn = first_response
    first_options = TranslationOptions(
        input_path=report_path,
        output_dir=output,
        backend="deepseek",
        batch_size=2,
        max_concurrency=1,
    )
    assert (
        run_translation_command(
            first_options,
            backend=_make_translator(first_state, max_retries=0),
        )
        == 0
    )
    assert len(first_state.requests) == 2
    first_progress = _progress(output)
    assert first_progress["completed_keys"] == ["key1", "key2"]
    assert first_progress["failed_keys"] == ["key3", "key4"]
    first_payload = _results(output)
    assert first_payload["summary"]["translated"] == 2
    assert first_payload["summary"]["failed"] == 2
    assert _read_json(output / "translation_cache.json")["entries"].__len__() == 2

    second_state = _APIState()
    second_options = TranslationOptions(
        input_path=report_path,
        output_dir=output,
        backend="deepseek",
        batch_size=2,
        max_concurrency=1,
        overwrite_target=True,
    )
    assert (
        run_translation_command(
            second_options,
            backend=_make_translator(second_state),
        )
        == 0
    )
    # Only the previously failed batch (key3/key4) is requested again.
    assert len(second_state.requests) == 1
    asked = _payload_from_body(second_state.bodies[0])["items"]
    assert [item["key"] for item in asked] == ["key3", "key4"]
    second_payload = _results(output)
    assert second_payload["summary"]["cached"] == 2
    assert second_payload["summary"]["translated"] == 2
    assert second_payload["summary"]["failed"] == 0
    second_progress = _progress(output)
    assert second_progress["completed_keys"] == ["key1", "key2", "key3", "key4"]
    assert second_progress["failed_keys"] == []
    assert _read_json(output / "failed_translations.json")["items"] == []
    assert len(_read_json(output / "translation_cache.json")["entries"]) == 4
    draft = _read_json(_draft(output))
    assert all(str(value).startswith("[ZH_CN] ") for value in draft.values())
    assert _fingerprint(jar) == jar_before
    assert report_path.read_bytes() == report_before


def test_mock_cache_is_not_hit_by_deepseek_and_cache_carries_backend(jar_factory, tmp_path):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(2))
    output = tmp_path / "backend-isolation"
    # Mock first: legacy six-field cache (no backend header).
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    mock_cache = _read_json(output / "translation_cache.json")
    assert "backend" not in mock_cache
    assert set(mock_cache) == {"version", "model_name", "prompt_version", "entries"}
    assert set(mock_cache["entries"]) == {
        make_cache_key(
            "examplemod",
            "key1",
            "Translatable source value number 1.",
            "zh_cn",
            "mock-translator-v1",
            "stage2-mock-v1",
        ),
        make_cache_key(
            "examplemod",
            "key2",
            "Translatable source value number 2.",
            "zh_cn",
            "mock-translator-v1",
            "stage2-mock-v1",
        ),
    }
    state = _APIState()
    # The target draft produced by Mock contains valid existing translations;
    # backend cache isolation is tested by making the target absent again.
    (output / "translated" / "examplemod" / "zh_cn.json").unlink()
    (output / "translation_results.json").unlink()
    assert _run_injected(report_path, output, state) == 0
    assert len(state.requests) == 1  # mock cache was not reused
    deepseek_payload = _results(output)
    assert deepseek_payload["summary"]["translated"] == 2
    assert deepseek_payload["summary"]["cached"] == 0
    assert deepseek_payload["backend"] == "deepseek"
    cache_payload = _read_json(output / "translation_cache.json")
    assert cache_payload["backend"] == "deepseek"
    assert set(cache_payload["entries"]) == {
        make_backend_cache_key(
            "deepseek",
            "examplemod",
            "key1",
            "Translatable source value number 1.",
            "zh_cn",
            "deepseek-flash",
            "stage4-prompt-v1",
        ),
        make_backend_cache_key(
            "deepseek",
            "examplemod",
            "key2",
            "Translatable source value number 2.",
            "zh_cn",
            "deepseek-flash",
            "stage4-prompt-v1",
        ),
    }
    assert mock_cache["entries"].keys().isdisjoint(cache_payload["entries"].keys())

    # A subsequent Mock run must not reuse DeepSeek entries either.
    assert run_cli(["translate", str(report_path), "--output", str(output), "--force-translate"]) == 0
    mock_again = _results(output)
    assert mock_again["summary"]["translated"] == 2
    assert "backend" not in _read_json(output / "translation_cache.json")


def test_force_failure_does_not_overwrite_success_cache(jar_factory, tmp_path):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(2))
    output = tmp_path / "protect-success-cache"
    state = _APIState()
    options = TranslationOptions(
        input_path=report_path,
        output_dir=output,
        backend="deepseek",
        batch_size=2,
        max_concurrency=1,
    )
    assert run_translation_command(options, backend=_make_translator(state)) == 0
    good_cache = _read_json(output / "translation_cache.json")
    assert len(good_cache["entries"]) == 2

    failing_state = _APIState()
    failing_state.response_fn = lambda body, attempt, request: httpx.Response(
        503, json={"error": {"message": "service unavailable"}}
    )
    failed_options = TranslationOptions(
        input_path=report_path,
        output_dir=output,
        backend="deepseek",
        batch_size=2,
        max_concurrency=1,
        force_translate=True,
    )
    assert (
        run_translation_command(
            failed_options,
            backend=_make_translator(failing_state, max_retries=0),
        )
        == 1
    )
    payload = _results(output)
    assert payload["summary"]["failed"] == 2
    assert payload["summary"]["translated"] == 0
    assert _read_json(output / "translation_cache.json") == good_cache


def test_network_failure_keeps_original_jar_language_file_and_stage1_report(jar_factory, tmp_path):
    jar, report_path = _make_scan(jar_factory, tmp_path, _values(2))
    mods_dir = jar.parent
    jar_before = _fingerprint(jar)
    language_before = _read_json(report_path)["language_files"][0]["key_count"]
    report_before = report_path.read_bytes()
    summary_before = (report_path.parent / "scan_summary.md").read_bytes()
    mods_before = sorted(item.name for item in mods_dir.iterdir())
    state = _APIState()

    def timeout(body, attempt, request):
        raise httpx.ReadTimeout("simulated read timeout", request=request)

    state.response_fn = timeout
    output = tmp_path / "network-failure"
    rc = _run_injected(
        report_path,
        output,
        state,
        batch_size=2,
        max_concurrency=1,
        _max_retries=1,
    )
    assert rc == 1
    assert len(state.requests) == 2  # one retry, no further work
    payload = _results(output)
    assert payload["summary"]["failed"] == 2
    assert {item["error_code"] for item in payload["results"]} == {"timeout"}
    assert _fingerprint(jar) == jar_before
    assert report_path.read_bytes() == report_before
    assert (report_path.parent / "scan_summary.md").read_bytes() == summary_before
    assert sorted(item.name for item in mods_dir.iterdir()) == mods_before
    assert not _draft(output).exists()
    assert language_before == 2


def test_max_concurrency_respected_for_multiple_batches(jar_factory, tmp_path):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(3))
    state = _APIState()
    active = 0
    max_active = 0
    lock = threading.Lock()

    def slow_response(body, attempt, request):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.08)
        with lock:
            active -= 1
        return httpx.Response(
            200, json=_chat_payload(_echo_translations(_payload_from_body(body)))
        )

    state.response_fn = slow_response
    output = tmp_path / "concurrent"
    assert (
        _run_injected(
            report_path,
            output,
            state,
            batch_size=1,
            max_concurrency=2,
        )
        == 0
    )
    assert len(state.requests) == 3
    assert max_active == 2
    assert _results(output)["summary"]["translated"] == 3
    assert _usage(output)["requests"] == 3


def test_mock_transport_cache_hit_zero_requests_and_force_requests_again(
    jar_factory, tmp_path
):
    """Req 22/23: use httpx.MockTransport request counts for hit and force."""

    _, report_path = _make_scan(jar_factory, tmp_path, _values(3))
    output = tmp_path / "mocktransport-cache"
    options = TranslationOptions(
        input_path=report_path,
        output_dir=output,
        backend="deepseek",
        batch_size=2,
        max_concurrency=1,
    )
    first_state = _APIState()
    assert (
        run_translation_command(
            options, backend=_make_translator(first_state)
        )
        == 0
    )
    assert len(first_state.requests) == 2
    first_cache = _read_json(output / "translation_cache.json")

    hit_state = _APIState()
    assert (
        run_translation_command(
            options, backend=_make_translator(hit_state)
        )
        == 0
    )
    assert hit_state.requests == []
    hit_payload = _results(output)
    assert hit_payload["summary"]["cached"] == 3
    assert hit_payload["summary"]["translated"] == 0
    assert hit_payload["api_usage"]["requests"] == 0
    assert _usage(output)["requests"] == 0
    assert _read_json(output / "translation_cache.json") == first_cache

    force_state = _APIState()
    forced_options = TranslationOptions(
        input_path=report_path,
        output_dir=output,
        backend="deepseek",
        batch_size=2,
        max_concurrency=1,
        force_translate=True,
    )
    assert (
        run_translation_command(
            forced_options, backend=_make_translator(force_state)
        )
        == 0
    )
    assert len(force_state.requests) == 2
    forced_payload = _results(output)
    assert forced_payload["summary"]["translated"] == 3
    assert forced_payload["summary"]["cached"] == 0
    assert forced_payload["api_usage"]["requests"] == 2


def test_budget_blocks_truncated_retry_and_reports_budget_failure(jar_factory, tmp_path):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(2))
    state = _APIState()

    def always_truncated(body, attempt, request):
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": '{"translations": ['},
                    }
                ],
                "usage": USAGE,
            },
        )

    state.response_fn = always_truncated
    output = tmp_path / "budget-truncated"
    assert (
        _run_injected(
            report_path,
            output,
            state,
            batch_size=2,
            max_concurrency=1,
            max_total_tokens=150,
        )
        == 1
    )
    # Without budget gating the client would retry; the budget blocks it.
    assert len(state.requests) == 1
    payload = _results(output)
    assert payload["summary"]["failed"] == 2
    assert payload["summary"]["translated"] == 0
    assert payload["stopped_reason"] == "budget_exceeded"
    assert payload["api_usage"]["total_tokens"] == 150
    assert payload["api_usage"]["requests"] == 1
    assert payload["api_usage"]["retries"] == 0
    assert {item["error_code"] for item in payload["results"]} == {"budget_exceeded"}
    assert payload["api_usage"]["truncated_responses"] == 1
    assert not _draft(output).exists()
    assert _progress(output)["failed_keys"] == ["key1", "key2"]


def test_cost_budget_stops_when_usage_is_unknown(jar_factory, tmp_path):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(3))
    state = _APIState()

    def missing_usage_response(body, attempt, request):
        return httpx.Response(
            200,
            json=_chat_payload(
                _echo_translations(_payload_from_body(body)), usage=None
            ),
        )

    state.response_fn = missing_usage_response
    pricing = PricingConfig(
        input_cache_miss_per_1m_tokens=1.0,
        input_cache_hit_per_1m_tokens=0.5,
        output_per_1m_tokens=2.0,
    )
    output = tmp_path / "cost-unknown"
    rc = run_translation_command(
        TranslationOptions(
            input_path=report_path,
            output_dir=output,
            backend="deepseek",
            batch_size=1,
            max_concurrency=2,
            max_estimated_cost_cny=0.0001,
        ),
        backend=_make_translator(state, pricing=pricing),
    )
    assert rc == 0  # one translated result was preserved
    assert len(state.requests) == 1
    payload = _results(output)
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["failed"] == 2
    assert payload["stopped_reason"] == "budget_exceeded"
    assert payload["api_usage"]["stopped_reason"] == "budget_exceeded"
    assert payload["api_usage"]["usage_status"] == "unknown"
    assert payload["api_usage"]["missing_usage_responses"] == 1
    assert payload["api_usage"]["estimated_cost_cny"] is None
    assert {
        item["error_code"]
        for item in payload["results"]
        if item["status"] == "failed"
    } == {"budget_exceeded"}


def test_cli_zero_budget_without_api_key_stops_without_request(
    jar_factory, tmp_path, local_api, monkeypatch, capsys
):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(2))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    output = tmp_path / "zero-budget-no-key"
    rc = run_cli(
        [
            "translate",
            str(report_path),
            "--output",
            str(output),
            "--backend",
            "deepseek",
            "--base-url",
            local_api.base_url,
            "--batch-size",
            "1",
            "--max-total-tokens",
            "0",
        ]
    )
    assert rc == 1
    assert local_api.bodies == []
    captured = capsys.readouterr()
    assert "API_KEY_MISSING" not in captured.err
    payload = _results(output)
    assert payload["stopped_reason"] == "budget_exceeded"
    assert payload["api_usage"]["requests"] == 0
    assert payload["summary"]["failed"] == 2
    assert {item["error_code"] for item in payload["results"]} == {"budget_exceeded"}


def test_progress_identity_disambiguates_same_key_across_mods(jar_factory, tmp_path):
    jar_factory(
        "moda.jar",
        {
            "META-INF/mods.toml": 'modId="moda"\n',
            "assets/moda/lang/en_us.json": _json_text(
                {"common": "A sufficiently long common source value for mod A."}
            ),
        },
    )
    jar_factory(
        "modb.jar",
        {
            "META-INF/mods.toml": 'modId="modb"\n',
            "assets/modb/lang/en_us.json": _json_text(
                {"common": "A sufficiently long common source value for mod B."}
            ),
        },
    )
    report = scan_paths([tmp_path / "mods"])
    scan_dir = tmp_path / "multi-scan"
    write_reports(report, scan_dir)
    report_path = scan_dir / "scan_report.json"
    state = _APIState()

    def second_batch_fails(body, attempt, request):
        if attempt == 2:
            return httpx.Response(503, json={"error": {"message": "second batch down"}})
        return httpx.Response(
            200, json=_chat_payload(_echo_translations(_payload_from_body(body)))
        )

    state.response_fn = second_batch_fails
    output = tmp_path / "multi-progress"
    assert (
        run_translation_command(
            TranslationOptions(
                input_path=report_path,
                output_dir=output,
                backend="deepseek",
                batch_size=1,
                max_concurrency=1,
            ),
            backend=_make_translator(state, max_retries=0),
        )
        == 0
    )
    progress = _progress(output)
    # Both mods have a key named "common"; detailed identities keep the states
    # separate instead of letting modb's failure erase moda's completion.
    assert progress["completed_items"] == [
        {"modid": "moda", "target_language": "zh_cn", "key": "common"}
    ]
    assert progress["failed_items"] == [
        {"modid": "modb", "target_language": "zh_cn", "key": "common"}
    ]
    assert progress["completed_keys"] == ["common"]
    assert progress["failed_keys"] == ["common"]

    retry_state = _APIState()
    assert (
        run_translation_command(
            TranslationOptions(
                input_path=report_path,
                output_dir=output,
                backend="deepseek",
                batch_size=1,
                max_concurrency=1,
            ),
            backend=_make_translator(retry_state),
        )
        == 0
    )
    assert len(retry_state.requests) == 1
    progress2 = _progress(output)
    assert progress2["failed_items"] == []
    assert progress2["completed_items"] == [
        {"modid": "moda", "target_language": "zh_cn", "key": "common"},
        {"modid": "modb", "target_language": "zh_cn", "key": "common"},
    ]


def test_unselected_previous_failure_details_are_carried_with_limit(jar_factory, tmp_path):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(3))
    output = tmp_path / "limit-failed-carry"
    first_state = _APIState()

    def first_run(body, attempt, request):
        if attempt == 1:
            return httpx.Response(
                200,
                json=_chat_payload(_echo_translations(_payload_from_body(body))),
            )
        return httpx.Response(503, json={"error": {"message": "temporarily down"}})

    first_state.response_fn = first_run
    assert (
        run_translation_command(
            TranslationOptions(
                input_path=report_path,
                output_dir=output,
                backend="deepseek",
                batch_size=1,
                max_concurrency=1,
            ),
            backend=_make_translator(first_state, max_retries=0),
        )
        == 0
    )
    assert len(first_state.requests) == 3
    first_failed = _read_json(output / "failed_translations.json")
    assert [item["key"] for item in first_failed["items"]] == ["key2", "key3"]
    assert _progress(output)["failed_keys"] == ["key2", "key3"]

    # Retry only one new item (key2); key3 remains failed and unselected.
    second_state = _APIState()
    assert (
        run_translation_command(
            TranslationOptions(
                input_path=report_path,
                output_dir=output,
                backend="deepseek",
                batch_size=1,
                max_concurrency=1,
                limit=1,
                overwrite_target=True,
            ),
            backend=_make_translator(second_state),
        )
        == 0
    )
    assert len(second_state.requests) == 1
    payload = _results(output)
    assert payload["summary"]["cached"] == 1
    assert payload["summary"]["translated"] == 1
    assert payload["summary"]["failed"] == 0
    progress = _progress(output)
    assert progress["completed_keys"] == ["key1", "key2"]
    assert progress["failed_keys"] == ["key3"]
    carried = _read_json(output / "failed_translations.json")
    assert [item["key"] for item in carried["items"]] == ["key3"]
    assert carried["items"][0]["error_code"] == "server_error"
    assert carried["items"][0]["error_message"]
    assert _draft(output).is_file()


# ---------------------------------------------------------------------------
# stage4-prompt-v1: optional context, glossary conflicts and prompt namespace
# ---------------------------------------------------------------------------


def _write_existing_target(out: Path, payload: dict[str, Any]) -> Path:
    target = _draft(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


def test_deepseek_context_without_existing_target_is_empty_and_safe(
    jar_factory, tmp_path
):
    _, report_path = _make_scan(jar_factory, tmp_path, _values(3))
    output = tmp_path / "no-chinese-context"
    state = _APIState()
    assert _run_injected(report_path, output, state) == 0
    assert len(state.bodies) == 2
    items: list[dict[str, Any]] = []
    for body in state.bodies:
        payload = _payload_from_body(body)
        assert payload["existing_translations"] == {}
        assert payload["glossary"] == {}
        assert payload["vanilla_reference"] == {}
        assert payload["batch_context"] == {}
        assert payload["force_translate"] is False
        assert "warnings" not in payload
        items.extend(payload["items"])
    assert [item["key"] for item in items] == ["key1", "key2", "key3"]
    assert all(isinstance(item["source_text"], str) for item in items)
    assert _results(output)["prompt_version"] == DEEPSEEK_PROMPT_VERSION
    cache = _read_json(output / "translation_cache.json")
    assert cache["backend"] == "deepseek"
    assert cache["prompt_version"] == DEEPSEEK_PROMPT_VERSION
    assert len(cache["entries"]) == 3


def test_existing_translation_context_uses_valid_inheritance_classification(
    jar_factory, tmp_path
):
    values = {
        "keep": "Existing valid Chinese source text.",
        "placeholder": "Placeholder English source text.",
        "empty": "Empty target source text.",
        "garbled": "Garbled target source text.",
        "new": "Brand new source text.",
    }
    _, report_path = _make_scan(jar_factory, tmp_path, values)
    output = tmp_path / "inherit-context"
    target = _write_existing_target(
        output,
        {
            "keep": "旧中文",  # short but semantically valid -> still existing_target
            "placeholder": values["placeholder"],  # English placeholder
            "empty": "",  # ignored empty target
            "garbled": "锟斤拷",  # mojibake must not be inherited
            "legacy": "额外已有译文",
        },
    )
    state = _APIState()
    assert _run_injected(report_path, output, state) == 0
    assert len(state.bodies) == 2
    items: list[dict[str, Any]] = []
    for body in state.bodies:
        payload = _payload_from_body(body)
        # Full read-only injection of every valid existing translation:
        # target-only legacy is included and both batches see the same context.
        assert payload["existing_translations"] == {
            "keep": "旧中文",
            "legacy": "额外已有译文",
        }
        assert payload["glossary"] == {}
        assert payload["vanilla_reference"] == {}
        assert payload["batch_context"] == {}
        assert payload["force_translate"] is False
        regular_items = payload["items"]
        assert all(item["key"] not in {"keep", "legacy"} for item in regular_items)
        items.extend(regular_items)
    assert [item["key"] for item in items] == [
        "placeholder",
        "empty",
        "garbled",
        "new",
    ]
    assert all(isinstance(item["source_text"], str) for item in items)
    draft = _read_json(target)
    assert draft["keep"] == "旧中文"
    assert draft["legacy"] == "额外已有译文"
    assert draft["placeholder"] == "[ZH_CN] " + values["placeholder"]
    assert draft["empty"] == "[ZH_CN] " + values["empty"]
    assert draft["garbled"] == "[ZH_CN] " + values["garbled"]
    assert draft["new"] == "[ZH_CN] " + values["new"]
    payload = _results(output)
    assert payload["summary"]["translated"] == 4
    assert payload["summary"]["cached"] == 1
    assert payload["summary"]["failed"] == 0
    garbled_warning = next(
        item
        for item in payload["warnings"]
        if item.get("code") == "existing_target_invalid"
        and item.get("key") == "garbled"
    )
    assert garbled_warning["error_code"] == "mojibake"
    assert payload["target_classification"]["existing_target_keys"] == 2
    assert payload["target_classification"]["existing_invalid_target_keys"] == 1
    assert payload["target_classification"]["existing_english_placeholder_keys"] == 1
    assert not any(
        set(warning) == {"key", "existing_value", "glossary_value"}
        for warning in payload["warnings"]
    )


def test_force_translate_items_may_overlap_existing_translations_context(
    jar_factory, tmp_path
):
    values = {
        "keep": "Existing key source text.",
        "new": "New key source text.",
    }
    _, report_path = _make_scan(jar_factory, tmp_path, values)
    output = tmp_path / "force-overlap"
    target = _write_existing_target(
        output, {"keep": "已有中文旧值", "extra": "额外旧中文"}
    )
    state = _APIState()
    assert _run_injected(report_path, output, state, force_translate=True) == 0
    assert len(state.bodies) == 1
    payload = _payload_from_body(state.bodies[0])
    assert payload["force_translate"] is True
    assert payload["existing_translations"] == {
        "keep": "已有中文旧值",
        "extra": "额外旧中文",
    }
    assert [item["key"] for item in payload["items"]] == ["keep", "new"]
    assert all("translated_text" not in item for item in payload["items"])
    draft = _read_json(target)
    assert draft["keep"] == "[ZH_CN] " + values["keep"]
    assert draft["new"] == "[ZH_CN] " + values["new"]
    assert draft["extra"] == "额外旧中文"
    payload_result = _results(output)
    assert payload_result["summary"]["translated"] == 2
    assert payload_result["summary"]["failed"] == 0


def test_glossary_context_conflict_warning_and_glossary_translation(
    jar_factory, tmp_path
):
    values = {
        "keep": "Existing key English source.",
        "plate_of_foo_bar": "Plate of Foo Bar",
        "new_item": "New item source.",
    }
    _, report_path = _make_scan(jar_factory, tmp_path, values)
    output = tmp_path / "glossary-conflict"
    target = _write_existing_target(
        output, {"keep": "旧术语译文", "legacy": "额外旧中文"}
    )
    config_path = tmp_path / "glossary-config.json"
    config_path.write_text(
        json.dumps(
            {
                "translation": {
                    "glossary": {
                        "keep": "术语表中的新译名",
                        "foo_bar": "示例译名",
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    state = _APIState()

    def response_fn(body, attempt, request):
        payload = _payload_from_body(body)
        # Deliberately return translations in reverse order: alignment must
        # remain by index, not by response array position.
        translations = []
        for item in reversed(payload["items"]):
            if item["key"] == "plate_of_foo_bar":
                text = "示例译名拼盘"
            else:
                text = "[ZH_CN] " + item["source_text"]
            translations.append(
                {
                    "index": item["index"],
                    "key": item["key"],
                    "translated_text": text,
                }
            )
        return httpx.Response(200, json=_chat_payload(translations))

    state.response_fn = response_fn
    assert _run_injected(report_path, output, state, config_path=config_path) == 0
    assert len(state.bodies) == 1
    request_payload = _payload_from_body(state.bodies[0])
    assert request_payload["glossary"] == {
        "keep": "术语表中的新译名",
        "foo_bar": "示例译名",
    }
    assert request_payload["existing_translations"] == {
        "keep": "旧术语译文",
        "legacy": "额外旧中文",
    }
    assert request_payload["vanilla_reference"] == {}
    assert request_payload["batch_context"] == {}
    assert request_payload["force_translate"] is False
    # The conflicting existing key is not scheduled; only new keys are items.
    assert [item["key"] for item in request_payload["items"]] == [
        "plate_of_foo_bar",
        "new_item",
    ]
    draft = _read_json(target)
    # Existing key keeps its old value; the new composite name uses glossary.
    assert draft["keep"] == "旧术语译文"
    assert draft["legacy"] == "额外旧中文"
    assert draft["plate_of_foo_bar"] == "示例译名拼盘"
    assert draft["new_item"] == "[ZH_CN] New item source."
    result = _results(output)
    conflicts = [
        warning
        for warning in result["warnings"]
        if set(warning) == {"key", "existing_value", "glossary_value"}
    ]
    assert conflicts == [
        {
            "key": "keep",
            "existing_value": "旧术语译文",
            "glossary_value": "术语表中的新译名",
        }
    ]
    assert result["summary"]["translated"] == 2
    assert result["summary"]["cached"] == 1
    assert result["summary"]["failed"] == 0
    assert result["prompt_version"] == "stage4-prompt-v1"
    markdown = (output / "translation_summary.md").read_text(encoding="utf-8")
    assert "glossary_conflict" in markdown
    cache = _read_json(output / "translation_cache.json")
    assert cache["prompt_version"] == "stage4-prompt-v1"
    assert len(cache["entries"]) == 2
    plate_entry = next(
        entry
        for entry in cache["entries"].values()
        if entry["language_key"] == "plate_of_foo_bar"
    )
    assert plate_entry["translated_text"] == "示例译名拼盘"


def test_old_prompt_cache_is_not_hit_and_new_seven_field_keys_are_used(
    jar_factory, tmp_path
):
    values = _values(2)
    _, report_path = _make_scan(jar_factory, tmp_path, values)
    output = tmp_path / "prompt-cache-namespace"
    output.mkdir()
    old_prompt = "stage3-deepseek-v1"
    old_entries = {}
    for key, source_text in values.items():
        cache_key = make_backend_cache_key(
            "deepseek",
            "examplemod",
            key,
            source_text,
            "zh_cn",
            "deepseek-flash",
            old_prompt,
        )
        old_entries[cache_key] = {
            "modid": "examplemod",
            "language_key": key,
            "source_text": source_text,
            "target_language": "zh_cn",
            "model_name": "deepseek-flash",
            "prompt_version": old_prompt,
            "translated_text": "旧版本缓存译文",
            "status": "success",
            "created_at": "2026-01-01T00:00:00+08:00",
        }
    cache_path = output / "translation_cache.json"
    cache_path.write_text(
        json.dumps(
            {
                "version": 1,
                "backend": "deepseek",
                "model_name": "deepseek-flash",
                "prompt_version": old_prompt,
                "entries": old_entries,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    state = _APIState()
    assert _run_injected(report_path, output, state) == 0
    assert DEEPSEEK_PROMPT_VERSION == "stage4-prompt-v1"
    # Old prompt namespace must miss and send a fresh request.
    assert len(state.requests) == 1
    result = _results(output)
    assert result["prompt_version"] == "stage4-prompt-v1"
    assert result["summary"]["translated"] == 2
    assert result["summary"]["cached"] == 0
    rebuilt = _read_json(cache_path)
    assert rebuilt["backend"] == "deepseek"
    assert rebuilt["model_name"] == "deepseek-flash"
    assert rebuilt["prompt_version"] == "stage4-prompt-v1"
    assert set(old_entries).isdisjoint(rebuilt["entries"])
    assert len(rebuilt["entries"]) == 2
    expected_keys = {
        make_backend_cache_key(
            "deepseek",
            "examplemod",
            key,
            source_text,
            "zh_cn",
            "deepseek-flash",
            "stage4-prompt-v1",
        )
        for key, source_text in values.items()
    }
    assert set(rebuilt["entries"]) == expected_keys
    for entry in rebuilt["entries"].values():
        assert len(entry) == 9
        assert entry["prompt_version"] == "stage4-prompt-v1"
    for key, source_text in values.items():
        manual = hashlib.sha256(
            "\x1f".join(
                [
                    "deepseek",
                    "examplemod",
                    key,
                    source_text,
                    "zh_cn",
                    "deepseek-flash",
                    "stage4-prompt-v1",
                ]
            ).encode("utf-8")
        ).hexdigest()
        assert manual in rebuilt["entries"]


def test_deepseek_items_never_include_non_string_source_values(jar_factory, tmp_path):
    good = jar_factory(
        "goodmod.jar",
        {
            "META-INF/mods.toml": 'modId="goodmod"\n',
            "assets/goodmod/lang/en_us.json": _json_text(
                {"text": "A valid string that must reach DeepSeek."}
            ),
        },
    )
    jar_factory(
        "badmod.jar",
        {
            "META-INF/mods.toml": 'modId="badmod"\n',
            "assets/badmod/lang/en_us.json": _json_text(
                {
                    "text": "This whole file is filtered by stage 1.",
                    "number": 42,
                    "flag": True,
                    "array": ["one", "two"],
                    "object": {"inner": "value"},
                }
            ),
        },
    )
    report = scan_paths([good.parent])
    scan_dir = tmp_path / "scan"
    write_reports(report, scan_dir)
    report_path = scan_dir / "scan_report.json"
    state = _APIState()
    output = tmp_path / "nonstrings-filtered"
    assert (
        _run_injected(
            report_path,
            output,
            state,
            batch_size=10,
            include_status=("invalid_value", "non_standard_nested"),
        )
        == 0
    )
    assert len(state.bodies) == 1
    request_payload = _payload_from_body(state.bodies[0])
    assert [item["key"] for item in request_payload["items"]] == ["text"]
    assert all(isinstance(item["source_text"], str) for item in request_payload["items"])
    assert request_payload["items"][0]["source_text"] == (
        "A valid string that must reach DeepSeek."
    )


def test_null_model_translation_is_invalid_and_preserves_existing_value(
    jar_factory, tmp_path
):
    values = {"bad": "You have %s items."}
    _, report_path = _make_scan(jar_factory, tmp_path, values)
    output = tmp_path / "null-defense"
    target = _write_existing_target(output, {"bad": "You have items."})
    old_bytes = target.read_bytes()
    state = _APIState()

    def null_response(body, attempt, request):
        payload = _payload_from_body(body)
        return httpx.Response(
            200,
            json=_chat_payload(
                [
                    {
                        "index": item["index"],
                        "key": item["key"],
                        "translated_text": None,
                    }
                    for item in payload["items"]
                ]
            ),
        )

    state.response_fn = null_response
    assert _run_injected(report_path, output, state) == 1
    assert target.read_bytes() == old_bytes
    result = _results(output)
    assert result["summary"]["failed"] == 1
    assert result["summary"]["translated"] == 0
    assert result["results"][0]["status"] == "failed"
    assert result["results"][0]["error_code"] == "invalid_response_structure"
    assert result["results"][0]["translated_text"] is None
    assert not (output / "backups").exists()
