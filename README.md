# MC 模组 JAR 语言扫描、翻译与资源包打包工具（阶段 1 + 阶段 2 + 阶段 3 + 阶段 4）

一个只读的 Windows 本地命令行工具：扫描一个或多个 Minecraft 模组 JAR，
定位其中的 JSON / `.lang` 语言文件，统计键与异常，按 modid 计算语言覆盖率并推荐
最完整的源语言，最后输出固定 schema 的 `scan_report.json` 与 `scan_summary.md`。

阶段 2 在阶段 1 报告的基础上，从 JAR 实际条目读取源文本，使用确定性的本地 Mock
翻译器生成译文，写入本地缓存，执行占位符/颜色代码/转义/长度等校验，并输出翻译工作清单、
翻译结果、校验信息、Markdown 摘要和 `translated/` 草稿（阶段 2 说明见后文）。

阶段 3 在保持默认 Mock 行为和阶段 1/2 报告语义不变的前提下，新增**可选的真实 DeepSeek
Chat Completions 后端**：批量请求、JSON Output 协商/降级、错误分类、有限重试与退避、
Token/费用统计、预算停止、断点进度和失败报告（阶段 3 说明见后文）。

阶段 4 新增**纯本地**的 `pack` 子命令：读取阶段 2/3 的翻译结果与正式草稿，按 Minecraft
资源包结构生成 `assets/<modid>/lang/<target_language>.{json,lang}`、固定内容的
`pack.mcmeta`、可复现的 `mc-lang-pack.zip`，以及打包/失败/复核报告和备份（阶段 4 说明见后文）。

**阶段 1 与默认/阶段 2 Mock 不访问网络；阶段 3 只有在用户显式选择 `deepseek` 后端
（或配置中指定）并提供有效 API Key 时才会向配置的 API 地址发起请求。**
阶段 2 的“翻译”仅为可重复的 Mock 文本，不是实际汉化内容；阶段 3 的真实译文质量取决于
所选 DeepSeek 模型与提示词，本工具不保证翻译质量。阶段 4 不调用任何 API。工具始终不修改
原始 JAR、原始语言文件、PCL mods 目录、翻译草稿和缓存。
当前推荐的单文件便携分发见下方“单 EXE 便携分发（v5，当前推荐）”；v4 的单 EXE 分发、玩家说明书与 v3 历史 GUI/打包说明见后文。

## 单 EXE 便携分发（v5，当前推荐）

v5 继续使用单一 `Taffy Minecraft Lang.exe`（内置 CLI、PySide6 与配置模板；程序内部标题与界面文字不变），在 v4 便携版基础上重做
API Key 与首次使用体验。下载/构建后直接把 EXE 放进任意可写目录双击即可，数据仍在 EXE 同级
`mc-lang-packer-data\`。

- **发布文件名与图标**：GUI 发布文件为 `dist\Taffy Minecraft Lang.exe`；EXE、任务栏/Alt+Tab、主窗口与子对话框使用 `assets\app.ico`（含 16/24/32/48/64/128/256 全尺寸）。构建仍使用原 v5 spec：`py -m PyInstaller --noconfirm --clean mc-lang-packer-gui.spec`（spec 内仅更新 name/icon/datas；CLI 仍为 `mc-lang-packer.exe`）。原 `dist\mc-lang-packer-gui.exe` 仅作为历史版本保留，不是发布文件；发布目录只放 `Taffy Minecraft Lang.exe` 与 `使用说明.txt`。详见发布文件名与图标替换报告（本地文档暂未公开）。

- **主界面 API Key 区**：在“② 翻译”顶部直接显示密码输入框、“显示/隐藏”“清除”“测试连接”，
  不再藏在“翻译高级设置”里。输入 Key 后下方立即出现“仅本次使用（默认）/ 永久保存到本机”和
  保存状态；“删除已保存的 Key”就在状态旁，无已保存 Key 时隐藏。
- **仅本次使用**：非空 Key 只注入本次翻译子进程的 `DEEPSEEK_API_KEY`（不改 GUI 自身
  `os.environ`、不写命令行/配置/日志/缓存/ZIP，不新增环境变量）；输入为空时不注入也不清空，
  继续继承原环境并沿用原有 `DEEPSEEK_API_KEY` > `api_key_env` 优先级。
- **永久保存**：仅在风险确认窗口点击“我已了解，继续保存”后才调用 Windows Credential
  Manager 的 `CredWriteW`（目标名 `MC_LANG_PACKER_DEEPSEEK_API_KEY`，Generic /
  `CRED_PERSIST_LOCAL_MACHINE`，UTF-16LE、无结尾 NUL）；`CredReadW` 读取并 `CredFree` 释放；
  不写明文文件、不依赖 pywin32。保存后只显示 `sk-****末4位` 掩码；风险窗口默认焦点在“取消”，
  取消/Esc/关闭 X 均不保存、保留输入并回到仅本次使用；从永久切换为仅本次时会询问是否删除已保存
  Key（默认“保留，仅本次使用”）；删除与失败都有明确提示。
- **测试连接**：真实请求优先 `GET /models`，仅 404/405 时回退最小
  `POST /chat/completions`（`messages:[{role:user,content:hi}]`、`max_tokens:5`、当前模型）；
  401/402/403/429/网络错误绝不无意义回退，文案给出下一步（含“API 地址通常只填
  https://api.deepseek.com，不要填写完整接口路径”）。GUI 输入为空时实时读取已保存凭据；
  也可使用系统/配置环境变量中的 Key，并在状态中只显示来源。日志只写来源/路径/结果/状态码/错误
  类型，不写 Key、掩码或 Authorization。
- **首次使用与内置 Q&A**：正常启动时自动打开 GUI 内置“首次使用向导（可关闭，之后可从“使用说明”
  重新打开）”，提供“路径 A：先试试演示”和“路径 B：直接真实翻译”两条并列路径、5 个分类
  共 25 题的 Q&A；可勾选“不再自动弹出”（仅写入 `mc-lang-packer-data/config/ui_state.json` 的
  `qa_auto_open`，不写 `config.json`/不含敏感数据）；主界面右上角“使用说明”始终可重新打开；
  “安全说明”“免责声明”有明确入口；简版免责声明直接显示在主界面。首次启动还会在
  `mc-lang-packer-data\使用说明.txt` 生成 UTF-8 BOM / CRLF / 25 题 / 带目录的 TXT（已存在不
  覆盖；数据目录已存在但缺文件时启动补齐）。
- **演示模式隔离**：GUI 的 mock 翻译固定使用独立缓存
  `mc-lang-packer-data/demo/cache/translation_cache.json`，真实 DeepSeek 使用原
  `cache/translation_cache.json`；mock 任务完成后写入 `.mc-lang-packer/demo_task.json` 标记，
  切到 DeepSeek 后必须先重新点击“开始翻译”，GUI/CLI 会强制重新翻译（不复用演示占位结果），
  真实结果完成前禁止把演示列表当真实资源包打包（并显示醒目提示）。若已有真实结果，切到演示模式
  会自动使用独立 `demo/translations` 与 `demo/output` 工作区，不覆盖真实产物；切回 DeepSeek 自动
  恢复真实目录。详细行为、限制与证据见 v5 最终报告。

**v5 验证**：全量 **628 passed**（550 项原有测试 + 78 项新增，failed=0/error=0）；最终产物与证据见
v5 最终报告（本地文档暂未公开）、UI 验收证据（本地文档暂未公开）、
便携冒烟证据（本地文档暂未公开）、首次启动证据（本地文档暂未公开）
与 player-gui-v5-*.png（本地文档暂未公开）。**真实 DeepSeek API 端到端翻译/真实计费未执行**（自动化与 v5 冻结
验收使用 mock、本地 loopback HTTP 与假测试 Key），真实 API 仍需玩家用自己的 Key 在本机验证。
下方 v4 说明书描述的是 v4 行为；v5 的 API Key/Q&A 以本报告、程序内置“使用说明”和
`使用说明.txt` 为准。

## 环境与安装

- Python 3.10+（在 Python 3.14.7、pytest 9.2.0、charset-normalizer 3.4.9、httpx 0.29.0 上验证）。
- 使用 `requirements.txt` 中的三个第三方依赖：

```text
pytest>=8.0
charset-normalizer>=3.3
httpx>=0.27,<1.0
```

```powershell
python -m pip install -r requirements.txt
```

若环境里没有可直接调用的 `pytest` 命令，可用等价的 `python -m pytest`。

## 命令行

```powershell
python main.py scan <jar_or_folder> [<jar_or_folder> ...] --output <report_dir>
python main.py scan D:/mods/examplemod.jar --output D:/scan-out
python main.py scan D:/mods D:/extra/another.jar --output D:/scan-out --max-depth 5
```

`translate`（阶段 2/3）与 `pack`（阶段 4）的完整参数分别在对应章节说明；
最简打包用法为 `python main.py pack <translation_output_dir> --mc-version 1.20.1`。

参数与行为：

- 支持单个 JAR、文件夹、多个路径；文件夹递归查找 `.jar`（扩展名大小写不敏感），重叠输入会去重。
- 输入路径本身为第 0 层，默认 `--max-depth 5`。
  - `--max-depth 0`：只检查输入本身是否是 JAR，不列举目录。
  - `--max-depth 1`：检查输入目录的直接子项，不进入更深层目录。
- 符号链接、junction/重解析点、挂载点会在每一层（包括显式输入根路径）被跳过；不可访问的目录也会被跳过。跳过信息打印到 stderr，并写入 `scan_summary.md` 的 `## Scan Warnings`。
- 输出目录不存在时自动创建；已存在时仅覆盖 `scan_report.json` 和 `scan_summary.md`，不删除目录里的其他文件。
- 输出位置保护：扫描文件夹时，`--output` 不能等于或位于该输入文件夹内；扫描单个 JAR 时，`--output` 不能直接等于该 JAR 所在目录。违反时在写任何文件前报错并返回 `1`，不创建输出目录或报告。为兼顾 `<tmp>/mod.jar` + `--output <tmp>/out` 的常见用法，显式扫描单个 JAR 时允许在其所在目录下写入用户指定的报告子目录（已存在或新建均可）；这是唯一会向 JAR 所在目录写入的显式例外，JAR 本身始终不变。
- 所有报告路径都使用绝对路径的 POSIX 风格（`/`），JAR 内路径也统一为 `/`。
- 退出码：
  - `0`：所有发现的 JAR 都成功，或部分失败但至少一个成功；
  - `1`：没有找到任何 JAR，或所有 JAR 都失败；
  - `2`：命令行参数错误（由 argparse 返回）。
- 某次扫描即使找不到 JAR，也会写出空报告；此时 Markdown 的 Overview 之后写有“未找到 JAR”。

## 语言文件识别

### 候选目录与 `path_type`

| JAR 内位置 | `path_type` | 说明 |
| --- | --- | --- |
| `assets/<modid>/lang/...` | `standard` | 标准资源目录 |
| `data/<modid>/lang/...` | `data_path` | 服务端/数据目录；**只认 `lang` 子目录** |
| `assets/<modid>/<其他子目录>/...` | `custom` | 包括 `i18n`、`locale`、`locales`、`translations` 及任意其他子目录 |
| 顶层 `i18n/`、`locale/`、`locales/`、`translations/` | `inferred_path` | 无 `assets/<modid>` / `data/<modid>` 前缀 |

- `data/<modid>/i18n/`、`data/<modid>/locale/`、`data/<modid>/locales/`、`data/<modid>/translations/`
  以及 `data/<modid>/` 下其他非 `lang` 目录**完全不扫描**，也不会被赋予新的 `path_type`。
- 直接放在 `assets/<modid>/` 根下（没有子目录）的 JSON/`.lang` 不是候选文件。
- 上述候选目录中的支持扩展名：`.json`、`.lang`、`.properties`（扩展名大小写不敏感）。
- 文件名（去掉扩展名）须像语言代码，例如 `en_us`、`zh_cn`、`ja_jp`、`lzh`、`es_419`；
  规则为 2–3 个字母开头、可跟若干 `_` 加 2–4 位字母数字段。文件名大小写不敏感，
  报告中的 `language` 一律小写（`EN_US.JSON` → `en_us`），而 JAR 内 `path` 保持原拼写。
- 除 `assets/<modid>/lang/` 外，其他语言目录允许继续嵌套（如 `i18n/sub/de_de.json`）。

### modid 识别

对每个 JAR，主 modid 按以下固定顺序确定：

1. `META-INF/mods.toml`：用正则 `modId\s*=\s*"([^"]+)"` 读取第一个匹配；不引入 TOML 解析器。
2. `fabric.mod.json`：读取 `id` 字段（不是 `modid`）。
3. 路径：语言文件位于 `assets/<pathmodid>/...` 或 `data/<pathmodid>/...` 时，唯一的路径 modid。
4. JAR 文件名去掉 `.jar`（如 `my-mod-1.2.jar` → `my-mod-1.2`）。

`modid_source` 只会是 `mods.toml`、`fabric.mod.json`、`path`、`jar_filename` 或（损坏 JAR 的）`null`。

如果元数据条目存在但读取失败（例如单个条目的 CRC 错误、加密或不支持的压缩方式），按“无可读元数据”处理并继续尝试下一优先级来源，不会因此丢弃其余可读语言文件。

语言文件自身的 `modid` 归属：

- 有 `assets/<modid>` / `data/<modid>` 前缀的文件，取该路径中的 modid 段；
- 顶层 `i18n`、`locale`、`locales`、`translations` 文件归属该 JAR 的主 modid，并标为 `inferred_path`；
- 没有元数据且路径中出现多个不同 `<modid>` 段（例如同时有 `assets/foo/...` 与 `assets/bar/...`）时，
  **JAR 的主 modid 回退为 JAR 文件名**（`jar_filename`），不会按出现次数猜测；这些带路径的文件仍分别归属其路径 modid。

## 解析与统计

### JSON

- 只接受 UTF-8 与 UTF-8 BOM。有 BOM 时用 `utf-8-sig` 解码并剥除，`encoding` 为 `utf-8-sig`；
  无 BOM 的 UTF-8 为 `utf-8`。两者 `encoding_confidence` 均为 `1.0`。
- 非 UTF-8 的 JSON 直接 `status: failed`，`encoding` / `encoding_confidence` 为 `null`，
  `parse_errors` 为 `{"type": "encoding_error", "message": "not valid utf-8"}`；**JSON 从不调用 charset-normalizer**。
- JSON 语法错误：`status: failed`，保留已确定的编码，`encoding_confidence: 1.0`，
  `parse_errors` 记录 `json_decode_error`（含 `message`、`line`、`column`）。
- 严格按 JSON 标准解析：Python 默认接受的 `NaN`、`Infinity`、`-Infinity` 会被拒绝，同样按 `json_decode_error` 记为 `failed`（用 `parse_constant` 拒绝，位置兜底为第 1 行第 1 列；`message` 如 `invalid JSON constant: NaN`）。
- 用 `object_pairs_hook` 检测重复键：保留最后一个值；`duplicate_keys` 记录所有重复键路径，
  每个不同位置只记一次、按首次出现顺序。顶层键就是键名；嵌套对象用点路径（`a.b`），数组内索引用 `a[0].b`。
  去重按原始 JSON 树的位置进行，遍历范围包括被后值覆盖的旧对象中的嵌套重复；如果键名本身含 `.` 或 `[0]` 导致不同位置的显示文本相同，输出列表会保留两条相同文本，而不会静默丢掉一个位置。
- 空值：空字符串、纯空白字符串、`null` 都计入 `empty_count`，同时计入 `key_count`。
  非空字符串计入 `non_empty_count`。
- 数字、布尔值等非字符串标量：不计入 `key_count` / `non_empty_count` / `empty_count`；
  记录到 `invalid_values` 和 `parse_errors` 的 `invalid_value`，`actual_type` 为 Python 类型名（`int`、`bool`、`float`…）。
- 顶层值是对象或数组：
  - `status` 为 `non_standard_nested`；**不扁平化**，也不使用嵌套内的键；
  - 这些顶层键计入 `key_count`（顶层对象/数组键），但不计入 `non_empty_count` / `empty_count`；
  - 它们同时作为非字符串值记录到 `invalid_values`，并记录一条 `nested_structure` 错误；
  - `nested_structure.top_level_keys` 是该 JSON 的全部顶层键（去重后按出现顺序）；
  - 整个文件不参与覆盖率计算。
- 数字/布尔等非法标量即使和嵌套结构出现在同一文件，也不计入 `key_count`；对象/数组键则按上一条计入。

### `.lang`

- 只支持等号 `=`，且只按第一个 `=` 切分一次；value 可以包含 `=`、`:`、URL 等。**不支持冒号分隔**。
- 逐行用 `splitlines()`，因此 CRLF 的 `\r` 不会进入行内容或指令匹配。
- 忽略空行；`lstrip()` 后以 `#` 开头的是注释；`!` 不是注释语法。
  非空、非注释且不含 `=` 的行（如 `https://example.com`、`foo: bar`、无等号的 `!` 行）静默忽略，不报 `lang_parse_error`。
- 含 `=` 但第一个 `=` 前只有空白（如 `=value`、`  =value`）的行报 `lang_parse_error`，保留原始行（**含行首空白**）。
  其余含 `=` 的行，键名保留原始拼写（不修改大小写/空格），值只用于空值判断。
- `key=` 或 `key=` 后只有空白 ⇒ 空值。重复键保留最后一个值；`duplicate_keys` 每个重复键只记一次。
  计数均基于去重后的最终键集合（与 JSON 的“最后值生效”一致）。
- 没有等号的行不参与键计数，也不产生错误；`=value` 这类错误行不参与计数。

编码规则（仅 `.lang` 使用 charset-normalizer）：

1. 有 UTF-8 BOM：先尝试 `utf-8-sig`；成功则 `encoding: utf-8-sig`、`encoding_confidence: 1.0`。
2. 无 BOM：先尝试 `utf-8`；成功则 `encoding: utf-8`、`encoding_confidence: 1.0`。
3. 失败后调用 `charset_normalizer.from_bytes(data).best()`；返回有效结果时取
   `encoding = 规范化后的小写 Python codec 名`，`encoding_confidence = best.percent_coherence / 100.0`。
   即使置信度低也不改变 status（不会仅因低置信度标为 `needs_review`）。
4. 返回 `None`（或没有可用的编码结果）⇒ `status: needs_review`、`encoding` / `encoding_confidence` 为 `null`，
   所有计数为 0，`parse_errors` 为 `{"type": "encoding_error", "message": "encoding not determined"}`。
5. `.lang` 使用 charset-normalizer 且 `encoding_confidence < 0.5` 时，额外列入 `low_confidence_encodings`
   （只含 `jar`、`path`、`encoding`、`encoding_confidence`，confidence 与 `language_files` 中完全同值）。
   0.5 只是人工复核阈值，不是 charset-normalizer 的硬阈值。

`#PARSE_ESCAPES`：

- 解码成功后、逐行解析前，先按 `splitlines()` 扫描。只有一行 `lstrip()` 后**整行恰好等于** `#PARSE_ESCAPES`
  才算指令；注释/说明里含该子串、或后面还有文字，都不触发。
- 触发后不按普通规则解析，也不报告其中的 `key:value` 行；文件标为 `needs_review`，计数全 0，
  `duplicate_keys` / `invalid_values` 为空，`parse_errors` 只记录**第一个**指令行：
  `{"type": "lang_parse_error", "line": 行号, "content": 原始行}`；原始行保留行首空白，但不含 `\r` / `\n`。

### `.properties`

不解析，也不尝试翻译；仅作为候选语言文件记录：`format: "properties"`、`status: "unsupported"`、
计数与错误列表为空、`encoding` / `encoding_confidence` 为 `null`。它会计入 `total_file_count`，
但不参与覆盖率。

### `status` 优先级

```
failed > non_standard_nested > invalid_value > needs_review > unsupported > ok_with_warnings > ok
```

其他问题不会被丢弃：例如重复键 + 非字符串值 ⇒ `status: invalid_value`，但 `duplicate_keys` 与
`invalid_values` / `parse_errors` 都保留。带重复键的 JSON / `.lang`、带无效行的 `.lang` 在没有更严重问题时为
`ok_with_warnings`。

## 主文件、覆盖率与源语言推荐

### 同 modid、同语言的多文件

**主文件选择**（只用于展示与推荐平局中的 `path_priority` / `file_path`）：

1. `standard` → `data_path` → `custom` → `inferred_path`；
2. 同一路径等级下，JSON 优先于 `.lang`（`properties` 排在最后）；
3. 同等级再按 JAR 内路径升序，取第一个；跨 JAR 同路径时最后用 JAR 路径升序保证确定性。

该选择在 `language_selector.select_primary_file()` 中实现，并在 `scan_summary.md` 的
`## Primary Files` 里逐 modid/语言列出（JSON schema 固定，没有主文件字段）。

**覆盖率合并**（独立于主文件规则）：

- 同一 `(modid, language)` 的所有参与文件，按 JAR 内路径升序排序后依次合并键；
  重复键以后面路径的文件为准（与主文件优先级无关）。
- 空字符串 / `null` / 纯空白字符串在合并结果中仍是“空值”，覆盖掉前面的非空值时会让该键变回未翻译。
- 参与覆盖率计算的文件：`status` 为 `ok` 或 `ok_with_warnings` 的 JSON / `.lang` 文件。
  以下文件**整体排除**：`failed`、`non_standard_nested`、`invalid_value`、`needs_review`、`unsupported`。
- `file_count` = 实际参与计算的文件数（即上述可参与文件数）；
  `total_file_count` = 该语言发现的全部文件数，包含被排除的损坏、嵌套、非字符串值、无法解码、
  需要复核和 `.properties` 文件。
- `non_empty_count` = 合并后最终值为非空字符串的**不同键**数量。
- 覆盖率分母 = 该 modid 下所有参与文件的键并集大小；空值键仍属于并集的一部分
  （例如 100 个键中 95 个非空 ⇒ 覆盖率 95%，而不是 100%）。
- 不同语言之间不合并键；同一个 modid 出现在多个 JAR 中时，仍按该 modid 统一合并。
- `coverage = 该语言合并后的 non_empty_count / 该 modid 所有参与文件的键并集大小`；
  并集为空时 `coverage = 0.0`，没有有效语言。

### 推荐排序与 `reason`

对每个有语言文件的 modid，按以下升序键排序（即从好到差）：

1. `-coverage`；
2. `-non_empty_count`；
3. 主文件的 `path_priority`（standard 0、data_path 1、custom 2、inferred_path 3）；
4. 所有参与文件中的最低 `encoding_confidence`，取负值（即越高越好）；
5. 所有参与文件的 `parse_errors` 总数（越少越好）；
6. 主文件的 JAR 内 `file_path` 字符串（稳定兜底，越靠前越好）。

`reason` 只取以下枚举：`highest coverage`、`tie-break: non_empty_count`、
`tie-break: path_priority`、`tie-break: encoding_confidence`、`tie-break: parse_errors`、
`tie-break: file_path`、`no_valid_language`。没有硬编码 `en_us`：如果 `de_de` 覆盖更完整或平局规则更优，
就推荐 `de_de`。

没有任何有效键的 modid 仍保留在 `recommended_source_language` 中：

```json
{
  "language": null,
  "coverage": 0.0,
  "non_empty_count": 0,
  "reason": "no_valid_language"
}
```

对应的覆盖率候选仍会列出（`is_recommended: false`，`file_count: 0`）。

关于“空值”口径：空值键（`""`、纯空白、`null`）仍是可识别的键，会进入该 modid 的键并集分母。因此，如果一个 modid 只包含这些空值键，它仍被视为有“有效键”，只是所有候选的 `coverage` 都是 `0.0`；`no_valid_language` 只在所有参与文件的键并集为空时使用（例如全部损坏、嵌套、非法值、待复核或不支持）。

## 输出与只读安全

- `scan_report.json`：顶层固定为 `jars`、`language_files`、`modid_language_coverage`、
  `recommended_source_language`、`duplicate_modids`、`failed_jars`、`low_confidence_encodings`、`summary`，
  不添加额外字段。损坏 JAR 在 `jars[]` 里保留完整记录（`modid` / `modid_source` 为 `null`、
  `status: "failed"`），`failed_jars[]` 只是 `{path, error}` 最小投影。
- `scan_summary.md`：包含 `# Scan Summary`、`## Overview`、`## Low Confidence Encodings`、
  `## Per Mod`、`## Errors`，并额外提供 `## Primary Files`（有内容）和 `## Scan Warnings`（有跳过项时）。
  `Files needing review` 与 `summary.needs_review_count` 完全一致（只统计严格等于 `needs_review` 的语言文件）。
  没有低置信度编码时 Low Confidence 写“无”；没有错误时 Errors 写“无”。
- 所有 JAR 仅通过 `zipfile.ZipFile(..., "r")` 在内存中读取条目；**不解压到磁盘**，不写、不移动、
  不重命名、不删除输入 JAR。工具不会自行向原始 mods 目录写入任何内容，报告只写到 `--output` 指定目录；
  输出位置保护按上文的规则执行（扫描文件夹时拒绝内部输出；显式扫描单个 JAR 时，仅允许用户指定的报告子目录这一例外）。
- 扫描不调用网络、不调用翻译 API，也不生成任何翻译文本、资源包或 ZIP。

## 测试

```powershell
python -m pytest tests/ -v
```

`tests/conftest.py` 的 `jar_factory` fixture 仅用 `zipfile` 在 pytest 的 `tmp_path` 下动态构造 JAR，
仓库不包含二进制 JAR。`tests/test_core.py` 的 docstring 标出对应的需求编号（1–51），
并补充了以下测试：路径优先级/合并方向、推荐平局的主要可触发 reason、嵌套键路径去重与点号碰撞、
状态优先级保留其他问题、输出目录保留已有文件、跳过不可读目录、跳过 junction/符号链接、
显式链接根路径与挂载点也跳过、缺失输入警告、严格 JSON 常量、元数据条目读取失败回退、
有效 fabric 回退、输出目录与输入重叠保护、混合有效/排除文件的 `file_count`/`total_file_count`、
多文件最低置信度与 `parse_errors` 汇总、主文件路径升序与全部路径等级、空值键口径等。共 83 个 pytest 用例。

安全测试会在扫描前后比较原始 JAR 的 SHA-256、字节大小、`st_mtime_ns`，并检查原始 mods 目录没有多出文件。

阶段 2 在 `tests/test_translation.py` 中另有 74 个 pytest 用例，分组覆盖：Mock 与校验单元测试、
缓存生命周期（命中、六字段失效、force、损坏备份、损坏条目重译）、核心 CLI 输出与计数一致性、
源语言/状态/过滤/limit 选择、`.lang` 与 JSON 草稿布局、目标合并/备份、部分与全部失败退出码、
真实 subprocess、`--rescan` 与阶段 1 报告保护、原始 JAR 和 mods 目录只读安全，
以及孤立代理项、缓存路径冲突、空主文件回退、force 写缓存等边界回归。
阶段 3 在 `tests/test_deepseek_client.py`（51 个）和 `tests/test_api_translation.py`（35 个）
中另有 **86** 个 pytest 用例，覆盖 API Key 来源/优先级/明文拒绝、请求与提示词协议、批次与索引校验、
空 content、Markdown 降级、`finish_reason=length`、401/403/402/413/422 不重试、
408/409/429/5xx/超时/连接错误重试与退避抖动、usage/费用/缺失 usage、token/费用预算、
`--limit` 与缓存命中的新口径、批次失败隔离、缓存命中零请求、force、后端缓存隔离、
断点进度、失败译文报告、`--dry-run`、真实 CLI 退出码、并发上限与本地 loopback 服务器冒烟，
以及 stage4-prompt-v1 的完整提示词契约、可选上下文字段、`existing_translations` 全量只读注入与
有效译文分类、普通/强制模式 items 与已有译文关系、`vanilla_reference`/`batch_context` 固定 `{}`、
glossary 配置读取/默认值、glossary 冲突 warning、已有键保留与术语表新译名、
防御性 null 单项失败并保留旧值、模型响应按 index 对齐、旧 stage3 缓存不命中与七字段新键。
所有 HTTP 测试只使用 `httpx.MockTransport` 或本次测试创建的 `127.0.0.1` 服务；autouse guard
会拒绝任何非 loopback 请求（真实 subprocess 测试也在子进程中安装同样的 loopback guard）。
阶段 1～3 另有 **32** 个目标继承补丁用例在 `tests/test_target_inheritance.py` 中，覆盖：
`existing_target`/英文占位/无效目标/缓存/待翻译分类，`--force-translate` 与 `--limit` 交互，
dry-run 与正式 `planned_job_ids`/后端请求逐项一致，目标缺失与精确 `translation_results.json`
回退，无效目标文件 `target_file_invalid`，空/非字符串目标忽略，真实 99 源键/37 旧键/19 缓存/
44 占位的合并草稿与再次 dry-run（100 键），字节相同不重写/不改 mtime，变化先备份再原子写，
写失败保护，原始目标 provenance/`original_<target>` 快照区分“原有键”与“缓存补入键”，
JSON BOM/CRLF/4 空格/键顺序与转义，`.lang` 目标继承，多 mod/多目标语言独立路径，
以及备份不进入阶段 4 ZIP。
阶段 1～3 合计 **275** 个用例。阶段 4 另有 `tests/test_resource_pack_builder.py` 的 **100** 个用例
（含补丁新增的错误码统一、草稿冲突回退、已有损坏文件整体排除与离线端到端场景），
全部测试合计 **375** 个用例。

## 阶段 1 限制

- 不实现完整 Java properties 转义；`#PARSE_ESCAPES` 文件只标记待复核。
- `.lang` 不支持 `:` 分隔符和 `!` 注释；非等号行按规范静默忽略。
- `.properties` 仅登记为 unsupported。
- 阶段 1 本身仅进行扫描、统计分析、推荐和报告，不执行翻译、缓存、资源包、GUI 或打包。
- 候选语言文件按语言代码文件名识别；自定义目录中命名不符合语言代码规则的其他 JSON 不会被当作语言文件。
- 按固定 JSON schema，跳过的文件系统路径不进 JSON；它们记录在 Markdown 的 `## Scan Warnings` 与 stderr。

## 阶段 2：本地 Mock 翻译、缓存与校验

阶段 2 读取阶段 1 的 `scan_report.json`，按报告中的 `jar` + `path` 从只读打开的原始 JAR
读取实际键和值（不使用 `key_count` 推断键），生成翻译工作项、Mock 译文、本地缓存、校验结果、
`translation_jobs.json`、`translation_results.json`、`translation_summary.md` 和
`translated/` 草稿。阶段 2 本身没有真实 DeepSeek 调用、网络请求、最终资源包、ZIP、GUI 或 EXE；
真实 DeepSeek 后端是阶段 3 的可选功能（见后文）。

### 用法

```powershell
python main.py translate D:/scan-out/scan_report.json --output D:/translated-out
python main.py translate D:/scan-out/scan_report.json --output D:/translated-out --target-language de_de
python main.py translate D:/scan-out/scan_report.json --output D:/translated-out --limit 20
python main.py translate D:/scan-out/scan_report.json --output D:/translated-out --modid examplemod --language en_us
python main.py translate D:/scan-out/scan_report.json --output D:/scan-out --rescan
python main.py translate D:/mods --rescan --max-depth 5 --output D:/translated-out
```

主要参数：

- 位置参数：默认必须是阶段 1 的 `scan_report.json`；带 `--rescan` 时也接受 JAR 文件、文件夹，
  或一个已有报告（从其 `jars[].path` 重新扫描）。
- `--output`：翻译报告、缓存、备份和草稿的输出根目录。与阶段 1 一样不会删除目录内其他文件。
- `--source-language`：覆盖所有 modid 的源语言；省略时逐 modid 使用阶段 1 的推荐源语言。
- `--target-language`：默认 `zh_cn`。目标与源相同则跳过该 modid（`same_language`）。
- `--language`：只处理该语言的源文件；未给 `--source-language` 时它同时作为源语言选择。
  两者都给且不相等时，没有可匹配的源文件，该 modid 不产生工作项。
- `--modid`：只处理指定 modid。筛选不到的 modid 会产生空报告并退出 `1`。
- `--limit N`：只取前 N 个**本次需要新翻译**的工作项（按 modid 排序、报告内文件顺序、
  键/行顺序；包括缺失、英文占位、目标无效、缓存未命中等）。有效的 `existing_target`、
  缓存命中、`skipped` 不消耗 limit；被截断的项不进入 jobs/results，草稿仍保留旧值或
  写入源英文占位。没有可翻译工作项时按退出码规则返回。
- `--force-translate`：忽略缓存命中与有效 `existing_target`，重新翻译全部源语言键；
  成功的新译文会覆盖同键缓存条目，失败项或被 `--limit` 截断的项保留旧目标值；
  未参与本次运行的旧键/额外键不得删除。
- `--overwrite-target`：兼容旧命令行的保留参数；现在已有目标始终按键合并，变化前都会备份，
  逐字节相同的内容不会重写，因此不再需要该参数来允许更新草稿。
- `--rescan`：先重新扫描再翻译，并把新的 `scan_report.json`、`scan_summary.md` 写进输出目录；
  `--max-depth` 仅影响对文件夹目标的重新扫描。
- `--include-status`：默认只处理 `ok` / `ok_with_warnings`；此参数可指定额外状态（可重复或用逗号分隔，
  例如 `--include-status failed needs_review unsupported`）。额外状态只生成 `skipped` 记录，
  永远不会进入翻译，也不会被强行解析或扁平化。额外状态的范围是 `--modid`/`--language`
  过滤后的全部语言文件，不限于最终选中的源语言；跳过记录的 `source_language` 写该文件的实际语言。
- `--cache-file`：自定义缓存路径；默认 `<output>/translation_cache.json`。缓存路径不得等于或
  覆盖阶段 1 的 `scan_report.json` / `scan_summary.md`、阶段 2 的报告/摘要、rescan 将写出的
  scan 报告，也不得落在 rescan 输入文件夹内或恰好等于某个草稿目标路径。
- 为便于测试缓存失效和 strict 校验，还支持 `--model-name`、`--prompt-version`、
  `--strict-placeholders`。默认 `model_name="mock-translator-v1"`、`prompt_version="stage2-mock-v1"`；
  修改前两者会改变缓存键并刷新缓存头，`--strict-placeholders` 把占位符顺序变化从 warning 升为 error。

退出码：

- `0`：至少有一个 `translated` 或 `cached` 结果；其他项可以跳过或失败（部分失败仍为 `0`）。
- `1`：没有成功译文（全为 skipped/failed）、没有可翻译项、报告不存在/格式无效、
  输入无效或其它的未处理输入/输出错误。
- `2`：argparse 参数错误。

### 输入选择与工作项

- 默认只读阶段 1 报告；`--rescan` 才调用阶段 1 扫描。未启用 `--rescan` 时，即使 `--output`
  就是报告所在目录也不会改写 `scan_report.json` 或 `scan_summary.md`。
- 每个 modid 的默认源语言取 `recommended_source_language[modid].language`；
  推荐为 `null`/没有可用非空键/唯一可翻译来源为空值文件时，只输出 `no_valid_source` 跳过报告，
  不调用翻译器。
- 对选定的源语言，只处理 `status` 为 `ok`/`ok_with_warnings` 且格式为 `json`/`lang` 的可用文件；
  同一语言有多个可翻译文件时，按阶段 1 的 `primary_sort_key` 依次尝试，选第一个
  **可读且至少有一个非空字符串**的可用文件作为主文件翻译；其余不生成工作项。
  这样最高优先级文件若全是空值或读取失败，不会被误报 `no_valid_source`，
  而会回退到下一个可用的同语言文件；默认草稿路径 `translated/<modid>/<target>.<ext>`
  也仍不会因多个源文件冲突。
- 实际键/值必须从 JAR 条目重新读取；报告中的计数只用于筛选状态，不用于枚举键。
  `.lang` 的主文件若含 `#PARSE_ESCAPES`，阶段 1 已把它标为 `needs_review`，默认排除，
  `--include-status needs_review` 时也只输出 `needs_review` 文件级跳过，不写草稿。
- 源语言与目标语言相同时，一个 modid 只产生一条文件级 `same_language` 跳过记录（`key=null`）。
- 工作项固定包含：`modid`、`source_language`、`target_language`、`jar`、`source_path`、
  `target_path`、`format`、`key`、`source_text`、`source_type="string"`、`context=null`。
  `target_path` 是 JAR 内目标路径（把源文件名换成 `<target>.<format>`，保留原目录段）。
  路径全部为 POSIX 斜杠；`jar` 为原报告的绝对路径。
- 只有非空字符串值进入 `jobs`。空字符串、纯空白、`null` 在可翻译文件中是键级 `empty_value` 跳过；
  非字符串标量是键级 `non_string_value`；整个嵌套 JSON 文件被排除（不是只跳过嵌套键）。
  若一个源文件最终没有任何可翻译键，则降为一条文件级 `no_valid_source`，不产生空草稿。
- JSON 字符串/键若是无法编码成 UTF-8 的孤立代理项（如 `\ud800`），该文件按 `encoding_error`
  文件级跳过；自定义后端若返回这种译文，该条为 `failed` 且 `validation` 有
  `invalid_json_string`，报告以安全转义写出，不会让进程崩溃或丢失文件。
- JSON 重复键遵循阶段 1 的最后值规则：`json.loads` 只保留最终值，工作项与草稿都不包含旧值。
  `.lang` 重复键也只对最后一行生成工作项，草稿中较早的重复行保持原文不动。
- 阶段 1 的 `duplicate_keys` 保留在未改动的 `scan_report.json` 中；阶段 2 的固定工作项/结果 schema
  不添加额外 `duplicate_keys` 字段。

### 跳过项

跳过项也出现在 `translation_results.json.results[]`，`status="skipped"`，`key` 对值级项是实际键名，
对文件级/模组级项是 `null`；`source_text` 与 `translated_text` 为 `null`，`validation.passed=true`。
`skip_reason` 只使用规定的十种枚举：

| `skip_reason` | 场景 |
| --- | --- |
| `empty_value` | 可翻译文件中的空串/纯空白/`null` 值（键级） |
| `non_string_value` | 数字、布尔等非字符串值，或被 `--include-status` 列入的 `invalid_value` 文件 |
| `nested_structure` | 嵌套 JSON 文件，或被列入的 `non_standard_nested` 文件 |
| `parse_error` | 无法读取 JAR 条目、JSON 语法错误、`failed` 且非编码原因 |
| `encoding_error` | 无法确定/执行解码，或 `failed` 且含 `encoding_error` |
| `unsupported_format` | `.properties` 等不支持的格式 |
| `needs_review` | 阶段 1 的 `needs_review` 文件（如 `#PARSE_ESCAPES`） |
| `same_language` | 目标语言等于源语言（`source and target language are the same`） |
| `no_valid_source` | 推荐为空、无可用来源或来源没有任何非空字符串 |
| `target_already_exists` | 旧版本曾用于“目标存在则整文件跳过”；当前按键合并流程不再产生该跳过项 |

`--include-status` 未指定的排除状态文件默认静默忽略；指定后才生成文件级跳过记录。
与选中源语言不同语言的排除文件也可通过 `--include-status` 出现在报告中（其 `source_language`
是实际文件语言），但不会生成工作项或草稿，也不会改变顶层或 Per Mod 的选中源语言
（它们优先按实际工作项的源语言聚合，只有没有任何工作项时才回退到结果记录）。
`same_language`、`no_valid_source` 不受 `--include-status` 影响，始终报告；`target_already_exists`
仅为兼容旧报告保留，不再由新的目标继承/合并流程写出。

### 输出文件与计数

输出根目录（`--output`）中会生成：

```text
translation_jobs.json
translation_results.json
translation_summary.md
translation_cache.json           # 或 --cache-file
translated/<modid>/<target>.json # 或 .lang
backups/<timestamp>/...           # 已存在目标被 changed 合并/替换时的旧文件备份
translation_target_baseline.json  # 原始可用目标键 provenance（正式运行、有原始目标时）
```

- `translation_jobs.json`：`version=1`、`source_language`、`target_language`、`model_name`、
  `prompt_version`、`total_items`、`translatable_items`、`skipped_items`、`jobs`。
  `jobs` **只包含本次计划实际送交后端的 new work（即 dry-run 的 Planned items）**；
  缓存命中与复用的 `existing_target` 不在 `jobs` 中。`translatable_items == len(jobs)`；
  `total_items` 等于结果数（结果还可能包含缓存命中、复用的已有目标、空值跳过等）。
  存在已有目标/缓存命中时，还会写出 `planned_job_ids`（与 dry-run `Planned job IDs` 一致）、
  `target_classification` 和必要的 `warnings` 字段。
- `translation_results.json`：`version=1`、`source_language`、`target_language`、`model_name`、
  `prompt_version`、`summary`、`results`。结果固定字段：
  `modid`、`source_language`、`target_language`、`jar`、`source_path`、`target_path`、`format`、
  `key`、`source_text`、`translated_text`、`status`、`cache_hit`、`validation`；
  当前每个结果另有 `classification`（`existing_target`/`existing_english_placeholder`/
  `existing_target_invalid`/`cached`/`to_translate`/`skipped` 等）；
  `skipped` 另有 `skip_reason`；校验失败为 `status="failed"`，保留译文与 `validation.errors`；
  后端抛出异常时也记为 `failed`（`translated_text=null`，额外带一个 `error` 字符串）。
  `status` 只使用 `translated`/`cached`/`skipped`/`failed`。
  存在已有目标或目标文件无效时，顶层还会带 `target_classification`、`draft_statuses`、
  `warnings`（见下文“目标语言继承、分类与按键合并”）；普通全新首跑保持原有顶层字段。
- `summary` 固定字段：`total_items`、`translated`、`cached`、`skipped`、`failed`、
  `validation_errors`、`validation_warnings`。前五者与 `results` 逐项计数一致，
  后两者分别是所有结果 `validation.errors` / `validation.warnings` 条目总数。
  校验失败/后端异常的译文不写入缓存；warning 不影响成功，仍正常 `translated`/`cached`。
- 单文件失败/校验错误不会令进程崩溃；其余键继续处理。
- `translation_summary.md` 固定包含 `# Translation Summary`、`## Overview`、`## Per Mod`、
  `## Errors`、`## Skipped Items`、`## Generated Drafts`，字段顺序与模板一致。
  没有错误/没有跳过项时对应章节写“无”；没有草稿时 Generated Drafts 也写“无”。
  `Generated Drafts` 列的是相对输出目录的 POSIX 路径（例如 `translated/examplemod/zh_cn.json`）。
- `source_language` 是全局覆盖值；否则优先取本次实际工作项（含校验失败项）的源语言集合：
  唯一语言写该语言，多种语言（正常多 modid 各自采用不同默认推荐）写 `"mixed"`。
  没有工作项时（如全是 `no_valid_source`/`same_language`/仅 `--include-status` 跳过）才回退到
  结果记录的语言聚合；完全没有来源时为 `null`（Markdown 显示“无”）。Per Mod 的 `Source`
  使用同一规则按 modid 聚合，因此其他语言的诊断跳过不会把已选 `en_us` 误标为 `mixed`。

### Mock 翻译器与校验

- `MockTranslator.translate(item)` 返回 `TranslationResult(translated_text="[<TARGET_UPPER>] " + source_text)`。
  `zh_cn` 标记是 `[ZH_CN] `，`de_de` 是 `[DE_DE] `。完全确定性，无随机/网络。
- 由于完整源文本被原样接在标记后，所有占位符（`%s`、`%d`、`%f`、`%s1`、`{0}`、`{1}`、`${name}`）、
  Minecraft 颜色代码（`§a`、`§l`、`§r` 等）、真实换行、`\t`、引号、反斜杠都保持顺序与数量。
- 空串、纯空白、`null`、数字、布尔、数组、对象或 `source_type != "string"` 传给 Mock
  会抛 `TranslationInputError`；正常流水线在调用前已过滤。
- 阶段 2 的 `TranslationBackend` 仅由 `MockTranslator` 实现；阶段 3 新增
  `DeepSeekTranslator`/`DeepSeekBackend`（见后文），并保持同一后端的单条 `translate` 协议。
- 校验结果固定为 `{"passed": bool, "errors": [{"code","message"}], "warnings": [...]}`。
  errors code 只用：`empty_translation`、`placeholder_missing`、`placeholder_count_mismatch`、
  `color_code_missing`、`escape_sequence_mismatch`、`invalid_json_string`、`unexpected_line_break`。
  warnings code 规范列表为：`translation_too_long`、`translation_too_short`、`untranslated_text`、
  `duplicate_translation`。
- 校验规则：空/纯空白译文 → `empty_translation`（并短路）；某占位符在源出现而译文完全没有 →
  `placeholder_missing`；类型仍出现但次数不同（或译文新增了源中没有的占位符）→
  `placeholder_count_mismatch`；类型与数量一致但顺序不同 → 非 strict 为 warning，
  `--strict-placeholders` 时为 error；颜色码数量不足/多余 → `color_code_missing`；
  换行、tab、反斜杠、双引号结构变化 → `escape_sequence_mismatch`（源无换行而译文新增换行单独记
  `unexpected_line_break`）；JSON 无法作为合法字符串序列化/回读 → `invalid_json_string`；
  译文长度 > 源 3 倍 → `translation_too_long`；< 源 10% → `translation_too_short`；
  译文等于源且不含目标标记 → `untranslated_text`；
  不同源文本得到完全相同的译文时，后续项记 `duplicate_translation` warning。
- 规范警告枚举没有单独的“占位符顺序”code；非 strict 的顺序变化因此复用允许的
  `placeholder_count_mismatch` 作为 warning code，message 明确写 “placeholder order changed”，
  strict 时同 code 放进 errors。规范的颜色码顺序警告也未单列 code，本实现只校验数量/存在性。

### 缓存

- 默认 `translation_cache.json`，结构与第 7 节一致：`version=1`、`model_name`、`prompt_version`、
  `entries`；每条 entry 固定 9 个字段，`status` 只写 `"success"`，`created_at` 为带时区的 ISO-8601。
  不保存 API Key、请求头、响应或无关个人信息；加载时拒绝带额外字段、无法 UTF-8 编码或
  `created_at` 不能按 ISO-8601 解析的条目（按损坏条目处理并备份）。
- 缓存键为六个字段按字面顺序用 `\x1f` 连接后 UTF-8 的 SHA-256：
  `modid`、`language_key`（工作项的 `key`）、`source_text`、`target_language`、
  `model_name`、`prompt_version`。`make_cache_key()` / `build_cache_key()` 可独立验证。
- 命中（同键且 `status=="success"`）直接复用缓存译文，不调用翻译器，`status="cached"`、
  `cache_hit=true`，不更新 `created_at`、不重复写条目。命中也会重新执行校验（用于统计/防止坏译文）。
- 改 modid/键/原文/目标语言/模型名/prompt_version 中任一项都会改变键；旧条目保留在缓存中但从
  不会被错误命中。模型或 prompt 改变导致缓存头不匹配时，旧缓存视为 stale：不备份，读取时忽略旧条目，
  保存时替换为新头和新条目。`--force-translate` 完全绕过读取命中，重新翻译全部源键并刷新
  同键条目；失败项不覆盖已有成功缓存，未进入计划的旧缓存条目仍保留。
- 缓存保存先合并本次成功条目，再写同目录临时文件、`fsync`、`os.replace` 原子替换。
  若整个文件结构损坏/JSON 非法，或某条目结构损坏（缺字段、类型错、status 非 success、键不匹配），
  旧文件不会被删除：在保存前重命名为同目录带时间戳的
  `translation_cache.corrupt-<YYYYMMDD-HHMMSS-ffffff>.json`（冲突时加后缀），随后写新缓存。
  仅语义校验失败（译文为空等）的命中会先失效该条目并触发同样的整文件备份与重译。

### 目标语言继承、分类与按键合并

对每个 `translated/<modid>/<target>.<ext>` unit，阶段 2/3 先按真实
`unit.draft_path`（不是仅按 modid 猜测）读取目标语言已有文件，再构造共享的
`_TranslationPlan`；`--dry-run` 和正式运行使用**同一份分类、缓存匹配、`--limit`
与选择结果**。每个源语言键按以下优先级分类：

1. `existing_target`：目标已有非空字符串，占位符/颜色/转义/JSON 字符串等校验通过
   （或未被未翻译检测判为英文占位）。不进入 API 队列、不被缓存或新译文覆盖。
   原始目标键的 provenance 由 `translation_target_baseline.json` 保留：首次发现一个目标文件时
   记录其中原本可用（非占位/无效）的键，之后这些键即使文字恰好等于某条缓存译文，也始终按
   `existing_target` 报告（真实数据的 37 个原有中文键即如此）。没有 baseline/快照可用时，
   若目标值已经与一条校验通过的缓存译文完全相同，则按 `cached` 报告（兼容旧的第二次运行
   相同命令幂等口径）；若缓存值与现有目标不同，始终保留 `existing_target`。
2. `existing_english_placeholder`：目标值等于源英文，或被现有未翻译检测判为英文占位。
   进入翻译队列；成功则覆盖，失败时保留原英文占位，不删除、不置空。
3. `existing_target_invalid`：目标字符串非空但占位符/颜色/转义/基础校验失败，或检测为乱码
   （mojibake：U+FFFD、`锟斤拷`、非法控制字符、可还原的 UTF-8 误解码文本）。
   进入翻译队列；成功覆盖，失败或未选中时保留旧值。
4. `cached`：缓存键、源文本、目标语言、模型名、`prompt_version`（以及后端命名空间）
   全部匹配且缓存值校验通过。不进入 API 队列，直接复用缓存值；`--force-translate`
   会忽略它并重新翻译。
5. `to_translate`：键缺失、目标值为空/空白/非字符串而被忽略、英文占位、目标无效、
   缓存缺失/失效/校验失败，或 `--force-translate`。

- 目标文件不存在时，才回退读取 `translation_results.json`：只接受
  `modid`、`target_language`、`key` 精确匹配的成功结果；若结果带 `source_text`、
  `format`、`target_path`，还必须与当前 unit/源文本一致，避免混入其他语言、其他模组、
  其他文件或旧源文本的运行结果。目标文件存在但解析失败时不使用结果回退。
- provenance：正式（非 `--dry-run`）运行结束时会原子写出
  `translation_target_baseline.json`，按相对草稿路径记录原始可用目标键（例如
  `targets["translated/<modid>/<target>.<ext>"]`）；`--dry-run` 绝不写它。
  若真实数据还保留了 `original_<target>.<ext>` 原始目标快照（单 unit 时放在输出根目录，
  或 `original_<modid>_<target>.<ext>` / 草稿目录内的同名文件），会先以它作为 provenance；
  即使历史合并草稿中 19 个新缓存键与 37 个原有键都在目标文件里，再次 dry-run 仍得到
  `Existing target keys:37`、`Cached keys:19`。baseline 损坏/缺失时退回上面的值相等口径。
  该文件只是输出根目录下的 provenance 元数据，不进入 `translated/`、备份目录或阶段 4 ZIP。
- 空字符串、纯空白和数字/null/数组/对象等非字符串目标值被忽略，按缺失值处理；
  只有非空字符串参与目标继承。已有的目标解析错误记录为 `target_file_invalid`
  （同时写入 `translation_results.json.warnings`、`translation_jobs.json.warnings`、
  `translation_summary.md` 的 `## Warnings` 并打印到 stderr），不会阻断该 modid。
- `existing_target_invalid` 会记录 `existing_target_invalid` warning（含键、错误码和
  忽略/入队说明）；乱码的错误码为 `mojibake`。这类值不会进入 `existing_translations`
  只读上下文，并会作为待修复键进入翻译队列；目标文件整体无效时继续用源语言键集构建任务。
- 目标中源语言不存在的额外**非空字符串**键保留在合并草稿中，并计入
  `Additional preserved target-only keys`；空值/非字符串额外项按“忽略无效值”规则不保留。
- 合并时先从当前完整目标内容出发：目标键保持原顺序，新增源语言键按源文件顺序追加。
  成功译文覆盖或新增；失败/跳过/未选中键保留旧目标值（目标缺失时才写入源英文占位）；
  所有未参与本次运行的旧键和目标额外键保留，不再按 selected jobs 重建整个文件。
- JSON 目标：保留可解析目标的 BOM、换行风格（LF/CRLF）、缩进、是否有末尾换行和键顺序；
  标准 `json.dumps` 仍会规范化空白（例如冒号后空格/紧凑空格）及 `\uXXXX` 转义风格。
  JSON 重复键会被 `json.loads` 归并为最后值（键位置取首次出现）。这些是已知的
  “尽量稳定”边界，不改变任何键/值。
- `.lang` 目标：以目标文件的行/注释/空行/换行/缩进为基础，保留注释与额外行和旧键顺序；
  只改成功译文对应行（保留值两侧空白），缺少的源语言键按源文件顺序追加。目标不存在或
  解析失败时沿用源 `.lang` 的布局重建草稿。
- 合并结果与当前目标逐字节比较：相同则**不重写、不备份、不改 mtime**，报告
  `draft_statuses`/`## Draft Writes` 中的 `unchanged`；不存在则写为 `generated`；
  已存在且有效目标被合并改写为 `merged`；目标文件整体无效而被替换为 `updated`。
  有变化时先 `copy2` 备份到
  `<output>/backups/<timestamp>/translated/<modid>/<target>.<ext>`，再经同目录临时文件、
  `fsync`、`os.replace` 原子写回；写失败不会破坏原目标（临时文件清理）。
  备份位于 `backups/` 而非 `translated/`，不会被阶段 4 的草稿扫描收集。
- `--overwrite-target` 为兼容旧 CLI 保留，但不再是覆盖前提：所有已有目标都按键合并并备份，
  逐字节相同的结果永不重写。`--force-translate` 跳过 `existing_target`/`cached`，
  重译所有源键，但未选中（如被 `--limit` 截断）的旧键、额外键和失败项的旧值仍保留。
- 为了在不改阶段 4 的前提下让保留的已有源键继续进包，`existing_target` 源键在
  `translation_results.json` 中写为 `status="cached"`、`cache_hit=false`、
  `classification="existing_target"`（`summary.cached` 因此也会统计这些复用结果）；
  实际缓存命中仍为 `cache_hit=true`、`classification="cached"`。目标额外键不写成结果条目：
  阶段 4 会用原始 JAR 校验结果键是否存在，源语言不存在的额外键仅保留在草稿中，
  不会进入最终资源包（阶段 4 逻辑未改动）。

### `--rescan` 与安全

- 默认对 `input_path` 做 `--rescan` 以外的读取；`--rescan` 支持：
  - 已有 `scan_report.json`：从其中 `jars[].path` 重新扫描这些 JAR；
  - JAR 文件或文件夹：直接作为阶段 1 输入扫描（文件夹使用 `--max-depth`）。
- `--rescan` 会把新的 `scan_report.json` 和 `scan_summary.md` 写到 `--output`。
  仅当 `--output` 也是输入报告所在目录时才会覆盖原阶段 1 报告；输出到其它目录时原报告原样保留。
  未给 `--rescan` 时，绝不写或覆盖阶段 1 的报告/摘要。
- 所有 JAR 只以 `zipfile.ZipFile(..., "r")` 在内存中读取；不写、不移动、不重命名、不删除原 JAR，
  不在 mods 目录内解压或生成草稿。默认输出在 `--output` 下。
- 输出位置保护：`--output` 不能等于任何源 JAR 所在目录，不能在 `--rescan` 输入文件夹内；
  否则退出 `1` 且不写文件。自定义 `--cache-file` 也不能落在源 JAR 目录中（除非它就在被允许的输出目录内）。
  此外，`--cache-file` 不能等于阶段 1 报告/摘要、阶段 2 报告/摘要、rescan 将写出的 scan 报告，
  不能落在 rescan 输入文件夹内，也不能恰好等于某个草稿目标路径；违反时在写文件前退出 `1`。
  与阶段 1 保持同一显式例外：扫描单个 JAR 时，用户**显式**指定的专用输出子目录
  （如 `<tmp>/mod.jar` + `--output <tmp>/out`）仍允许；扫描输入文件夹时不允许其内部输出。
  该例外只影响用户显式指定的输出位置，原 JAR 始终不变。
- 不删除输出目录已有其他文件；仅覆盖阶段 2 自己的报告/缓存，覆盖草稿前按上文备份。
- 本阶段不调用网络、不读取/保存 API Key，不生成最终资源包、ZIP、EXE 或 GUI。

### 阶段 2 限制与口径说明

- 阶段 2 本身仅本地 Mock 翻译，不是真实汉化；真实 DeepSeek API 由阶段 3 的可选后端提供。
- 每个 modid/源语言只翻译按阶段 1 优先级排序后第一个“可读且至少一个非空字符串”的可用文件；
  其余同语言可用源文件不翻译。最高优先级文件全空或读取失败时会回退到下一个可用文件。
- 由于阶段 1 将嵌套 JSON、非法非字符串值文件标为排除状态，正常默认流程不会为它们写草稿；
  草稿保留非字符串/null/空值的能力主要用于防御性健壮性与合成的报告。
- 阶段 1 的 `duplicate_keys` 保留在原始 `scan_report.json`；工作项/结果沿用固定 schema，没有额外字段。
- 已有目标按源键分类后按键合并：有效中文不会被缓存/新译文覆盖；英文占位与无效值会进入
  翻译队列，失败时保留旧值；目标额外键只保留在草稿中。逐字节相同不重写、不备份、不改 mtime；
  有差异才先备份再原子写。`--overwrite-target` 仅为兼容旧命令行保留。
- 占位符顺序 warning 复用 `placeholder_count_mismatch` code（因规范警告枚举没有专用 code）；
  strict 时进入 errors。颜色码顺序不变时不告警；数量不一致（含多余）均为 `color_code_missing`。
- 后端抛异常时 `failed` 结果额外有一个 `error` 字符串字段；普通校验失败只通过 `validation` 表达。
- `translation_jobs.json` 的 `jobs` 只列本次计划的新工作项（与 dry-run Planned items 一致），
  `total_items` 等于结果数（可包含缓存命中、复用的已有目标、空值跳过）；如果 `--limit` 截断，
  被截断的新工作项不出现在 jobs/results，但已有目标/额外键继续保留在草稿中。
- 已知格式边界：JSON 键顺序/BOM/换行/缩进/末尾换行尽量保留，但标准序列化器会规范化空白与
  Unicode 转义，重复 JSON 键归并为最后值；`.lang` 保留目标行布局和注释。目标额外键
  （源语言不存在）保留在最终草稿，但阶段 4 仍按原始 JAR 校验结果键，不会将其打进 ZIP。

## 阶段 3：可选真实 DeepSeek API 后端

阶段 3 新增可替换的 DeepSeek 后端（`--backend deepseek`），保留默认 Mock、阶段 1/2 的
扫描/缓存核心语义、退出码和原 JAR 只读安全。使用 `httpx` 直接调用
`<base_url>/chat/completions`（OpenAI 兼容的 DeepSeek Chat Completions 接口），
**不引入 OpenAI/DeepSeek SDK**。真实请求只在显式选择 `deepseek` 且已有 API Key 时发生；
`--dry-run` 与所有自动化测试都不发送真实外部请求。

### 配置：`config.example.json`

`config.example.json` 只含非敏感默认值，不含 API Key：

```json
{
  "translation": {
    "backend": "deepseek",
    "api_key_env": "DEEPSEEK_API_KEY",
    "model": "deepseek-flash",
    "base_url": "https://api.deepseek.com",
    "batch_size": 10,
    "max_concurrency": 2,
    "timeout_seconds": 60,
    "max_retries": 4,
    "temperature": 0.3,
    "max_tokens": 4096,
    "request_interval_seconds": 0.0,
    "max_total_tokens": null,
    "max_estimated_cost_cny": null,
    "glossary": {},
    "_glossary_comment": "glossary 格式：英文键或词根 → 固定简体中文译名（例如 \"foo_bar\": \"示例译名\"）；默认为 {}，此时不触发术语冲突检测。"
  },
  "pricing": {
    "currency": "CNY",
    "input_cache_miss_per_1m_tokens": null,
    "input_cache_hit_per_1m_tokens": null,
    "output_per_1m_tokens": null,
    "pricing_source": "user_config_or_official_page",
    "pricing_note": "价格仅为用户填写的估算值；DeepSeek 官方价格可能按模型、高峰/低谷时段变化，以官方 Models & Pricing 页面为准。"
  }
}
```

- 模板根目录为 `translation`（后端/模型/批次/重试等）与 `pricing`（用户填写的估算单价）。
  `api_key_env` 可选；省略或未配置 `--api-key-env` 时为 `DEEPSEEK_API_KEY`。
- `translation.glossary`：可选术语表，默认 `{}`，格式为“英文键或词根 → 固定简体中文译名”
  （例如 `{"foo_bar": "示例译名"}`）。它只作为请求上下文传给模型，并用于按 key 检测与已有有效译文的
  冲突；没有配置或为空时不会触发冲突检测。`_glossary_comment` 只是示例配置文件里的说明字段，
  不参与配置语义；现有字段的名称、顺序与含义均未改变。
- 不传 `--config` 且不传 `--backend` 时仍为 **mock**（阶段 2 行为不变）；传入
  `config.example.json`（或复制为 `config.json` 并传入 `--config config.json`）
  会选择 `deepseek`，除非 CLI 用 `--backend mock` 覆盖。
- CLI 参数覆盖配置：`--backend`、`--model`（旧 `--model-name` 仍兼容）、`--base-url`、
  `--api-key-env`、`--batch-size`、`--max-concurrency`、`--timeout-seconds`、`--max-retries`、
  `--temperature`、`--max-tokens`、`--request-interval-seconds`、`--max-total-tokens`、
  `--max-estimated-cost-cny`。`--config` 文件不存在/JSON 无效/字段类型或范围非法会在写文件或发请求前失败。
- DeepSeek 默认 `model=deepseek-flash`、`prompt_version=stage4-prompt-v1`（提示词内容见下文）；
  Mock 仍为 `model_name=mock-translator-v1`、`prompt_version=stage2-mock-v1`。
  可用 `--prompt-version` 覆盖（主要用于实验/测试），它同时进入缓存键与报告。
- **模型名、价格、并发限制和接口行为以 DeepSeek 官方文档及用户账户实际可用模型为准**：
  `deepseek-flash` 是任务给出的当前文档/定价示例名，但可能随模型版本、账户权限和官方策略变化；
  用户应通过配置或 `--model` 覆盖为账户实际可用的模型。本工具不内置或硬编码任何“官方价格”。
- 应用不自动读取当前目录的 `config.json`：必须显式 `--config`，避免旧命令被配置意外切到真实 API。

### API Key：来源、优先级与安全

API Key 的读取顺序（高 → 低）：

1. 运行时显式参数（程序化 `TranslationOptions.api_key`；没有 `--api-key` 命令行参数，
   避免密钥出现在 shell 历史和进程参数中）；
2. 环境变量 `DEEPSEEK_API_KEY`；
3. 配置文件 `api_key_env` 指定的环境变量（默认同名）；
4. 仅当标准输入是真实交互终端时的 `getpass` 安全输入。

如果无 Key 且本次确实需要至少一次新 API 请求（存在缓存未命中且 `--limit` 允许处理）、
又无法交互输入，则在**任何网络请求与输出写入前**失败：

```text
error: API_KEY_MISSING: DEEPSEEK_API_KEY is not set
```

返回 `1`（没有成功结果）。`--dry-run`、无工作项/全跳过、以及所有选中项都能命中缓存的
场景不需要 Key（不会发起请求）。`--limit 0` 且没有需要新处理的工作项时也不需要 Key；
预算上限为 0（会立即按 `budget_exceeded` 停止）且没有缓存成功结果时同样无需 Key。
`DEEPSEEK_API_KEY` 始终优先于配置中自定义的 `api_key_env`。

- API Key **不会写入** `config.example.json`、`translation_cache.json`、`translation_results.json`、
  `translation_summary.md`、`api_usage.json`、`translation_progress.json`、
  `failed_translations.json`、日志、测试报告、README 或本仓库文件。错误消息仅保留有限长度的
  服务端错误摘要，不保存完整请求头或完整原始响应；服务端错误消息若意外回显 Key 会先被
  `[REDACTED]` 替换（再截断），异常字符串路径也做同样脱敏。
- 配置文件中若出现 `api_key`/`apiKey`/`authorization`/`access_token`/`token`/`access_key`/
  `secret`/`credential`/`password` 等明文字段（以及含 `apikey`/`secret`/`credential` 的未知字段名，
  `api_key_env` 除外），或任何值呈现常见 API Key / Bearer 令牌形态，配置会被**整体拒绝**
  （`API_CONFIG_ERROR`），且错误信息不包含该值；
  请改用 `api_key_env` 指向环境变量。报错不会回显密钥。
- `.gitignore` 已忽略 `config.json`、`*.local.json`、`.env`、`output/` 与 Python/pytest 缓存。
  请不要把真实 Key 写进任何可分享文件。

### CLI：真实 API 示例与参数

```powershell
# 临时在 PowerShell 当前会话设置（不要把密钥写入脚本或配置文件）
$env:DEEPSEEK_API_KEY = "<your-deepseek-api-key>"
python main.py translate .\scan-out\scan_report.json `
  --output .\output `
  --target-language zh_cn `
  --backend deepseek `
  --config .\config.json `
  --limit 5
```

- 原有阶段 2 参数全部保留。新增/生效的阶段 3 参数：
  `--backend mock|deepseek`、`--config`、`--api-key-env`、`--model`（兼容 `--model-name`）、
  `--base-url`、`--batch-size`、`--max-concurrency`、`--timeout-seconds`、`--max-retries`、
  `--temperature`、`--max-tokens`、`--request-interval-seconds`、`--max-total-tokens`、
  `--max-estimated-cost-cny`、`--dry-run`，以及原本的 `--limit`。
- 默认：`batch_size=10`、`max_concurrency=2`、`timeout_seconds=60`、`max_retries=4`、
  `temperature=0.3`、`max_tokens=4096`、`request_interval_seconds=0`、无预算（null）。
- `--max-retries N` 指首次请求之外的**重试次数**（0 表示只发一次）；见下文各错误类别。
- `--limit N` 的阶段 3 口径：**最多新处理 N 个缓存未命中的可翻译工作项**；所有命中缓存的键
  仍按阶段 2 规则作为 `cached` 结果参与报告，不消耗 N。`--limit` 不影响跳过项、缓存已存在
  条目、报告 schema 或原 JAR。没有缓存时等同于“前 N 个工作项”。成功/缓存/跳过/失败计数
  仍按最终 results 计算。
- 退出码沿用阶段 2：至少一个 `translated`/`cached` 结果 → `0`（即使有 failed 或预算停止）；
  无成功结果、无可翻译项、输入无效、全部失败、或需要请求但缺少 Key → `1`；argparse
  参数错误 → `2`。
- 真实 API 模式下 `translation_jobs.json`/`translation_results.json` 仍保持阶段 2 字段；
  DeepSeek 额外在 results 顶层写 `backend`、`stopped_reason`、`api_usage`，并写入
  `api_usage.json`、`translation_progress.json`、`failed_translations.json`。
  Mock 模式的报告 schema 与阶段 2 完全一致，不生成这些额外文件。

### 批量翻译协议

- 只把阶段 2 的可翻译非空字符串工作项按 `batch_size` 分组；空、数字、布尔、数组、对象
  不进入 API。一个批次对应一次 Chat Completions HTTP 请求（重试/降级时才可能有多次尝试）。
- 系统提示词 `SYSTEM_PROMPT` 已替换为 **stage4-prompt-v1** 完整中文内容：覆盖“没有中文文件”和
  “已有中文文件但内容残缺”两种输入场景；已有译文、术语表、原版译名、同批次上下文、原文的
  翻译依据优先级；食物/复合名称命名规则；界面文本；歧义处理；占位符、颜色码、转义字符、
  URL/路径/命令等格式保护；普通模式与强制重译模式；无参考信息时的兜底；以及只返回合法
  JSON `translations` 的输出协议。旧 stage3 英文提示词已完全移除。
- 提示词要求保留 `%s`、`%d`、`%1$s`、`{0}`、`{{name}}` 等占位符；`§a`、`§l`、`§r` 颜色/样式码；
  `\n`、`\t`、`\"`、`\\` 转义；不添加解释、Markdown、代码块或额外文字；数组与 `index`
  必须与输入一致；空字符串、纯空白和无法安全翻译的字符串原样返回。
- **响应协议仍只使用 `translations`**：每个元素为 `index`、`key`（可选但出现时必须匹配）、
  `translated_text`，不新增 `warnings` 字段；程序侧不要求也不回显模型侧 warnings。
- user 消息是稳定 JSON 输入：

```json
{
  "target_language": "zh_cn",
  "source_language": "en_us",
  "force_translate": false,
  "existing_translations": {"已有键": "已有译文"},
  "glossary": {"foo_bar": "示例译名"},
  "vanilla_reference": {},
  "batch_context": {},
  "items": [
    {"index": 0, "key": "block.example", "source_text": "Example Block", "context": null}
  ]
}
```

- **可选上下文字段**（缺失时稳定输出 `{}` / `false`，不会导致请求失败）：
  - `existing_translations`：第一版**全量注入**当前批次涉及 modid 的所有有效已有目标译文，
    不做词根/前缀/后缀/复合词相关性筛选。它复用阶段 2/3 已有中文继承的目标语言读取与有效译文
    分类：只包含通过校验、非英文占位、非无效、非乱码（`mojibake`）的非空目标字符串，
    包括目标语言中源语言没有的额外有效键。普通模式下这些已有键不会进入 `items`；
    `--force-translate` 时 `items` 可与已有译文重叠，已有译文仍只放在上下文字段中作术语/风格参照。
  - `glossary`：来自 `config.json` 的 `translation.glossary`，默认 `{}`；完整传入所有请求。
  - `vanilla_reference`：第一版固定 `{}`（不内置词根表或原版译名表），字段结构保留。
  - `batch_context`：第一版固定 `{}`（不做跨批次译文累积），字段结构保留。
  - `force_translate`：布尔值，与本次 `--force-translate` 一致；缺失时为 `false`。
- `existing_translations` 是只读上下文：不参与翻译、改写或草稿合并；正常模式下已有键继续由
  目标继承逻辑保留，强制模式下仅允许对待翻译列表中的重叠键重译。
- 程序侧在**构建任务时**按 key 确定性检测 `glossary[key]` 与 `existing_translations[key]`
  同时存在且值不同的冲突，写入 `translation_results.json` 的顶层 `warnings`：
  `{"key": ..., "existing_value": ..., "glossary_value": ...}`（按 key 排序）。冲突不触发
  翻译失败、不影响缓存，也不要求模型处理已有键；已有键继续保留旧值，新的复合名称由模型按
  glossary 翻译。`translation_summary.md` 的 `## Warnings` 以 `glossary_conflict` 展示；
  dry-run 也会打印该警告。配置中没有 glossary 时不会产生任何 glossary 冲突警告。

- 期望模型输出（每个索引恰好一条）：

```json
{
  "translations": [
    {"index": 0, "key": "block.example", "translated_text": "示例方块"}
  ]
}
```

- 请求体包含 `model`、`messages`、`temperature`、`max_tokens`，默认携带
  `response_format: {"type":"json_object"}`。`base_url` 末尾自动补 `/chat/completions`
  （若已是该路径则不重复添加）；`Authorization: Bearer <key>` 只存在于 HTTP 请求头中。
- 响应按 `index`（而非数组位置）对齐；数组顺序错乱无影响。返回数量可以少于请求数量：
  缺失的索引单独标为 `failed`（`missing_translation_result`），同批次已成功条目**不会丢弃**。
- 结构错误（顶层不是对象、缺 `translations`、元素缺 `index`/`translated_text`、
  `index` 非整数、重复 `index`、越界 `index`、非 null 且非字符串的 `translated_text`）
  会使该批次失败；空/纯空白 `translated_text` 单独标记为失败（`empty_translation`）。
  防御性协议：JSON `translated_text: null` 不再使整批失败，而是该 index 单项失败
  （`invalid_response_structure`），继续保留同批次其他成功条目和原目标值；正常流程中非字符串
  值不会进入 items，提示词中的 null 规则只是防御性兜底，测试也不主动把非字符串塞入 items。
  缺失索引与结构性错误不会用原文冒充译文。
- `index` 从每批的 0 开始，与请求 `items[].index` 对应；映射以 index 为准，不按数组位置。
  响应元素若带 `key`，它必须是字符串且等于该 index 请求项的 key（否则整批
  `response_key_mismatch`），防止 index/key 互换时静默错配；按 8.3 的最低协议，缺少 `key`
  仍可只按 index 接受。

### JSON Output、空内容、截断与降级

- 默认每个模型都尝试 `response_format: {"type": "json_object"}`，不按模型名静态判断能力。
- 正常 JSON Output 响应的 `content` 先 `strip()`；为空或只有空白 → 记录
  `empty_json_content`。若 `max_retries > 0`，该批次会**额外重试一次**相同协议请求；
  仍为空则整批失败，`error_code=empty_json_content`。不会从空字符串中提取 Markdown。
- `finish_reason == "length"` → 记录 `truncated`（即使恰好还能解析出 JSON 也按截断处理）。
  若 `max_retries > 0`，有限重试一次并把该次 `max_tokens` 加倍；仍截断则整批失败，
  错误信息包含“increase max_tokens or reduce batch_size”的建议。`api_usage.json` 的
  `truncated_responses`/`events` 会记录发生次数。
- HTTP 400 且错误文本明确指向 `response_format`/`json_object`/JSON Output 不支持等 →
  记录 `json_mode_unavailable` 降级事件；**不重复发送完全相同的请求**，而是去掉
  `response_format` 对该批次立即再请求一次（即使 `max_retries=0` 也允许这一次协议降级），
  并记住该客户端后续批次不再带 `response_format`。降级响应允许先清理一层
  ```` ```json ... ``` ````（或 ```` ``` ... ``` ````）代码块，清理后必须 `json.loads` 成功；
  仍不合法则失败（`invalid_json_response`）。正常 JSON Output 模式不做代码块清理。
- 非 JSON Output 相关的 400（请求体、模型、温度、max_tokens 等）**不降级、不重试**，
  分类为 `invalid_request` 或 `invalid_parameters`。
- 响应 JSON 结构/索引错误不盲目重试；批次失败后继续处理其他批次。

### HTTP 错误分类、重试与退避

| 情况 | 最终 `error_code` | 重试 |
| --- | --- | --- |
| 401 / 403 | `authentication_failed` | 否 |
| 402 | `insufficient_balance` | 否 |
| 400 非 JSON Output 相关 | `invalid_request` / `invalid_parameters` | 否 |
| 413 | `payload_too_large`（提示减小 `batch_size` 或文本长度） | 否 |
| 422 | `invalid_parameters`（提示检查 model/temperature/max_tokens 等） | 否 |
| 408 | `timeout` | 是 |
| 409 | `conflict` | 是 |
| 429 | `rate_limited` | 是 |
| 500 / 502 / 503 / 504 | `server_error` | 是 |
| 连接超时、读取超时 | `timeout` | 是 |
| DNS、连接拒绝、TLS 等网络错误 | `network_error` / `connection_error` | 是 |
| 响应不是 JSON / JSON 结构非法 | `invalid_json_response` / `invalid_response_structure` 等 | 否 |

- 重试采用 `delay = min(base=1.0s * 2^(attempt-1), 30s)` 的指数退避并加入 ±20% 有限抖动
  （最终仍不超过 30s）；`compute_backoff_delay()` 可独立测试。可用配置/测试注入 `sleep_fn`。
  每次 HTTP 重试都会记录重试次数并计入 `requests`；重试耗尽后返回失败，不崩溃、不丢其他批次。
- 400 JSON Output 降级与空/截断的“语义重试”不计入 HTTP `failed_requests`（它们收到了
  2xx 响应），但会体现在 `retry_count`、`usage.retries`、`empty_content_responses`/
  `truncated_responses`/`json_mode_fallbacks` 与 `events` 中。
- 批次失败后保存错误码、HTTP 状态、重试次数、请求 ID、模型、批次大小；继续后续批次。
  所有失败/成功/跳过都按阶段 2 退出码规则汇总。
- 客户端不自动做“校验失败后让模型修复”的额外请求；校验失败直接标为 `failed` 并保留
  失败译文到 `failed_translations.json`（不进入正式草稿、不写成功缓存）。

### 缓存、后端隔离、`--limit` 与断点续翻

- 阶段 3 仍使用 `<output>/translation_cache.json`。DeepSeek 的缓存键是七字段
  `sha256("\x1f".join([backend, modid, language_key, source_text, target_language, model_name, prompt_version]))`；
  `make_cache_key(..., backend="deepseek")` 和 `make_backend_cache_key(...)` 可独立验证。
  DeepSeek 缓存文件顶层额外有 `"backend": "deepseek"`；条目仍为固定 9 字段。
- 当前 DeepSeek 默认 `prompt_version=stage4-prompt-v1`。从 `stage3-deepseek-v1` 升级后，
  七字段缓存键中的 `prompt_version` 不同，旧缓存条目不会再被命中（这是预期行为，不是缓存损坏）；
  不会为兼容旧版而删除/压缩/重排/新增缓存字段，也不改缓存键结构。缓存文件仍是同一路径，
  新 prompt 的成功条目写回该缓存文件；旧 prompt 头按现有 stale 规则由新头+新条目替换。
  测试覆盖“旧 stage3 缓存不被 stage4 命中、发出新请求、写出新七字段键”。
- **向后兼容例外**：为了保持阶段 2 的 157 个既有测试与旧输出完全不变，`backend="mock"` 的
  缓存条目继续使用阶段 2 的六字段键（不含 `"backend"`），Mock 缓存文件也保持原四个顶层字段。
  这不会造成跨后端误命中：读取时同时核对顶层 `backend`、模型、prompt 与键；旧 Mock 缓存缺少
  `backend` 只对 Mock 有效，DeepSeek 会把仅 Mock 的缓存视为 stale，绝不命中；DeepSeek 缓存对
  Mock 同样 stale。即使二者使用相同 model/prompt 名称，Mock 六字段键与 DeepSeek 七字段键也不相同。
- 缓存命中（成功条目且校验通过）不调用 API，`status="cached"`、`cache_hit=true`、不更新
  `created_at`。**用 `httpx.MockTransport` 的测试断言缓存命中时请求数为 0**；
  `--force-translate` 忽略成功缓存并重新请求。若强制重译失败，已有成功缓存不会被失败响应覆盖。
- 缓存条目标记为失败时不会被当作命中（默认重试）；成功条目默认不重复请求。阶段 3 不把
  API 失败写成缓存成功条目：失败由 `translation_progress.json`、results、`failed_translations.json`
  记录，下次运行自然重试。
- `--limit` 不消耗缓存命中（详见 CLI 小节）；跳过项统计不受影响。
- 可选断点文件 `<output>/translation_progress.json`（仅 DeepSeek 运行）：

```json
{
  "version": 1,
  "backend": "deepseek",
  "model": "deepseek-flash",
  "prompt_version": "stage4-prompt-v1",
  "target_language": "zh_cn",
  "completed_keys": ["key1", "key2"],
  "failed_keys": ["key3"],
  "completed_items": [
    {"modid": "examplemod", "target_language": "zh_cn", "key": "key1"},
    {"modid": "examplemod", "target_language": "zh_cn", "key": "key2"}
  ],
  "failed_items": [
    {"modid": "examplemod", "target_language": "zh_cn", "key": "key3"}
  ],
  "updated_at": "2026-12-20T14:00:00+08:00"
}
```

  `completed_keys`/`failed_keys` 是便于阅读的语言键名列表；真正去重与合并使用
  `completed_items`/`failed_items` 的 `(modid, target_language, key)` 复合身份，因此不同
  modid 或不同目标语言下同名的 `common` 不会互相覆盖。按本次选中的工作项合并上次同
  backend/model/prompt/target_language 的进度；本次成功会从 failed 移除，本次失败会从
  completed 移除。模型/后端/prompt/target 不匹配的旧进度会被忽略（旧格式只有纯键列表时
  按通配 modid 兼容读取）。失败键没有缓存成功条目，下一轮即使不使用 `--limit` 也会重新请求；
  部分批次留下的失败由该文件和 results 共同恢复。
  进度文件不保存 API Key、完整请求头或完整原始响应。
- `failed_translations.json`（仅 DeepSeek）保留所有 `failed` 项的源文、失败译文（若有）、
  `error_code`、HTTP 状态、重试次数、请求 ID、模型、批次大小与 validation，不覆盖正式草稿。
  使用 `--limit` 续跑且上次失败项本次未被选中时，会从上次文件按复合身份延续尚未解决的失败
  详情，与 `translation_progress.json` 的 `failed_items` 保持一致。

### Token、费用与预算

- 每次 HTTP 尝试计入 `requests`；HTTP 2xx 计入 `successful_requests`，HTTP 非 2xx 或网络异常
  计入 `failed_requests`（因此 `requests = successful_requests + failed_requests`；语义失败如
  `empty_json_content`/`truncated` 仍属于 HTTP 成功。）。
- `api_usage.json` 固定包含 `version/backend/model/prompt_version/requests/successful_requests/
  failed_requests/prompt_tokens/completion_tokens/total_tokens/prompt_cache_hit_tokens/
  prompt_cache_miss_tokens/estimated_cost_cny/pricing_source/stopped_reason`，并额外提供
  `usage_status`、`missing_usage_responses`、`retries`、`json_mode_fallbacks`、
  `empty_content_responses`、`truncated_responses`、`events`、`pricing_configured` 等诊断字段。
- 从每个 2xx 响应的 `usage` 读取 `prompt_tokens`、`completion_tokens`、`total_tokens`、
  `prompt_cache_hit_tokens`、`prompt_cache_miss_tokens`。必须同时有可用的 prompt 与
  completion 计数（total 可推导）才算完整 usage；缺失整个 usage、只有 total 或只用其中
  一个计数时：记录 `usage_status="unknown"`、`missing_usage_responses` 增加，**不编造 token**，
  且 `estimated_cost_cny=null`；部分响应缺失时为 `partial` 且同样不估价。全部请求失败
  （`requests>0, successful_requests==0`）时 `usage_status="unknown"`、`estimated_cost_cny=null`，
  不会把“没有观测到 usage”当成已知的 0 元。`api_usage.json` 的数字字段是已观测到的已知值
  之和（全部缺失时为 0），`unknown/partial` 明确标记不完整。
- 费用只按用户配置的估算单价计算：
  `miss_tokens/1e6 * input_cache_miss_per_1m_tokens + hit_tokens/1e6 *
  input_cache_hit_per_1m_tokens + completion_tokens/1e6 * output_per_1m_tokens`。
  若缺少 `input_cache_miss_per_1m_tokens` 或 `output_per_1m_tokens`，或出现缓存命中 token
  但没有配置 hit 单价，或 usage 不完整，则 `estimated_cost_cny=null`，报告中写
  “未配置完整单价，无法估算费用”/usage unknown 说明。
- **价格免责声明**：DeepSeek 价格可能按模型、高峰/低谷时段、缓存命中情况等变化；
  本工具不自动判断高峰/低谷时段，也不硬编码或抓取官方价格；用户应填写自己适用的平均单价，
  最终费用以 DeepSeek 平台账单为准。`pricing_source` 只是用户配置的来源标记。
- 预算：`--max-total-tokens` 与 `--max-estimated-cost-cny` 在调度每个新批次前以及**每次重试/
  降级/语义重试之前**都检查已记录的 usage/估算费用；达到/超过任一上限就停止后续请求
  （已成功结果照常保存、写缓存与报告；若首个 2xx 响应为空/截断且重试会超预算，则该批不再
  重试并按 `budget_exceeded` 失败），
  `api_usage.json["stopped_reason"]`、`translation_results.json["stopped_reason"]` 与
  Markdown 的 `Stopped reason: budget_exceeded` 都会记录。未发送的条目为 `failed`
  （`error_code=budget_exceeded`，`http_status=null`、`retry_count=0`）；至少一个成功/缓存结果
  时退出 `0`，一条都没有则退出 `1`。启用任一预算时，为保证不超支，批次按顺序逐批发送
  （等效 `max_concurrency=1`，每批响应后立即检查预算）；未配置预算时才按 `max_concurrency`
  并发发送。这样预算停止的请求数不会因并发预先发出后续批次而超出预期。
  若配置费用预算但三档单价不齐或 `currency` 不是 `CNY`，运行前以 `API_CONFIG_ERROR` 拒绝；
  token 或费用预算运行中若 usage 缺失而无法计算，则停止后续批次并以 `budget_exceeded` 记录
  （`stop_detail` 为 `usage_unknown`/`cost_unknown`；不会把未知用量当作未达预算继续花）。
  预算为 0 时不发任何请求、
  不需要 API Key，并写出 `budget_exceeded` 的失败报告；无成功结果退出 `1`。

### `--dry-run`

`--dry-run` 在加载报告、构建工作项、应用 `--limit` 和读取缓存（只读）后，只打印计划并返回 `0`，
不发送任何请求、不需要 API Key、不创建输出目录、不写报告/缓存/草稿/进度/usage。输出包含：

```text
Dry run: no requests sent; no files written.
Backend: deepseek
Total source keys: 5
Existing target keys: 0
Existing English placeholder keys: 0
Existing invalid target keys: 0
Cached keys: 0
Additional preserved target-only keys: 0
Total translatable items: 5
Selected items: 3
Cache hits: 0
Limit: 3
Planned items: 3
Planned keys: 3
Planned batches: 2
Final draft keys: 5
Planned job IDs: 0, 1, 2
Batch 1: 2 item(s) - ...
Batch 2: 1 item(s) - ...
```

“Planned”是共享分类计划中 `--limit` 生效后的新工作项（缺失、英文占位、目标无效、
缓存未命中等）；`existing_target`、缓存命中、跳过项不消耗 limit。`Planned job IDs` 与正式
`translation_jobs.json.planned_job_ids`、`jobs` 和实际后端请求的 job_id/modid/target/key/
source_text 完全一致。`Existing target keys` 计入源语言外保留的有效目标键，
`Additional preserved target-only keys` 单独列出；`Final draft keys` 是合并后的预期键数。
`--dry-run` 与 `--rescan` 同用只会在内存中重新扫描，不写任何文件。

### 阶段 3 验证与限制说明

- 测试网络边界：`tests/test_deepseek_client.py` 全部使用 `httpx.MockTransport`；
  `tests/test_api_translation.py` 除 MockTransport 外只启动本测试的 `127.0.0.1` 临时
  `ThreadingHTTPServer`；autouse fixture 对非 loopback 主机直接抛错，真实 subprocess CLI
  测试通过 PYTHONPATH 注入 sitecustomize 安装同样的 loopback guard，确保没有真实外部请求。
- 验证覆盖：无 Key 拦截（请求数 0）、Mock 回归、缓存命中（MockTransport 请求数 0）、
  跨后端隔离、force、`--limit` 新口径、批次失败隔离、JSON Output 降级、空 content/截断、
  重试退避、重试受预算限制、usage 缺失/费用未知时不估价且停止后续批次、
  token/费用预算与停止、预算成功/失败退出码、`--dry-run`、CLI 退出码、并发上限、
  progress 复合身份、失败译文在 `--limit` 续跑中的延续、stage4-prompt-v1 完整提示词与上下文
  注入、`existing_translations` 有效分类/全量注入、强制模式重叠 items、glossary 默认/读取/
  冲突警告/已有键保留、`vanilla_reference`/`batch_context` 固定空对象、防御性 null 单项失败
  并保留旧值、旧 stage3 缓存不命中与新七字段键，以及原始 JAR/阶段 1 报告不变。
- 本实现不实现流式输出（`stream=false`）、不自动修复校验失败（可选能力未开启）、不做
  模型名/价格自动探测、不自动读取未显式 `--config` 的本地配置；不生成 ZIP/资源包/GUI/EXE。
- DeepSeek 的模型能力、模型名、定价、限流、并发限制和接口行为可能随官方策略变化；
  以 DeepSeek 官方文档及用户账户实际可用模型为准。工具不保证模型输出质量或费用与账单完全一致。

## 阶段 4：资源包生成与 ZIP 打包

阶段 4 是纯本地打包阶段，不调用 DeepSeek API、不读取 API Key、不下载资源，也不修改原始 JAR、
原始语言文件、PCL mods 目录、阶段 2 的正式翻译草稿、阶段 3 的缓存/用量文件或任何翻译结果。
它不自动把资源包安装到 PCL 或 `mods` 目录，不生成 GUI、EXE、PyInstaller 包或安装程序。

### 输入与输出目录

```text
python main.py pack <translation_output_dir> --mc-version 1.20.1
python main.py pack D:/translated-out --output D:/pack-out --mc-version 1.20.1
```

- `translation_output_dir`：阶段 2/3 的翻译输出目录。优先读取正式草稿
  `translated/<modid>/<target_language>.json` 与 `translated/<modid>/<target_language>.lang`，
  同时读取 `translation_results.json`、`translation_summary.md`、`failed_translations.json`；
  `translation_jobs.json` 仅在原始 JAR 不可读时用于键存在性兜底。
- `--output`：阶段 4 的输出根目录。**资源包目录**是 `<output>/resource_pack/`；
  ZIP 是 `<output>/mc-lang-pack.zip`；`pack_report.json`、`pack_summary.md`、
  `pack_failures.json`、`pack_review_items.json` 均在 `<output>/` 下；备份在
  `<output>/backups/<timestamp>/` 下。
  如果 `--output` 路径本身名为 `resource_pack`，则该路径直接作为资源包目录，其父目录用于 ZIP
  与报告（方便按“资源包目录”字面值传参）。
- `--output` 省略时，输出根目录就是 `translation_output_dir`，因此默认资源包目录是
  `<translation_output_dir>/resource_pack/`，默认 ZIP 是
  `<translation_output_dir>/mc-lang-pack.zip`，默认报告位于 `translation_output_dir` 下；
  `translated/` 草稿和已有缓存不会被改动。
- `--target-language`：目标语言；省略时从 `translation_results.json` 的 `target_language`
  读取，缺失时从结果条目的目标语言或草稿文件名推断。结果与草稿都有多个目标语言且无法推断时，
  返回 `PACK_TARGET_LANGUAGE_REQUIRED`（退出码 1），请显式传入。
  若显式目标语言没有匹配的结果，会把现有结果的译文按该语言输出并在 `warnings` 中记录
  `target_language_override`；这会改变文件语言标签，应与本次翻译的目标语言一致。
- `--modid MODID`：只打包指定 modid，可重复传入（也支持逗号分隔）。未匹配的请求 modid 会以
  `no_successful_entries` 和 `modid_not_found` 警告记录；没有任何选中 modid 成功时退出码为 1。
- `--no-zip`：只生成资源包目录、报告和失败/复核文件，不生成 ZIP；报告中 `zip_path`、
  `zip_sha256` 为 `null`，`zip_size_bytes` 为 0。
- `--dry-run`：只打印计划创建、覆盖、跳过、删除和备份的文件及统计；不创建目录、不写任何文件、
  不生成 ZIP、不创建备份、不改写报告，也不删除 `--clean-output` 的目标。退出码与实际运行一致：
  至少一个 modid 有成功条目时为 0，否则为 1。
- 退出码：至少一个 modid 成功且有资源包目录或 ZIP 生成成功 → 0；部分 modid 失败但至少一个成功
  → 0；全部 modid 没有成功条目、输入目录无效、`pack_format` 无法确定、ZIP 写入/校验失败或
  ZIP 已存在且未传 `--overwrite-zip` → 1；参数错误 → 2（argparse）。

### pack_format 与 Minecraft 版本

资源包格式**只**来自以下两级优先级，绝不读取 `config.json` 中的 `pack_format`，也不使用数据包
格式、相邻版本猜测或未核实版本号：

1. 显式 `--pack-format N`；
2. 根据 `--mc-version VERSION` 查询内置映射。

两者都缺失，或 `--mc-version` 不在下表范围内且没有 `--pack-format` 时，停止打包并返回
`PACK_FORMAT_UNKNOWN`（退出码 1），不会创建资源包目录或 ZIP。标准错误示例：

```text
PACK_FORMAT_UNKNOWN: cannot determine resource pack format for Minecraft version 1.20.7
Use --pack-format to specify the required format explicitly.
```

第一版内置并已核实的传统 `pack_format` 节点：

| Minecraft 版本 | 资源包格式 |
| --- | --- |
| 1.20–1.20.1 | 15 |
| 1.20.2 | 18 |
| 1.20.3–1.20.4 | 22 |
| 1.20.5–1.20.6 | 32 |
| 1.21–1.21.1 | 34 |
| 1.21.2–1.21.3 | 42 |
| 1.21.4 | 46 |
| 1.21.5 | 55 |
| 1.21.6 | 63 |
| 1.21.7–1.21.8 | 64 |

映射实现为可维护的版本区间表（`MC_VERSION_PACK_FORMATS`），不是逐小版本重复字典。该表只覆盖
已核实的常见版本；版本映射可能随 Mojang 更新而变化；用户应以目标 Minecraft 版本的官方资源包
格式为准；未知版本必须显式传入 `--pack-format`。显式 `--pack-format` 总是优先于版本映射。

**1.21.9+ 支持边界**：从 Minecraft 1.21.9 快照开始，资源包元数据引入 `min_format` 与
`max_format`，`supported_formats` 被移除。第一版**不实现**新的 `min_format`/`max_format`
元数据，也不会自行猜测整数或 `[major, minor]` 版本元数据。若 `--mc-version` 为 1.21.9 或更新
且没有显式 `--pack-format`，立即返回 `PACK_FORMAT_UNKNOWN`；若用户显式提供 `--pack-format`，
按该值生成传统 `pack_format` 写法（不会混写 `min_format`/`max_format`）。需要新版元数据支持时，
请等待后续版本或显式选择兼容的格式值并在游戏中验证。

`pack.mcmeta` 始终写成固定结构，`description` 永远是固定字符串
`MC Lang Packer generated translation resource pack`，不包含生成时间、工具版本、用户名、
绝对路径、API Key 或其他动态内容：

```json
{
  "pack": {
    "pack_format": 15,
    "description": "MC Lang Packer generated translation resource pack"
  }
}
```

### 输出结构与适用加载器

每个成功 modid 的语言文件写到资源包目录（以及 ZIP 内）：

```text
assets/<modid>/lang/<target_language>.json
assets/<modid>/lang/<target_language>.lang
```

- `.json` 是原版 Minecraft、Fabric、NeoForge 以及 Forge 1.13+ 使用的语言文件格式；
- `.lang` 是 Forge 1.12.x 及更早版本使用的旧格式；
- 同时生成两种格式不会导致加载错误，但不会自动替用户选择格式；
- 实际加载哪种格式由目标游戏版本、加载器和模组实现决定；
- 如果目标环境是原版、Fabric、NeoForge 或 Forge 1.13+，通常只需要 `.json`；
- 如果目标环境是旧版 Forge，应确认 `.lang` 已生成。

`pack_report.json` 的 `mods[].format_support` 为每种已生成格式记录 `format`、`path` 与
`supported_loaders`：

- JSON：`vanilla_minecraft`、`fabric`、`neoforge`、`forge_1_13_plus`；
- Lang：`forge_1_12_x_or_older`、`other_loaders_explicitly_using_lang`。

同一 modid 同时存在 JSON 与 Lang 时分别生成 `zh_cn.json` 与 `zh_cn.lang`；**不同格式的相同键
不会互相覆盖**，也不会当作重复键冲突。只有同一格式、同一 modid 的重复键才按扫描顺序合并。

### 成功、跳过、失败与人工复核过滤

只有同时满足以下条件的条目才会进入正式语言文件：结果状态为成功（`translated` 或 `cached`）、
译文非空且非纯空白、校验通过、不是未翻译原文、不是失败/跳过/预算停止条目、键存在于原始语言
文件或扫描结果中、格式为目标语言支持的 JSON 或 `.lang`。所有最终进入资源包的译文都会再次经过
阶段 2 的校验规则（占位符、颜色代码、转义、空白、未翻译等）。

以下条目不会进入正式 `assets/`，只进入 `pack_failures.json`（若同时是状态为 skipped 的条目则
`status` 为 `skipped`）：

```text
failed
empty_translation
invalid_json
placeholder_mismatch
color_code_mismatch
escape_error
untranslated
truncated
empty_json_content
budget_exceeded
invalid_parameters
authentication_failed
insufficient_balance
payload_too_large
```

阶段 2/3 的底层校验码和跳过原因会归一化到上述打包口径：`placeholder_missing`/
`placeholder_count_mismatch` → `placeholder_mismatch`，`color_code_missing` →
`color_code_mismatch`，`escape_sequence_mismatch`/`unexpected_line_break` → `escape_error`，
`invalid_json_string` → `invalid_json`，`untranslated_text` → `untranslated`；其他 API/传输错误码
保留原错误码进入失败报告。状态为 skipped 的条目保留 `skip_reason` 作为错误码（例如
`empty_value`）。

#### 空译文错误码统一：`empty_value` → `canonical_error_code=empty_translation`

阶段 2/3 的实际错误码同时存在两种语义相近但来源不同的值：

- `empty_value`：阶段 2/3 的 **skip_reason**，用于源语言 JSON/Lang 中本来就是空值或 `null`
  的键（这些键被跳过，不送翻译）；阶段 2/3 的结果/草稿/既有测试继续保留该原始错误码。
- `empty_translation`：阶段 2 校验器或阶段 3 DeepSeek 客户端在“模型返回的译文为空/纯空白”时
  使用的失败错误码。

阶段 4 不修改阶段 2/3 的原始错误码；`pack_failures.json` 的**每条**记录都同时包含原始
`error_code` 与规范化 `canonical_error_code`：

| 原始 `error_code` | `canonical_error_code` |
| --- | --- |
| `empty_value` | `empty_translation` |
| 其他任意错误码（如 `placeholder_mismatch`、`empty_translation`、`invalid_json`、`draft_and_result_invalid`） | 与 `error_code` 相同 |

例如：

```json
{
  "error_code": "empty_value",
  "canonical_error_code": "empty_translation"
}
```

`canonical_error_code` 字段在 `pack_failures.json` 中始终存在，便于下游统一消费；映射由
`src/resource_pack_builder.py` 的 `CANONICAL_ERROR_CODE_MAP` / `canonicalize_error_code()`
实现。`pack_review_items.json` 不包含空译文条目，因此复核条目**不包含**
`canonical_error_code` 字段。`empty_translation`（以及经规范化映射的 `empty_value`）只进入
`pack_failures.json`，不会进入 `pack_review_items.json`，也不会写入正式 JSON/Lang 文件或 ZIP。

`--include-failed` 默认关闭。开启后，**只有**以下可人工复核的错误码可写入
`pack_review_items.json`，且必须存在非空的候选译文：

```text
placeholder_mismatch
color_code_mismatch
escape_error
untranslated
```

复核条目只写入 `pack_review_items.json`，**绝不会写入 `assets/`，也不会生成失败译文语言文件**；
它们同时仍进入 `pack_failures.json`。**`empty_translation` 不进入 `pack_review_items.json`**：
空译文表示模型没有产生可用文本，不属于“已有候选译文但格式或占位符校验失败”的人工复核场景，
它只进入 `pack_failures.json`。`authentication_failed`、`insufficient_balance`、
`payload_too_large`、`invalid_parameters`、`budget_exceeded`、`truncated`、
`empty_json_content`、`invalid_json` 等不可恢复错误同样不进入复核文件。未开启
`--include-failed` 时不生成 `pack_review_items.json`。

一个 modid 的所有条目都失败或跳过时，不会生成空的 `zh_cn.json`/`zh_cn.lang`，该 modid 在报告中
标记为 `no_successful_entries`；若所有 modid 都没有成功条目，退出码为 1，仍写出报告、失败报告
和（开启时的）复核报告，但不生成资源包目录、`pack.mcmeta` 或 ZIP。

### 草稿、结果、重复键与重建

- **草稿值只在自身有效时才可覆盖结果值**。有效条件：草稿文件可正常解析；键名匹配；目标
  语言与文件格式正确；译文为非空字符串；并通过阶段 2 的占位符、颜色代码、转义、未翻译、
  空白和 JSON 字符串等适用校验（长度类提示不阻断；未翻译与错误会阻断）。草稿文件采用
  `translated/<modid>/<target_language>.<fmt>` 布局；非目标语言草稿不会被当作目标语言值
  （显式 `--target-language` 覆盖旧结果/草稿时的 `target_language_override` 兼容路径除外，
  且会记录该警告）。
- **双方均有效但值不同**：采用草稿值，并记录字段完整的 `draft_result_mismatch`：
  `selected_source="draft"`、`selected_value`=草稿值、`rejected_source="translation_results"`、
  `rejected_value`=结果值、`rejected_reason="value_differs"`。同时保留
  `difference_type="value_mismatch"` 兼容字段。双方均有效且值相同时不产生冲突记录，采用
  草稿值。
- **草稿值无效、结果值有效**：采用结果值并进入 ZIP；记录 `draft_result_mismatch`：
  `selected_source="translation_results"`、`selected_value`=结果值、
  `rejected_source="draft"`、`rejected_value`=草稿原值、
  `rejected_reason`=草稿实际校验错误码（例如 `placeholder_mismatch`、
  `color_code_mismatch`、`escape_error`、`untranslated`、`empty_translation`、`invalid_json`）。
  空草稿/纯空白草稿的 `rejected_value` 保留空串或原空白串，不会被写入结果。
- **结果值无效、草稿值有效**：对于占位符/颜色/转义/未翻译/空译文/JSON 字符串等值校验失败，
  采用通过校验的草稿值，记录 `selected_source="draft"`、`rejected_source="translation_results"`、
  `rejected_reason`=结果错误码；`authentication_failed`、`budget_exceeded`、`truncated`、
  `empty_json_content`、参数/余额/载荷错误及 skipped 条目保留原始失败，不由草稿覆盖。
- **草稿与结果均无效**（草稿存在且键存在、草稿值校验失败，同时结果属于值校验失败）：该键不进入
  ZIP，只生成一条 `status="failed"`、`error_code="draft_and_result_invalid"`（canonical 同值）、
  `message="草稿和结果中的译文均未通过校验"` 的失败记录，并附加
  `selected_source="both_invalid"`、`result_error_code`、`draft_error_code` 便于诊断；不会
  再重复生成原结果错误码或复核条目。`pack_failures.json` 与 `pack_review_items.json` 都不含
  该坏值。
- **草稿文件存在但整体损坏 / 不可读取 / 编码失败 / JSON 语法错误**：视为该 modid/格式的所有
  草稿键不可用，正常回退 `translation_results.json` 中的成功译文；结果也无效时保留结果失败
  （不会把损坏草稿或空译文写入 ZIP）。在 `pack_report.json` 的 `warnings` 记录：

  ```json
  {
    "code": "draft_file_invalid",
    "modid": "example_mod",
    "language": "zh_cn",
    "path": "translated/example_mod/zh_cn.json",
    "error_code": "invalid_json",
    "action": "fallback_to_translation_results"
  }
  ```

  `.lang` 草稿解码/读取失败时 `error_code` 为 `invalid_lang`；`path` 始终是相对于
  `translation_output_dir` 的 POSIX 路径。
- **草稿文件不存在**：这是正常降级路径，不是错误。回退到结果译文；在
  `pack_report.json` 新增的 `info` 列表中记录（**不得**写入 `warnings` 或 `errors`）：

  ```json
  {
    "code": "draft_file_missing",
    "modid": "example_mod",
    "language": "zh_cn",
    "path": "translated/example_mod/zh_cn.json",
    "error_code": "draft_file_missing",
    "action": "fallback_to_translation_results"
  }
  ```

- 成功结果键在有效草稿中缺失时，采用结果值并记录 `draft_result_mismatch`
  （`selected_source="translation_results"`、`rejected_source="draft"`、
  `rejected_value=null`、`rejected_reason="missing_in_draft"` 及兼容字段
  `difference_type="missing_in_draft"`）；草稿中不存在于任何结果的额外键记录
  `difference_type="extra_in_draft"` 且不会进入资源包。`draft_result_mismatch` 同时保留
  `difference_type` 兼容字段；`pack_report.json` 顶层 `draft_result_mismatches`、`warnings`
  和 `mods[].warnings` 均记录它。
- 草稿缺失/损坏时可以从结果重建：优先只读打开结果中的原始 JAR 条目，复用阶段 2 的
  JSON/Lang 草稿渲染规则；JAR 不可读时退化为按结果顺序生成标准 JSON 或 `key=value` 行。
  键存在性检查优先对照原始 JAR；JAR 不可读时用 `translation_jobs.json`，再不可用时以翻译
  结果/草稿中来自扫描的键为准。
- 草稿缺失时可以仅凭 `translation_results.json` 重建：优先只读打开结果中的原始 JAR 条目，复用
  阶段 2 的 JSON/Lang 草稿渲染规则；JAR 不可读时退化为按结果顺序生成标准 JSON 或
  `key=value` 行。键存在性检查优先对照原始 JAR；JAR 不可读时用 `translation_jobs.json`，
  再不可用时以翻译结果/草稿中来自扫描的键为准。
- JSON 输出保持成功译文的键顺序；草稿键集合与成功键完全一致且值未被过滤时，直接保留草稿原始
  字节（包括缩进、空行、转义、CRLF/LF 与键顺序）；需要过滤或重建时保留检测到的缩进与换行风格，
  只写入标准 JSON（不写注释；阶段 2 没有保留 JSON 注释的机制）。标准 JSON 由 `json.loads`
  校验，值必须全部为字符串。
- `.lang` 输出保留原注释、空行、键顺序、转义和原有行尾；只保留成功键的最终行，删除失败/跳过
  键、早先的重复键行和非 `key=value` 的杂项行，确保每个非注释非空行仍是 `key=value`。缺失的
  成功键会以 `key=value` 补在末尾；同时保留 `.lang` 的注释与空行。不会把 JSON 语法写进
  `.lang`。
- 同一 modid 的同一格式有多个源文件（或结果条目）时按扫描/结果顺序合并，后出现者覆盖先出现者，
  并记录 `duplicate_key_overwritten`（包含 `modid`、`language`、`format`、`key`、`source_files`、
  `selected_source_file`）。如果不同源文件的候选译文不同，先看正式草稿最终值；没有可确定的草稿
  值时记录 `duplicate_key_conflict`、跳过该键并写入失败报告，不会随机选择。
- `pack_report.json` 的 `warnings`、`mods[].warnings`、`mods[].duplicate_keys` 和顶层
  `draft_result_mismatches`/`duplicate_keys` 都会记录相应警告；`pack_summary.md` 也列出它们。

### 覆盖保护、备份与 clean-output

- 资源包目录中已存在的目标语言文件默认**不写、不覆盖**。在决定是否纳入 ZIP 前，阶段 4 会把
  整个现有文件解析并校验；只有语法正确、所有条目均为可交付成功译文时，才保留原文件、计入
  `files_skipped`、记录 `existing_target_skipped` 并原样纳入 ZIP。`pack.mcmeta` 已存在且内容
  不同也默认保留，并记录 `existing_pack_mcmeta_skipped` 警告；同内容则不重写。
- **已有目标文件整体无效**（JSON 语法/编码错误、JSON 非对象/非字符串值、`.lang` 非注释行不是
  `key=value` 或空键、无法确定最终值的重复键、空译文、未翻译原文、占位符/颜色/转义错误等）：
  整个文件默认**不纳入本次 ZIP**；不会删除坏键后保留剩余键，也不会部分重写用户文件。损坏文件
  原样留在磁盘上（内容、大小、修改时间和哈希不变），并计入 `summary.files_excluded`；所有坏键
  列入 `invalid_keys`（语法损坏时尽力从原文提取键名），每个坏键同时按实际错误码写入
  `pack_failures.json`。`pack_report.json` 的 `warnings` 与 `existing_file_invalid` 记录：

  ```json
  {
    "code": "existing_file_invalid",
    "modid": "example_mod",
    "language": "zh_cn",
    "path": "assets/example_mod/lang/zh_cn.json",
    "error_code": "invalid_json",
    "invalid_keys": ["block.example"],
    "action": "excluded_from_zip"
  }
  ```

  语法合法但含占位符错误、空译文、未翻译、颜色代码错误等坏键时，`invalid_keys` 列出所有坏键，
  `error_code` 为首个坏键错误码，并附 `key_errors` 映射。`.lang` 格式错误使用
  `error_code="invalid_lang"`；重复键值冲突使用 `error_code="duplicate_key_conflict"`。
- 若一个 modid 的所有目标文件都因已有文件无效被排除，该 modid 标记为
  `no_successful_entries`，不会生成空语言文件；部分 modid 成功、部分被排除时退出码仍为 0；
  全部 modid 均无法生成有效文件时退出码为 1。被排除的已有文件不进入 ZIP，也不被覆盖。
- `--overwrite-output`：先用当前成功草稿/结果重建，覆盖已存在的目标语言文件和
  `pack.mcmeta`；写入前把旧文件（包括损坏的旧文件）复制到
  `<output>/backups/<timestamp>/resource_pack/...`，保留原目录结构。旧文件字节不变；报告中
  原损坏文件记录 `existing_file_invalid`，`action="overwritten_after_backup"`，不纳入
  `files_excluded`，不产生失败条目。新写入的文件仍经 ZIP 校验。
- `--overwrite-zip`：覆盖已存在的 ZIP 前，先把旧 ZIP 复制到
  `<output>/backups/<timestamp>/mc-lang-pack.zip`。如果 ZIP 已存在但没有传 `--overwrite-zip`
  （且没有 `--clean-output`、不是 `--no-zip`），在写任何新文件前返回退出码 1，并提示使用
  `--overwrite-zip`。
- 一次运行的语言文件、`pack.mcmeta` 与旧 ZIP 备份共用同一个 `<timestamp>` 目录（若目录已存在会
  自动加后缀避免覆盖旧备份）。报告 `backup_dir` 为相对当前工作目录的路径（跨盘符时为绝对路径并
  产生 `absolute_path_used` 警告）；`backups` 列表中的 `source`/`backup` 为相对于输出根目录的
  POSIX 路径；`summary.files_backed_up` 统计实际复制到备份目录的文件数（语言文件、
  `pack.mcmeta` 和旧 ZIP 均计入）。
- `--clean-output`：只清理本次计算出的工具资源包目录与目标 ZIP。若资源包目录存在且包含非
  `pack.mcmeta`/`assets/` 的顶层条目、不是固定工具 `pack.mcmeta`（或无法解析）、是符号链接、
  或路径不安全，会以 `PACK_CLEAN_REFUSED` 拒绝并返回 1，不删除任何东西。清理前将待删除文件列表
  写入报告的 `cleanup_deleted`（相对于输出根目录）和摘要；清理不会删除输出根目录下的用户文件
  （例如 `user_note.txt`）、翻译草稿、原始 JAR、`backups/` 或翻译缓存；清理的旧文件不另做备份
  （显式 clean 即授权删除，删除列表已记录）。`--clean-output` 允许删除旧 ZIP 后重建，不需要
  `--overwrite-zip`；`--clean-output --dry-run` 只打印 `DELETE` 计划而不删除。

### ZIP 内容边界、安全与可复现性

- ZIP 根目录为 `pack.mcmeta`；语言文件位于 `assets/<modid>/lang/`；**不包含外层
  `resource_pack/` 目录**。只写入 `pack.mcmeta` 和成功条目的语言文件，不递归打包资源包目录中
  的任意文件。
- ZIP 默认不包含 `translation_cache.json`、`api_usage.json`、`failed_translations.json`、
  `translation_progress.json`、`pack_report.json`、`pack_summary.md`、`pack_failures.json`、
  `pack_review_items.json`、`translation_results.json`、`translation_jobs.json`、
  `translation_summary.md`、原始 JAR、日志、API Key、配置文件、临时文件或备份。
- 每个 ZIP 条目使用固定修改时间 `1980-01-01 00:00:00`、固定 Unix 权限 `0644`、固定
  `create_system=3`、`ZIP_DEFLATED`（压缩级别 9），文件按 `pack.mcmeta` 后按 POSIX 路径排序，
  相同输入重复打包得到相同的 ZIP 字节和 SHA-256。ZIP 不含目录条目。
- 生成 ZIP 前写入临时文件并用 `zipfile.ZipFile` 重新打开校验：CRC、路径穿越（`../`、绝对路径、
  盘符路径）、`pack.mcmeta` 根位置、语言路径、禁止的运行时文件、每个 JSON 的 `json.loads` 与
  对象/字符串类型、每个 `.lang` 非注释非空行的 `key=value` 形式、目标语言文件名、预期条目集合、
  `pack.mcmeta` 固定描述/格式、ZIP 内文件数与清单一致。校验成功后才原子替换正式 ZIP，并把实际
  SHA-256 与大小写入报告；任何失败都会删除本次临时 ZIP、保留旧 ZIP 并返回 1。
- 报告不得包含 API Key、`Authorization` 头、请求头或完整 API 响应；输入中的缓存/用量文件不会
  被复制到 ZIP 或报告。

### 报告与路径

- `pack_report.json`：版本、生成时间、目标语言、Minecraft 版本、`pack_format`、输入目录、
  资源包目录、ZIP 路径/大小/SHA-256、备份目录、逐 mod 文件/格式/加载器/键统计/重复键/警告、
  `summary`、`warnings`、`info`、`errors`、`existing_file_invalid`、`draft_result_mismatches`、
  `cleanup_deleted`、`backups`、`zip_backed_up`。`info` 仅用于 `draft_file_missing` 等正常
  降级信息，不属于 `warnings`/`errors`。`summary` 包含
  `mods_total`/`mods_packed`/`mods_failed`/`mods_skipped`、
  `files_written`/`files_skipped`/`files_excluded`/`files_backed_up`、成功/跳过/失败键数、
  `excluded_keys`、复核条目数、重复键数。`pack_failures.json` 中每条记录同时有原始
  `error_code` 与 `canonical_error_code`；`pack_review_items.json` 不含 `canonical_error_code`。
- `pack_summary.md`：中文摘要，列出目标语言/版本/格式、mod/文件/键统计、ZIP 路径/大小/SHA-256、
  备份相对位置、清理列表、重复键/草稿冲突/格式冲突说明、失败摘要、JSON/Lang 加载器说明与资源包
  加载优先级。`pack_failures.json` 在存在失败或跳过条目时生成；`pack_review_items.json` 仅在
  `--include-failed` 时生成。失败/复核条目中的 `source_file`、`target_file` 均为相对于资源包
  根目录的 POSIX 路径（如 `assets/example_mod/lang/en_us.json`、`.../zh_cn.json`）。
- `input_dir`、`resource_pack_dir`、`zip_path`、`backup_dir` 默认使用**相对于执行
  `python main.py pack ...` 时进程当前工作目录**的 POSIX 相对路径，而不是相对于
  `translation_output_dir` 或 `--output`。若无法相对化（例如 Windows 不同盘符/不同根），
  对应字段使用绝对 POSIX 路径，并在 `warnings` 加入：

```json
{
  "code": "absolute_path_used",
  "fields": ["input_dir", "resource_pack_dir", "zip_path"],
  "message": "Some report paths could not be represented relative to the current working directory."
}
```

### 资源包加载优先级

生成资源包后，请在 Minecraft 的“资源包”界面中将汉化资源包放在模组资源之上，通常拖到资源包列表顶部。Minecraft 对语言文件采用按键合并：资源包只需要定义要修改的键，未定义的键会从下方资源包或模组资源回退。如果汉化资源包位于模组资源下方，可能出现汉化不生效或只部分生效。

原版、Fabric、NeoForge 和 Forge 1.13+ 通常使用 `.json`；Forge 1.12.x 及更早版本使用 `.lang`。同时生成两种格式不会自动选择，也不会因格式并存而报错，但应根据目标加载器确认实际使用的文件。

### 阶段 4 验证与限制说明

- `tests/test_resource_pack_builder.py` 的 **100** 个离线用例覆盖 JSON/Lang/双格式生成、
  加载器报告、多 modid ZIP、固定根结构与无外层目录、成功/跳过/失败统计与所有必需错误码、
  `--include-failed` 边界与 `empty_translation` 排除、草稿重建与原始 JAR 布局、草稿/结果不一致、
  重复键覆盖/冲突/草稿解决、跨格式同键独立、JSON/Lang 布局与转义/换行保留、已有目标/ZIP 保护、
   覆盖备份、clean-output（成功、拒绝、dry-run）、dry-run、no-zip、modid 过滤、target-language、
  全部/部分失败退出码、真实 subprocess CLI、`pack_format` 映射与优先级、未知版本/1.21.9+ 不猜测、
  config.json 不读取、相对路径与跨盘符警告、恶意 modid/ZIP 路径穿越与非法内容拒绝、ZIP 复现性、
  SHA-256/大小一致性、原始 JAR/草稿/缓存不变和敏感文件不进入 ZIP 等。阶段 4 补丁新增
  `empty_value → canonical_error_code=empty_translation` 与其余错误码 canonical 同值、
  草稿值为空/占位符/颜色/转义/未翻译错误时回退结果、草稿与结果均无效的
  `draft_and_result_invalid`、草稿文件损坏 `draft_file_invalid`（warnings）与草稿缺失
  `draft_file_missing`（info）、已有目标 JSON/Lang 整体校验（损坏/空译文/未翻译/颜色/占位符/
  重复键）、`existing_file_invalid`、默认不纳入 ZIP、原文件不变、`--overwrite-output` 备份重建、
  部分/全部损坏退出码、dry-run 排除以及覆盖冲突/回退/已有文件的离线端到端场景。
- 所有测试完全离线，不调用真实 DeepSeek API、不访问外网；HTTP/loopback 的既有阶段 3 限制仍适用。
- 阶段 4 不实现 `min_format`/`max_format` 新元数据；需要时请显式传入兼容的 `--pack-format` 并在
  目标游戏版本中验证，或等待后续阶段。
- 不自动选择加载器格式、不自动安装资源包、不修改 PCL mods 目录；实际加载效果与翻译质量需在
  目标 Minecraft 环境中验证。工具不保证第三方服务器/模组对资源包的额外限制。
- 阶段 4 自身不新增第三方依赖（仍为 `pytest`、`charset-normalizer`、`httpx`），也不包含
  GUI、EXE 或 PyInstaller；桌面 GUI 是后续阶段 5 的独立附加层（见下节），不改变 CLI 行为。

## 单 EXE 便携分发（v4，历史参考）

> 当前用户只需分发 **一个文件**：`dist/mc-lang-packer-gui.exe`。它已内置完整的 PySide6 界面运行时、
> 配置模板 `config.example.json` 和完整的单文件 CLI（`mc-lang-packer.exe`）。用户数据全部放在
> EXE 同级的 `mc-lang-packer-data\`；不会写入 `%APPDATA%`、`%LOCALAPPDATA%`、当前工作目录、
> PyInstaller 的 `_MEI*` 解压目录或 `%TEMP%`（只有启动早期日志位于 `%TEMP%`，见下）。
> v3 的响应式翻译列表、`filename_hint`、manifest、重命名/归档、打包核心均未重写；v3 的 518 项
> 测试继续原样通过，v4 新增 32 项便携分发测试。仍可查看文末 v3 历史章节了解界面行为。
>
> 📖 面向玩家的完整使用说明书（首次启动、API Key/地址/模型、全部高级字段、常见问题、备份迁移、CLI）：player-gui-v4-user-guide.md（本地文档暂未公开）。

### 1. 如何使用 / 放在哪里

1. 将 `dist\mc-lang-packer-gui.exe` 复制到一个**独立、可写**目录，例如：
   `D:\mc-lang-packer\mc-lang-packer-gui.exe`。不需要安装、不需要管理员权限、不需要复制 CLI 或任何 DLL。
2. 双击运行。首次启动会在 EXE 同级自动创建：

   ```text
   D:\mc-lang-packer\
   ├── mc-lang-packer-gui.exe
   └── mc-lang-packer-data\
       ├── config\          config.json（从内置模板首次生成，之后永不自动覆盖）
       ├── cache\           translation_cache.json（翻译缓存）
       ├── logs\            gui.log、startup.log、migration.log
       ├── translations\    可读 JSON、_translation_manifest.json、translated\<modid>\<lang>.json、翻译报告、.mc-lang-packer\scan-output
       ├── output\          资源包 ZIP、pack_report.json、pack_summary.md、resource_pack\
       └── temp\            任务工作区、Modrinth 下载临时目录、打包适配临时目录（正常结束/取消会清理）
   ```

   不会创建 `pictures` 或 `musics`（本轮没有图片/音乐功能）。不需要用户手动创建任何数据目录。
3. **不要把 EXE 放在 `C:\Program Files`、`C:\` 根目录、系统受保护目录、只读盘或杀毒软件禁止写入的目录**。
   放在这些位置时 EXE 同级无法创建 `mc-lang-packer-data`，程序会显示 `QMessageBox.critical` 错误对话框，
   提示把 EXE 移动到可写目录，用户确认后以退出码 1 退出，**不会进入主界面**，也不会静默回退到
   `_MEIPASS`、当前工作目录或系统用户目录。
4. 最终用户只需要这**一个 GUI EXE**；`dist\mc-lang-packer.exe` 是构建中间产物，用于验证独立的单文件
   CLI 或供高级用户单独使用，**不需要**与 GUI 一起复制。`dist\` 中不再有 v3 onedir 的 `_internal` 目录。
5. 源码运行与重新构建见 §8；可直接使用的构建产物及哈希见 §9。

### 2. 首次初始化与配置

- 首次启动（EXE 同级还没有 `mc-lang-packer-data` 时）会创建六个子目录，并把内置只读模板
  `_MEIPASS/config.example.json` 作为 `mc-lang-packer-data\config\config.json` 生成。
  **数据目录只生成 `config.json`，不会把 `config.example.json` 复制成用户可见配置。**
- 原子创建，绝不覆盖已有配置：写同目录唯一临时文件并 `fsync` → `os.link(temp, target)`；目标已存在时
  `os.link` 的 `FileExistsError` 被吞掉并清理临时文件。若文件系统不支持硬链接，则回退
  `os.open(target, O_CREAT | O_EXCL | O_WRONLY)`（同样不会替换已有文件）。**不使用 `os.replace` 覆盖
  `config.json`**。两个进程同时首次启动时只有一个能创建成功，另一个保留已有配置并清理临时文件。
- 用户配置保存在 `mc-lang-packer-data\config\config.json`；修改后重启保留（已实测把 `batch_size`
  从 10 改为 7 后重启/重新启动任务仍为 7）。GUI 会把该路径作为 `--config` 传给 CLI。
  - 注意：GUI“翻译高级设置”中的批量/并发/超时/重试/温度/max_tokens 等数值控件各自有默认值并会
    显式传参，因此会覆盖 `config.json` 中**同名字段**；`config.json` 中的 `model`、`api_key_env`、
    `base_url`、`pricing`、`glossary` 等未由 GUI 显式传参的字段会被 CLI 使用。直接在 GUI 中调整数值
    或修改 config 中未被覆盖的字段即可。
- API Key 不写入 EXE、模板、日志或截图。请用系统环境变量 `DEEPSEEK_API_KEY`（或你在配置里指定的
  `api_key_env`），或在 `config\config.json` 中自行填写；真实 DeepSeek 调用仍由用户用自己的 Key 手动
  触发，本轮未进行真实 API 端到端测试。未配置 Key 时扫描、mock 翻译、缓存、打包、列表、重命名、归档
  仍全部可用。
- 配置模板缺失（只可能是构建错误）会显示明确错误并退出 1；请重新获取完整 EXE。

### 3. 数据、日志、缓存与临时文件分别在哪里

| 数据 | 位置（相对 EXE 同级 `mc-lang-packer-data\`） | 说明 |
|---|---|---|
| 用户配置 | `config\config.json` | 首次从内置模板创建；不覆盖 |
| 翻译缓存 | `cache\translation_cache.json` | GUI 默认传给 CLI `--cache-file`；不再写进翻译结果目录 |
| GUI 日志 | `logs\gui.log` | 每次启动追加；界面“运行日志”同步，已脱敏 |
| 启动初始化日志 | `logs\startup.log` | 目录/迁移/配置初始化结果 |
| 迁移日志 | `logs\migration.log` | 仅发生旧标准目录迁移或冲突时生成；只记标签/相对文件名/计数 |
| 翻译结果 / manifest / 阶段 2 / 报告 | `translations\` | 可读 JSON、`_translation_manifest.json`、`translated\<modid>\<lang>.json`、报告；扫描在 `translations\.mc-lang-packer\scan-output\` |
| 打包输出 | `output\` | 默认 `mc-lang-pack.zip`（或自定义包名）、`pack_report.json`、`pack_summary.md`、`resource_pack\` |
| 任务与适配临时文件 | `temp\` | GUI 任务工作区、Modrinth 候选下载、`build_selection_adapter` 适配目录；成功、失败、取消后清理 |

- GUI 默认值直接显示为这些便携路径（翻译结果目录、打包输出、扫描输出、缓存、配置、运行日志、临时目录）。
- 日志继续脱敏：API Key/`Authorization`/`sk-*` 以及用户主目录前缀会被替换（主目录显示为
  `%USERPROFILE%`，路径也统一脱敏，不再把真实用户名写入日志）。**不要把 API Key 填进脚本、文件名、
  项目目录或截图。**
- GUI 传给 CLI 的当前工作目录固定为 GUI 的 `app_root()`（冻结态为 EXE 所在目录）；同时显式设置
  `MC_LANG_PACKER_DATA_ROOT=<GUI 解析出的 data_root>`，不继承未知桌面/快捷方式 cwd。
  若设置了测试用 `MC_LANG_PACKER_TEST_DATA_ROOT`，CLI 收到的 `MC_LANG_PACKER_DATA_ROOT` 就等于该测试根；
  生产环境不设置测试变量。
- `temp\` 为空是正常状态。PyInstaller 自己会用 `%TEMP%\_MEI*` 临时解压本 EXE 和内置 CLI，属于运行时
  机制，不是用户数据目录；正常退出会清理。

### 4. CLI 内置方式与行为

- CLI 入口仍是 v3 的 `main.py`，未改名、未新建 `main_cli.py`。CLI 单文件 EXE 先构建，再作为**只读数据
  文件**通过 GUI 构建的 `--add-data` 等价物（spec `datas`）放入 GUI；没有用 `--add-binary`，也没有把
  onedir 的 bootloader 当 CLI 打包。运行时 GUI 从 `_MEIPASS\mc-lang-packer.exe` 定位它。
- GUI 仍然通过 `subprocess.Popen` 调用 CLI（`gui/runner.py`），保留 v3 的任务取消、实时输出、进程清理、
  日志捕获和错误隔离；没有把 GUI 改成直接 import 调业务函数。每次子进程显式传入：
  `MC_LANG_PACKER_DATA_ROOT=<GUI 的 data_root>`、UTF-8 环境与受控 cwd。
- CLI 自身也是单文件：可单独复制到空目录运行，不依赖任何 `_internal`；`--help`、`pack --help`、
  `scan --help` 正常，不启动 GUI；用 `MC_LANG_PACKER_DATA_ROOT` 指定数据根时，配置/缓存等落到该目录。
- `src/app_paths.py` 是纯 Python（只用标准库，不 import PySide6/PyQt/Qt/gui）。**CLI 完全不 import
  gui 包**，因此 CLI 构建只收集 `src`，不需要任何 gui hidden-import，也没有 `--collect-submodules gui`；
  `gui/__init__.py` 本来就只有 docstring/`__version__`。v3 的纯 Python gui 模块无需迁移。
- CLI 路径优先级：`MC_LANG_PACKER_TEST_DATA_ROOT`（仅测试） > `MC_LANG_PACKER_DATA_ROOT` >
  冻结 EXE 同级 `mc-lang-packer-data`（源码模式为项目根 `mc-lang-packer-data`）。环境变量每次调用
  动态读取，不在 import 时缓存。
- 如果 CLI 被错误地直接从 PyInstaller 临时解压目录（`_MEI*`/`_MEIPASS`）启动，且两个数据根环境变量
  都未设置，CLI 会向 **stderr** 输出：
  `error: CLI 被错误地从 PyInstaller 临时解压目录直接调用，请通过 GUI 启动，或显式设置 MC_LANG_PACKER_DATA_ROOT。`
  并以退出码 **1** 退出，不向 `_MEIPASS`、cwd 或用户目录写入任何数据。通过 GUI 启动时环境变量已传入，
  不会触发此错误。

### 5. 备份、迁移到另一台电脑与卸载

- **备份**：关闭 GUI 后，复制 `mc-lang-packer-data\` 中需要的内容：
  `config\config.json`、`translations\`（含 manifest/可读 JSON/阶段 2/扫描报告）、`cache\`（可选，翻译缓存）、
  `output\`（ZIP 与报告）、`logs\`（可选，排查用）。保持相对目录结构；同时备份 EXE 可以完整复现环境。
- **迁移到另一台电脑**：把 `mc-lang-packer-gui.exe` 与整个 `mc-lang-packer-data\` 一起复制到新电脑的
  任意可写目录（保持二者同级）。首次启动文件已存在时不会重新初始化或覆盖配置；数据目录里的路径
  记录若来自旧机器，GUI 会显示原始路径不可用，但当前目录中的翻译/打包仍可使用（v3 行为）。
- **卸载**：关闭 GUI，删除 `mc-lang-packer-gui.exe` 和同级的 `mc-lang-packer-data\` 即可。本工具不写
  注册表、不安装服务/驱动、不创建系统级配置。卸载前请先备份；删除数据目录后**无法恢复**翻译、
  配置、manifest 和输出。`%TEMP%\mc-lang-packer-gui-startup.log` 也可手动删除（不会自动清理）。
- 如果想保留旧数据再删除：先复制 `mc-lang-packer-data\` 到安全位置，再删除；不要删除项目目录下的
  `smoke-output`、`scan-output`、`pack-input-*`、`pack-output-*`、`pack-*-keys-output`、原始 JAR、v3
  报告/截图等历史产物——它们不是本轮生成物，也**不会**被迁移或删除。

### 6. 桌面快捷方式

- 推荐：在文件资源管理器中右键 `mc-lang-packer-gui.exe` → “显示更多选项” → “发送到” → “桌面快捷方式”；
  或右键 → 创建快捷方式，再把快捷方式移到桌面。不需要批处理或安装器。
- 必须确认快捷方式属性：**目标**指向单 EXE（例如 `D:\mc-lang-packer\mc-lang-packer-gui.exe`），
  **起始位置/Start in** 设置为 EXE 所在目录（例如 `D:\mc-lang-packer`）。数据目录始终由 EXE 的真实位置
  解析，与快捷方式放在哪里或从哪个 cwd 启动无关。
- 已实测：在桌面创建 `.lnk`，目标=测试目录的 `mc-lang-packer-gui.exe`，起始位置=该 EXE 所在目录；
  通过 `.lnk` 启动后 GUI 正常显示、`mc-lang-packer-data` 生成在 EXE 旁边，桌面没有生成数据目录。
  验证后已移除测试快捷方式（不把测试快捷方式留在你的桌面）；请按上述步骤为最终 EXE 创建自己的快捷方式。

### 7. 故障排查：无反应、权限、杀毒软件、日志

1. **GUI 没有反应 / 一闪而过**：先检查 `%TEMP%\mc-lang-packer-gui-startup.log`。每次启动会尝试覆盖
   该文件（覆盖失败则追加）；早期数据目录/模板/Qt 初始化异常的类型、消息、堆栈和 Python/冻结/平台信息
   记录在这里。它不会自动清理，可手动删除。
2. 如果 `mc-lang-packer-data\logs\` 已经存在，继续检查 `logs\startup.log`（数据目录初始化/迁移/配置）
   和 `logs\gui.log`（GUI 启动、任务命令、子进程输出、错误）。日志已脱敏。
3. **提示无法创建 `mc-lang-packer-data`**：说明 EXE 所在目录不可写，或被杀毒软件拦截。把 EXE 移到
   例如 `D:\mc-lang-packer\` 或其他你有写权限的普通目录后重试；不要放在 `C:\Program Files`、`C:\`
   根目录、系统盘受保护目录或只读介质。该错误会以 `QMessageBox.critical` 显示，确认后退出码 1，
   不会进入主界面；不会偷偷写到 `AppData`、`_MEIPASS` 或 cwd。
4. **杀毒软件误报**：PyInstaller 单文件 EXE 自解压是常见误报来源。请保留来自可信来源的完整 EXE；
   不要把真实 API Key、日志或配置塞进 EXE；如被拦截，先将 EXE 加入可信/排除项或让管理员审核，再放到
   可写目录运行。**本轮未在真实杀毒软件拦截下测试**，无法保证各安全软件的具体提示。
5. **`%TEMP%` 下 `_MEI*` 目录**：这是 PyInstaller 单文件正常运行时解压 EXE/内置 CLI 的临时目录；正常
   退出会自动清理。进程被强杀、断电或崩溃时可能留下 `_MEI*` 孤儿目录，**可以安全删除**（不要在 GUI
   仍运行时删除当前正在使用的目录）。`%TEMP%\mc-lang-packer-gui-startup.log` 也保留给排查，需手动删。
6. `%TEMP%` 若还有更早的 `_MEI*` 或其他产品的目录，不要混删；本工具正常启动不会把业务数据写到
   那里。临时目录设置、`MC_LANG_PACKER_DATA_ROOT` 是高级/测试选项，普通用户无需设置（尤其不要把
   `MC_LANG_PACKER_TEST_DATA_ROOT` 带去生产）。

### 8. 构建、测试与结构（维护者）

| 产物 | 路径 | 大小 | SHA-256 |
|---|---|---|---|
| GUI 单文件 | `dist/mc-lang-packer-gui.exe` | 58,428,149 字节（约 58.4MB / 55.7MiB） | `ab154ec159038010f264e4175af6ec91cb6538178b16d3ec333a1217573c70b9` |
| CLI 单文件 | `dist/mc-lang-packer.exe` | 14,436,895 字节（约 14.4MB） | `e77c7d0c03fd40d343a4dca38ac9bbb11d95e8cbd7375efeeb00c7327235c5b2` |

> GUI 实测约 58.4MB，**低于**此前“约 100MB 量级”的预估（含完整 PySide6 运行时和完整内置 CLI 单文件）；
> CLI 保持约 14MB 量级（v3 为 14,309,252 字节，v4 +127,643 字节来自共享路径/启动守卫等）。实际体积以
> 上述构建证据和 `Get-FileHash` 为准，PySide6/PyInstaller 版本不同会有差异。

```powershell
# 先构建单文件 CLI（main.py 必须保持 CLI 入口）
py -m PyInstaller --noconfirm --clean mc-lang-packer.spec
# 再构建单文件 GUI；spec 自动把 dist\mc-lang-packer.exe 与 config.example.json 作为 DATA 资源加入
py -m PyInstaller --noconfirm --clean mc-lang-packer-gui.spec

# 测试（offscreen；测试数据根由 tests/conftest.py 自动隔离到 tmp_path）
$env:PYTHONDONTWRITEBYTECODE='1'; $env:QT_QPA_PLATFORM='offscreen'
py -m pytest tests/ -q -p no:cacheprovider
```

- `mc-lang-packer.spec`：入口 `main.py`，单文件（无 COLLECT），`console=True`；
  `hiddenimports=collect_submodules('src')`；`excludes=['PySide6','PyQt5','PyQt6','PySide2','shiboken6','gui']`；
  `datas=[('config.example.json','.')]`；`binaries=[]`。CLI 构建日志 0 条 PySide/Qt/gui 收集记录，归档递归
  检查 791 条目中 0 个 PySide6/PyQt/Qt/GUI 模块；唯一数据文件是配置模板；CLI 14.44MB。
- `mc-lang-packer-gui.spec`：入口 `main_gui.py`，单文件、`windowed`；
  `hiddenimports=collect_submodules('src') + collect_submodules('gui')`；
  `datas=[('config.example.json','.'), ('dist/mc-lang-packer.exe','.')]`；`binaries=[]`；`excludes=[]`
  （GUI 需要 PySide6）。构建日志 0 错误/0 警告；归档 949 条目，其中 GUI 所需的 PySide6/Qt6/shiboken6
  条目均存在；数据文件只有模板和 `mc-lang-packer.exe`；无 `.env`、真实 Key、日志、缓存、截图、用户配置、
  测试文件或 `mc-lang-packer-data` 负载。
- 共享路径逻辑在 `src/app_paths.py`（纯 Python）；`src/app_paths.py` 及全部 `src/*.py` 经 AST 检查无
  GUI/Qt import；`main.py` 传递导入链只有 `main.py` + `src/{app_paths,api_config,jar_scanner,report,
  resource_pack_builder,translation_report}.py`，无 gui。没有迁移任何 v3 纯 Python 模块；CLI 不需要任何 gui 模块。
- 运行机制：`main_gui.py` 先写 `%TEMP%` 启动日志→初始化数据目录/迁移/原子配置→成功后导入并显示
  `MainWindow`；`MainWindow` 默认值来自 `src.app_paths`；`gui/runner.py` 注入 `data_root` 环境与 cwd；
  `gui/cli_mapping.py` 冻结态从 `_MEIPASS` 定位内置 CLI；`build_selection_adapter` 的临时目录传入
  `data_root/temp`（v3 适配/压缩/清理逻辑未改）。
- 本轮全量测试：**550 passed in 73.82s**（exit 0）。分项：原有非 GUI 375 + `test_modid_local.py` 14 +
  `test_modrinth_resolver.py` 19 + `test_translation_manifest.py` 62 + `test_pack_adapter.py` 7 +
  `test_gui.py` 41 + 新增 `test_app_paths.py` 32。**518 项 v3 测试未修改断言全部通过**；新增测试覆盖
  冻结/源码 path、动态 env 优先级、目录创建失败、配置并发/ O_EXCL、迁移只复制/冲突、日志脱敏/覆盖、
  GUI 启动失败对话框/退出 1、GUI 默认便携路径、runner env/cwd、内置 CLI 解析、CLI `_MEI` 守卫、
  `src` AST 无 GUI 依赖等。
- 完整证据：player-gui-v4-single-file-build-evidence.json（本地文档暂未公开）；
  便携验收报告：player-gui-v4-portable-test-report.md（本地文档暂未公开）；
  最终报告：player-gui-v4-final-report.md（本地文档暂未公开）。
- 旧数据迁移：仅检查 `%APPDATA%\mc-lang-packer`、`%LOCALAPPDATA%\mc-lang-packer`、`~/.mc-lang-packer`；
  新数据目录不存在或为空时**只复制**旧文件（源数据保留，先写 `logs\migration.log`）；新目录已有内容时
  不覆盖、只在日志/GUI 提示“未自动迁移，请手动复制”。**不会迁移**项目目录/当前工作目录下的
  `smoke-output`、`scan-output`、`pack-input-*`、`pack-output-*`、`pack-*-keys-output`、测试输出、原始 JAR、
  源码、文档、证据、截图或构建目录。
- 已知未验证项：真实 DeepSeek API 端到端翻译（需用户自己的 Key）；其他 Windows 版本/非中文代码页；
  真实 NTFS 只读 ACL 或杀毒软件拦截（数据目录失败路径已用现有文件强制触发同分支并用 pytest 覆盖）；
  真实私人旧数据的迁移（本机旧标准目录不存在，迁移/冲突用临时夹具验证）；`--add-binary`（未使用，未遇到
  需要切换的问题）。详见报告。

### 9. v4 验收结果摘要

- **空目录首次启动**：干净目录仅 `mc-lang-packer-gui.exe`；通过桌面快捷方式启动（目标=EXE，起始位置=EXE
  目录）→ 自动生成六个数据目录、`config\config.json`（1014 字节，与模板一致，无 `config.example.json`）、
  `logs\gui.log`、`logs\startup.log`；桌面、无关 cwd、`%APPDATA%`/`%LOCALAPPDATA%`/`~/.mc-lang-packer`
  均没有数据。截图见 player-gui-v4-portable-first-launch.png（本地文档暂未公开）。
- **重启持久化**：修改 `config.json`（batch_size 7）并放缓存标记后重启；配置/缓存保留，`gui.log` 追加
  （824→1648 字节），`startup.log` 每次覆盖，`%TEMP%` 启动日志每次覆盖；无关 cwd 始终为空。
- **GUI → 内置 CLI 实际调用**：真实 `miners_delight` JAR（复制件）→ 真实窗口 → 真实 TaskRunner →
  `_MEIPASS\mc-lang-packer.exe` 的 scan、translate（mock）、pack 三段全部退出码 0；`data_root` 环境与
  实际输出一致；`translations\矿工乐事__zh_cn.json`（7146 字节，SHA `ee387df1…6030bf8b`）、manifest、
  缓存、`output\便携验收包.zip`（1610 字节，99 键，pack_format 15，条目 `pack.mcmeta` +
  `assets/miners_delight/lang/zh_cn.json`）；`temp\` 空；cwd 无数据；配置/缓存/单文件 EXE 哈希不变；
  原 JAR 未变。日志确认实际执行路径是 `%TEMP%\_MEI…\mc-lang-packer.exe`。
- **取消**：第二个干净目录中用同一 EXE 取消扫描阶段；子进程被终止（退出码 1，cancelled=true），
  后续翻译/打包未启动，无 manifest/ZIP/适配残留，`temp\` 空，进程退出；`exit_code=0`（取消属预期结果）。
- **数据目录失败**：把数据根强制指向已存在文件；GUI 显示 `QMessageBox.critical` “mc-lang-packer 启动失败”，
  明确说明无法在 EXE 同级创建 `mc-lang-packer-data`、提示移到可写目录（不要放 Program Files/C:\ 根）；
  点击 OK 后退出码 **1**，没有进入主界面、没有创建数据目录、没有回退；`%TEMP%` 启动日志记录
  `AppPathsError`/堆栈/Python/冻结/平台信息，无 API Key。截图见
  player-gui-v4-portable-startup-error.png（本地文档暂未公开）。
- **旧数据迁移**：临时旧标准目录夹具（含假 Key 以验证不写日志）→ 4 文件复制、源数据哈希不变、项目式
  cwd 历史目录（smoke-output/scan-output/pack-input-99）未被复制/修改；新目录已有配置 + 旧目录存在时
  `status=conflict`、0 文件复制、旧配置/文件不覆盖、GUI 日志有“未自动迁移”提示、源文件保留。
- **单文件 CLI**：干净目录只有 `mc-lang-packer.exe`；`--help` 退出 0、不启动 GUI、未创建数据目录；
  `pack --help` / `scan --help` 参数齐全；无参数退出 2；设置 `MC_LANG_PACKER_DATA_ROOT` 后独立完成
  scan → mock translate → pack（99 键 ZIP，退出 0），配置/缓存/输出在数据根、CLI 目录仍只有 EXE、cwd 干净。
  把它放入 `_MEI*` 且不设数据根时，stderr 中文错误 + 退出码 **1**，`_MEI` 目录无新增文件。
- **分发安全**：最终 `dist\` 仅 `mc-lang-packer-gui.exe` 与 `mc-lang-packer.exe`（旧 v3 onedir 已移除）；
  归档/TOC/日志/原始字符串扫描无 `.env`、真实 API Key、日志、缓存、截图、用户配置、测试数据或
  `mc-lang-packer-data`；CLI 归档无任何 Qt/GUI；GUI 归档 Qt 运行时为界面所需且符合预期。
  v3 的报告/证据/截图/保护产物与桌面原始 JAR 哈希未变。

## 桌面 GUI v3（历史）：玩家汉化、翻译清单、响应式列表与 PCL 文件名候选（PySide6）

> 本节是 v3 历史文档（v3 onedir 分发已被 v4 单 EXE 取代；当前推荐见上一章“单 EXE 便携分发（v4，当前推荐）”，v3 报告/证据/截图保留）。v3 在 v2 的玩家三步工作流上新增：
> 翻译列表响应式操作区（窄窗口“更多”菜单）、PCL 中文方括号文件名候选（`filename_hint`）、
> 确认状态、可读文件安全重命名/归档历史与旧 manifest 兼容。扫描、翻译、语言键校验与 ZIP 构建
> 核心仍被复用；打包依旧走 `main.py pack` → `src/resource_pack_builder.py`。

### 启动、安装与分发

```powershell
py -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-gui.txt
.venv\Scripts\python.exe main_gui.py                 # 源码运行
dist\mc-lang-packer-gui\mc-lang-packer-gui.exe       # 免安装 onedir 分发
dist\mc-lang-packer-gui\mc-lang-packer.exe --help    # 同目录附带的 CLI
```

- 主窗口 980×720、最小 860×620；左 55 / 右 45 双栏；左侧 QScrollArea 三个可折叠步骤：
  `① 拖入模组`、`② 翻译`、`③ 打包资源包`；右侧当前状态、输出目录、运行日志、错误信息四卡。
- 三个高级设置（模组导入、翻译、打包）默认折叠；`③ 打包资源包` 默认折叠，翻译完成后展开。
- 普通基础区不显示开发参数：没有 `translate_modid` / `pack_modid` 自由输入框、没有 `pack_format`
  输入框、没有扫描目录/后端/API Key/批次/并发等控件。
- v3 源码变更：`gui/player_widgets.py`（`ElidedLabel`、响应式 `TranslationRow`、`_RowActionButton`、
  `_RowToolButton`、信息弹窗新字段/按钮）、`gui/display_names.py`（PCL 文件名提取/校验、
  `filename_hint`、旧来源别名）、`gui/translation_manifest.py`（兼容字段、确认/重命名/归档/删除检测）、
  `gui/main_window.py`（新确认流程、冲突选择、任务开始与刷新的归档检查、420px 左栏最小宽度）。
- 分发安全：`dist/mc-lang-packer-gui/` 仅包含 onedir 应用（`_internal/`、GUI exe、捆绑 CLI exe），
  不含 `.env`、本地配置、翻译缓存、日志、截图或用户目录；日志默认脱敏；API Key 由最终用户在本机
  自行配置（环境变量或本机配置）。源码与构建验证见
  player-gui-v3-build-evidence.json（本地文档暂未公开） 与
  player-gui-v3-final-report.md（本地文档暂未公开）。

### v3 重点一：翻译列表响应式操作区

`TranslationRow`（`gui/player_widgets.py`）不再让长文本把操作按钮挤出窗口：

- 左侧信息区：`QWidget` 容器可压缩（最小 56px）、`ElidedLabel` 文本标签最小宽度 0，长中文名、英文名、
  版本、文件名、modID、状态等全部单行省略号绘制，`tooltip` 保留完整文本；`text()` 仍返回完整值。
- 右侧操作区：`QWidget` 固定宽度（`QSizePolicy.Fixed` + 每次状态变化 `setFixedWidth`），不随文本增长。
  操作按钮使用 `_RowActionButton` / `_RowToolButton` 的确定性 `sizeHint`（按实际字体度量、
  图标尺寸、内边距计算），不受父布局/Windows DPI 缩放导致的样式表尺寸膨胀影响。
- 两态行为，不做部分收起：
  - 宽度充足（wide）：悬停时 `信息 | 打开所在文件夹 | 打开文件 | 删除`，非悬停只显示“信息”；
  - 宽度不足（compact）：悬停时 `信息 | 更多`，三个次要动作**全部**进入“更多” `QMenu`，非悬停
    只显示“信息”。“更多”始终位于操作区最右端（即原“删除”的位置）；“信息”始终位于操作区最左端。
- 阈值严格按当前行宽度、实际按钮 `sizeHint`、间距、右侧布局边距计算：
  `row.width() - 左侧信息区最小宽度 < 全部次要按钮的 sizeHint().width() 之和 + 按钮间距 + 右侧布局边距`
  （`needs_more_menu_for_width` / `_secondary_required_width` / `_left_info_min_width`）。
  左侧信息区最小宽度 = 左外边距 + 32px 图标 + 8px 间隔 + 195px 可读内容（阈值用，实际文本可继续压缩）。
  按钮 sizeHint 由字体度量实时计算；行在 `resizeEvent`、`showEvent`、字体/样式/DPI 变更事件
  都会重算，而不是只在创建时判断。
- “更多”菜单不是静态装饰：`more_button.menu()` 为 `QMenu`，`menu.actions()` 顺序固定为
  `打开所在文件夹`、`打开文件`、`删除`；文字、`QIcon`、快捷键、启用状态与原按钮同步
  （按钮 `EnabledChange` 事件也会同步），触发菜单动作调用原按钮的 `click()`。
  测试与 offscreen 运行不调用 `QMenu.exec()` / `popup()`，只验证按钮可见性、`menu.actions()` 与宽度判定。
- 行高约 96px（最小 94），四行信息：中文主名称 + 标签 / 英文副名称 + 版本 / 可读文件 + 大小·修改 /
  模组 ID·语言·键数·状态；超长文本始终单行省略，不因换行遮挡按钮或改变行高。
- 已验证尺寸：980×720 普通窗口悬停为 wide（完整四按钮）；1240×1080 最大化悬停为 wide；
  860×620 窄窗口为 compact（信息 + 更多），左右两栏均不互相裁切；滚动条出现时行宽/阈值会按实际
  viewport 重算。列表右内边距 8px，纵向滚动条不覆盖操作按钮。
- 交互保持：悬停/离开显示隐藏、选中 `activeRow` 高亮、信息按钮常显、删除仍走原确认文本
  `删除的是翻译结果文件，不会删除原始模组。`、禁用按钮状态同步到“更多”菜单。
- 布局相关测试：`test_gui.py` 中 `test_responsive_row_wide_hover_shows_all_actions_without_clipping`、
  `test_responsive_row_narrow_860_uses_more_menu_and_keeps_info_clickable`、
  `test_responsive_threshold_recomputes_and_has_only_two_states`、
  `test_more_menu_actions_match_icons_shortcuts_enabled_and_callback`、
  `test_long_text_and_scrollbar_do_not_overlap_action_area`。

### v3 重点二：PCL 中文文件名（`filename_hint`）

`extract_filename_hints` / `extract_filename_name_hint` / `extract_filename_name_candidate`
（`gui/display_names.py`）：

- 支持半角 `[中文名]` 与全角 `【中文名】`；按从左到右扫描方括号组，**第一个通过校验**的作为
  `filename_name_candidate`，`filename_name_raw` 保留实际匹配的方括号原文（例如 `[ 矿工乐事 ]`）。
  多个方括号时无效标签自动跳过：`[汉化] [矿工乐事] miners_delight.jar` → `矿工乐事`。
- 有效候选：清理首尾空格/换行/重复括号/多余符号后长度 1～40；至少一个 CJK 字符；不等于空、纯数字、
  版本号、英文或加载器；包含“汉化、测试、备份、旧版、新版、修复、临时、搬运、转载”等任务标签的
  候选直接无效；经由《版本/正式版/最新版/下载/资源/网盘/补丁/模组/加载器》等噪声词剔除后必须
  仍剩有效中文内容；**超过 40 个字符不截断，直接无效**。无效是所有方括号都无效 → 候选与 raw 为 null。
- `filename_hint` 默认生效，不需要先确认：只要没有更高优先级来源，主名称自动显示中文候选；
  `filename_name_confirmed` 只记录是否显式确认，不决定候选是否生效。
- 固定来源优先级（按列表位置，不比较置信度数值）：
  1. `user_override`（1.0）
  2. `local_metadata`（1.0）
  3. `modrinth`（0.95）
  4. `extracted_from_lang`（0.8）
  5. `filename_hint`（0.55）
  6. `fallback_english`（null）
- 列表主行显示中文候选（如“矿工乐事”），副行显示英文名 + 版本（如 `Miner's Delight · v1.4.5`）；
  若 JAR 元数据没有正式英文名，可用文件名英文候选（如 `miners delight（文件名候选）`），
  并设 `english_name_source=filename_candidate` 明确标记，不伪装为 JAR 确认名称；
  无英文候选时显示 `（来自模组 ID）`。没有有效中文候选时保持英文兜底，不编造中文。
- 信息窗口显示：当前显示名、英文名称及来源、`display_name_source`、置信度、原始文件名、
  `filename_name_candidate`、`filename_name_raw`、`filename_name_confirmed`、
  “是否需要用户确认”、警告文本、modid 及 modid 来源、版本/语言/键数/状态/大小/时间/SHA 等。
- 未确认：`display_name_source=filename_hint`、`display_name_confidence=0.55`、
  `filename_name_confirmed=false`，仍显示中文；信息窗口显示 `是否需要用户确认：是` 与
  `文件名候选尚未由用户确认`。确认后来源仍为 `filename_hint`，置信度仍 0.55，`confirmed=true`；
  只确认名称不自动改可读文件（可读文件已使用该候选时无需改名）。
- 文件名变化：重新扫描发现候选变化时只更新 `filename_name_candidate` / `filename_name_raw` 并把
  `filename_name_confirmed` 重置为 false；`display_name` 保留旧值、来源仍为 `filename_hint`、置信度
  仍 0.55；信息窗口显示 `是否需要用户确认：是` 和
  `文件名候选已变化，当前显示的是旧候选，请重新确认。`。提供“使用新名称”按钮更新显示名并确认，
  或“保留旧名称”将其转为 `user_override`（1.0，`confirmed=false`），之后重扫不再覆盖。
- `user_override` 与 `filename_name_confirmed` 独立：手动修改（即使文字恰好等于候选）走
  `user_override`、confirmed=false 并保持；用户直接确认候选则 `filename_hint` + confirmed=true。
- `filename_hint` 只影响列表、信息窗口与可读 JSON 文件名；不改变真实 modid、阶段 2
  `translated/<modid>/<language>.json`、临时适配目录、ZIP 内 `assets/<modid>/lang/<lang>.json`、
  原始 JAR、翻译结果或打包核心。最终 modid 仍以 JAR 元数据、已有 manifest 或用户确认/修正为准。
- 列表渲染只读 manifest，不为了取中文名重复解压 JAR；扫描/翻译/打包时复用已解析元数据与缓存。
- 旧 manifest 兼容：`display_name_source` 的旧值 `mods.toml`、`fabric.mod.json`、`mcmod.info`、
  `MANIFEST.MF` 加载时规范化为 `local_metadata`，原始值写入 `display_name_source_raw`，不会被判非法、
  重置显示名或加载失败；新条目与原本就是 `local_metadata` 的条目该字段为 null。旧枚举原值仅作诊断保留。

### 可读 JSON 命名、当前文件字段与重命名/归档历史

- 首次导出若 `filename_hint` 是最高可用来源，直接使用中文名：`矿工乐事__zh_cn.json`；
  更高优先级本地中文名/Modrinth/译文提取仍优先。重名：先 `<显示名>__<lang>.json`，再
  `<显示名> (<modid>)__<lang>.json`，仍冲突追加 ` (2)`。消歧只影响可读文件名，不改 modid/内部/ZIP 路径。
- **旧英文可读文件不自动重命名/删除**：例如已有 `Miner's Delight__zh_cn.json`，之后扫描发现
  `filename_hint` 时，显示名可自动变成“矿工乐事”，但 `readable_file` 保持旧英文文件；信息窗口显示
  目标名并提供“使用新名称生成/重命名可读文件”“保留旧文件并另存新文件”。只有显式操作才改名/归档。
  同理导出/重译/刷新都不会因为显示名变化自动删除旧可读文件。
- 当前文件字段（新旧两组始终一致）：
  - `readable_file`：当前磁盘上的可读文件；
  - `readable_file_size` / `readable_file_sha256`：当前文件大小/SHA256（权威字段）；
  - `file_size` / `sha256`：兼容别名，只表示当前可读文件；旧 manifest 缺少新字段时由旧字段回退映射；
    新写入同时写两组且一致。不再用它们记录原始 JAR 或内部文件；若未来记录需独立字段
    （如 `source_mod_size`/`source_mod_sha256`、`internal_file_size`/`internal_file_sha256`）。
- 重命名（`set_display_name` / `use_filename_candidate` / `rename_readable_file`）：
  - 当前 `readable_file`、`readable_file_size`、`readable_file_sha256` 指向新文件；
  - 旧路径/大小/SHA 与时间写入 `previous_readable_file`、`previous_readable_file_size`、
    `previous_readable_file_sha256`、`readable_file_renamed_at`；多次重命名只保留最近一次；
  - 目标文件存在时**绝不静默覆盖**：`ReadableFileTargetExistsError` 提示选择“取消 / 自动追加序号 /
    手动指定新文件名”（GUI 注入 `rename_conflict_resolver` 或原生对话框）；`on_conflict` 支持
    `cancel` / `auto_suffix`；手动名仍冲突会再次拒绝。
- 归档（`archive_old=True` / “保留旧文件并另存新文件”）：旧文件留在磁盘，当前 `readable_file` 指向
  新文件，条目 `status` 保持 `completed`；写入 `archived_readable_file`、`archived_readable_file_size`、
  `archived_readable_file_sha256`、`archived_at`、`archived_reason`（仅
  `replaced_by_new_readable_file`）。多次归档只保留最近一次。
- `previous_*` 只由重命名更新；`archived_*` 只由归档更新，两者独立互不覆盖：
  先重命名再归档时 `previous_*` 保持第一次重命名前记录、`archived_*` 记录本次旧文件；
  先归档再重命名时 `archived_*` 保持归档记录、`previous_*` 记录重命名前文件。导出、生成新文件、
  删除、恢复、目录迁移都不修改它们。
- 归档删除检测：归档文件仍存在时绝不把它当 deleted；仅在①用户点“刷新列表”、②开始扫描/翻译/打包等
  任务、③信息窗口手动“标记为已删除”时检查（无后台轮询、无定时器）。文件不存在时只更新归档记录：
  `archived_readable_file_status=deleted`、`archived_readable_file_deleted_at`、
  `archived_readable_file_deletion_method`（`refresh` / `task_start` / `manual`）、
  `archived_readable_file_deleted_sha256`（记录归档哈希）；当前条目仍为 `completed`，当前可读文件与
  打包资格不受影响。手动“标记为已删除”是清单状态更新，不静默删除归档磁盘文件。
- 两段 history 字段与 `display_name`/`filename_name_*` 等完整列表见下节与
  `gui/translation_manifest.py` 的 `default_entry`。

### `_translation_manifest.json` 字段、兼容与恢复

- 根目录自包含清单：`manifest_version`、`generated_at`、`updated_at`、`translation_directory`、`entries`。
  条目字段包含：`file_id`、`mod_id`、`modid_source`、`display_name`、`english_name`、
  `english_name_source`、`display_name_source`、`display_name_source_raw`、`display_name_confidence`、
  `metadata_file`、`version`、`language`、`key_count`、`status`、`json_valid`、`readable_file`、
  `readable_file_size`、`readable_file_sha256`、`file_size`、`sha256`、`internal_file`、
  `internal_file_present`、`source_mod`、`source_mod_path`、`scan_report_path`、
  `translation_results_path`、`filename_name_candidate`、`filename_name_raw`、
  `filename_name_confirmed`、`previous_readable_file`/`_size`/`_sha256`、`readable_file_renamed_at`、
  `archived_readable_file`/`_size`/`_sha256`、`archived_at`、`archived_reason`、
  `archived_readable_file_status`/`_deleted_at`/`_deletion_method`/`_deleted_sha256`、`created_at`、
  `updated_at`、`deleted_at`、`error_message`、`tags` 等。
- 旧 manifest 缺少 filename / previous / archived 字段时默认 null/false 正常加载；旧来源别名规范化；
  `file_size`/`sha256` → `readable_file_size`/`readable_file_sha256` 回退；写入保持一致。
- 状态仍只允许 `completed` / `failed` / `deleted` / `mod_id_unconfirmed`；非删除 `deleted_at=null`；
  `deleted` 保留旧大小/SHA；`failed` 与 `mod_id_unconfirmed` 不可勾选打包；重新翻译成功可恢复同 `file_id`。
- 原子写：同目录临时文件 → JSON 可解析/结构校验 → `os.replace`；失败时旧清单不变、临时文件清理。
- 删除：`delete_readable_entry` 只删可读文件，写 `status=deleted`、`deleted_at`、旧大小/SHA；不删
  JAR、内部阶段 2 或归档/历史字段。删除后的可读文件重新翻译导出会恢复 completed。
- 旧目录恢复：无清单时从 `translated/<modid>/<lang>.json` 和根可读 JSON 重建；根-only 的 modid
  仅从 `translation_results` 的 key、原始扫描报告或严格键名前缀规则交叉确认，**绝不从中文文件名猜**；
  无法确认 → `mod_id_unconfirmed`（禁用打包）。读取旧目录写回清单/可读副本，阶段 2 文件不动。
- 迁移：只按当前清单目录解析可读/内部文件；`translation_directory` 与历史 `source_mod_path` 等保持
  原值、不校验可用性；信息窗口对失效路径提示“原始路径不可用”，打包仍可用当前目录的可读文件。
- `normalize_entry` 对来源/固定置信度/状态/归档原因做归一与校验；文件名变化后的
  `display_name=旧值、source=filename_hint、confidence=0.55、candidate=新值、confirmed=false`
  过渡状态是合法状态，不会被拒绝。

### 翻译列表、信息窗口与确认/重命名/归档操作

- 翻译列表区（在 ② 翻译内部、默认展开、标题 `翻译文件（N）`）：搜索（中文名/英文名/文件名/modid）、
  排序（名称/modid/状态/修改时间/键数）、降序、刷新、统计（共/成功/失败/未确认/已删除）；空态
  `暂无翻译文件` / 无结果 `没有匹配的翻译文件`。
- 每行四行布局：中文主名称 + 标签；英文副名 + 版本；可读文件名 + 大小/修改；modid + 语言 + 键数 +
  状态。悬停时按响应式规则显示全部按钮或“更多”菜单；信息按钮常显；选中 `activeRow` 高亮。
- 信息窗口新增操作（按状态显示）：
  - `确认使用该名称`（候选已生效但未确认）→ `confirm_filename_name(rename_readable=False)`；
  - `使用新名称生成/重命名可读文件` → `use_filename_candidate(...)`（`filename_hint`，confirmed=true，
    可读文件重命名并写 previous_*）；
  - `保留旧文件并另存新文件`（候选） → `use_filename_candidate(archive_old=True)`（archived_*，旧文件
    保留，previous_* 不动）；
  - `保留旧名称` → `keep_old_filename_display(...)`（转 `user_override`，不再被新候选覆盖）；
  - `保留旧文件并另存新文件…`（通用，输入新显示名）→ `set_display_name(..., archive_old=True)`；
  - `标记为已删除`（归档记录，见上）→ `mark_archived_readable_deleted(...)`。
  - 原有 `修改显示名…` / `手动修正模组 ID…` 保留；手动显示名走 `user_override`、`confirmed=false`，
    冲突时走同一“取消/自动追加序号/手动新文件名”处理。
- 重命名/归档失败、冲突取消、目标仍存在都不覆盖不丢原文件；日志记录操作结果；操作后刷新清单、
  翻译列表、勾选列表与输出摘要。

### 自动翻译、勾选打包与报告（沿用 v2）

- `开始翻译` 自动 `scan → translate`，之后由 `export_translation_manifest` 生成可读 JSON 与清单；
  任务开始时**不**先建空清单；阶段 2 结构不变；失败/部分失败可导出 failed；重试成功恢复可打包；
  API Key 缺失快速失败并提示（`gui/runner.py` 用立即关闭的 stdin 管道，避免 Windows 下
  `DEVNULL` 被 `getpass` 误判为交互终端而永久阻塞）。
- 勾选表显示全部条目（含禁用原因），只有 completed、有效 modid/language、JSON 有效、可读存在、
  键数一致且无未解决冲突的条目可勾选；`全选` 只选可打包项，`全不选`/`反选` 同步；`已选 N 个` 动态。
  无选择提示 `请先勾选至少一个翻译文件。`
- `build_selection_adapter` 只把勾选可读 JSON 复制到临时
  `mc-lang-packer-pack-*/translated/<modid>/<lang>.json`；原可读、阶段 2、原始 JAR/ZIP 不变；
  临时目录成功/失败/取消清理。调用链不变：
  `MainWindow._start_pack_with_context` → `build_selection_adapter` → `build_cli_arguments("pack", …)`
  → `main.py pack` → `src.resource_pack_builder.run_pack_command`
  → `_build_plan`/`_execute_plan`/`pack_mcmeta_bytes`/`_build_zip_file`/`validate_zip_archive`
  → 核心报告 → `build_pack_report` 增补并原子写回。
- 冲突默认 `block`（精确消息 `多个翻译文件对应同一个模组 ID，最终语言文件路径冲突。`）；
  高级可选 `keep_first`/`keep_last`，记录 `dropped_conflict_file_ids`；手动修正 modid 可解决。
- 资源包名称默认 `mc-lang-pack`，空/空格回退；名称原文写 `pack.mcmeta.description`；ZIP 文件名独立
  清理非法字符/长度/设备名；UI 无独立 ZIP 名或 `pack_format` 输入。MC 版本由打包高级设置填写并
  `map_mc_version_to_pack_format` 自动映射（1.20.1→15）；空/未知不猜。
- 报告保留核心字段并增补资源包/选择/冲突/占位符与键检查/保真快照/ZIP 验证；`source_files_preserved`
  记录可读文件打包前后大小/SHA/mtime；成功失败取消路径与报告开关见 v2 报告与
  player-gui-v3-final-report.md（本地文档暂未公开）。

### 测试、真实冒烟、截图与构建（v3）

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'; $env:QT_QPA_PLATFORM='offscreen'
py -m pytest tests/ -q -p no:cacheprovider
py -m PyInstaller --noconfirm --clean mc-lang-packer.spec
py -m PyInstaller --noconfirm --clean --windowed --name mc-lang-packer-gui `
  --collect-submodules src --collect-submodules gui main_gui.py
Copy-Item dist\mc-lang-packer.exe dist\mc-lang-packer-gui\mc-lang-packer.exe -Force
```

- v3 全量：**518 passed in 66.86s**。分项：原有非 GUI 375 + `test_modid_local.py` 14 +
  `test_modrinth_resolver.py` 19 + `test_translation_manifest.py` 62 + `test_pack_adapter.py` 7 +
  `test_gui.py` 41 = 518。`test_translation_manifest.py` 新增 PCL 提取/长度/标签、优先级、过渡状态、
  确认/保留旧名、旧英文可读保留、冲突/序号/手动名、重命名/归档字段独立、两次重命名、归档删除检测
  （refresh/task_start/manual）、旧别名/旧字段映射、两次归档与顺序对称、user_override 迁移/删除/重译
  持久性等；`test_gui.py` 新增响应式行（1240/980/860、超长文本、滚动条、菜单动作/图标/快捷键/禁用、
  阈值重算、无部分收起）、filename_hint 列表/信息弹窗/确认/变化/使用新名称/保留旧名、旧英文可读
  冲突选择、归档删除、filename_hint 打包命名空间等。
- 真实 JAR 冒烟（v3，player-gui-v3-smoke-evidence.json（本地文档暂未公开））：只读复制桌面
  `[矿工乐事] miners_delight-1.20.1-1.4.5-backport.jar` → 拖入 → 自动翻译 99 键 →
  清单自动 `display_name=矿工乐事`、`display_name_source=filename_hint`、`confidence=0.55`、
  `filename_name_confirmed=false`、`readable_file=矿工乐事__zh_cn.json`、英文 `Miner's Delight` →
  信息窗口 `是否需要用户确认：是` + `文件名候选尚未由用户确认` → 确认后仍为 `filename_hint`/0.55 且
  `confirmed=true`、不改名 → 勾选 → 打包“矿工乐事 汉化包” → ZIP 仅 `pack.mcmeta` +
  `assets/miners_delight/lang/zh_cn.json`（99 键，`pack_format=15`，description 原文）→ 解压核验。
  随后将真实 JAR 改名为 `[新名称] …` 重新扫描/翻译：显示名保留“矿工乐事”、候选更新为“新名称”、
  raw `[新名称]`、confirmed 重置 false、来源/置信度仍 filename_hint/0.55、可读文件未改名；信息窗口
  出现 `文件名候选已变化…` 并显示“使用新名称 / 保留旧名称 / 归档”按钮；选择“保留旧名称”后转为
  `user_override`/1.0；再改名为 `[第三名称] …` 重扫，显示名仍为“矿工乐事”、来源 user_override、
  候选“第三名称”、不需确认。99 键源/结果/阶段 2/可读/ZIP 一致；占位符/颜色码 0 不一致；
  hot_cocoa 额外键文本结论 `not_found`；可读与阶段 2 大小/SHA/mtime 未变；原始 JAR 与桌面源 SHA
  `a335a6d6…f0ae3` 未变；适配目录已删。
- v3 截图（真实/模拟 GUI 流程，900×/1240× offscreen 抓取）：
  - player-gui-v3-normal-idle.png（本地文档暂未公开）：980×720 普通窗口非悬停（仅“信息”按钮；三条中文候选行）；
  - player-gui-v3-normal-hover.png（本地文档暂未公开）：980×720 普通窗口悬停（完整四按钮，无裁切）；
  - player-gui-v3-max-hover.png（本地文档暂未公开）：1240×1080 最大化悬停（完整四按钮）；
  - player-gui-v3-narrow-more.png（本地文档暂未公开）：860×620 窄窗口超长名称，悬停显示
    `信息 | 更多`，并合成展示真实 `QMenu` 的三个次要动作（打开所在文件夹/打开文件/删除）。
- v3 构建（2026-12-21）：`dist/mc-lang-packer.exe` 14,309,252 字节，SHA-256
  `0b3e0a8a638f8cd6a01936a27088523d9f1f21f318b0d0335dbfa78f7674b62d`；
  `dist/mc-lang-packer-gui/mc-lang-packer-gui.exe` 6,329,305 字节，SHA-256
  `2f4a5a979a2b6d82a99f636d2c8e86e58bb93e0022fe25d61398a2649899a4af`；
  onedir 210 文件 / 120,557,805 字节（含捆绑 CLI，哈希与顶层 CLI 一致）。
- 冻结验证：CLI `pack --help`/`scan --help` 含新参数，真实扫描与自定义包名 ZIP（`冻结V3 测试包 v1.zip`）
  通过；冻结 GUI UIA 启动标题/三步区/按钮/状态/错误/日志、`1470×1080 @150% DPI` 与正常退出码 0 通过。
  分发目录 210 个文件扫描：无 `.env`/配置/缓存/日志/截图/用户数据文件，无可识别真实 API Key 模式。

### 已知限制（v3）

- 一次打包仍要求所选条目使用同一目标语言；混合语言会明确提示分批，不误标语言。
- 分类标签暂无可靠数据源，未识别显示“标签：未分类”，不编造分类。
- 仅自动处理 JSON 草稿；旧 `.lang` 核心能力保持但不新建可读 JSON。GUI 不提供 `pack_format` 手动覆盖。
- `filename_hint` 只做文件名提取；不爬 MC 百科、不读取 PCL 本地映射、不做在线名称查询或
  `community_mapping`，不从 modid/英文名/语言键猜中文，不自动翻译英文名称。
- 归档删除检测只在刷新/任务开始/手动标记时进行，不后台轮询；手动“标记为已删除”只更新清单记录，
  不会自动删除磁盘上的归档旧文件。
- 候选 modid 对话框点击流仍由底层 33 项本地/Modrinth 测试覆盖，重写后的 GUI 测试未单列该对话框流程。
- 取消只保证停止后续阶段并清理临时输入/适配器，无法回滚外部程序正在写的目标文件；错误区明确提示，
  不显示成功。
