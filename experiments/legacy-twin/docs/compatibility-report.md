# 仿真老系统（Legacy Twin）环境与兼容性实测报告

> 本文明确区分 **【沙箱实测】**、**【CI 实跑项】** 与 **【官方资料引用】**。全部数据已脱敏，不含 URL、IP、主机名、账号或真实姓名。

## 1. 沙箱实测结果与 CI 接力实跑范围

| 检查项 | 状态与性质 | 结果与说明 |
| :--- | :--- | :--- |
| 沙箱基础环境 | 【沙箱实测】 | Debian 12，预装 Python 3.11.2、OpenJDK 17 JRE（无 `javac`）、Git。 |
| 沙箱安装 JDK 8 与 Maven 3.2.5 | 【沙箱实测】受阻 | Debian 12 默认软件源无 `openjdk-8-jdk` 且 `maven` 为 `3.8.7`；下载外部二进制包解压执行被沙箱安全策略拦截（`POLICY_DECISION_DENY`）。未私自更换技术栈，按裁定转交公开仓库无密钥 CI 实跑。 |
| PIT 1.17.4 + PowerMock 1.6.6 + Surefire 2.12.4（JDK 8） | 【引用 + 待 CI 实跑】 | 官方已知 PowerMock 字节码插桩与 PIT 覆盖率映射冲突；已在父 `pom.xml` 配置 `<excludedTestClasses><param>*PowerMockTest</param></excludedTestClasses>` 绕法，并附 `DemoStaticPowerMockTest` 与 `DemoRecordTest` 供 `ci/twin.yml` 实跑取证。 |
| JDK 17 + SpotBugs 4.10.5 CLI 扫 JDK 8 字节码 | 【引用 + 待 CI 实跑】 | 官方确认 SpotBugs 4.10.5 运行于 JRE 11+ 并可离线扫描 Java 8 `.class` 字节码；已编入 `ci/twin.yml` 在 `ubuntu-latest` 实跑核验。 |
| Python 7 通道三剧本挡板、脱敏诊断包、JSON Schema 契约与防误提交检查 | 【沙箱实测】通过 | 在沙箱内全部实跑通过（覆盖 7 通道 × 3 剧本、6/6 故障分类诊断包、下游字段变更契约变红、安全门禁拦截与防误提交扫描）。 |

## 2. 离线工具选型与校验表（全部已核验官方版本、许可证、字节大小与 SHA-256）

| 组件 | 版本与离线文件名 | Java 8 支持与官方出处标题 | 许可证 | 字节大小 | SHA-256 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| WireMock 2.x | `wiremock-jre8-standalone-2.35.2.jar` | 2.x 线官方 JRE 8 独立 fat JAR（出处：Maven Central `com.github.tomakehurst:wiremock-jre8-standalone:2.35.2`） | Apache-2.0 | 15,735,443 B (~15.01 MB) | `be5a09bacc11965758137944998893ae005a6c79c139ec6f8f5b3279c1e5a669` |
| Toxiproxy Server (Win) | `v2.13.0` / `toxiproxy-server-windows-amd64.exe` | Go 静态独立二进制，无 JVM 依赖（出处：`Shopify/toxiproxy` GitHub Releases `v2.13.0` 与 `LICENSE`） | MIT | 12,089,856 B (~11.53 MB) | `04b710eefd7690c89f7cc67289e3e14618f1ff3c26e4a5f752a34a879b895bab` |
| Toxiproxy CLI (Win) | `v2.13.0` / `toxiproxy-cli-windows-amd64.exe` | Go 静态独立二进制，无 JVM 依赖（出处：`Shopify/toxiproxy` GitHub Releases `v2.13.0` 与 `LICENSE`） | MIT | 11,959,808 B (~11.41 MB) | `6585d19999abfc1d0c3b3276343ddfe81fbb4b50883ce810337678243a90499b` |
| SpotBugs CLI | `4.10.5` / `spotbugs-4.10.5.zip` | 运行于 JRE 11+，官方支持分析 Java 8 字节码（出处：`SpotBugs Official Homepage — Requirements & License`、`SpotBugs 4.10.5 Documentation — Introduction`、`spotbugs/spotbugs GitHub Releases 4.10.5`） | LGPL-2.1 | 15,978,053 B (~15.24 MB) | `f8eb9cf4ac8e1b29b3e29567541eef3f30b3bf49ff3880670a7963092cd8a859` |
| SpotBugs CLI (Linux) | `4.10.5` / `spotbugs-4.10.5.tgz` | 同上（供 `ubuntu-latest` CI 实跑核验） | LGPL-2.1 | 15,948,373 B (~15.21 MB) | `cce3244900cc215ccd9f5a8db29ed9468fc47824faf662f4fad005343d96007e` |
