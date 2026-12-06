package com.demo.legacytwin.common;

import java.util.Properties;

/**
 * 复刻 6 类典型老系统启动问题开关（默认全部关闭，关闭时正常启动）。
 * 打开任意开关后，启动阶段将抛出带 [FAULT_CAT:<类别>] 标记的异常供诊断包精确归类。
 */
public final class StartupFaultSwitches {
    public static final String CAT_BYPASS_VALIDATION = "BYPASS_VALIDATION";
    public static final String CAT_CRYPTO = "CRYPTO";
    public static final String CAT_CONFIG = "CONFIG";
    public static final String CAT_LOGGING = "LOGGING";
    public static final String CAT_DEP_BUILD = "DEP_BUILD";
    public static final String CAT_LOMBOK_ENV = "LOMBOK_ENV";

    private StartupFaultSwitches() {
    }

    public static void checkAll(Properties props) {
        if (isOn(props, "fault.bypass.validation")) {
            throw new IllegalStateException("[FAULT_CAT:" + CAT_BYPASS_VALIDATION
                    + "] 启动校验门禁失败：检测到未授权的校验绕过标记");
        }
        if (isOn(props, "fault.crypto.init")) {
            throw new IllegalStateException("[FAULT_CAT:" + CAT_CRYPTO
                    + "] 加解密模块初始化失败：本地仿真密钥长度或算法策略不匹配");
        }
        if (isOn(props, "fault.config.missing")) {
            throw new IllegalStateException("[FAULT_CAT:" + CAT_CONFIG
                    + "] 核心配置缺失：未找到必选配置项 demo.core.port");
        }
        if (isOn(props, "fault.logging.appender")) {
            throw new IllegalStateException("[FAULT_CAT:" + CAT_LOGGING
                    + "] 日志系统初始化异常：归档目录不可写或 Appender 配置冲突");
        }
        if (isOn(props, "fault.dep.build")) {
            throw new IllegalStateException("[FAULT_CAT:" + CAT_DEP_BUILD
                    + "] 依赖与构建冲突：运行时缺少兼容版本的工具类或类加载冲突");
        }
        if (isOn(props, "fault.lombok.env")) {
            throw new IllegalStateException("[FAULT_CAT:" + CAT_LOMBOK_ENV
                    + "] Lombok 注解处理环境异常：未生成预期 Getter/Builder 方法");
        }
    }

    private static boolean isOn(Properties props, String key) {
        String sysVal = System.getProperty(key);
        if (sysVal != null) {
            return "true".equalsIgnoreCase(sysVal.trim());
        }
        String envVal = System.getenv(key.toUpperCase().replace('.', '_'));
        if (envVal != null) {
            return "true".equalsIgnoreCase(envVal.trim());
        }
        return "true".equalsIgnoreCase(props.getProperty(key, "false").trim());
    }
}
