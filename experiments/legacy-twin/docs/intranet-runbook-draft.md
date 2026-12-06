# 内网一次跑通操作单（草稿）

> 适用环境：Windows + PowerShell 5.1、JDK 8、Maven 3.2.5、离线无 Docker。
> 权限原则：**AI 编码智能体只能调用已审批的启停脚本 `scripts\start-twin.ps1`**，不得直接修改全局 git 钩子、不得擅自改动共享环境配置。

## 操作步骤与责任分工

| 步骤 | 执行角色 | 操作内容 | 停止点 / 失败带回材料 |
| :--- | :--- | :--- | :--- |
| 1. 离线包核验 | 人工 | 核对带入内网的离线依赖包、WireMock 2.35.2、Toxiproxy v2.13.0 与 SpotBugs 4.10.5 的 SHA-256 与 `compatibility-report.md` 一致。 | 任一 SHA-256 不符立即停止，不解包。 |
| 2. 配置只读模板确认 | 人工 | 检查 `demo-app\src\main\resources\demo-twin.properties`：确认全部 `*.host=LOOPBACK`、`twin.scheduler.enabled=false`、`twin.discovery.register=false`。 | 任一项指向非 `LOOPBACK` 或未关闭，禁止继续。 |
| 3. 防误提交自检 | 人工 / AI（只读） | 执行 `python scripts\check_bypass_patch.py .`，确认无临时安全绕过补丁残留。 | 命中则清理补丁后再继续，不得带绕过补丁提交。 |
| 4. 一键启动与诊断采集 | AI（经审批脚本）或人工 | 在 Windows PowerShell 5.1 中执行 `powershell.exe -ExecutionPolicy Bypass -File scripts\start-twin.ps1`。脚本会自动先跑安全门禁，再启动并采集诊断包。 | **无论成败均停在此处**：将 `diagnostics\diag-bundle.json` 与 `diagnostics\diag-summary.txt` 过脱敏扫描后带回外网分析。 |
| 5. 端到端回归与契约验证 | 人工 | 确认全部 22 场景通过并导出 JUnit XML 报告，执行 `python contracts\contract_verify.py` 验证消费方契约。 | 任一用例失败或契约变红，带回脱敏诊断包与 JUnit 汇总计数，不强行放行。 |

## 失败时必须带回的脱敏诊断包清单
1. `diagnostics\diag-bundle.json`（含启动退出码、故障类别 `fault_category`、监听端口列表、类路径条目摘要、脱敏后的首个异常栈、各挡板请求计数）。
2. `diagnostics\diag-summary.txt`（一屏可读摘要）。
3. 带出前必须确认：全文无 IP（回环统一为 `LOOPBACK`）、无主机名、无账号密码、无本机用户名路径（统一 `<HOME>`）。
