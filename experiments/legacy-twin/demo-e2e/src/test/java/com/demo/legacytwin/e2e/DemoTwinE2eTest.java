package com.demo.legacytwin.e2e;

import com.demo.legacytwin.app.DemoTwinApplication;
import org.junit.AfterClass;
import org.junit.BeforeClass;
import org.junit.Test;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Properties;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

/**
 * 22 个虚构场景端到端回归测试（每个场景独立用例，Surefire JUnit XML 逐一可见）。
 * 严格禁止假通过：挡板未启动时测试必须直接失败并给出明确原因。
 */
public class DemoTwinE2eTest {
    private static DemoTwinApplication app;
    private static int appPort;

    @BeforeClass
    public static void startTwinAndRequireStubs() throws Exception {
        // 启动前先确认本地挡板控制端已就绪，禁止挡板缺失时假通过
        ensureStubsReachable();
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

    private static void ensureStubsReachable() {
        int adminPort = Integer.parseInt(System.getProperty("twin.stub.admin.port", "19000"));
        try {
            String host = InetAddress.getLoopbackAddress().getHostAddress();
            URL url = new URL("http", host, adminPort, "/admin/health");
            HttpURLConnection conn = (HttpURLConnection) url.openConnection();
            conn.setConnectTimeout(1000);
            conn.setReadTimeout(1000);
            int code = conn.getResponseCode();
            if (code != 200) {
                fail("Downstream stubs admin endpoint returned HTTP " + code
                        + " on LOOPBACK:" + adminPort + ". Start stubs/multi_channel_stubs.py before running E2E.");
            }
        } catch (IOException e) {
            fail("Downstream stubs are NOT running on LOOPBACK:" + adminPort
                    + " (" + e.getClass().getSimpleName() + "). E2E tests refuse to fake-pass without stubs.");
        }
    }

    private String get(String path) throws Exception {
        String host = InetAddress.getLoopbackAddress().getHostAddress();
        URL url = new URL("http", host, appPort, path);
        HttpURLConnection conn = (HttpURLConnection) url.openConnection();
        conn.setConnectTimeout(2000);
        conn.setReadTimeout(2000);
        int code = conn.getResponseCode();
        InputStream stream = code >= 400 ? conn.getErrorStream() : conn.getInputStream();
        StringBuilder sb = new StringBuilder();
        if (stream != null) {
            try (BufferedReader br = new BufferedReader(new InputStreamReader(stream, StandardCharsets.UTF_8))) {
                String line;
                while ((line = br.readLine()) != null) {
                    sb.append(line);
                }
            }
        }
        assertEquals("Unexpected HTTP status for " + path + " body=" + sb, 200, code);
        return sb.toString();
    }

    private void assertScenarioContract(String sid, String expectedChannel, String expectedDownstreamToken) throws Exception {
        String resp = get("/api/demo/scenario/" + sid);
        assertTrue("Missing scenario id " + sid + " in " + resp, resp.contains("\"scenario\":\"" + sid + "\""));
        assertTrue("Wrong channel for " + sid + " expected=" + expectedChannel + " in " + resp,
                resp.contains("\"channel\":\"" + expectedChannel + "\""));
        assertTrue("Wrong status for " + sid + " in " + resp, resp.contains("\"status\":\"OK\""));
        assertTrue("Wrong code for " + sid + " in " + resp, resp.contains("\"code\":\"0000\""));
        assertTrue("Missing downstream evidence '" + expectedDownstreamToken + "' for " + sid + " in " + resp,
                resp.contains(expectedDownstreamToken));
    }

    @Test
    public void testHealthUp() throws Exception {
        String body = get("/health");
        assertTrue(body.contains("\"status\":\"UP\""));
        assertTrue(body.contains("\"host\":\"LOOPBACK\""));
    }

    @Test public void testScenario_SC01_CoreTcp() throws Exception { assertScenarioContract("SC-01", "core_tcp", "core_tcp"); }
    @Test public void testScenario_SC02_CoreTcp() throws Exception { assertScenarioContract("SC-02", "core_tcp", "SC-02"); }
    @Test public void testScenario_SC03_CoreTcp() throws Exception { assertScenarioContract("SC-03", "core_tcp", "SC-03"); }
    @Test public void testScenario_SC04_CoreTcp() throws Exception { assertScenarioContract("SC-04", "core_tcp", "SC-04"); }

    @Test public void testScenario_SC05_HttpA() throws Exception { assertScenarioContract("SC-05", "http_a", "http_a"); }
    @Test public void testScenario_SC06_HttpA() throws Exception { assertScenarioContract("SC-06", "http_a", "SC-06"); }
    @Test public void testScenario_SC07_HttpA() throws Exception { assertScenarioContract("SC-07", "http_a", "SC-07"); }
    @Test public void testScenario_SC08_HttpA() throws Exception { assertScenarioContract("SC-08", "http_a", "SC-08"); }

    @Test public void testScenario_SC09_HttpB() throws Exception { assertScenarioContract("SC-09", "http_b", "http_b"); }
    @Test public void testScenario_SC10_HttpB() throws Exception { assertScenarioContract("SC-10", "http_b", "SC-10"); }
    @Test public void testScenario_SC11_HttpB() throws Exception { assertScenarioContract("SC-11", "http_b", "SC-11"); }

    @Test public void testScenario_SC12_Smtp() throws Exception { assertScenarioContract("SC-12", "smtp", "250 OK"); }
    @Test public void testScenario_SC13_Smtp() throws Exception { assertScenarioContract("SC-13", "smtp", "250 OK"); }
    @Test public void testScenario_SC14_Smtp() throws Exception { assertScenarioContract("SC-14", "smtp", "250 OK"); }

    @Test public void testScenario_SC15_Declarative() throws Exception { assertScenarioContract("SC-15", "declarative", "declarative"); }
    @Test public void testScenario_SC16_Declarative() throws Exception { assertScenarioContract("SC-16", "declarative", "SC-16"); }
    @Test public void testScenario_SC17_Declarative() throws Exception { assertScenarioContract("SC-17", "declarative", "SC-17"); }

    @Test public void testScenario_SC18_Mq() throws Exception { assertScenarioContract("SC-18", "mq", "ACK OK"); }
    @Test public void testScenario_SC19_Mq() throws Exception { assertScenarioContract("SC-19", "mq", "ACK OK"); }
    @Test public void testScenario_SC20_Mq() throws Exception { assertScenarioContract("SC-20", "mq", "ACK OK"); }

    @Test public void testScenario_SC21_RawTcp() throws Exception { assertScenarioContract("SC-21", "raw_tcp", "connected"); }
    @Test public void testScenario_SC22_RawTcp() throws Exception { assertScenarioContract("SC-22", "raw_tcp", "connected"); }
}
