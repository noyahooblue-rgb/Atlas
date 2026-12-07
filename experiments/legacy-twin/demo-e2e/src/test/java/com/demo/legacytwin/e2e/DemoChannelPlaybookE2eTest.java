package com.demo.legacytwin.e2e;

import com.demo.legacytwin.app.DemoTwinApplication;
import org.junit.After;
import org.junit.AfterClass;
import org.junit.BeforeClass;
import org.junit.Test;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Properties;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

/**
 * 7 个通道 x 3 种剧本（normal / timeout / error）Java 侧端到端覆盖（21 个独立用例）。
 * 通过本机回环控制端动态切换挡板剧本，验证真实 Java 客户端与服务端在不同故障剧本下的端到端行为。
 */
public class DemoChannelPlaybookE2eTest {
    private static DemoTwinApplication app;
    private static int appPort;
    private static int adminPort;

    @BeforeClass
    public static void setup() throws Exception {
        adminPort = Integer.parseInt(System.getProperty("twin.stub.admin.port", "19000"));
        verifyAdminUp();
        Properties props = DemoTwinApplication.loadDefaultProperties();
        props.setProperty("twin.app.port", "0");
        app = new DemoTwinApplication(props);
        appPort = app.start();
    }

    @AfterClass
    public static void teardown() {
        try {
            resetAllStubs();
        } catch (Exception ignored) {
            // best effort
        }
        if (app != null) {
            app.stop();
        }
    }

    @After
    public void resetAfterEach() throws Exception {
        resetAllStubs();
    }

    private static void verifyAdminUp() {
        try {
            String host = InetAddress.getLoopbackAddress().getHostAddress();
            URL url = new URL("http", host, adminPort, "/admin/health");
            HttpURLConnection conn = (HttpURLConnection) url.openConnection();
            conn.setConnectTimeout(1000);
            conn.setReadTimeout(1000);
            if (conn.getResponseCode() != 200) {
                fail("Stub admin endpoint unhealthy on LOOPBACK:" + adminPort);
            }
        } catch (IOException e) {
            fail("Stub admin endpoint unreachable on LOOPBACK:" + adminPort + " — cannot run playbook E2E.");
        }
    }

    private static void postAdmin(String path, String json) throws Exception {
        String host = InetAddress.getLoopbackAddress().getHostAddress();
        URL url = new URL("http", host, adminPort, path);
        HttpURLConnection conn = (HttpURLConnection) url.openConnection();
        conn.setConnectTimeout(1500);
        conn.setReadTimeout(1500);
        conn.setRequestMethod("POST");
        conn.setRequestProperty("Content-Type", "application/json; charset=UTF-8");
        conn.setDoOutput(true);
        try (OutputStream out = conn.getOutputStream()) {
            out.write(json.getBytes(StandardCharsets.UTF_8));
        }
        assertEquals("Admin call failed: " + path, 200, conn.getResponseCode());
    }

    private static void setMode(String channel, String mode) throws Exception {
        postAdmin("/admin/mode", "{\"channel\":\"" + channel + "\",\"mode\":\"" + mode + "\"}");
    }

    private static void resetAllStubs() throws Exception {
        postAdmin("/admin/reset", "{}");
    }

    private HttpResult callScenario(String sid) throws Exception {
        String host = InetAddress.getLoopbackAddress().getHostAddress();
        URL url = new URL("http", host, appPort, "/api/demo/scenario/" + sid);
        HttpURLConnection conn = (HttpURLConnection) url.openConnection();
        conn.setConnectTimeout(2000);
        conn.setReadTimeout(3000);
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
        return new HttpResult(code, sb.toString());
    }

    private void verifyPlaybook(String channel, String sid, String mode) throws Exception {
        setMode(channel, mode);
        HttpResult res = callScenario(sid);
        if ("normal".equals(mode)) {
            assertEquals("normal mode expected HTTP 200 for " + channel + " body=" + res.body, 200, res.status);
            assertTrue(res.body.contains("\"channel\":\"" + channel + "\""));
            assertTrue(res.body.contains("\"status\":\"OK\""));
            assertTrue(res.body.contains("\"code\":\"0000\""));
        } else if ("timeout".equals(mode)) {
            assertEquals("timeout mode expected HTTP 504 for " + channel + " body=" + res.body, 504, res.status);
            assertTrue(res.body.contains("\"channel\":\"" + channel + "\""));
            assertTrue(res.body.contains("\"errorType\":\"TIMEOUT\""));
        } else {
            assertEquals("error mode expected HTTP 502 for " + channel + " body=" + res.body, 502, res.status);
            assertTrue(res.body.contains("\"channel\":\"" + channel + "\""));
            assertTrue(res.body.contains("\"errorType\":\"DOWNSTREAM_ERROR\""));
        }
    }

    private static final class HttpResult {
        final int status;
        final String body;

        HttpResult(int status, String body) {
            this.status = status;
            this.body = body;
        }
    }

    // 1. core_tcp
    @Test public void testCoreTcp_Normal() throws Exception { verifyPlaybook("core_tcp", "SC-01", "normal"); }
    @Test public void testCoreTcp_Timeout() throws Exception { verifyPlaybook("core_tcp", "SC-01", "timeout"); }
    @Test public void testCoreTcp_Error() throws Exception { verifyPlaybook("core_tcp", "SC-01", "error"); }

    // 2. http_a
    @Test public void testHttpA_Normal() throws Exception { verifyPlaybook("http_a", "SC-05", "normal"); }
    @Test public void testHttpA_Timeout() throws Exception { verifyPlaybook("http_a", "SC-05", "timeout"); }
    @Test public void testHttpA_Error() throws Exception { verifyPlaybook("http_a", "SC-05", "error"); }

    // 3. http_b
    @Test public void testHttpB_Normal() throws Exception { verifyPlaybook("http_b", "SC-09", "normal"); }
    @Test public void testHttpB_Timeout() throws Exception { verifyPlaybook("http_b", "SC-09", "timeout"); }
    @Test public void testHttpB_Error() throws Exception { verifyPlaybook("http_b", "SC-09", "error"); }

    // 4. smtp
    @Test public void testSmtp_Normal() throws Exception { verifyPlaybook("smtp", "SC-12", "normal"); }
    @Test public void testSmtp_Timeout() throws Exception { verifyPlaybook("smtp", "SC-12", "timeout"); }
    @Test public void testSmtp_Error() throws Exception { verifyPlaybook("smtp", "SC-12", "error"); }

    // 5. declarative
    @Test public void testDeclarative_Normal() throws Exception { verifyPlaybook("declarative", "SC-15", "normal"); }
    @Test public void testDeclarative_Timeout() throws Exception { verifyPlaybook("declarative", "SC-15", "timeout"); }
    @Test public void testDeclarative_Error() throws Exception { verifyPlaybook("declarative", "SC-15", "error"); }

    // 6. mq
    @Test public void testMq_Normal() throws Exception { verifyPlaybook("mq", "SC-18", "normal"); }
    @Test public void testMq_Timeout() throws Exception { verifyPlaybook("mq", "SC-18", "timeout"); }
    @Test public void testMq_Error() throws Exception { verifyPlaybook("mq", "SC-18", "error"); }

    // 7. raw_tcp
    @Test public void testRawTcp_Normal() throws Exception { verifyPlaybook("raw_tcp", "SC-21", "normal"); }
    @Test public void testRawTcp_Timeout() throws Exception { verifyPlaybook("raw_tcp", "SC-21", "timeout"); }
    @Test public void testRawTcp_Error() throws Exception { verifyPlaybook("raw_tcp", "SC-21", "error"); }
}
