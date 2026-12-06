package com.demo.legacytwin.e2e;

import com.demo.legacytwin.app.DemoTwinApplication;
import org.junit.AfterClass;
import org.junit.BeforeClass;
import org.junit.Test;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Properties;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

/**
 * 22 个虚构场景端到端回归测试（一条 mvn test 命令运行并由 Surefire 输出 JUnit XML）。
 * 运行前需先启动本地 Python 多协议挡板（stubs/multi_channel_stubs.py）。
 */
public class DemoTwinE2eTest {
    private static DemoTwinApplication app;
    private static int appPort;

    @BeforeClass
    public static void startTwin() throws Exception {
        Properties props = DemoTwinApplication.loadDefaultProperties();
        props.setProperty("twin.app.port", "0");
        app = new DemoTwinApplication(props);
        appPort = app.start();
    }

    @AfterClass
    public static void stopTwin() {
        if (app != null) {
            app.stop();
        }
    }

    private String get(String path) throws Exception {
        String host = InetAddress.getLoopbackAddress().getHostAddress();
        URL url = new URL("http", host, appPort, path);
        HttpURLConnection conn = (HttpURLConnection) url.openConnection();
        conn.setConnectTimeout(2000);
        conn.setReadTimeout(2000);
        assertEquals("Unexpected HTTP status for " + path, 200, conn.getResponseCode());
        StringBuilder sb = new StringBuilder();
        try (BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), StandardCharsets.UTF_8))) {
            String line;
            while ((line = br.readLine()) != null) {
                sb.append(line);
            }
        }
        return sb.toString();
    }

    @Test
    public void testHealthUp() throws Exception {
        String body = get("/health");
        assertTrue(body.contains("\"status\":\"UP\""));
    }

    @Test
    public void testAll22SyntheticScenarios() throws Exception {
        if (!"true".equalsIgnoreCase(System.getProperty("twin.stubs.running", "false"))) {
            // 当未拉起外部挡板时仅验证健康检查（CI/一键脚本传入 -Dtwin.stubs.running=true 执行全 22 场景）
            assertTrue(get("/health").contains("LOOPBACK"));
            return;
        }
        for (int i = 1; i <= 22; i++) {
            String sid = String.format("SC-%02d", i);
            String resp = get("/api/demo/scenario/" + sid);
            assertTrue("Scenario failed: " + sid + " -> " + resp, resp.contains("\"status\":\"OK\""));
        }
    }
}
