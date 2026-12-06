package com.demo.legacytwin.app;

import com.demo.legacytwin.clients.DemoHttpClients;
import com.demo.legacytwin.common.DemoRecord;
import com.demo.legacytwin.common.StartupFaultSwitches;
import com.demo.legacytwin.protocol.DemoProtocolClients;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.Map;
import java.util.Properties;
import java.util.concurrent.ConcurrentHashMap;

/**
 * 虚构 Java 8 多模块老系统主入口（无 SQL，纯内存存储，严格监听本机回环）。
 */
public class DemoTwinApplication {
    private final Properties props;
    private final DemoProtocolClients protocolClients = new DemoProtocolClients();
    private final DemoHttpClients httpClients = new DemoHttpClients();
    private final Map<String, DemoRecord> memoryStore = new ConcurrentHashMap<String, DemoRecord>();
    private HttpServer server;

    public DemoTwinApplication(Properties props) {
        this.props = props;
    }

    public static Properties loadDefaultProperties() throws IOException {
        Properties props = new Properties();
        try (InputStream in = DemoTwinApplication.class.getResourceAsStream("/demo-twin.properties")) {
            if (in != null) {
                props.load(in);
            }
        }
        return props;
    }

    public void validateSafetyGuards() {
        for (String name : props.stringPropertyNames()) {
            if (name.endsWith(".host")) {
                String val = props.getProperty(name, "").trim();
                if (!"LOOPBACK".equalsIgnoreCase(val) && !"localhost".equalsIgnoreCase(val)) {
                    throw new IllegalStateException("安全门禁拒绝启动：配置项 " + name + " 未指向 LOOPBACK");
                }
            }
        }
        if ("true".equalsIgnoreCase(props.getProperty("twin.scheduler.enabled", "false"))) {
            throw new IllegalStateException("安全门禁拒绝启动：定时任务未关闭");
        }
        if ("true".equalsIgnoreCase(props.getProperty("twin.discovery.register", "false"))) {
            throw new IllegalStateException("安全门禁拒绝启动：服务注册未关闭");
        }
    }

    public int start() throws IOException {
        validateSafetyGuards();
        StartupFaultSwitches.checkAll(props);

        int port = Integer.parseInt(props.getProperty("twin.app.port", "18080"));
        server = HttpServer.create(new InetSocketAddress(InetAddress.getLoopbackAddress(), port), 0);
        server.createContext("/health", this::handleHealth);
        server.createContext("/api/demo/scenario", this::handleScenario);
        server.start();
        return server.getAddress().getPort();
    }

    public void stop() {
        if (server != null) {
            server.stop(0);
        }
    }

    private void handleHealth(HttpExchange ex) throws IOException {
        sendJson(ex, 200, "{\"status\":\"UP\",\"host\":\"LOOPBACK\",\"records\":" + memoryStore.size() + "}");
    }

    private void handleScenario(HttpExchange ex) throws IOException {
        String path = ex.getRequestURI().getPath();
        String scenarioId = path.substring(path.lastIndexOf('/') + 1);
        int timeoutMs = 1500;
        try {
            String result;
            String channel;
            int num = parseScenarioNumber(scenarioId);
            if (num <= 4) {
                channel = "core_tcp";
                int p = Integer.parseInt(props.getProperty("twin.channel.core_tcp.port", "19001"));
                result = protocolClients.callCoreTcp(p, "{\"scenario\":\"" + scenarioId + "\",\"lang\":\"GBK中文\"}", timeoutMs);
            } else if (num <= 8) {
                channel = "http_a";
                int p = Integer.parseInt(props.getProperty("twin.channel.http_a.port", "19002"));
                result = httpClients.callHttpServiceA(p, scenarioId, timeoutMs);
            } else if (num <= 11) {
                channel = "http_b";
                int p = Integer.parseInt(props.getProperty("twin.channel.http_b.port", "19003"));
                result = httpClients.callHttpServiceB(p, scenarioId, timeoutMs);
            } else if (num <= 14) {
                channel = "smtp";
                int p = Integer.parseInt(props.getProperty("twin.channel.smtp.port", "19004"));
                result = protocolClients.sendSmtpMail(p, "Demo " + scenarioId, "Synthetic body", timeoutMs);
            } else if (num <= 17) {
                channel = "declarative";
                int p = Integer.parseInt(props.getProperty("twin.channel.declarative.port", "19005"));
                result = httpClients.callDeclarativeViaDiscovery(p, "demo-downstream", scenarioId, timeoutMs);
            } else if (num <= 20) {
                channel = "mq";
                int p = Integer.parseInt(props.getProperty("twin.channel.mq.port", "19006"));
                result = protocolClients.publishMqMessage(p, "demo.topic", scenarioId, timeoutMs);
            } else {
                channel = "raw_tcp";
                int p = Integer.parseInt(props.getProperty("twin.channel.raw_tcp.port", "19007"));
                boolean ok = protocolClients.probeRawTcp(p, timeoutMs);
                if (!ok) {
                    throw new IOException("raw_tcp unreachable");
                }
                result = "{\"connected\":true}";
            }
            DemoRecord rec = new DemoRecord(scenarioId, channel, "OK", result);
            memoryStore.put(scenarioId, rec);
            sendJson(ex, 200, "{\"scenario\":\"" + scenarioId + "\",\"channel\":\"" + channel + "\",\"status\":\"OK\"}");
        } catch (Exception e) {
            sendJson(ex, 502, "{\"scenario\":\"" + scenarioId + "\",\"status\":\"ERROR\",\"message\":\""
                    + e.getClass().getSimpleName() + "\"}");
        }
    }

    private int parseScenarioNumber(String scenarioId) {
        String digits = scenarioId.replaceAll("[^0-9]", "");
        return digits.isEmpty() ? 1 : Integer.parseInt(digits);
    }

    private void sendJson(HttpExchange ex, int status, String body) throws IOException {
        byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
        ex.getResponseHeaders().set("Content-Type", "application/json; charset=UTF-8");
        ex.sendResponseHeaders(status, bytes.length);
        try (OutputStream out = ex.getResponseBody()) {
            out.write(bytes);
        }
    }

    public static void main(String[] args) throws Exception {
        Properties props = loadDefaultProperties();
        DemoTwinApplication app = new DemoTwinApplication(props);
        int port = app.start();
        System.out.println("DEMO_TWIN_STARTED port=" + port + " host=LOOPBACK");
        if (args.length > 0 && "--once".equals(args[0])) {
            app.stop();
            return;
        }
        Thread.currentThread().join();
    }
}
