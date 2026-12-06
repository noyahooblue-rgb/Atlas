#!/usr/bin/env python3
"""纯 Python 标准库多协议挡板（严格只监听本机回环 127.0.0.1 / LOOPBACK）。

覆盖 7 个虚构通道，每个通道支持 normal / timeout / error 三种可切换剧本，
并提供本机控制端（默认 19000，仅绑定 127.0.0.1，POST 强制校验 application/json）：
  0. admin        (默认 19000): GET /admin/health, GET /admin/counts, POST /admin/mode, POST /admin/reset
  1. core_tcp     (默认 19001): 5 字节 ASCII 长度头 + GBK 编码 JSON
  2. http_a       (默认 19002): HTTP + JSON 服务 A
  3. http_b       (默认 19003): HTTP + JSON 服务 B
  4. smtp         (默认 19004): 轻量 SMTP 服务
  5. declarative  (默认 19005): 声明式 HTTP + 本机服务发现替身
  6. mq           (默认 19006): 本机 MQ 替身（PUB <topic> <msg>）
  7. raw_tcp      (默认 19007): 帧格式未知 raw TCP 连通探针
"""

import argparse
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BIND_HOST = "127.0.0.1"
CHANNELS = ("core_tcp", "http_a", "http_b", "smtp", "declarative", "mq", "raw_tcp")


class StubController:
    def __init__(self, ports=None, timeout_delay=0.75, admin_port=19000):
        default_ports = {
            "core_tcp": 19001,
            "http_a": 19002,
            "http_b": 19003,
            "smtp": 19004,
            "declarative": 19005,
            "mq": 19006,
            "raw_tcp": 19007,
        }
        self.ports = dict(default_ports)
        if ports:
            self.ports.update(ports)
        self.admin_port = admin_port
        self.timeout_delay = timeout_delay
        self.modes = {ch: "normal" for ch in CHANNELS}
        self.counts = {ch: 0 for ch in CHANNELS}
        self.recordings = {ch: [] for ch in CHANNELS}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._threads = []
        self._sockets = []
        self._http_servers = []

    def set_mode(self, channel, mode):
        if channel not in CHANNELS:
            raise ValueError("Unknown channel: %s" % channel)
        if mode not in ("normal", "timeout", "error"):
            raise ValueError("Unknown mode: %s" % mode)
        with self._lock:
            self.modes[channel] = mode

    def reset_modes(self):
        with self._lock:
            for ch in CHANNELS:
                self.modes[ch] = "normal"

    def get_mode(self, channel):
        with self._lock:
            return self.modes[channel]

    def bump(self, channel, sample=None):
        with self._lock:
            self.counts[channel] += 1
            if sample is not None:
                self.recordings[channel].append(sample)

    def snapshot_counts(self):
        with self._lock:
            return dict(self.counts)

    def start_all(self):
        if self.admin_port is not None:
            self._start_admin_http()
        self._start_tcp_loop("core_tcp", self._handle_core_tcp)
        self._start_tcp_loop("smtp", self._handle_smtp)
        self._start_tcp_loop("mq", self._handle_mq)
        self._start_tcp_loop("raw_tcp", self._handle_raw_tcp)
        self._start_http("http_a")
        self._start_http("http_b")
        self._start_http("declarative")
        return dict(self.ports)

    def stop_all(self):
        self._stop_event.set()
        for srv in self._http_servers:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        for sock in self._sockets:
            try:
                sock.close()
            except Exception:
                pass
        for t in self._threads:
            t.join(timeout=1.0)

    def _start_admin_http(self):
        controller = self

        class AdminHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send(self, status, payload):
                body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=UTF-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/admin/health":
                    self._send(200, {"status": "UP", "host": "LOOPBACK", "ports": controller.ports})
                elif self.path == "/admin/counts":
                    self._send(200, controller.snapshot_counts())
                else:
                    self._send(404, {"status": "NOT_FOUND"})

            def do_POST(self):
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ctype != "application/json":
                    self._send(415, {"status": "ERROR", "message": "Content-Type must be application/json"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    req = json.loads(raw.decode("utf-8"))
                except ValueError:
                    self._send(400, {"status": "ERROR", "message": "Invalid JSON body"})
                    return
                if self.path == "/admin/mode":
                    try:
                        controller.set_mode(req.get("channel", ""), req.get("mode", ""))
                        self._send(200, {"status": "OK", "channel": req.get("channel"), "mode": req.get("mode")})
                    except ValueError as exc:
                        self._send(400, {"status": "ERROR", "message": str(exc)})
                elif self.path == "/admin/reset":
                    controller.reset_modes()
                    self._send(200, {"status": "OK", "modes": {ch: "normal" for ch in CHANNELS}})
                else:
                    self._send(404, {"status": "NOT_FOUND"})

        srv = ThreadingHTTPServer((BIND_HOST, self.admin_port), AdminHandler)
        self.admin_port = srv.server_address[1]
        self._http_servers.append(srv)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self._threads.append(th)

    def _start_tcp_loop(self, channel, handler_fn):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((BIND_HOST, self.ports[channel]))
        sock.listen(32)
        sock.settimeout(0.2)
        self.ports[channel] = sock.getsockname()[1]
        self._sockets.append(sock)

        def loop():
            while not self._stop_event.is_set():
                try:
                    conn, _ = sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                t = threading.Thread(target=handler_fn, args=(conn,), daemon=True)
                t.start()

        th = threading.Thread(target=loop, daemon=True)
        th.start()
        self._threads.append(th)

    def _handle_core_tcp(self, conn):
        with conn:
            mode = self.get_mode("core_tcp")
            if mode == "timeout":
                time.sleep(self.timeout_delay)
            head = conn.recv(5)
            if len(head) < 5:
                return
            length = int(head.decode("ascii").strip())
            body = b""
            while len(body) < length:
                chunk = conn.recv(length - len(body))
                if not chunk:
                    break
                body += chunk
            req = json.loads(body.decode("gbk", errors="replace"))
            if mode == "error":
                resp = {"code": "ERR_CORE_500", "status": "ERROR", "channel": "core_tcp"}
            else:
                resp = {"code": "0000", "status": "OK", "channel": "core_tcp", "scenario": req.get("scenario", "SC-01")}
            self.bump("core_tcp", resp)
            encoded = json.dumps(resp, ensure_ascii=False).encode("gbk")
            try:
                conn.sendall(("%05d" % len(encoded)).encode("ascii") + encoded)
            except OSError:
                pass

    def _handle_smtp(self, conn):
        with conn:
            mode = self.get_mode("smtp")
            if mode == "timeout":
                time.sleep(self.timeout_delay)
            try:
                conn.sendall(b"220 LOOPBACK Demo SMTP Ready\r\n")
            except OSError:
                return
            data_mode = False
            while True:
                try:
                    line = conn.recv(1024)
                except OSError:
                    break
                if not line:
                    break
                text = line.decode("utf-8", errors="replace")
                if data_mode:
                    if "\n." in text or text.strip() == ".":
                        data_mode = False
                        self.bump("smtp", {"status": "ERROR" if mode == "error" else "OK"})
                        try:
                            if mode == "error":
                                conn.sendall(b"550 Demo SMTP Error\r\n")
                            else:
                                conn.sendall(b"250 OK Queued\r\n")
                        except OSError:
                            break
                    continue
                upper = text.strip().upper()
                try:
                    if upper.startswith("QUIT"):
                        conn.sendall(b"221 Bye\r\n")
                        break
                    elif upper.startswith("DATA"):
                        data_mode = True
                        conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                    else:
                        conn.sendall(b"250 OK\r\n")
                except OSError:
                    break

    def _handle_mq(self, conn):
        with conn:
            mode = self.get_mode("mq")
            if mode == "timeout":
                time.sleep(self.timeout_delay)
            try:
                line = conn.recv(1024).decode("utf-8", errors="replace").strip()
            except OSError:
                return
            self.bump("mq", {"cmd": line, "mode": mode})
            try:
                if mode == "error":
                    conn.sendall(b"ERR MQ_REJECTED\n")
                else:
                    conn.sendall(b"ACK OK\n")
            except OSError:
                pass

    def _handle_raw_tcp(self, conn):
        with conn:
            mode = self.get_mode("raw_tcp")
            self.bump("raw_tcp", {"mode": mode})
            if mode == "timeout":
                time.sleep(self.timeout_delay)
            elif mode == "error":
                return
            try:
                conn.sendall(b"OK")
            except OSError:
                pass

    def _start_http(self, channel):
        controller = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    req = json.loads(raw.decode("utf-8"))
                except ValueError:
                    req = {}
                mode = controller.get_mode(channel)
                if mode == "timeout":
                    time.sleep(controller.timeout_delay)
                if mode == "error":
                    resp = {"status": "ERROR", "channel": channel, "code": "500"}
                    controller.bump(channel, resp)
                    body = json.dumps(resp).encode("utf-8")
                    try:
                        self.send_response(500)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    except OSError:
                        pass
                    return

                if channel == "declarative" and self.path == "/discovery/resolve":
                    resp = {"host": "LOOPBACK", "port": controller.ports["declarative"], "status": "OK"}
                else:
                    resp = {
                        "status": "OK",
                        "channel": channel,
                        "scenario": req.get("scenario", "SC-00"),
                        "code": "0000",
                    }
                controller.bump(channel, resp)
                body = json.dumps(resp).encode("utf-8")
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

        srv = ThreadingHTTPServer((BIND_HOST, self.ports[channel]), Handler)
        self.ports[channel] = srv.server_address[1]
        self._http_servers.append(srv)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self._threads.append(th)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="7 通道多协议本地回环挡板")
    parser.add_argument("--admin-port", type=int, default=19000)
    parser.add_argument("--timeout-delay", type=float, default=0.75)
    args = parser.parse_args()
    ctrl = StubController(timeout_delay=args.timeout_delay, admin_port=args.admin_port)
    bound = ctrl.start_all()
    print(
        "MULTI_CHANNEL_STUBS_UP host=LOOPBACK admin_port=%d ports=%s"
        % (ctrl.admin_port, json.dumps(bound, sort_keys=True)),
        flush=True,
    )
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        ctrl.stop_all()
