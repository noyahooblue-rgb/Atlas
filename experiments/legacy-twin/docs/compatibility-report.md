# 仿真老系统（Legacy Twin）环境与兼容性实测报告

> 本文逐项明确区分 **【CI 实测】**、**【沙箱实测】**、**【官方资料引用】** 与 **【离线模板（外网 CI 未直接运行）】**。
> 脱敏范围说明：本报告与诊断包仅覆盖合成样本与本仓库诊断输出字段级规则脱敏（统一将回环写为 `LOOPBACK`，将任意盘符绝对路径与 UNC 路径替换为 `<PATH>/<文件名>`、清理 Unix 用户目录名与常见凭据键，并剥离 PowerShell 包装行；经 `gitleaks v8.30.1` 复核 0 命中），不代表生产级全量日志脱敏认证。
> 实测依据：公开仓库无密钥免费 CI 流水线 `.github/workflows/legacy-twin.yml`，代码提交 `896b7ab` 对应实跑编号 **`47668254760`**（`pull_request`）与 **`47668248047`**（`push`），`ubuntu-latest` 与 `windows-latest` 双作业全绿。

## 1. CI 与沙箱实测结果总表

| 检查项 | 性质 | 实测结果与依据 |
| :--- | :--- | :--- |
| Temurin JDK 8 + Apache Maven 3.2.5 多模块构建与单测 | 【CI 实测】通过 | CI `#47668254760`（`ubuntu-latest`）：Temurin JDK 8 + Apache Maven `3.2.5`（SHA-256 `8c190264...755` 核对通过）编译安装全部 5 模块；`demo-common` 7/7 通过（含 `DemoRecordTest` 6 个 + `DemoStaticPowerMockTest` 1 个，已移除 `assertTrue(true)` 并覆盖 fail-closed 门禁单测）。 |
| 离线 Maven 模板（`mvn -o -s settings-offline.xml`） | 【CI 实测】通过 | CI `#47668254760`：将本地仓库同步至 `~/.m2/legacy-twin-offline-repo` 后离线执行 `mvn -B -o -s settings-offline.xml -pl demo-common test`，7/7 通过（`OFFLINE_MAVEN_SETTINGS_VERIFIED`）。 |
| 单一事实源启动前安全门禁（fail-closed） | 【CI 实测】通过 | CI `#47668254760`：`SafetyConfigValidator` 与 `collect_diagnostics.py --check-config` 共享唯一事实源，对冒号/空格分隔符、非显式 `false` 布尔值（`"true "`、`1`、`yes`、`on`）及 `.url`/`.address`/`.endpoint`/`.hostname`/`.server` 非回环配置均返回退出码 1（`SINGLE_SOURCE_PREFLIGHT_VERIFIED`）。 |
| 杜绝假通过（无挡板必失败） | 【CI 实测】通过 | CI `#47668254760`：未启动挡板时运行 `DemoTwinE2eTest`，确认退出码非 0（`rc=1`），拒绝假通过。 |
| 22 个独立场景真实下游计数校验 + 源码级改坏变红（已移除生产代码 break 开关） | 【CI 实测】通过 | CI `#47668254760`：已从 `DemoTwinApplication` 彻底移除 `-Dtwin.inject.break.scenarios`。所有 22 个场景均在调用前后核对 `/admin/counts` 递增（`+1`，`declarative` 为 `+2`）及 `downstream` 字段特征。CI 临时打补丁让 `DemoHttpClients.callHttpServiceA` 与 `DemoProtocolClients.callCoreTcp` 直接返回常量不连挡板，分别精确检出 `SC05-SC08`（4/4 红）与 `SC01-SC04`（4/4 红）；还原后全绿（`DemoTwinE2eTest` 24/24 + `DemoChannelPlaybookE2eTest` 21/21 = 45/45），Linux 7 通道计数全部 `> 0`（`core_tcp:11, declarative:22, http_a:10, http_b:12, mq:12, raw_tcp:9, smtp:11`）。 |
| 7 通道 × 3 剧本（Java 侧端到端覆盖） | 【CI 实测】通过 | CI `#47668254760`：`DemoChannelPlaybookE2eTest` 21/21 全绿（`core_tcp`、`http_a`、`http_b`、`smtp`、`declarative`、`mq`、`raw_tcp` 各自 `normal` 200 / `timeout` 504 / `error` 502）。 |
| 真 Java 8 进程 6 类启动故障开关 + 脱敏诊断包归类 | 【CI 实测】通过 | CI `#47668254760`：`scripts/verify_startup_faults.py` 在真 JDK 8 进程上验证全关正常启动（`DEMO_TWIN_STARTED port=18080 host=LOOPBACK`）以及 6/6 故障开关（`BYPASS_VALIDATION`、`CRYPTO`、`CONFIG`、`LOGGING`、`DEP_BUILD`、`LOMBOK_ENV`）均失败退出并被诊断包精准归类。 |
| 操作单第 5 步原样命令（`contract_verify.py`） | 【CI 实测】通过 | CI `#47668254760` 在 Linux（`python3 contracts/contract_verify.py`）与 Windows（`python contracts\contract_verify.py`）双端原样无参执行均返回 `CONTRACT_PASS`（退出码 0），验证 `contracts/scenarios_22.json` 22 场景 × 7 通道及改坏变红自检。 |
| PIT 1.17.4 + PowerMock 1.6.6 兼容绕法 | 【CI 实测】通过 | CI `#47668254760`：在 JDK 17 上运行 `pitest-maven:1.17.4` 并通过 `-Djvm=<JDK8>/bin/java` 驱动 JDK 8 子进程，配合 `*PowerMockTest` 排除配置，实测生成 129 个变异体、击杀 49 个（38%）。 |
| JDK 17 + SpotBugs 4.10.5 CLI（`-exitcode`）扫 JDK 8 字节码 | 【CI 实测】通过 | CI `#47668254760`：SpotBugs `4.10.5`（SHA-256 `cce32449...07e` 核对通过）加 `-exitcode` 扫描全部 4 个主模块 JDK 8 `.class` 字节码，退出码 0（0 告警）。 |
| Windows PowerShell 5.1 全流程、7 通道计数与故障归类 | 【CI 实测】通过 | CI `#47668254760`（`windows-latest`）：`scripts\start-twin.ps1 -Online` 改用 `2>&1 \| Out-File -Encoding utf8`、`127.0.0.1` 健康轮询与 5s 计数采集，实测 `status=STARTED, fault_category=NONE, counts_unavailable=False, stack_len=0`（`"Errors: 0"` 不再误判），7 通道计数全 `> 0`（`core_tcp:7, declarative:10, http_a:6, http_b:6, mq:6, raw_tcp:5, smtp:5`）；另加 Windows 故障开关实测（`-Dfault.crypto.init=true`）精准归类 `status=FAILED, fault_category=CRYPTO, stack_len=10`。 |
| Python 挡板/契约/诊断/编码/门禁/防误提交单测 | 【沙箱实测 + CI 实测】通过 | 沙箱与 CI（Python 3.12）均 8/8 全绿，`check_bypass_patch.py` 返回 `BYPASS_CHECK_PASS`。 |
| 离线参考模板（`stubs/wiremock/mappings/service-a.json`、`stubs/toxiproxy/inject_toxics.py`） | 【离线模板（外网 CI 未直接运行）】 | 供内网引入 WireMock 2.35.2 / Toxiproxy v2.13.0 后使用的参考配置与脚本，当前外网 CI 直接使用纯标准库 `stubs/multi_channel_stubs.py`，上述两文件标记为未在 CI 运行验证。 |

## 2. 离线工具选型与校验表（全部已核验官方版本、许可证、字节大小与 SHA-256）

| 组件 | 性质 | 版本与离线文件名 | Java 8 支持与官方出处标题 | 许可证 | 字节大小 | SHA-256 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Apache Maven | 【CI 实测】 | `3.2.5` / `apache-maven-3.2.5-bin.tar.gz` | 官方运行于 JDK 1.6+，本次 CI 已实跑验证（出处：Apache Maven 3.2.5 Release Archive） | Apache-2.0 | 官方归档包 | `8c190264bdf591ff9f1268dc0ad940a2726f9e958e367716a09b8aaa7e74a755` |
| WireMock 2.x | 【官方资料引用】 | `wiremock-jre8-standalone-2.35.2.jar` | 2.x 线官方 JRE 8 独立 fat JAR（出处：Maven Central `com.github.tomakehurst:wiremock-jre8-standalone:2.35.2`） | Apache-2.0 | 15,735,443 B (~15.01 MB) | `be5a09bacc11965758137944998893ae005a6c79c139ec6f8f5b3279c1e5a669` |
| Toxiproxy Server (Win) | 【官方资料引用】 | `v2.13.0` / `toxiproxy-server-windows-amd64.exe` | Go 静态独立二进制，无 JVM 依赖（出处：`Shopify/toxiproxy` GitHub Releases `v2.13.0` 与 `LICENSE`） | MIT | 12,089,856 B (~11.53 MB) | `04b710eefd7690c89f7cc67289e3e14618f1ff3c26e4a5f752a34a879b895bab` |
| Toxiproxy CLI (Win) | 【官方资料引用】 | `v2.13.0` / `toxiproxy-cli-windows-amd64.exe` | Go 静态独立二进制，无 JVM 依赖（出处：`Shopify/toxiproxy` GitHub Releases `v2.13.0` 与 `LICENSE`） | MIT | 11,959,808 B (~11.41 MB) | `6585d19999abfc1d0c3b3276343ddfe81fbb4b50883ce810337678243a90499b` |
| SpotBugs CLI (Win) | 【官方资料引用】 | `4.10.5` / `spotbugs-4.10.5.zip` | 运行于 JRE 11+，官方支持分析 Java 8 字节码（出处：`SpotBugs Official Homepage — Requirements & License`、`SpotBugs 4.10.5 Documentation — Introduction`、`spotbugs/spotbugs GitHub Releases 4.10.5`） | LGPL-2.1 | 15,978,053 B (~15.24 MB) | `f8eb9cf4ac8e1b29b3e29567541eef3f30b3bf49ff3880670a7963092cd8a859` |
| SpotBugs CLI (Linux) | 【CI 实测】 | `4.10.5` / `spotbugs-4.10.5.tgz` | 同上，本次 CI `#47668254760` 已用 JDK 17 + `-exitcode` 实跑扫描 JDK 8 字节码通过（0 告警） | LGPL-2.1 | 15,948,373 B (~15.21 MB) | `cce3244900cc215ccd9f5a8db29ed9468fc47824faf662f4fad005343d96007e` |
