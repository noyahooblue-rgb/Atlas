package com.demo.legacytwin.common;

import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Properties;
import java.util.Set;
import java.util.TreeSet;

/**
 * 启动前安全门禁唯一事实源（fail-closed）：
 * 1. 所有主机/地址/端点类配置必须严格指向本机回环（LOOPBACK / localhost / 127.0.0.1 / ::1）。
 * 2. twin.scheduler.enabled 与 twin.discovery.register 必须显式为 false（去空白后），
 *    任何非 false 值（如 "true "、"1"、"yes"、"on"、空串）一律拒绝启动。
 */
public final class SafetyConfigValidator {
    private static final Set<String> LOOPBACK_HOSTS = Collections.unmodifiableSet(new HashSet<String>(
            Arrays.asList("loopback", "localhost", "127.0.0.1", "::1", "[::1]")));

    private static final List<String> HOST_KEY_SUFFIXES = Collections.unmodifiableList(Arrays.asList(
            ".host", ".hostname", ".address", ".addr", ".url", ".uri",
            ".endpoint", ".server", ".servers", ".broker", ".brokers", ".target"
    ));

    private static final Set<String> HOST_KEY_EXACT = Collections.unmodifiableSet(new HashSet<String>(
            Arrays.asList("host", "hostname", "address", "addr", "url", "uri", "endpoint", "server", "broker", "target")));

    private SafetyConfigValidator() {
    }

    public static boolean isHostLikeKey(String key) {
        if (key == null) {
            return false;
        }
        String lower = key.trim().toLowerCase(Locale.ROOT);
        if (HOST_KEY_EXACT.contains(lower)) {
            return true;
        }
        for (String suffix : HOST_KEY_SUFFIXES) {
            if (lower.endsWith(suffix)) {
                return true;
            }
        }
        return false;
    }

    public static boolean isLoopbackValue(String rawValue) {
        if (rawValue == null) {
            return false;
        }
        String val = rawValue.trim();
        if (val.isEmpty()) {
            return false;
        }
        if (LOOPBACK_HOSTS.contains(val.toLowerCase(Locale.ROOT))) {
            return true;
        }
        // Reject userinfo trick such as http://localhost@evil.example
        if (val.contains("@")) {
            return false;
        }
        // Handle URL/URI values (e.g., http://localhost:19002/path or tcp://LOOPBACK:19001)
        if (val.contains("://")) {
            try {
                URI uri = new URI(val);
                if (uri.getUserInfo() != null) {
                    return false;
                }
                String host = uri.getHost();
                return host != null && LOOPBACK_HOSTS.contains(host.toLowerCase(Locale.ROOT));
            } catch (Exception e) {
                return false;
            }
        }
        // Handle host:port or comma-separated host:port list (e.g., broker list)
        String[] parts = val.split(",");
        for (String part : parts) {
            String item = part.trim();
            if (item.isEmpty()) {
                return false;
            }
            String hostOnly = stripPort(item);
            if (hostOnly == null || !LOOPBACK_HOSTS.contains(hostOnly.toLowerCase(Locale.ROOT))) {
                return false;
            }
        }
        return true;
    }

    private static String stripPort(String hostPort) {
        if (hostPort.startsWith("[")) {
            int close = hostPort.indexOf(']');
            if (close < 0) {
                return null;
            }
            String after = hostPort.substring(close + 1);
            if (!after.isEmpty() && !after.matches(":\\d+")) {
                return null;
            }
            return hostPort.substring(0, close + 1);
        }
        int colon = hostPort.indexOf(':');
        if (colon < 0) {
            return hostPort;
        }
        // Reject multiple colons (non-bracketed IPv6 or malformed)
        if (hostPort.indexOf(':', colon + 1) >= 0) {
            return "::1".equals(hostPort) ? "::1" : null;
        }
        String portStr = hostPort.substring(colon + 1);
        if (!portStr.matches("\\d+")) {
            return null;
        }
        return hostPort.substring(0, colon);
    }

    public static List<String> validate(Properties props) {
        List<String> errors = new ArrayList<String>();
        if (props == null) {
            errors.add("配置对象为空，拒绝启动");
            return errors;
        }
        for (String name : new TreeSet<String>(props.stringPropertyNames())) {
            if (isHostLikeKey(name)) {
                String val = props.getProperty(name, "");
                if (!isLoopbackValue(val)) {
                    errors.add("安全门禁拒绝启动：配置项 " + name + " 未指向本机回环（LOOPBACK）");
                }
            }
        }
        String scheduler = props.getProperty("twin.scheduler.enabled", "false").trim();
        if (!"false".equalsIgnoreCase(scheduler)) {
            errors.add("安全门禁拒绝启动：twin.scheduler.enabled 必须显式为 false（当前值非法）");
        }
        String discovery = props.getProperty("twin.discovery.register", "false").trim();
        if (!"false".equalsIgnoreCase(discovery)) {
            errors.add("安全门禁拒绝启动：twin.discovery.register 必须显式为 false（当前值非法）");
        }
        return errors;
    }

    public static void enforce(Properties props) {
        List<String> errors = validate(props);
        if (!errors.isEmpty()) {
            throw new IllegalStateException(errors.get(0));
        }
    }

    public static Properties loadPropertiesFile(String path) throws IOException {
        Properties props = new Properties();
        try (InputStreamReader reader = new InputStreamReader(new FileInputStream(path), StandardCharsets.UTF_8)) {
            props.load(reader);
        }
        return props;
    }

    public static void main(String[] args) {
        if (args.length < 1) {
            System.err.println("Usage: SafetyConfigValidator <properties-file>");
            System.exit(2);
        }
        try {
            Properties props = loadPropertiesFile(args[0]);
            List<String> errors = validate(props);
            if (!errors.isEmpty()) {
                for (String err : errors) {
                    System.err.println("GUARD_BLOCK: " + err);
                }
                System.exit(1);
            }
            System.out.println("GUARD_PASS: java-single-source all host-like keys=LOOPBACK, scheduler=false, discovery.register=false");
        } catch (IOException e) {
            System.err.println("GUARD_BLOCK: 无法读取配置文件: " + e.getClass().getSimpleName());
            System.exit(1);
        }
    }
}
