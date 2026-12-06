package com.demo.legacytwin.protocol;

import java.io.BufferedReader;
import java.io.DataInputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.io.OutputStreamWriter;
import java.io.PrintWriter;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.charset.Charset;
import java.nio.charset.StandardCharsets;

/**
 * 覆盖 4 条非 HTTP 协议通道（全部严格只连本机回环）：
 * 1) 核心后台 TCP：5 字节 ASCII 长度头 + GBK 编码 JSON
 * 2) 帧格式未知 raw TCP：连通并读取回执
 * 3) SMTP 邮件通道：轻量本地 SMTP 握手与发送
 * 4) 消息队列通道：连本机 Python/进程内 MQ 替身（不引入真实中间件）
 */
public class DemoProtocolClients {
    private static final Charset GBK = Charset.forName("GBK");

    public String callCoreTcp(int port, String jsonPayload, int timeoutMs) throws IOException {
        byte[] body = jsonPayload.getBytes(GBK);
        String lenHeader = String.format("%05d", body.length);
        byte[] head = lenHeader.getBytes(StandardCharsets.US_ASCII);
        try (Socket socket = new Socket()) {
            socket.connect(new InetSocketAddress(InetAddress.getLoopbackAddress(), port), timeoutMs);
            socket.setSoTimeout(timeoutMs);
            OutputStream out = socket.getOutputStream();
            out.write(head);
            out.write(body);
            out.flush();

            DataInputStream in = new DataInputStream(socket.getInputStream());
            byte[] respHead = new byte[5];
            in.readFully(respHead);
            int respLen = Integer.parseInt(new String(respHead, StandardCharsets.US_ASCII).trim());
            byte[] respBody = new byte[respLen];
            in.readFully(respBody);
            String respText = new String(respBody, GBK);
            if (respText.contains("\"status\":\"ERROR\"") || respText.contains("ERR_CORE")) {
                throw new IOException("Core TCP downstream error: " + respText);
            }
            return respText;
        }
    }

    public boolean probeRawTcp(int port, int timeoutMs) throws IOException {
        try (Socket socket = new Socket()) {
            socket.connect(new InetSocketAddress(InetAddress.getLoopbackAddress(), port), timeoutMs);
            socket.setSoTimeout(timeoutMs);
            byte[] buf = new byte[2];
            int n = socket.getInputStream().read(buf);
            if (n < 2) {
                return false;
            }
            return "OK".equals(new String(buf, 0, n, StandardCharsets.US_ASCII));
        }
    }

    public String sendSmtpMail(int port, String subject, String body, int timeoutMs) throws IOException {
        try (Socket socket = new Socket()) {
            socket.connect(new InetSocketAddress(InetAddress.getLoopbackAddress(), port), timeoutMs);
            socket.setSoTimeout(timeoutMs);
            BufferedReader reader = new BufferedReader(new InputStreamReader(socket.getInputStream(), StandardCharsets.UTF_8));
            PrintWriter writer = new PrintWriter(new OutputStreamWriter(socket.getOutputStream(), StandardCharsets.UTF_8), true);
            String greeting = reader.readLine();
            if (greeting == null || !greeting.startsWith("220")) {
                throw new IOException("SMTP greeting error: " + greeting);
            }
            writer.println("HELO LOOPBACK");
            reader.readLine();
            writer.println("MAIL FROM:<demo@loopback.local>");
            reader.readLine();
            writer.println("RCPT TO:<ops@loopback.local>");
            reader.readLine();
            writer.println("DATA");
            reader.readLine();
            writer.println("Subject: " + subject);
            writer.println("");
            writer.println(body);
            writer.println(".");
            String dataResp = reader.readLine();
            writer.println("QUIT");
            reader.readLine();
            if (dataResp == null || !dataResp.startsWith("250")) {
                throw new IOException("SMTP data rejected: " + dataResp);
            }
            return greeting + " | " + dataResp;
        }
    }

    public String publishMqMessage(int port, String topic, String message, int timeoutMs) throws IOException {
        try (Socket socket = new Socket()) {
            socket.connect(new InetSocketAddress(InetAddress.getLoopbackAddress(), port), timeoutMs);
            socket.setSoTimeout(timeoutMs);
            PrintWriter writer = new PrintWriter(new OutputStreamWriter(socket.getOutputStream(), StandardCharsets.UTF_8), true);
            BufferedReader reader = new BufferedReader(new InputStreamReader(socket.getInputStream(), StandardCharsets.UTF_8));
            writer.println("PUB " + topic + " " + message);
            String resp = reader.readLine();
            if (resp == null || !resp.startsWith("ACK")) {
                throw new IOException("MQ rejected: " + resp);
            }
            return resp;
        }
    }
}
