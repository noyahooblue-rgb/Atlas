# 实验跑台（`experiments/harness`）Windows + PowerShell 5.1 用法指南

纯 Python 标准库实现（兼容 Python 3.12 / 3.14，无第三方依赖），支持 **华为云 ModelArts MaaS（默认）** 与 **DeepSeek 官方 API** 双格式调用、精确 `Decimal` 记账、三级预算熔断、动态 `max_completion_tokens` 封顶、跨进程文件锁、崩溃恢复与脱敏原始日志。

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

## 4. 预算熔断与防超额机制

- **默认预算样例**（可在配置文件 `budget` 中调整）：总上限 `1070` 元，单次运行上限 `7` 元；各实验上限：`EXP-0` `35`、`EXP-2` `180`、`EXP-6` `105`、`EXP-3` `355`、`EXP-5` `395`。
- **80% 熔断线**：单实验已花达到上限 `80%` 即停止发起新运行，返回退出码 `3` 并打印 `预算停止报告`（含已花、剩余、已完成/失败轮次），绝不突破总上限。
- **请求前动态封顶**：发请求前按最坏价估算输入（中文 1 字 1 令牌、其他 3 字符 1 令牌，取大）并动态下调 `max_completion_tokens` 使其同时不超过单次/实验 80%/总上限；若下调后 `< 1024`，直接拦截并触发 `预算停止`。
- **崩溃与并发保护**：每次预占与结算均经跨平台文件锁（Windows `msvcrt.locking` / Linux `fcntl.flock`）+ `flush` + `os.fsync` 落盘，重启不清零，多进程并发不超额。

## 5. 脱敏与防泄密说明

- 对 `sk-` 前缀密钥，复用到 `precheck` 分支的 `precheck-free-text-secret` 扫描规则。
- 因华为云 ModelArts MaaS 密钥为 86 位非 `sk-` 字符串，本跑台以 `SecretRedactor` 按**精确密钥值**（含原文、URL 编码、Base64 编码、对半/分段截断及 `Authorization: Bearer` 头）统一替换为 `<已隐藏>` 作为主防线，覆盖 `repr`/日志/异常/恶意回显错误体。
