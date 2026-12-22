"""Core CLI: a real DeepSeek run must not reuse mock placeholder targets."""

from __future__ import annotations

import json

from main import run_cli
from src.jar_scanner import scan_paths
from src.report import write_reports
from src.task_isolation import demo_marker_active, real_marker_active
from test_api_translation import _LocalAPIServer


def test_cli_mock_then_deepseek_forces_real_requests_with_existing_targets(
    tmp_path, jar_factory, monkeypatch
):
    jar = jar_factory(
        "isomod.jar",
        {
            "META-INF/mods.toml": 'modId="isomod"\n',
            "assets/isomod/lang/en_us.json": json.dumps(
                {"key1": "Apple", "key2": "Banana"}
            ),
        },
    )
    report = scan_paths([jar])
    scan_dir = tmp_path / "scan"
    write_reports(report, scan_dir)
    report_path = scan_dir / "scan_report.json"
    output = tmp_path / "out"

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert run_cli(["translate", str(report_path), "--output", str(output)]) == 0
    target = output / "translated" / "isomod" / "zh_cn.json"
    first = json.loads(target.read_text(encoding="utf-8"))
    assert all(value.startswith("[ZH_CN] ") for value in first.values())
    assert demo_marker_active(output) is True
    assert real_marker_active(output) is False

    server = _LocalAPIServer()
    try:
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-isolation-test-1234567890")
        rc = run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--backend",
                "deepseek",
                "--base-url",
                server.base_url,
                "--batch-size",
                "2",
            ]
        )
        assert rc == 0
        # Even though valid-looking mock targets still existed, a real API
        # request was required; the mock cache/target was not silently reused.
        assert len(server.bodies) == 1
        results = json.loads(
            (output / "translation_results.json").read_text(encoding="utf-8")
        )
        assert results["backend"] == "deepseek"
        assert results["summary"]["translated"] == 2
        assert results["summary"]["cached"] == 0
        cache = json.loads(
            (output / "translation_cache.json").read_text(encoding="utf-8")
        )
        assert cache["backend"] == "deepseek"
        assert len(cache["entries"]) == 2
        assert demo_marker_active(output) is False
        assert real_marker_active(output) is True
        # A further real run now follows the normal cache rules (no new call).
        second = run_cli(
            [
                "translate",
                str(report_path),
                "--output",
                str(output),
                "--backend",
                "deepseek",
                "--base-url",
                server.base_url,
                "--batch-size",
                "2",
            ]
        )
        assert second == 0
        assert len(server.bodies) == 1
        second_results = json.loads(
            (output / "translation_results.json").read_text(encoding="utf-8")
        )
        assert second_results["summary"]["cached"] == 2
    finally:
        server.close()
