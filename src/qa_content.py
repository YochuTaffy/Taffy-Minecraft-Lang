"""Single source of player-facing help content for the v5 GUI.

This module is pure Python and has no Qt dependency.  Both the built-in
Q&A window and the portable ``使用说明.txt`` are generated from the data
below, so the two views cannot drift apart.  There are exactly 25 questions
in five categories.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

HANDBOOK_FILENAME = "使用说明.txt"

DOCUMENT_TITLE = "mc-lang-packer v5 使用说明"

DEMO_WARNING_TEXT = (
    "演示模式只用于验证流程，生成的是占位结果，不是真正翻译，不能用于游戏。"
    "要得到可用的中文资源包，必须填写 API Key 并进行真实翻译。"
)

FIRST_RUN_INTRO = (
    "第一次使用？下面两条路任选一条，不需要先做演示再做真实翻译。"
    "无论选哪条，工具都不会自动开始翻译：请选择模组后点击“开始翻译”。"
)

FIRST_RUN_PATHS: tuple[dict[str, Any], ...] = (
    {
        "key": "A",
        "title": "路径 A：先试试演示",
        "subtitle": "不消耗 API 费用，只熟悉扫描、翻译和打包流程",
        "steps": (
            "在“② 翻译 → 翻译高级设置 → 翻译后端”选择“本地演示（不联网）”。",
            "在“① 拖入模组”选择或拖入模组 JAR、ZIP 或文件夹。",
            "点击“开始翻译”，或填好 Minecraft 版本后点“一键扫描、翻译并打包”。",
            "演示结果只用来验证流程，不能用于游戏。",
        ),
        "footer": "以后可以直接切到“DeepSeek 在线翻译”做真实翻译，不需要重新选择模组。",
    },
    {
        "key": "B",
        "title": "路径 B：直接真实翻译",
        "subtitle": "填写 API Key，生成真正可用的中文译文",
        "steps": (
            "在主界面的“API Key”输入框粘贴 Key。",
            "选择“仅本次使用”，或选“永久保存到本机”并按提示确认风险。",
            "在“① 拖入模组”选择或拖入模组 JAR、ZIP 或文件夹。",
            "确认“翻译后端”为“DeepSeek 在线翻译”，再点击“开始翻译”。",
        ),
        "footer": "从演示模式切换过来后，请重新点击“开始翻译”；演示结果不会被当成真实翻译。",
    },
)

SECURITY_TITLE = "安全说明"
SECURITY_NOTES: tuple[str, ...] = (
    "本工具不会主动把 API Key、模组文件、翻译内容、日志、缓存或个人信息上传到作者服务器。",
    "翻译时，模组中的文字内容、必要的上下文/术语表设置和 API Key 会发送到你填写的 API 服务地址；默认是 DeepSeek 官方 API，这是翻译的必要过程。使用第三方兼容接口时，数据处理受该服务商规则约束。",
    "仅本次使用不会保存 Key；永久保存使用 Windows 凭据管理器（Credential Manager）的当前 Windows 用户凭据，或采用同等可靠的系统安全存储。本版本使用 Windows 凭据管理器，不写明文文件。",
    "日志可能记录错误类型、状态码、模组名称、条目数量、Key 来源等运行信息，但不会记录完整 Key、掩码片段、完整 Authorization 请求头或其他鉴权参数；日志仍可能包含本地路径和文件名，分享前请检查。",
    "不要在聊天、截图、日志、配置文件、压缩包或公开仓库中发送完整 API Key。",
    "如果怀疑 Key 泄露，应先在 DeepSeek 平台重置或删除旧 Key，再在本工具中删除本地保存值；仅删除本地文件或凭据不会让平台上的旧 Key 失效。",
    "工具不提供官方账号、额度、代理、代充或付费翻译服务；API 账户、余额和额度由服务商管理。",
    "扫描时如果本地元数据无法确认模组 ID，工具可能联网访问 Modrinth 做模组识别；这一步不会发送 API Key。翻译后端仍只在“DeepSeek 在线翻译”时访问你填写的 API 地址。",
)

DISCLAIMER_SHORT = (
    "本工具是本地运行的免费项目，作者会尽力修复问题，但 AI 翻译和资源包兼容性可能存在误差。"
    "请自行备份原始模组、翻译结果和资源包，并妥善保管 API Key。"
)

DISCLAIMER_FULL = (
    "本工具按“现状”和“现有可用”基础提供，不承诺翻译结果、资源包格式或与任何 Minecraft 版本、加载器、"
    "模组的兼容性完全无误，也不承诺服务不中断。AI 翻译可能出现语境、术语或格式错误；使用前请自行备份原始模组、"
    "翻译结果和资源包，并在自己的游戏环境中验证后再使用。\n\n"
    "真实翻译依赖你自行选择的第三方 API 服务（默认 DeepSeek）。API 的可用性、收费、额度、账户状态、"
    "数据处理规则和模型输出由该服务商决定，本工具不提供官方账号、额度、代理、代充或付费翻译服务，"
    "也不会自动续费、自动扣款。\n\n"
    "请妥善保管 API Key，不要把它发送给他人或写入公开文件。对因用户违反安全提示、向不可信服务地址发送 Key、"
    "人工修改翻译文件或忽略备份建议而造成的风险，请自行评估并承担责任。\n\n"
    "在适用法律允许的范围内，本工具的作者不对间接损失、数据丢失或利润损失承担责任；"
    "但本条不免除因故意、重大过失或法律强制性规定不得排除或限制的责任，也不限制你依法享有的其他权利。"
)

# The user-facing 25 questions.  Keep answers short enough for the Q&A pane;
# the same strings are used verbatim in the generated TXT handbook.
QA_CATEGORIES: tuple[dict[str, Any], ...] = (
    {
        "key": "start",
        "title": "一、开始使用",
        "questions": (
            {
                "key": "purpose",
                "question": "这个工具是干什么的？",
                "answer": "它可以扫描 Minecraft 模组里的文字，调用翻译服务生成中文，并打包成可以放进游戏的资源包。",
            },
            {
                "key": "requirements",
                "question": "我需要安装 Java 或 Python 吗？",
                "answer": "运行本工具不需要安装 Java 或 Python，拿到 Windows 的 EXE 后双击即可。Minecraft 游戏本身仍按游戏的要求运行。",
            },
            {
                "key": "first-steps",
                "question": "第一次打开应该怎么操作？",
                "answer": "在首次使用向导里任选一条路：路径 A 先选“本地演示（不联网）”熟悉流程；路径 B 直接在主界面填 API Key，再选模组或文件夹并点“开始翻译”。两条路不需要依次都做。",
            },
            {
                "key": "demo-usable",
                "question": "演示模式翻译出来的结果能用吗？",
                "answer": "不能。演示模式只用于检查扫描、翻译和打包流程，结果是 [ZH_CN] 占位内容，不是真正翻译。真正可用的资源包必须填写 API Key，用“DeepSeek 在线翻译”重新翻译后再打包。",
            },
            {
                "key": "cost",
                "question": "这个工具收费吗？翻译一个模组大概多少钱？",
                "answer": "工具本身不收费。真实翻译要调用 DeepSeek API，按官方实际用量计费，费用取决于文字数量和当前价格，请以官方价格页为准。本工具不会自动续费或自动扣款，只有你主动开始翻译（以及回退的极小测试请求）才会发起 API 请求。",
            },
        ),
    },
    {
        "key": "api-key",
        "title": "二、API Key",
        "questions": (
            {
                "key": "get-key",
                "question": "我还没有 API Key，去哪里获取？",
                "answer": "打开 DeepSeek 官方平台 platform.deepseek.com，注册并登录后，在 API Keys 页面创建 Key。注册、免费额度和计费方式以官方页面为准，本工具不提供账号或额度。",
            },
            {
                "key": "where",
                "question": "API Key 应该填在哪里？",
                "answer": "直接粘贴到主界面“② 翻译”顶部的 API Key 输入框（不是高级设置）。填完后选择“仅本次使用”或“永久保存到本机”；永久保存需要先确认风险。",
            },
            {
                "key": "scope",
                "question": "“仅本次使用”和“永久保存”有什么区别？",
                "answer": "“仅本次使用”不会保存 Key，关闭程序后要重新填写。“永久保存到本机”会把 Key 存进当前 Windows 用户的系统凭据管理器，下次打开自动填入；主界面保存状态只显示掩码。",
            },
            {
                "key": "risk",
                "question": "永久保存有什么风险？",
                "answer": "能访问当前 Windows 用户账户的程序或恶意软件，可能尝试读取本机保存的 Key。如果怀疑泄露，请立即在 DeepSeek 后台重置 Key，并在本工具中删除已保存的 Key。本工具不会主动把 Key 上传到作者服务器。",
            },
            {
                "key": "delete-saved",
                "question": "如何删除已保存的 Key？",
                "answer": "在主界面“当前已保存到本机”状态旁点击“删除已保存的 Key”并确认。删除后，这台电脑不再自动填入该 Key；DeepSeek 平台上的 Key 仍然存在，如需作废要到平台重置或删除。如果电脑配置过系统级 DEEPSEEK_API_KEY，删除本机保存值后程序仍可能使用该系统配置。",
            },
            {
                "key": "forgot",
                "question": "忘记 Key 怎么办？",
                "answer": "DeepSeek 平台通常只显示脱敏后的 Key，不能查看原文。如果无法找回原文，请在平台创建新 Key，替换旧 Key，并在本工具里保存或更新新 Key。",
            },
            {
                "key": "leaked",
                "question": "怀疑 Key 泄露怎么办？",
                "answer": "请立即在 DeepSeek 后台重置或删除旧 Key，然后在本工具中点击“删除已保存的 Key”。重置平台 Key 不会自动删除电脑上的本地保存值；请两边都处理，并检查日志、备份和发布包里有没有旧 Key。",
            },
            {
                "key": "uploads",
                "question": "工具会把我的 Key、模组或翻译内容上传到哪里？",
                "answer": "不会上传到作者服务器。真实翻译时，模组中待翻译的文字、必要上下文/术语和 API Key 会发送到你填写的 API 服务地址，默认是 DeepSeek 官方 API；使用第三方接口时受该服务商规则约束。扫描时若本地无法识别模组 ID，可能联网查询 Modrinth，但不会发送 API Key。",
            },
            {
                "key": "test-cost",
                "question": "测试连接会花钱吗？",
                "answer": "“测试连接”优先调用通常不计费的模型列表接口（GET /models）。如果服务端不支持，才会发送一条极小的测试对话（max_tokens=5，包含模型名），通常只消耗极少量 token；具体以服务商计费为准。",
            },
            {
                "key": "no-request",
                "question": "为什么填了 Key 却没有调用 API？",
                "answer": "先确认“翻译后端”是“DeepSeek 在线翻译”而不是演示模式；之前翻译过且源文、模型、目标语言没变时，工具可能复用本地缓存或已有译文，不再重复调用。从演示模式切到真实翻译后，需要重新点击“开始翻译”；演示结果不会被当成真实翻译。",
            },
        ),
    },
    {
        "key": "translate-pack",
        "title": "三、翻译与打包",
        "questions": (
            {
                "key": "duration",
                "question": "翻译一个模组需要多久？",
                "answer": "取决于文字数量、模型、网络和限流。没有固定时长承诺；首次真实翻译通常比命中本地缓存慢。请以任务进度和日志为准，不要同时重复启动多个任务。",
            },
            {
                "key": "inaccurate",
                "question": "翻译结果不准确怎么办？",
                "answer": "AI 翻译可能出现语境或术语误差。可以重新翻译、更换模型或调整翻译设置。当前版本没有在 GUI 内逐条修改译文的编辑器；需要时可在备份后手动修改 translations 文件夹里的可读 JSON，再回到列表刷新并重新打包。",
            },
            {
                "key": "interrupted",
                "question": "中途关闭或失败会丢失进度吗？",
                "answer": "已经成功保存的译文和缓存通常会保留，失败或未完成项需要重试。重新打开程序后，先在“② 翻译”点“刷新列表”载入已有清单，再检查失败条目并重新点击“开始翻译”。",
            },
            {
                "key": "zip-location",
                "question": "打包后的 ZIP 在哪里？",
                "answer": "默认在 mc-lang-packer-data\\output 文件夹中，文件名通常是你填的资源包名称加 .zip（默认 mc-lang-pack.zip）。界面上的“输出目录”会显示实际路径，也可以点“打开输出目录”。",
            },
            {
                "key": "install-game",
                "question": "ZIP 怎么放进游戏？",
                "answer": "本工具不提供自动安装功能。请按当前 Minecraft 版本或启动器的资源包导入方式，把 output 里的 ZIP 导入并在游戏中启用（常见做法是通过游戏资源包界面，或复制到对应实例的 resourcepacks 文件夹，具体以你的版本为准）。游戏内显示尚未在本项目验收，请自行测试。",
            },
        ),
    },
    {
        "key": "errors",
        "title": "四、常见错误",
        "questions": (
            {
                "key": "http-errors",
                "question": "提示 401、403、402、429 或网络错误怎么办？",
                "answer": "401：Key 不正确或已失效，请从 DeepSeek 平台重新复制完整 Key，粘贴时不要带空格、换行或多余字符。403：账户没有访问权限，请检查 DeepSeek 后台账户状态、API 权限或接口开通情况。402：账户余额不足，请充值或检查计费设置后重试。429：请求过于频繁，请等待后重试，或降低并发数、批次大小。网络错误：请检查网络、代理、防火墙和 API 地址；API 地址通常只填 https://api.deepseek.com，不要填写 /v1/chat/completions 这样的完整接口路径。",
            },
            {
                "key": "pack-failed",
                "question": "翻译完成但打包失败怎么办？",
                "answer": "翻译已经完成，但打包没有成功。请检查 Minecraft 版本、输出目录、文件占用和写入权限，然后重新打包，不需要重新翻译。",
            },
        ),
    },
    {
        "key": "data-help",
        "title": "五、数据与求助",
        "questions": (
            {
                "key": "clear-cache",
                "question": "如何清理缓存？",
                "answer": "关闭程序后，可删除 mc-lang-packer-data\\cache 目录。真实翻译缓存和演示缓存分开存放（演示缓存在 cache\\demo 下）；删除缓存后，下一次真实翻译可能重新调用 API。不要删除 translations 和 output，除非你确认不再需要它们。",
            },
            {
                "key": "report-info",
                "question": "遇到问题应该提供什么信息？",
                "answer": "请提供日志文件、错误提示、当前翻译后端、Minecraft 版本、模组文件名和复现步骤。不要发送完整 API Key，也不要发送完整的 Authorization 请求头；分享前请检查日志里的路径和文件名。",
            },
            {
                "key": "liability",
                "question": "工具出问题造成损失怎么办？",
                "answer": "本工具是本地运行的免费项目，作者会尽力修复问题，但 AI 翻译和资源包兼容性可能存在误差。请自行备份原始模组、翻译结果和资源包，并妥善保管 API Key。详细说明见“安全说明”和“免责声明”；法律规定的强制性责任不受免责声明影响。",
            },
        ),
    },
)


def flattened_questions() -> list[dict[str, Any]]:
    """Return every question in display order with global 1-based numbering."""

    rows: list[dict[str, Any]] = []
    number = 0
    for category in QA_CATEGORIES:
        for item in category["questions"]:
            number += 1
            rows.append(
                {
                    "number": number,
                    "category": category["title"],
                    "category_key": category["key"],
                    "key": item["key"],
                    "question": item["question"],
                    "answer": item["answer"],
                }
            )
    return rows


def question_count() -> int:
    return len(flattened_questions())


def toc_lines() -> list[str]:
    """Plain-text table of contents with category ranges and all questions."""

    rows = flattened_questions()
    lines: list[str] = ["目录"]
    for category in QA_CATEGORIES:
        members = [row for row in rows if row["category_key"] == category["key"]]
        if not members:
            continue
        lines.append(
            f"{category['title']}（Q{members[0]['number']}–Q{members[-1]['number']}，{len(members)} 题）"
        )
        for row in members:
            lines.append(f"  Q{row['number']}. {row['question']}")
    return lines


def handbook_text() -> str:
    """Return the complete handbook as LF-normalised text."""

    rows = flattened_questions()
    lines: list[str] = [
        DOCUMENT_TITLE,
        "=" * 32,
        "",
        "这份说明与程序内置的 Q&A 使用说明使用同一份内容。",
        "程序里随时可以点击主界面的“使用说明”重新打开；也提供“安全说明”和“免责声明”入口。",
        "",
        "【第一次使用：两条路径，任选其一】",
        FIRST_RUN_INTRO,
        "",
    ]
    for path in FIRST_RUN_PATHS:
        lines.append(f"{path['title']}（{path['subtitle']}）")
        for index, step in enumerate(path["steps"], 1):
            lines.append(f"  {index}. {step}")
        lines.append(f"  说明：{path['footer']}")
        lines.append("")
    lines.extend(["【演示模式重要提示】", DEMO_WARNING_TEXT, "", "【目录】"])
    lines.extend(toc_lines())
    lines.extend(["", "【Q&A 使用说明（25 个问题）】"])
    current_category = ""
    for row in rows:
        if row["category"] != current_category:
            current_category = row["category"]
            lines.extend(["", current_category, "-" * 24])
        lines.append(f"Q{row['number']}. {row['question']}")
        lines.append(f"A：{row['answer']}")
        lines.append("")
    lines.extend(["【安全说明】"])
    for index, note in enumerate(SECURITY_NOTES, 1):
        lines.append(f"{index}. {note}")
    lines.extend(
        [
            "",
            "【免责声明】",
            DISCLAIMER_SHORT,
            "",
            "更多法律信息：",
            DISCLAIMER_FULL,
            "",
            "— 完 —",
            "",
        ]
    )
    return "\n".join(lines)


def handbook_bytes() -> bytes:
    """Return UTF-8 with BOM and CRLF line endings, as required by players."""

    text = handbook_text().replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\n", "\r\n")
    return b"\xef\xbb\xbf" + text.encode("utf-8")


def handbook_path(root: str | os.PathLike[str]) -> Path:
    return Path(root) / HANDBOOK_FILENAME


def ensure_handbook_file(root: str | os.PathLike[str]) -> dict[str, Any]:
    """Create the handbook only when missing; never overwrite an existing file."""

    target_root = Path(root)
    path = handbook_path(target_root)
    if path.exists():
        return {"path": str(path), "created": False, "existed": True}
    target_root.mkdir(parents=True, exist_ok=True)
    data = handbook_bytes()
    try:
        # Exclusive create: a concurrent startup must never overwrite an
        # existing handbook (or a player's edited copy).
        with open(path, "xb") as handle:
            handle.write(data)
        return {"path": str(path), "created": True, "existed": False}
    except FileExistsError:
        return {"path": str(path), "created": False, "existed": True}


def handbook_question_count_from_text(text: str) -> int:
    """Small helper used by tests / acceptance scripts to count Q lines."""

    count = 0
    for line in text.splitlines():
        # The body questions start at column 0; the TOC entries are indented.
        if line.startswith("Q") and ". " in line:
            prefix = line[1 : line.find(". ")]
            if prefix.isdigit():
                count += 1
    return count


__all__ = [
    "DEMO_WARNING_TEXT",
    "DISCLAIMER_FULL",
    "DISCLAIMER_SHORT",
    "DOCUMENT_TITLE",
    "FIRST_RUN_INTRO",
    "FIRST_RUN_PATHS",
    "HANDBOOK_FILENAME",
    "QA_CATEGORIES",
    "SECURITY_NOTES",
    "SECURITY_TITLE",
    "ensure_handbook_file",
    "flattened_questions",
    "handbook_bytes",
    "handbook_path",
    "handbook_question_count_from_text",
    "handbook_text",
    "question_count",
    "toc_lines",
]
