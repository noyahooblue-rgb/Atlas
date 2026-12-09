# 实验跑台（`experiments/harness`）Windows + PowerShell 5.1 用法指南

纯 Python 标准库实现（兼容 Python 3.12 / 3.14，无第三方依赖），支持 **华为云 ModelArts MaaS（默认）** 与 **DeepSeek 官方 API** 双格式调用、精确 `Decimal` 记账、三级预算熔断、动态输出令牌封顶、跨进程文件锁、崩溃隔离修复与脱敏原始日志。

## 1. 环境准备（Windows PowerShell 5.1）

密钥**只从环境变量 `DEEPSEEK_API_KEY` 读取**，绝不写入配置文件、命令行参数、日志或仓库：

```powershell
# 1) 在仓库根目录设置会话级环境变量（关闭窗口即失效）
$env:DEEPSEEK_API_KEY = "<你的 API 密钥>"

# 2) 可选：切到 DeepSeek 官方（默认已是 huawei_maas）
# $env:DEEPSEEK_PROVIDER = "deepseek"
# $env:DEEPSEEK_BASE_URL = "https://api.deepseek.com"
# $env:DEEPSEEK_MODEL    = "deepseek-flash"
```

配置优先级（从高到低）：`命令行参数 > 配置文件 > 环境变量 > 内置默认值`。

- **输出封顶参数自动选择与覆盖（`--max-tokens-param` / `DEEPSEEK_MAX_TOKENS_PARAM`）**：
  - `provider="deepseek"` 或 `base_url` 主机为 `api.deepseek.com` 时，默认发送 `max_tokens`；
  - `provider="huawei_maas"` 等默认发送 `max_completion_tokens`；
  - 可通过 `--max-tokens-param max_tokens|max_completion_tokens` 或环境变量 `DEEPSEEK_MAX_TOKENS_PARAM` 显式覆盖，两个字段绝不同时发送。
- **主机白名单与 URL 校验（`--allow-insecure-local` / `--allow-custom-host`）**：
  - 默认白名单仅包含 `api.modelarts-maas.com` 与 `api.deepseek.com`，且**无条件拒绝含嵌入式凭据（`user:pass@host`）或非法端口（如 `:abc`、`:0`）的 URL**；
  - **边界说明**：HTTPS 主机白名单用于**防止配置误配**（例如手误把请求发到错误域名），**不用于防御有意绕过**——持有环境变量或配置文件权限的操作者可通过 `--allow-custom-host` / `DEEPSEEK_ALLOW_CUSTOM_HOST=true` 显式放行自定义 HTTPS 网关；
  - 访问本地假服务器（`http://127.0.0.1` / `http://localhost`）需显式传 `--allow-insecure-local`。
- **HTTP 3xx 重定向阻断策略**：
  - 所有请求（含 `chat/completions` 与 `/user/balance`）均禁止自动跟随 HTTP 3xx 重定向，防止 `Authorization` 头泄露；触发 3xx 时忽略响应体中任何 `usage`，一律按预扣金额保守结算。

## 2. 常用命令

```powershell
# A. 批前检查（只读，不修改账本文件；华为 MaaS 提醒去费用中心核对，DeepSeek 查 /user/balance）
python -m experiments.harness balance `
  --config experiments\harness\config.huawei_maas.sample.json `
  --experiment EXP-0

# B. 单次调用（华为 MaaS 默认开启 thinking，使用 max_completion_tokens）
python -m experiments.harness run `
  --config experiments\harness\config.huawei_maas.sample.json `
  --experiment EXP-0 `
  --run-id EXP-0-001 `
  --prompt "请用一句话回复 OK"

# C. 批量运行（整份 JSONL 先校验后执行；每行 {"run_id": "...", "messages": [...]}，可选按任务覆盖 max_completion_tokens / min_completion_tokens）
python -m experiments.harness run `
  --config experiments\harness\config.huawei_maas.sample.json `
  --experiment EXP-2 `
  --batch-jsonl tasks.jsonl

# D. 独立审计重算（严格只读，仅凭 rawlog.jsonl 重算总花费、推理令牌与差额）
python -m experiments.harness recalc `
  --rawlog harness_data\rawlog.jsonl `
  --pricing experiments\harness\pricing.sample.json

# E. 账本与原始日志完整性检查（严格只读，退出码 0=正常，1=损坏，2=末尾未换行残行，3=文件不存在）
python -m experiments.harness verify `
  --ledger harness_data\ledger.jsonl `
  --rawlog harness_data\rawlog.jsonl
```

### 子命令退出码对照表

| 退出码 | `verify` | `run` / `balance` | `recalc` |
| --- | --- | --- | --- |
| `0` | 账本与日志完整无损 | 正常完成 | 重算成功且无差额 |
| `1` | 存在坏行、字段违规、UTF-8 损坏、无换行非 JSON 或末尾残片超阈值 | 单次运行失败（`status=failed`） | `rawlog.jsonl` 存在坏行/非法 UTF-8（报错含行号，无 traceback） |
| `2` | 末尾存在未换行残行（只读未修改） | 配置/参数校验失败、缺密钥或批量 JSONL 格式/字段错误（整份批量先校验，未发请求不花钱） | 重算完成但与账面费用存在差额 |
| `3` | **目标文件不存在（`status=missing`）** | **触发预算停止（打印预算停止报告）** | — |

> **脚本集成提醒**：`verify` 的退出码 `3` 表示**文件不存在**，而 `run` / `balance` 的退出码 `3` 表示**预算停止**；自动化脚本务必按子命令分别判断退出码语义。

## 3. 本地假服务器演练（不联网、不花钱）

```powershell
# 窗口 1：启动本地 127.0.0.1 假服务器（默认回放华为实测冒烟回执）
python -m experiments.harness fakeds --port 18080 --scenario huawei_smoke_receipt

# 窗口 2：显式开启 --allow-insecure-local 指向本地假服务器
$env:DEEPSEEK_API_KEY = "dummy-local-test-key-0000000000000000"
python -m experiments.harness run `
  --config experiments\harness\config.huawei_maas.sample.json `
  --base-url http://127.0.0.1:18080/v2 `
  --allow-insecure-local `
  --experiment EXP-0 `
  --prompt "ping"
```

## 4. 预算熔断、保守结算与崩溃恢复机制

- **默认预算样例**（可在配置文件 `budget` 中调整）：总上限 `1070` 元（默认预留 `2%` 安全余量，按 `总额 × 0.98` 作为硬线），单次运行上限 `7` 元（按 `(experiment_id, run_id)` 隔离计数，不同实验同名 `run_id` 互不影响）；各实验上限：`EXP-0` `35`、`EXP-2` `180`、`EXP-6` `105`、`EXP-3` `355`、`EXP-5` `395`。
- **80% 熔断线、输出封顶违约熔断与超预扣熔断**：
  - 单实验已花达到上限 `80%`、触及总上限 `0.98` 硬线、或同一实验累计出现 `3` 次实际花费超预扣，立即停止并打印 `预算停止报告`（退出码 `3`）；
  - 若服务端返回 `completion_tokens > 本次请求上限 + cap_exceeded_tolerance`（默认容差 `0`），按实际用量入账后立即停止本实验，并全局封禁同一 `(provider, model, max_tokens_param)` 组合，防止跨实验继续超额。
  - **如何人工解除输出封顶违约（`completion_cap_exceeded`）标志**：出于防失控设计，跑台**不提供**自动清除或重置该标志的 CLI 命令。排查并修复服务端或参数后，可通过以下两种方式之一人工解除：
    1. 切换到已修正的 `(provider, model, max_tokens_param)` 组合（例如将 `max_completion_tokens` 切换为 `max_tokens`）；
    2. 备份并归档旧 `ledger.jsonl`（保留作费用审计依据），在配置中指向新的账本路径并从总预算中人工扣除旧账本已花金额。
- **请求前动态封顶与防少记保守结算**：
  - 发请求前按最坏价估算输入（中文 1 字 1 令牌、其他 3 字符 1 令牌取大，并默认叠加对话模板固定开销 `input_token_fixed_overhead=64` 与每条消息开销 `input_token_per_message_overhead=8`，防止极短 prompt 触发误判超预扣）并动态下调输出上限（仅在剩余预算压低上限且 `< min_completion_tokens` 时停发）；
  - 仅在可确认请求未发出（连接被拒、DNS 失败）或服务端明确拒绝且无用量（400/401/402/403/404/413/422 无 `usage`）时释放预扣；
  - 超时、读回复断线、HTTP 200 畸形 JSON/SSE（含结构异常）、HTTP 3xx、5xx/429 无 `usage` 一律**按预扣保守结算**；200 回执 `usage` 缺失或字段不认识时取 `max(按字段算的金额, 该次预扣金额)`。
- **崩溃隔离修复（`.crash-*`）、可配置阈值、只读原则与人工恢复步骤**：
  - **只读与写入分离**：`snapshot`、`balance`、`recalc`、`verify` 均为**严格只读**，遇到末尾残片只报告不修改原文件；仅在写入路径（`reserve`/`settle`/`release`/`record_run_outcome`/`rawlog.append`）的 `FileLock` 内执行末尾 seek 检查与修复；
  - **末尾 seek 修复与防清零保护**：检查文件末尾单字节，仅在末尾非 `\n` 时向回扫描。若末尾字节本身是完整合法的 JSON 对象（仅缺 `\n`），只补写 `\n` 不丢弃；若非合法 JSON 且满足安全阈值（默认 `1 MiB = 1048576` 字节且文件内存在合法换行），则将残字节原样保存到同目录 `*.crash-<UTC>`、截断并 `fsync`（账本追加 `crash_repair`）；若非空文件完全找不到换行或待丢弃字节超过阈值，直接抛 `LedgerCorruptionError` 拒绝静默清零；
  - **可配置丢弃上限（`max_crash_repair_discard_bytes`）**：默认 `1048576`（1 MiB），支持通过配置文件 `budget.max_crash_repair_discard_bytes`、环境变量 `DEEPSEEK_MAX_CRASH_REPAIR_DISCARD_BYTES` 或 CLI `--max-crash-repair-discard-bytes <N>` 调整（优先级：`CLI > 配置文件 > 环境变量 > 默认 1 MiB`）；
  - **超过阈值或全新账本首行截断的人工恢复步骤**：
    - *场景 A（末尾残片超过阈值）*：先备份原文件并运行 `verify` 确认字节数与最后一行内容；若确认为单条超大日志（如含长上下文的 `rawlog` 残行），可临时调大 `--max-crash-repair-discard-bytes` 后再启动，或人工截断至最后一个 `\n` 并将残片另存备查；
    - *场景 B（全新账本首行写入中途断电，全文件无 `\n` 且非合法 JSON）*：由于防清零保护拒绝自动截断为 0 字节，请先备份该文件，确认其仅含一条未写完的首行残片且 `rawlog.jsonl` 无已计费记录后，将该残片文件移出/归档，再重新启动跑台生成全新账本。
  - **先写 `rawlog.jsonl` 再写账本 `settle`**：若在两者之间崩溃，重启时 `reconcile_from_rawlog` 会自动按原始日志补记真实费用与输出封顶违约标记；
  - **账本中部坏行（`LedgerCorruptionError`）人工处理步骤**：
    1. 立即备份 `ledger.jsonl` 与 `rawlog.jsonl`；
    2. 运行 `python -m experiments.harness verify --ledger harness_data\ledger.jsonl --rawlog harness_data\rawlog.jsonl` 定位精确的损坏行号（`corrupted_lines`）；
    3. 对照 `rawlog.jsonl` 中同 `reservation_id` 的原始记录，核实该行是未完整写入的 `settle` 还是脏字节；
    4. 若原行无法还原，宁可保留其 `reserve` 预扣记录（按最坏预扣计入）并仅移除损坏行到单独备份文件，切勿删除对应的 `reserve` 行以免少记；
    5. 重新运行 `verify` 确认返回码为 `0` 后再恢复实验。

## 5. 脱敏与防泄密说明

- 对 `sk-` 前缀密钥，复用到 `precheck` 分支的 `precheck-free-text-secret` 扫描规则。
- 因华为云 ModelArts MaaS 密钥为 86 位非 `sk-` 字符串，本跑台以 `SecretRedactor` 按**精确密钥值**统一替换为 `<已隐藏>` 作为主防线，覆盖：原文、大小写 URL 百分号编码、标准/URL-safe/Basic 偏移 Base64 编码、十六进制、反转、对半/三段/12 字符滑动窗口切片、去除零宽字符/`-`/换行及大小写不敏感归一化匹配、敏感头键名及 `Authorization: Bearer/Basic` 模式，作用于 `repr`/日志/异常/错误体/HTTP 200 回显响应。
- **脱敏仍不覆盖的形态清单**（需在业务代码中避免主动拼装/转换输出）：
  1. 带空格或 `0x` 前缀的十六进制（如 `0x61 0x62 ...` 或按字节空格分隔的 hex）；
  2. 用空格、`.`、`,` 等分隔符切分为短于 12 字符的分块碎片；
  3. 全角字符、ROT13、HTML 实体（`&#x...;`）或 JSON `\uXXXX` Unicode 转义碎片；
  4. 先将密钥整体转大写后再做 Base64 编码的变体；
  5. 按 76 字符折行的 MIME Base64 编码；
  6. 按空格拆分的 Base64 片段；
  7. 任意自定义加密/压缩编码、短于 12 字符的极短片段（如首尾各 11 字符）以及 `abc...xyz` 类的有损截断掩码。

### 动态输出上限与 `--min-completion-tokens`

- `budget.min_completion_tokens`（默认 `1024`）仅在**剩余预算把请求上限压低**（`max_affordable < requested_max_completion_tokens`）且压低后低于该阈值时触发预算停止；调用方在预算充足时显式传入更小上限（例如 `--max-completion-tokens 16` 做近零成本连通性探测）会按原样发出，不被 `1024` 下限拦截。
- 可通过 CLI 参数 `--min-completion-tokens <N>` 覆盖配置文件中的 `budget.min_completion_tokens`，也可在 `--batch-jsonl` 单条任务中传 `"min_completion_tokens": <N>` 实现按任务覆盖。
- **显式小上限与 `cap_exceeded_tolerance=0` 封禁风险说明**：为保证正式实验零容忍不超限，`budget.cap_exceeded_tolerance` 默认保持 `0`。但在使用极小显式上限（如 `--max-completion-tokens 16`）做连通性探测时，部分服务端可能因额外结束符多返回 1 个令牌（如 `completion_tokens=17 > 16`），在容差为 `0` 时会触发 `completion_cap_exceeded` 并在当前账本中全局封禁该 `(provider, model, max_tokens_param)` 组合。**建议**：正式实验维持默认 `cap_exceeded_tolerance=0`；做小上限探测时，请改用独立探测账本（`--ledger probe_ledger.jsonl`）并适当放宽探测上限（如 `>= 32`），或在专用探测配置中设置 `budget.cap_exceeded_tolerance: 2`。
