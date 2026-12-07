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
- **主机安全策略（`--allow-insecure-local` / `--allow-custom-host`）**：
  - 默认仅允许 HTTPS 访问白名单主机（`api.modelarts-maas.com`、`api.deepseek.com`），且**无条件拒绝含嵌入式凭据（`user:pass@host`）的 URL**；
  - 访问自定义 HTTPS 网关需显式传 `--allow-custom-host`（或 `DEEPSEEK_ALLOW_CUSTOM_HOST=true`）；
  - 访问本地假服务器（`http://127.0.0.1` / `http://localhost`）需显式传 `--allow-insecure-local`。
- **HTTP 3xx 重定向阻断策略**：
  - 所有请求（含 `chat/completions` 与 `/user/balance`）均禁止自动跟随 HTTP 3xx 重定向，防止 `Authorization` 头泄露；触发 3xx 时忽略响应体中任何 `usage`，一律按预扣金额保守结算。

## 2. 常用命令

```powershell
# A. 批前检查（华为 MaaS 打印本地账本并提醒去华为云费用中心核对；DeepSeek 查 /user/balance）
python -m experiments.harness balance `
  --config experiments\harness\config.huawei_maas.sample.json `
  --experiment EXP-0

# B. 单次调用（华为 MaaS 默认开启 thinking，使用 max_completion_tokens）
python -m experiments.harness run `
  --config experiments\harness\config.huawei_maas.sample.json `
  --experiment EXP-0 `
  --run-id EXP-0-001 `
  --prompt "请用一句话回复 OK"

# C. 批量运行（输入 JSONL，每行 {"run_id": "...", "messages": [...]}）
python -m experiments.harness run `
  --config experiments\harness\config.huawei_maas.sample.json `
  --experiment EXP-2 `
  --batch-jsonl tasks.jsonl

# D. 独立审计重算（仅凭 rawlog.jsonl 重算总花费、推理令牌与差额）
python -m experiments.harness recalc `
  --rawlog harness_data\rawlog.jsonl `
  --pricing experiments\harness\pricing.sample.json
```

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

## 4. 预算熔断、保守结算与崩溃隔离修复机制

- **默认预算样例**（可在配置文件 `budget` 中调整）：总上限 `1070` 元（默认预留 `2%` 安全余量，按 `总额 × 0.98` 作为硬线），单次运行上限 `7` 元（按 `(experiment_id, run_id)` 隔离计数，不同实验同名 `run_id` 互不影响）；各实验上限：`EXP-0` `35`、`EXP-2` `180`、`EXP-6` `105`、`EXP-3` `355`、`EXP-5` `395`。
- **80% 熔断线、输出封顶违约熔断与超预扣熔断**：
  - 单实验已花达到上限 `80%`、触及总上限 `0.98` 硬线、或同一实验累计出现 `3` 次实际花费超预扣，立即停止并打印 `预算停止报告`（退出码 `3`）；
  - 若服务端返回 `completion_tokens > 本次请求上限 + cap_exceeded_tolerance`（默认容差 `0`），按实际用量入账后立即停止本实验，并全局封禁同一 `(provider, model, max_tokens_param)` 组合，防止跨实验继续超额。
- **请求前动态封顶与防少记保守结算**：
  - 发请求前按最坏价估算输入（中文 1 字 1 令牌、其他 3 字符 1 令牌，取大）并动态下调输出上限（下调后 `< 1024` 停发）；
  - 仅在可确认请求未发出（连接被拒、DNS 失败）或服务端明确拒绝且无用量（400/401/402/403/404/413/422 无 `usage`）时释放预扣；
  - 超时、读回复断线、HTTP 200 畸形 JSON/SSE、HTTP 3xx、5xx/429 无 `usage` 一律**按预扣保守结算**；200 回执 `usage` 缺失或字段不认识时取 `max(按字段算的金额, 该次预扣金额)`。
- **崩溃隔离修复（`.crash-*`）、`LedgerCorruptionError` 与 `rawlog` 先落盘对账**：
  - 账本与原始日志每次读写均经跨平台文件锁（Windows `msvcrt.locking` / Linux `fcntl.flock`）+ `flush` + `os.fsync`；
  - **锁内读前修复**：若进程强杀导致 `ledger.jsonl` 或 `rawlog.jsonl` 末尾残留未以 `\n` 结尾的半行/NUL 字节，下次加锁读写前会自动将末尾残字节原样隔离保存到同目录 `*.crash-<UTC时间戳>` 文件，将原文件截断至最后一个 `\n` 并 `fsync`（账本同时追加一条 `crash_repair` 审计记录）。被丢弃的未落盘 `settle` 对应 `reserve` 保持按预扣最坏金额计入，后续读写持续畅通；
  - **中部损坏拒绝启动**：若账本中存在任何非末尾损坏 JSON 行或非 JSON 对象行，直接抛出 `LedgerCorruptionError` 拒绝启动（宁停不少记），需人工核查后再恢复；
  - **先写 `rawlog.jsonl` 再写账本 `settle`**：若在两者之间崩溃，重启时 `reconcile_from_rawlog` 会自动按原始日志补记真实费用（含实际大于预扣的情况）及输出封顶违约标记。

## 5. 脱敏与防泄密说明

- 对 `sk-` 前缀密钥，复用到 `precheck` 分支的 `precheck-free-text-secret` 扫描规则。
- 因华为云 ModelArts MaaS 密钥为 86 位非 `sk-` 字符串，本跑台以 `SecretRedactor` 按**精确密钥值**（含原文、大小写 URL 百分号编码、标准/URL-safe/Basic 偏移 Base64 编码、对半/三段/12 字符滑动窗口切片、敏感头键名及 `Authorization: Bearer/Basic` 模式）统一替换为 `<已隐藏>` 作为主防线，覆盖 `repr`/日志/异常/错误体/HTTP 200 回显响应。
