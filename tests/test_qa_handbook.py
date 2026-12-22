"""Tests for the built-in Q&A content, TXT handbook and ui_state preferences."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src import app_paths
from src import qa_content


def test_qa_count_categories_and_short_answer_style():
    rows = qa_content.flattened_questions()
    assert qa_content.question_count() == 25
    assert len(qa_content.QA_CATEGORIES) == 5
    assert [len(c["questions"]) for c in qa_content.QA_CATEGORIES] == [5, 10, 5, 2, 3]
    assert [r["number"] for r in rows] == list(range(1, 26))
    assert all(r["question"].strip() and r["answer"].strip() for r in rows)
    # Answers stay concise (the combined 401/403/402/429 answer is the longest).
    assert all(len(r["answer"]) <= 300 for r in rows)
    assert max(len(r["answer"]) for r in rows) == len(rows[20]["answer"])


def test_qa_content_contains_required_topics_and_player_warnings():
    text = qa_content.handbook_text()
    rows = qa_content.flattened_questions()
    questions = "\n".join(r["question"] for r in rows)
    answers = "\n".join(r["answer"] for r in rows)

    assert "这个工具是干什么的？" in questions
    assert "我需要安装 Java 或 Python 吗？" in questions
    assert "第一次打开应该怎么操作？" in questions
    assert "演示模式翻译出来的结果能用吗？" in questions
    assert "这个工具收费吗？" in questions
    assert "我还没有 API Key，去哪里获取？" in questions
    assert "API Key 应该填在哪里？" in questions
    assert "“仅本次使用”和“永久保存”有什么区别？" in questions
    assert "永久保存有什么风险？" in questions
    assert "如何删除已保存的 Key？" in questions
    # Forgot and leaked are separate questions.
    assert "忘记 Key 怎么办？" in questions
    assert "怀疑 Key 泄露怎么办？" in questions
    assert "工具会把我的 Key、模组或翻译内容上传到哪里？" in questions
    assert "测试连接会花钱吗？" in questions
    assert "为什么填了 Key 却没有调用 API？" in questions
    assert "翻译一个模组需要多久？" in questions
    assert "翻译结果不准确怎么办？" in questions
    assert "中途关闭或失败会丢失进度吗？" in questions
    assert "打包后的 ZIP 在哪里？" in questions
    assert "ZIP 怎么放进游戏？" in questions
    assert "提示 401、403、402、429 或网络错误怎么办？" in questions
    assert "翻译完成但打包失败怎么办？" in questions
    assert "如何清理缓存？" in questions
    assert "遇到问题应该提供什么信息？" in questions
    assert "工具出问题造成损失怎么办？" in questions

    # Two parallel first-run paths and the strong demo warning.
    assert "路径 A：先试试演示" in text
    assert "路径 B：直接真实翻译" in text
    assert "不需要先做演示再做真实翻译" in text
    assert qa_content.DEMO_WARNING_TEXT in text
    assert "不能用于游戏" in qa_content.DEMO_WARNING_TEXT
    assert "必须填写 API Key 并进行真实翻译" in qa_content.DEMO_WARNING_TEXT

    # Uploads go to the user's API service address, never the author's server.
    assert "不会上传到作者服务器" in answers
    assert "发送到你填写的 API 服务地址" in answers
    assert "默认是 DeepSeek 官方 API" in answers
    # URL guidance and next-step wording.
    assert "https://api.deepseek.com" in answers
    assert "完整接口路径" in answers
    assert "重新打包，不需要重新翻译" in answers
    # No invented auto-install or GUI per-string editor.
    assert "不提供自动安装功能" in answers
    assert "没有在 GUI 内逐条修改译文的编辑器" in answers


def test_qa_content_security_and_disclaimer_wording():
    security = "\n".join(qa_content.SECURITY_NOTES)
    assert len(qa_content.SECURITY_NOTES) >= 7
    assert "不会主动把 API Key、模组文件、翻译内容、日志、缓存或个人信息上传到作者服务器" in security
    assert "第三方兼容接口" in security
    assert "Credential Manager" in security
    assert "Authorization" in security
    assert "重置" in security and "删除本地保存值" in security
    assert "不提供官方账号、额度、代理、代充或付费翻译服务" in security
    assert "按“现状”和“现有可用”基础提供" in qa_content.DISCLAIMER_FULL
    assert "法律强制性规定" in qa_content.DISCLAIMER_FULL
    assert "任何损失均不负责" not in qa_content.DISCLAIMER_FULL
    assert "任何损失均不" not in qa_content.DISCLAIMER_FULL
    assert qa_content.DISCLAIMER_SHORT in qa_content.handbook_text()


def test_handbook_is_utf8_bom_crlf_with_directory_and_25_questions(tmp_path):
    root = tmp_path / "mc-lang-packer-data"
    root.mkdir()
    result = qa_content.ensure_handbook_file(root)
    path = root / "使用说明.txt"
    assert result["created"] is True
    assert Path(result["path"]) == path
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert raw.count(b"\r\n") > 100
    assert raw.count(b"\n") == raw.count(b"\r\n")  # every LF is part of CRLF
    text = raw.decode("utf-8-sig")
    assert "【目录】" in text
    assert "Q1. 这个工具是干什么的？" in text
    assert "Q25. 工具出问题造成损失怎么办？" in text
    assert qa_content.handbook_question_count_from_text(text) == 25
    assert "一、开始使用" in text and "五、数据与求助" in text
    assert "【安全说明】" in text and "【免责声明】" in text
    assert qa_content.DEMO_WARNING_TEXT in text
    assert text.endswith("— 完 —\r\n")
    # All GUI question/answer strings are identical to the TXT content.
    for row in qa_content.flattened_questions():
        assert f"Q{row['number']}. {row['question']}" in text
        assert f"A：{row['answer']}" in text
    assert "sk-test" not in text


def test_handbook_is_create_only_and_never_overwrites(tmp_path):
    root = tmp_path / "data"
    path = root / "使用说明.txt"
    root.mkdir()
    path.write_text("玩家自己修改过的说明", encoding="utf-8")
    before = path.read_bytes()
    result = qa_content.ensure_handbook_file(root)
    assert result["created"] is False
    assert result["existed"] is True
    assert path.read_bytes() == before
    assert "玩家自己修改过的说明" in path.read_text(encoding="utf-8")


def test_handbook_is_recreated_when_data_dir_exists_but_file_missing(tmp_path):
    root = tmp_path / "existing-data"
    root.mkdir()
    assert not (root / "使用说明.txt").exists()
    first = qa_content.ensure_handbook_file(root)
    assert first["created"] is True
    second = qa_content.ensure_handbook_file(root)
    assert second["created"] is False
    assert (root / "使用说明.txt").is_file()


def test_ui_state_is_whitelisted_and_defaults_to_auto_open(tmp_path, monkeypatch):
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(tmp_path / "portable"))
    state = app_paths.load_ui_state()
    assert state == {"qa_auto_open": True}
    target = app_paths.save_ui_state(
        {
            "qa_auto_open": False,
            "api_key": "sk-never-write-me-1234567890",
            "authorization": "Bearer secret",
            "token": "secret-token",
        }
    )
    assert target == tmp_path / "portable" / "config" / "ui_state.json"
    raw = target.read_text(encoding="utf-8")
    payload = json.loads(raw)
    assert payload == {"qa_auto_open": False}
    assert "sk-never" not in raw
    assert "secret" not in raw.lower()
    assert "Bearer" not in raw
    assert not (tmp_path / "portable" / "config" / "config.json").exists()
    assert app_paths.load_ui_state() == {"qa_auto_open": False}
    # Unknown/corrupt files fall back safely to defaults.
    target.write_text("{not-json", encoding="utf-8")
    assert app_paths.load_ui_state() == {"qa_auto_open": True}
    target.write_text(json.dumps({"qa_auto_open": "no"}), encoding="utf-8")
    assert app_paths.load_ui_state() == {"qa_auto_open": True}


def test_ui_state_save_preserves_auto_open_toggle(tmp_path, monkeypatch):
    monkeypatch.setenv(app_paths.TEST_DATA_ROOT_ENV, str(tmp_path / "portable"))
    app_paths.save_ui_state({"qa_auto_open": False})
    app_paths.save_ui_state({"qa_auto_open": True})
    assert app_paths.load_ui_state() == {"qa_auto_open": True}
    # Only qa_auto_open may exist in the file even after multiple calls.
    payload = json.loads(app_paths.ui_state_path().read_text(encoding="utf-8"))
    assert set(payload) == {"qa_auto_open"}
