package com.demo.legacytwin.clients;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.URL;
import java.nio.charset.StandardCharsets;

/**
 * 覆盖 3 条 HTTP 通道（全部严格只连本机回环）：
 * 5) HTTP+JSON 服务 A
 * 6) HTTP+JSON 服务 B
 * 7) 声明式 HTTP 客户端 + 本机服务发现替身（不引入真实注册中心）
 */
public class DemoHttpClients {
    public String postJson(int port, String path, String jsonBody, int timeoutMs) throws IOException {
        String host = InetAddress.getLoopbackAddress().getHostAddress();
        URL url = new URL("http", host, port, path);
        HttpURLConnection conn = (HttpURLConnection) url.openConnection();
        conn.setConnectTimeout(timeoutMs);
        conn.setReadTimeout(timeoutMs);
        conn.setRequestMethod("POST");
        conn.setRequestProperty("Content-Type", "application/json; charset=UTF-8");
        conn.setDoOutput(true);
        try (OutputStream out = conn.getOutputStream()) {
            out.write(jsonBody.getBytes(StandardCharsets.UTF_8));
        }
        int code = conn.getResponseCode();
        InputStream stream = code >= 400 ? conn.getErrorStream() : conn.getInputStream();
        String body = readAll(stream);
        if (code >= 400) {
            throw new IOException("HTTP " + code + ": " + body);
        }
        return body;
    }

    public String callHttpServiceA(int port, String scenarioId, int timeoutMs) throws IOException {
        return postJson(port, "/service-a/check", "{\"scenario\":\"" + scenarioId + "\"}", timeoutMs);
    }

    public String callHttpServiceB(int port, String scenarioId, int timeoutMs) throws IOException {
        return postJson(port, "/service-b/query", "{\"scenario\":\"" + scenarioId + "\"}", timeoutMs);
    }

    public String callDeclarativeViaDiscovery(int discoveryPort, String serviceName, String scenarioId, int timeoutMs)
            throws IOException {
        String resolved = postJson(discoveryPort, "/discovery/resolve", "{\"service\":\"" + serviceName + "\"}", timeoutMs);
        int resolvedPort = extractPort(resolved, discoveryPort);
        return postJson(resolvedPort, "/declarative/invoke", "{\"scenario\":\"" + scenarioId + "\"}", timeoutMs);
    }

    private int extractPort(String json, int fallback) {
        int idx = json.indexOf("\"port\":");
        if (idx < 0) {
            return fallback;
        }
        StringBuilder digits = new StringBuilder();
        for (int i = idx + 7; i < json.length(); i++) {
            char c = json.charAt(i);
            if (Character.isDigit(c)) {
                digits.append(c);
            } else if (digits.length() > 0) {
                break;
            }
        }
        return digits.length() > 0 ? Integer.parseInt(digits.toString()) : fallback;
    }

    private String readAll(InputStream in) throws IOException {
        if (in == null) {
            return "";
        }
        StringBuilder sb = new StringBuilder();
        try (BufferedReader br = new BufferedReader(new InputStreamReader(in, StandardCharsets.UTF_8))) {
            String line;
            while ((line = br.readLine()) != null) {
                sb.append(line);
            }
        }
        return sb.toString();
    }
}
