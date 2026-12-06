# 仿真老系统（Legacy Twin）环境与兼容性实测报告

> 本文逐项明确区分 **【CI 实测】**、**【沙箱实测】** 与 **【官方资料引用】**。全部数据已脱敏，不含 URL、IP、主机名、账号或真实姓名。
> 实测依据：公开仓库无密钥免费 CI 流水线 `.github/workflows/legacy-twin.yml`，基线实跑编号 **`47642558362`**（`ubuntu-latest` 与 `windows-latest` 双作业全绿）。

## 1. CI 与沙箱实测结果总表

| 检查项 | 性质 | 实测结果与依据 |
| :--- | :--- | :--- |
| Temurin JDK 8 + Apache Maven 3.2.5 多模块构建与单测 | 【CI 实测】通过 | CI `#47642558362`（`ubuntu-latest`）：Temurin `1.8.0_514` + Apache Maven `3.2.5`（SHA-256 `8c190264...755` 核对通过）编译安装全部 5 模块；`demo-common` 4/4 通过（含 `DemoRecordTest` 3 个 + `DemoStaticPowerMockTest` 1 个，Surefire `2.12.4`、JUnit `4.13.2`、Mockito `1.10.19`、PowerMock `1.6.6`、Lombok `1.16.22`）。注：Maven 3.2.5 默认 super POM 指向旧 HTTP 仓库，需在 `pom.xml` 显式配置 HTTPS central 仓库（内网离线走 `mvn -o -s settings-offline.xml`）。 |
| 杜绝假通过（无挡板必失败） | 【CI 实测】通过 | CI `#47642558362`：未启动挡板时运行 `DemoTwinE2eTest`，确认退出码非 0（`rc=1`），拒绝假通过。 |
| 22 个独立场景回归 + 3 场景改坏变红验证 | 【CI 实测】通过 | CI `#47642558362`：注入 `-Dtwin.inject.break.scenarios=SC-01,SC-06,SC-15` 后，Surefire JUnit XML 精确检出 3 个失败用例（`testScenario_SC01_CoreTcp`、`testScenario_SC06_HttpA`、`testScenario_SC15_Declarative`），其余 20 用例保持通过；恢复后 23/23（1 健康检查 + 22 独立场景）全绿。 |
| 7 通道 × 3 剧本（Java 侧端到端覆盖） | 【CI 实测】通过 | CI `#47642558362`：`DemoChannelPlaybookE2eTest` 21/21 全绿（`core_tcp`、`http_a`、`http_b`、`smtp`、`declarative`、`mq`、`raw_tcp` 各自 `normal` 200 / `timeout` 504 / `error` 502）。 |
| 真 Java 8 进程 6 类启动故障开关 + 脱敏诊断包归类 | 【CI 实测】通过 | CI `#47642558362`：`scripts/verify_startup_faults.py` 在真 JDK 8 进程上验证全关正常启动（`DEMO_TWIN_STARTED port=18080 host=LOOPBACK`）以及 6/6 故障开关（`BYPASS_VALIDATION`、`CRYPTO`、`CONFIG`、`LOGGING`、`DEP_BUILD`、`LOMBOK_ENV`）均失败退出并被诊断包精准归类。 |
| PIT 1.17.4 + PowerMock 1.6.6 兼容绕法 | 【CI 实测】通过 | CI `#47642558362`：在 JDK 17 上运行 `pitest-maven:1.17.4` 插件并通过 `-Djvm=<JDK8>/bin/java` 驱动 JDK 8 测试子进程，配合父 `pom.xml` 的 `<excludedTestClasses><param>*PowerMockTest</param></excludedTestClasses>` 成功避开 PowerMock 字节码插桩冲突，实测生成 59 个变异体、击杀 13 个（22%）。 |
| JDK 17 + SpotBugs 4.10.5 CLI 扫 JDK 8 字节码 | 【CI 实测】通过 | CI `#47642558362`：SpotBugs `4.10.5`（SHA-256 `cce32449...07e` 核对通过）在 Temurin JDK 17 下离线扫描全部 4 个主模块 JDK 8 `.class` 字节码，退出码 0，并真实检出 1 条中优先级提示（`EI2`），证实字节码分析链路生效。 |
| Windows PowerShell 5.1 一键启动与脱敏诊断包 | 【CI 实测】通过 | CI `#47642558362`（`windows-latest`）：使用 `powershell.exe`（Windows PowerShell 5.1）全流程执行 `scripts\start-twin.ps1 -Online` 与 `scripts\check_bypass_patch.py`，完成安全门禁、7 通道挡板、JDK 8 Maven 构建与 48 个 Java 用例 E2E 及脱敏诊断包采集（`status=STARTED, fault_category=NONE`）。实测暴露并修复了 PowerShell 5.1 `Out-File -Encoding utf8` 写入 UTF-8 BOM 及 Windows 英文控制台 `cp1252` 编码问题。 |
| Python 挡板/契约/诊断/防误提交单测 | 【沙箱实测 + CI 实测】通过 | 沙箱（Python 3.11.2）与 CI（Python 3.12）均 6/6 全绿，`check_bypass_patch.py` 返回 `BYPASS_CHECK_PASS`。 |

## 2. 离线工具选型与校验表（全部已核验官方版本、许可证、字节大小与 SHA-256）

| 组件 | 性质 | 版本与离线文件名 | Java 8 支持与官方出处标题 | 许可证 | 字节大小 | SHA-256 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Apache Maven | 【CI 实测】 | `3.2.5` / `apache-maven-3.2.5-bin.tar.gz` | 官方运行于 JDK 1.6+，本次 CI 已实跑验证（出处：Apache Maven 3.2.5 Release Archive） | Apache-2.0 | 官方归档包 | `8c190264bdf591ff9f1268dc0ad940a2726f9e958e367716a09b8aaa7e74a755` |
| WireMock 2.x | 【官方资料引用】 | `wiremock-jre8-standalone-2.35.2.jar` | 2.x 线官方 JRE 8 独立 fat JAR（出处：Maven Central `com.github.tomakehurst:wiremock-jre8-standalone:2.35.2`） | Apache-2.0 | 15,735,443 B (~15.01 MB) | `be5a09bacc11965758137944998893ae005a6c79c139ec6f8f5b3279c1e5a669` |
| Toxiproxy Server (Win) | 【官方资料引用】 | `v2.13.0` / `toxiproxy-server-windows-amd64.exe` | Go 静态独立二进制，无 JVM 依赖（出处：`Shopify/toxiproxy` GitHub Releases `v2.13.0` 与 `LICENSE`） | MIT | 12,089,856 B (~11.53 MB) | `04b710eefd7690c89f7cc67289e3e14618f1ff3c26e4a5f752a34a879b895bab` |
| Toxiproxy CLI (Win) | 【官方资料引用】 | `v2.13.0` / `toxiproxy-cli-windows-amd64.exe` | Go 静态独立二进制，无 JVM 依赖（出处：`Shopify/toxiproxy` GitHub Releases `v2.13.0` 与 `LICENSE`） | MIT | 11,959,808 B (~11.41 MB) | `6585d19999abfc1d0c3b3276343ddfe81fbb4b50883ce810337678243a90499b` |
| SpotBugs CLI (Win) | 【官方资料引用】 | `4.10.5` / `spotbugs-4.10.5.zip` | 运行于 JRE 11+，官方支持分析 Java 8 字节码（出处：`SpotBugs Official Homepage — Requirements & License`、`SpotBugs 4.10.5 Documentation — Introduction`、`spotbugs/spotbugs GitHub Releases 4.10.5`） | LGPL-2.1 | 15,978,053 B (~15.24 MB) | `f8eb9cf4ac8e1b29b3e29567541eef3f30b3bf49ff3880670a7963092cd8a859` |
| SpotBugs CLI (Linux) | 【CI 实测】 | `4.10.5` / `spotbugs-4.10.5.tgz` | 同上，本次 CI `#47642558362` 已用 JDK 17 实跑扫描 JDK 8 字节码通过 | LGPL-2.1 | 15,948,373 B (~15.21 MB) | `cce3244900cc215ccd9f5a8db29ed9468fc47824faf662f4fad005343d96007e` |
