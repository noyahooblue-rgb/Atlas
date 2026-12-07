package com.demo.legacytwin.e2e;

import com.demo.legacytwin.app.DemoTwinApplication;
import org.junit.AfterClass;
import org.junit.BeforeClass;
import org.junit.Test;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Properties;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

/**
 * 22 个虚构场景端到端回归测试（每个场景独立用例，Surefire JUnit XML 逐一可见）。
 * 严格禁止假通过：
 * 1. 挡板未启动时测试直接失败；
 * 2. 每个场景调用前后均读取挡板 /admin/counts，强制校验对应通道计数真实递增（+1，declarative 为 +2），
 *    同时校验下游返回体包含真实挡板特征，杜绝仅凭应用自身回显假通过。
 */
public class DemoTwinE2eTest {
    private static DemoTwinApplication app;
    private static int appPort;
    private static int adminPort;

    @BeforeClass
    public static void startTwinAndRequireStubs() throws Exception {
        adminPort = Integer.parseInt(System.getProperty("twin.stub.admin.port", "19000"));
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

    private String httpGet(int port, String path) throws Exception {
        String host = InetAddress.getLoopbackAddress().getHostAddress();
        URL url = new URL("http", host, port, path);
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

    private int readStubChannelCount(String channel) throws Exception {
        String countsJson = httpGet(adminPort, "/admin/counts");
        Pattern p = Pattern.compile("\"" + Pattern.quote(channel) + "\"\\s*:\\s*(\\d+)");
        Matcher m = p.matcher(countsJson);
        assertTrue("Channel '" + channel + "' missing from /admin/counts: " + countsJson, m.find());
        return Integer.parseInt(m.group(1));
    }

    private String extractDownstreamPayload(String resp) {
        int idx = resp.indexOf("\"downstream\":\"");
        assertTrue("Missing downstream field in response: " + resp, idx >= 0);
        return resp.substring(idx + "\"downstream\":\"".length());
    }

    private void assertScenarioContract(String sid, String expectedChannel, String expectedDownstreamToken) throws Exception {
        int expectedDelta = "declarative".equals(expectedChannel) ? 2 : 1;
        int beforeCount = readStubChannelCount(expectedChannel);

        String resp = httpGet(appPort, "/api/demo/scenario/" + sid);

        int afterCount = readStubChannelCount(expectedChannel);
        assertEquals("Downstream stub count for channel '" + expectedChannel + "' did not increment by "
                        + expectedDelta + " during " + sid + " (before=" + beforeCount + ", after=" + afterCount + ")",
                expectedDelta, afterCount - beforeCount);

        assertTrue("Missing scenario id " + sid + " in " + resp, resp.contains("\"scenario\":\"" + sid + "\""));
        assertTrue("Wrong channel for " + sid + " expected=" + expectedChannel + " in " + resp,
                resp.contains("\"channel\":\"" + expectedChannel + "\""));
        assertTrue("Wrong status for " + sid + " in " + resp, resp.contains("\"status\":\"OK\""));
        assertTrue("Wrong code for " + sid + " in " + resp, resp.contains("\"code\":\"0000\""));

        String downstream = extractDownstreamPayload(resp);
        assertTrue("Missing downstream stub evidence '" + expectedDownstreamToken + "' inside downstream field for "
                        + sid + ": " + downstream,
                downstream.contains(expectedDownstreamToken));
    }

    @Test
    public void testHealthUp() throws Exception {
        String body = httpGet(appPort, "/health");
        assertTrue(body.contains("\"status\":\"UP\""));
        assertTrue(body.contains("\"host\":\"LOOPBACK\""));
    }

    @Test
    public void testScenarios22JsonAlignedWithSuite() throws Exception {
        File f = new File("../contracts/scenarios_22.json");
        if (!f.isFile()) {
            f = new File("contracts/scenarios_22.json");
        }
        assertTrue("contracts/scenarios_22.json not found", f.isFile());
        StringBuilder sb = new StringBuilder();
        try (BufferedReader br = new BufferedReader(new InputStreamReader(new FileInputStream(f), StandardCharsets.UTF_8))) {
            String line;
            while ((line = br.readLine()) != null) {
                sb.append(line).append('\n');
            }
        }
        String text = sb.toString();
        for (int i = 1; i <= 22; i++) {
            String sid = String.format("SC-%02d", i);
            assertTrue("Missing " + sid + " in scenarios_22.json", text.contains("\"" + sid + "\""));
        }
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

    @Test public void testScenario_SC21_RawTcp() throws Exception { assertScenarioContract("SC-21", "raw_tcp", "probe"); }
    @Test public void testScenario_SC22_RawTcp() throws Exception { assertScenarioContract("SC-22", "raw_tcp", "probe"); }
}
