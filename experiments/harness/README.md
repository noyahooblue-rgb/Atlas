# 实验跑台（`experiments/harness`）Windows + PowerShell 5.1 用法指南

纯 Python 标准库实现（兼容 Python 3.12 / 3.14，无第三方依赖），支持 **华为云 ModelArts MaaS（默认）** 与 **DeepSeek 官方 API** 双格式调用、精确 `Decimal` 记账、三级预算熔断、动态 `max_completion_tokens` 封顶、跨进程文件锁、预扣兜底防少记与脱敏原始日志。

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

## 4. 预算熔断、保守结算与预扣兜底机制

- **默认预算样例**（可在配置文件 `budget` 中调整）：总上限 `1070` 元（默认预留 `2%` 安全余量，按 `总额 × 0.98` 作为硬线），单次运行上限 `7` 元（按 `(experiment_id, run_id)` 隔离计数，不同实验同名 `run_id` 互不影响）；各实验上限：`EXP-0` `35`、`EXP-2` `180`、`EXP-6` `105`、`EXP-3` `355`、`EXP-5` `395`。
- **80% 熔断线与超预扣熔断**：单实验已花达到上限 `80%`、触及总上限 `0.98` 硬线、或同一实验累计出现 `3` 次实际花费超预扣（账本与原始日志均记录 `over_reservation=true` 与超出金额），均立即停止并打印 `预算停止报告`（退出码 `3`）。
- **请求前动态封顶与防少记保守结算**：发请求前按最坏价估算输入（中文 1 字 1 令牌、其他 3 字符 1 令牌，取大）并动态下调 `max_completion_tokens`（下调后 `< 1024` 停发）。仅在可确认请求未发出（连接被拒、DNS 失败）或服务端明确拒绝且无用量（400/401/403/404 无 `usage`）时释放预扣；超时、读回复断线、5xx/429 无 `usage` 一律**按预扣保守结算**；200 回执 `usage` 缺失或字段不认识时取 `max(按字段算的金额, 该次预扣金额)`。
- **崩溃恢复（预扣兜底）与并发保护**：账本与原始日志每次写入均经跨平台文件锁（Windows `msvcrt.locking` / Linux `fcntl.flock`）+ `flush` + `os.fsync` 落盘。运行时先写 `reserve` 预扣再发请求、结算后再写 `settle` 与 `rawlog.jsonl`，因此进程崩溃后的恢复逻辑是**预扣兜底**（重启后所有未结算的 `reserve` 按预扣最坏金额持续计入已花，绝不归零也不依赖未落盘的原始日志补记），确保重启不清零、多进程并发不超额。

## 5. 脱敏与防泄密说明

- 对 `sk-` 前缀密钥，复用到 `precheck` 分支的 `precheck-free-text-secret` 扫描规则。
- 因华为云 ModelArts MaaS 密钥为 86 位非 `sk-` 字符串，本跑台以 `SecretRedactor` 按**精确密钥值**（含原文、URL 编码、Base64 编码、对半/分段截断及 `Authorization: Bearer` 头）统一替换为 `<已隐藏>` 作为主防线，覆盖 `repr`/日志/异常/恶意回显错误体。
