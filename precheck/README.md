# precheck — 提交前检查工具包

用机器结果代替智能体自述的提交前检查工具包，专为离线内网环境设计：
Python 侧仅使用标准库（不装任何第三方 pip 包），对被检查的文件严格只读；
其中 `relay pack` / `relay unpack` 的脱敏扫描额外依赖离线带入的固定版本 `gitleaks v8.30.1` 单文件可执行程序（MIT 协议，需核对 SHA-256，找不到或版本不符时直接拒绝放行）。

| 子命令 | 解决的问题 |
| --- | --- |
| `snapshot` / `verify` | 已批准的文档在批准后被改动，靠指纹清单复核并细分差异 |
| `junit-tally` | 报告里写的测试用例数和实际对不上，按 JUnit XML 机器对账 |
| `diffstat` | 一轮改动到底改了多少，说不清时用 git 只读命令统计 |

## 安装

把整个 `precheck/` 目录复制到任意位置即可，没有别的依赖。
需要 Python 3.8 或以上。

两种运行方式等价（在 `precheck/` 的上一层目录执行第一种，
在 `precheck/` 目录内执行第二种）：

```bat
python -m precheck --help
python precheck.py --help
```

每个子命令都支持 `--json` 输出给其他脚本用，`--encoding` 指定输出
编码（默认 `utf-8`，Windows 控制台下也不会因编码报错）。

## 子命令 1：snapshot / verify（文件指纹）

`snapshot` 对给定的一组文件、目录或通配模式计算 sha256，写出一份
JSON 清单，含相对路径、大小、sha256、行尾类型统计（CRLF/LF/CR
各多少）、是否有 BOM、逐行 sha256、记录时间，可用 `--label` 加说明。
支持 `--exclude` 排除（可多次使用）。

`--strip-fenced NAME`（可多次使用）声明「审批块」：文档里 info
字符串等于 NAME 的围栏代码块（如 ` ```stage-approvals `）每次提交
都会被改写，清单会同时记录整文件 sha256 和剥离这些块之后的
「正文」sha256，以及剥离了几个块、各块起止行号。规则写进清单，
`verify` 自动执行，不用再传参。正文的定义是去掉命中块（从开头
围栏行到结束围栏行，含这两行）后剩下的字节，其余字节原样保留，
不做行尾归一化、不去 BOM。待剥离块没有闭合时，snapshot 和
verify 都报错退出 2 并指出起始行号。

`verify` 拿清单复核当前文件，逐个报告：一致 / 内容变了 / 缺失 /
多出。对「内容变了」再细分并明确提示：只差行尾（CRLF/LF）、
只差 BOM、只差文件末尾空行或空白、仅行尾与 BOM 等的组合差异、
其他实质变化；实质变化给出首个差异所在的行号（只报行号，
不输出文件内容）。清单带正文指纹时，整文件变了但正文一致的
文件单独归类为「只差审批块」：不算检查不通过（退出码仍为 0），
但会在输出里明确列出；正文变了仍按上面的细分分类，行号按
原文件计（审批块占的行也算）。

例子：

```bat
rem 例 1：给批准版文档目录生成清单
python -m precheck snapshot docs -o approved.json --label "v1 批准版"

rem 例 2：复核当前文件是否和批准版一致
python -m precheck verify approved.json

rem 例 3：用通配只收 md 文件并排除草稿目录，结果给脚本用
python -m precheck snapshot "docs\*.md" --exclude drafts/ -o snap.json --json

rem 例 4：文档末尾有每次提交都会改写的审批块，剥离后再比对正文
python -m precheck snapshot docs -o approved.json --strip-fenced stage-approvals
```

清单里记录的是快照时各来源目录的绝对路径；整棵目录搬走后，
用 `verify 清单 --base 新目录` 可按相对路径在新位置复核
（多出检查只对目录型来源生效）。

## 子命令 2：junit-tally（用例对账）

输入一个或多个 JUnit XML 报告文件或目录（目录递归找 `*.xml`），
支持 `testsuite` 与 `testsuites` 两种根元素（含嵌套）。按文件、
按测试类汇总 tests / failures / errors / skipped 以及总计。

- 同名测试类出现在不同模块（不同报告文件）时分别计数并提示；
- 同一个报告被重复传入（同文件两次、复制件、目录与文件重叠）
  按内容去重并提示；
- testsuite 上的 tests / failures / errors / skipped 属性与实际
  testcase 统计对不上时给警告（不改退出码）；
- 出现 flakyFailure / flakyError / rerunFailure / rerunError 的
  用例单独计数，并警告这些用例是「重跑后才通过」；
- 空目录或合计零用例时明确报「零用例」，退出码 1，不能当通过；
- `--expect-tests N`、`--expect-failures N`、`--expect-errors N`、
  `--expect-skipped N` 与声称值比对，不一致退出 1 并指出差多少；
- XML 损坏或根元素不是 JUnit 报告时报错退出 2，不打印堆栈。

例子：

```bat
rem 例 1：统计一个 surefire 报告目录
python -m precheck junit-tally target\surefire-reports

rem 例 2：和报告里声称的用例数对账
python -m precheck junit-tally reports-a reports-b --expect-tests 120 --expect-failures 0

rem 例 3：多个报告文件，结果输出 JSON
python -m precheck junit-tally TEST-a.xml TEST-b.xml --json
```

## 子命令 3：diffstat（改动量）

输入一个或多个 git 工作区路径，输出固定格式表格和 JSON：每个仓库的
已修改、已新增、已删除、未跟踪文件清单，以及受跟踪文件相对基线
（`--base`，默认 `HEAD`）的增删行数；未跟踪文件单独统计行数，
二进制未跟踪文件只标明是二进制、不数行数。只差行尾（CRLF/LF）
的已修改文件会标注「只差行尾」。可用 `--include` / `--exclude`
过滤（可多次使用）。

只调用 git 的只读命令（`status`、`diff --numstat`），绝不执行
任何会改动仓库的命令；所有 git 调用都带 `GIT_OPTIONAL_LOCKS=0`，
避免 status 刷新索引时写 `.git/index`。非 git 目录报错退出 2。
`--base` 必须是单个版本引用（如提交、标签、分支名），不能以
`-` 开头（以 `-` 开头会直接报错退出 2，防止被 git 当成选项
解析）；调用 diff 时还会给基线拼上 `^{tree}` 后缀，双重保证
基线不会被当成选项。

`--declared FILE` 做声明清单对账：FILE 是 UTF-8 文本，每行一个
相对仓库根目录的路径，支持 fnmatch 风格通配（`*` 不跨目录、
`**` 跨目录），`#` 开头为注释，空行忽略，路径分隔符 `/` 和
`\` 都接受。实际改动（先经过 `--include` / `--exclude` 过滤）
里，已修改、已新增、已删除、重命名（新旧路径任一命中即算已
声明）、未跟踪文件凡不在声明里的，列为「未声明改动」，退出 1；
声明了但实际没改的列为「声明未改动」，只提示，不影响退出码。
`--json` 输出里包含这两张清单。声明文件不存在或读不了时
退出 2。

`--java-classes` 把改动和未跟踪文件里路径含 `src/main/java/`
片段的 `.java` 路径转成全限定类名，逗号分隔输出一行，方便直接
填进 PIT 的 `-DtargetClasses`。片段可位于路径任意位置：仓库根
目录下（`src/main/java/...`）或任意模块目录下
（`<模块>/src/main/java/...`，模块可多层），多模块工程同样适用；
同一路径出现多次片段时以最后一次为准；`src/test/java/` 不算。
汇总行之后还会按模块逐行再输出一遍（根目录文件的模块记为 `.`），
格式如 `模块 mod-a：com.a.A,com.a.B`；`--json` 里除原有的
`java_classes` 汇总清单外，另有 `java_classes_by_module` 按模块
分组。已删除的 `.java` 文件不输出。

例子：

```bat
rem 例 1：看当前工作区改了多少
python -m precheck diffstat .

rem 例 2：相对某个提交统计，并排除构建产物
python -m precheck diffstat . --base v1.0-tag --exclude target/

rem 例 3：一次统计两个仓库，输出 JSON
python -m precheck diffstat repo-a repo-b --json

rem 例 4：和本轮开工时登记的声明清单对账
python -m precheck diffstat . --declared declared.txt --exclude target/

rem 例 5：输出本轮改动涉及的 Java 类（给 PIT 用）
python -m precheck diffstat . --java-classes
```

## 退出码

| 退出码 | 含义 |
| --- | --- |
| 0 | 正常：verify 全部一致（「只差审批块」也算通过）/ junit-tally 对账通过 / diffstat 统计完成且无未声明改动 |
| 1 | 检查不通过：verify 有变了/缺失/多出；junit-tally 对不上声称值或零用例；diffstat 有未声明改动 |
| 2 | 参数错误、路径不存在、读文件或清单/XML 解析失败、非 git 目录、声明文件不存在、审批块未闭合、基线以 `-` 开头等预期内错误（不打印堆栈） |

## 测试

共 87 个 unittest 用例，覆盖：只改行尾、只多末尾空行、BOM 增删、
中文路径与空格路径、GBK 字节文件名、二进制文件、同名测试类、
重复报告去重、空报告目录、testsuites 嵌套、损坏 XML、非 git
目录、未跟踪二进制文件等场景，以及本次返工新增的：`--base`
参数注入被拒且不写出任何文件、审批块只改/正文同改/两个审批块/
未闭合/CRLF/其他语言围栏块/整块删除、声明清单对账（未声明的
已修改与未跟踪文件、通配、重命名、反斜杠路径、声明文件缺失）、
testsuite 属性对不上警告、flaky 用例计数、只差行尾标注、
`--java-classes` 转换（含多模块路径：根模块、一层与两层模块、
按模块分组输出、已删除类不输出）。在仓库根目录执行一条命令跑完：

```bat
python -m unittest discover -s precheck/tests -v
```

（diffstat 的用例需要本机有 git，没有 git 时自动跳过那部分。）

## 已知限制

- 清单按「来源目录的绝对路径 + 相对路径」定位文件；整树搬移后
  需用 `verify --base` 复核，且 `--base` 模式下多出检查只覆盖
  目录型来源，文件/通配型来源不做多出断言。
- 清单内含逐行 sha256，行数很多的大文件会让清单体积明显变大；
  本工具面向文档与源码级文件，不适合给大型二进制产物建清单。
- junit-tally 以 testsuite 的 name 作为测试类名；同一报告文件内
  同名 testsuite 会合并计数。没有 testcase 子元素的报告退回用
  testsuite 属性上的计数，属性缺失按 0 计。
- diffstat 的「已新增」指已暂存的新文件；未暂存的新文件算未跟踪。
  重命名按「已修改」计并标注原路径。未跟踪文件行数按本工具读取
  文件内容统计，二进制判定为前 8192 字节含 NUL 字节。
- diffstat 的 `--base` 只接受单个版本引用，不支持 `A..B` 这类
  范围写法（内部会给基线拼 `^{tree}` 后缀）。「只差行尾」标注
  依赖 `git diff --ignore-cr-at-eol`，极旧的 git 不支持该选项
  时自动跳过标注，其余统计不受影响。
- 正文指纹只处理反引号围栏块（` ``` `），不处理 `~~~` 围栏；
  info 字符串须与 `--strip-fenced` 给的名字完全相等才剥离。
  声明清单里无通配符的条目按「精确路径或目录前缀」命中：
  写一个目录名即声明其下全部文件。
- 文件名为非法 UTF-8 字节序列（如 POSIX 上的 GBK 字节文件名）时，
  清单可正常生成与读回，但终端与 `--json` 输出中的该文件名可能
  显示为替换字符。
- 本工具语法按 Python 3.8 兼容编写，已在 CI 中同时覆盖 Linux（Python 3.12 / 3.14）与 Windows（`windows-latest` + Python 3.12）双平台自动化测试。


## 新增子命令（LOOP-A 工具大包）

以下子命令 Python 侧仅使用标准库（`relay pack`/`unpack` 需配合离线带入的固定版本 `gitleaks v8.30.1` 单文件）、对被检文件只读，支持 `--json`、`--encoding`，退出码沿用 `0` 通过 / `1` 检查不通过 / `2` 参数或读取错误。

### gate-lint（规格工作流门禁预演）
```bat
python -m precheck gate-lint specs/demo --stage analyze
python -m precheck gate-lint specs/demo --stage delivery --stage-map custom_map.json
```
- 默认四阶段：`analyze` / `design` / `build` / `delivery`；可通过 `--stage-map` 指定自定义阶段别名与规则映射。
- 必须显式传 `--stage` 或 `--rules`，无参调用直接退出 2。

### approve-record / approve-verify（批准作废与台账防篡改）
```bat
python -m precheck approve-record approvals.json --doc req.md --approval-id D-101 --approver 技术负责人 --code-commit <SHA> --spec-commit <SHA>
python -m precheck approve-verify approvals.json --base specs/demo --code-commit <SHA> --spec-commit <SHA>
```
- 正文哈希严格采用两步规范化：去 UTF-8 BOM、统一 CRLF → LF（剥离审批块后计算）；空格、标点等任何实质改动或文件改名/移动均报“批准已作废”。
- 审批块交叉核对：在保持正文哈希剥离审批块的同时，台账还会单独记录文档审批块（`stage-approvals`）经去 BOM 与 CRLF → LF 规范化后的 `approval_block_sha256` 并封入台账防篡改哈希 `ledger_sha256`；私自修改、删除或从无到有新增审批块（无论改范围、批准人、日期还是批准号）均报“批准已作废（审批块被改）”，仅 BOM/CRLF 变化仍通过。
- 修改台账中的批准号、批准人、日期或哈希字段会报“台账被改”。**安全边界说明**：`ledger_sha256` 密封为无私钥摘要，**防误改不防恶意篡改**；真正防恶意修改需将台账纳入独立受控仓或只读归档。
- 提交号强绑定：`approve-verify` 必须提供 `--code-commit`/`--code-repo` 与 `--spec-commit`/`--spec-repo`，缺省或格式非法（须 7–40 位十六进制，前缀匹配较短方至少 7 位）均非零退出并报“未核对提交绑定”。

### relay pack / relay unpack（一键往返、脱敏检查与一屏决策卡）
```bat
python -m precheck relay pack outbox -o bundle.zip --card-out decision-card.md
python -m precheck relay unpack bundle.zip -o inbox
```
- 打包前按 `precheck/rules/default_redline_rules.json`（可用 `--rules` 替换）扫描 IP、主机名、URL、账号、密码/凭证键名（支持 `.` / `_` / `-` / 驼峰拆词）、无分隔符自由文本口令与前缀令牌、中文直连 URL/IP/主机名、真实姓名、验证码密钥、源码块及未替换为 `<HOME>` 的用户路径；命中即拒绝打包并报 `file:line`。
- 多通道还原：除 NFKC 全角转半角、相邻行拼接、URL 百分号解码、`\uXXXX` 转义还原外，还会去除零宽字符（`U+200B`/`U+200C`/`U+200D`/`U+2060`/`U+FEFF`）、还原 HTML 实体（`&#x..;` / `&#..;` / `&amp;` 等）、还原 JSON 转义斜杠 `\/`，并解码标准与 URL-safe（含 `-`/`_`、无 `=` 补位、嵌在引号或更长字符串内）的 Base64 片段。**Base64 最小解码长度阈值**：编码串长度 `>= 12` 字符且解码后字节长度 `>= 8` 字节（兼顾短令牌检出与常规英文/中文文本零误报）。

### whitelist-check / receipt-check / skill-backup / skill-restore
```bat
python -m precheck whitelist-check . --declared declared.txt --config precheck/rules/default_whitelist_config.json
python -m precheck receipt-check receipt.json --test-plan test.md --code-commit <SHA>
python -m precheck skill-backup my-skill -o backup.zip --manifest backup.json
python -m precheck skill-restore backup.zip --manifest backup.json --target restored-skill
```
- **注意（whitelist-check）**：默认 `--max-files`（3）与 `--max-lines`（30）仅为占位值，**阈值待定**，实际使用时可通过 `--config` 配置文件覆盖。

### redline-guard 与 test-static-check（全局钩子与测试静态检查）
```bat
python -m precheck redline-guard --config precheck/hooks/hooks.yaml --audit-log audit.jsonl --tool run_command --command "git status"
python -m precheck test-static-check src/test
```
- `precheck/hooks/hooks.yaml` 提供全局 `before_tool_call` 阻塞钩子示例，不占用也不修改 git 全局 `core.hooksPath`，无需管理员权限；带 `path` 参数的工具默认按写操作受控（仅显式只读工具家族豁免），路径比对忽略大小写并剥离末尾点/空格与 NTFS ADS 流后缀（`::$DATA`），同时覆盖 `sed -i`/`perl -pi`/`python` 写文件/`truncate`/`dd of=`/`install`/`rsync`/`ln`/`chmod`/`curl -o`/`wget -O`/PowerShell `WriteAllText`、`cd` 相对路径及 `time`/`nohup`/`timeout`/`nice`/`command`/`xargs`/`exec`/子 shell 包装。
- **诚实安全边界（必读）**：`redline-guard` 是**尽力拦截，不是完备防线**；真正把门关死必须在操作系统/环境层做到：**把已批准文件设为只读，并确保推送凭据不进入 AI 执行环境**。
- **事件 JSON 约定（fail-closed）**：`redline-guard --event <file.json>` 必须传入 JSON 对象；工具名支持顶层 `tool` / `tool_name` / `name`；参数可位于顶层或嵌套在 `tool_input` / `input` / `args` / `arguments`（支持 JSON 字符串）/ `params` / `parameters` 中；命令字段支持 `command` / `cmd` / `commandLine` / `command_line` / `shell_command`（字符串或非空字符串列表，列表会自动拼成命令行）；路径字段支持 `path` / `target_path` / `targetPath` / `file_path` / `filePath` / `file` / `filename` / `dest` / `destination` / `src` / `source` 及列表字段 `paths` / `files` / `targets` / `file_paths` / `filePaths`；动作字段支持 `action` / `mode` / `operation`（只读工具带 `write`/`edit`/`delete` 等写动作仍按写受控）。若事件不是对象、缺少工具名、Shell 工具拿不到有效字符串命令、或写类/未知工具拿不到目标路径，一律 `BLOCK`（`rule_id: UNRECOGNIZED_EVENT`）。
- **钩子调用方约束**：集成 `redline-guard` 时，**任何非零退出码（包括配置文件读取或解析失败返回的退出码 `2`）都必须按 `BLOCK` 处理**，绝不可将退出码 `2` 当作放行。
- `allowed_temp_dir`（配置项或 `--allowed-temp-dir` 参数）：指定相对于工作区根的临时目录，目录内创建/写入临时文件自动放行（不受 `UNDECLARED_FILE_WRITE` 拦截），但通过 `..` 或符号链接逃出该临时目录时仍按 `WORKSPACE_ESCAPE` 拦截。
- `test-static-check` 除 `Runtime.exec`、`ProcessBuilder`、`Socket`/`ServerSocket`/`HttpClient`、越界写文件外，同样检出 Java 8 的 `new URL(...).openStream()` / `.openConnection()` 及 `HttpURLConnection` / `URLConnection`。

### gitleaks 脱敏引擎与固定版本校验（cnk2x7c6）
- 引擎：`gitleaks v8.30.1`（MIT，官方 release 单文件，不使用 GitHub Action）：
  - Linux x64（`gitleaks_8.30.1_linux_x64.tar.gz`）SHA-256：`551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb`
  - Windows x64（`gitleaks_8.30.1_windows_x64.zip`）SHA-256：`d29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e`
- 规则配置：`precheck/rules/gitleaks-extra.toml`（`[extend] useDefault = true`），补充工号/账号、中文角色+人名、英文大小写混写人名、`captchaKey`、内网主机名/IP/URL（含中文直连）、任意位置大小写无关键值口令与占位符 `allowlist`。
- 薄前置还原层：`precheck/gitleaks_engine.py` 先还原零宽字符、全角 NFKC、HTML 实体、`\uXXXX`、JSON `\/` 与 `\"`、CSV `""`、URL `%XX` 及跨两行拼接，再交 `gitleaks stdin --max-decode-depth 5` 扫描并将命中行号映射回原 `file:line`。
- 保底策略（fail-closed）：`relay pack` / `relay unpack` 每次调用都会校验 `gitleaks version == 8.30.1` 并强制传入 `--ignore-gitleaks-allow`（禁用行内 `gitleaks:allow` 绕过）；显式传入 `--gitleaks-bin` 无效时直接报错绝不回退默认路径；仅接受退出码 `0` + 空列表 `[]` 或退出码 `1` + 非空列表，其余一律报错拒绝；打包前强断言待打包文件与已扫描文件集合一致（按 BOM 识别 UTF-16LE/BE/UTF-8-SIG，否则 UTF-8 失败回退 GBK，仅放行显式后缀白名单里的真二进制，其余含 NUL 文件一律拒绝）；自写 `sanitize.py` 保留为第二道防线，两边任一命中即拦。
- 离线带入与 SHA-256 核对示例：
  - Linux：`sha256sum gitleaks_8.30.1_linux_x64.tar.gz` 核对 `551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb` 后解压到 `~/.local/bin/gitleaks`（或通过 `--gitleaks-bin` 指定）。
  - Windows：`Get-FileHash -Algorithm SHA256 gitleaks_8.30.1_windows_x64.zip` 核对 `d29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e` 后解压 `gitleaks.exe` 加入 `PATH`（或通过 `--gitleaks-bin` 指定）。
- `test-static-check` 已覆盖 Java 8 `InetAddress.getByName` / `getAllByName` / `getByAddress` / `getLocalHost` / `isReachable` 等 DNS 解析网络访问。
