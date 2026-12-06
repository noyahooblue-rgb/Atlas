#!/usr/bin/env python3
"""Toxiproxy 本机故障注入辅助脚本（超时 latency/timeout 与断连 reset_peer）。

严格只连接本机回环（LOOPBACK）上的 Toxiproxy 管理端口（默认 8474）。
"""

import json
import sys
import urllib.request


def api_post(port, path, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        "http://localhost:%d%s" % (port, path),
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=3) as resp:
        return json.loads(resp.read().decode("utf-8"))


def configure_faults(admin_port=8474, proxy_name="demo_http_a", listen_port=19102, upstream_port=19002, mode="timeout"):
    api_post(admin_port, "/proxies", {
        "name": proxy_name,
        "listen": "localhost:%d" % listen_port,
        "upstream": "localhost:%d" % upstream_port,
        "enabled": True,
    })
    if mode == "timeout":
        return api_post(admin_port, "/proxies/%s/toxics" % proxy_name, {
            "name": "inject_timeout",
            "type": "timeout",
            "stream": "downstream",
            "attributes": {"timeout": 2000},
        })
    if mode == "disconnect":
        return api_post(admin_port, "/proxies/%s/toxics" % proxy_name, {
            "name": "inject_reset",
            "type": "reset_peer",
            "stream": "downstream",
            "attributes": {"timeout": 0},
        })
    raise ValueError("Unsupported mode: %s" % mode)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "timeout"
    print(json.dumps(configure_faults(mode=mode), ensure_ascii=False))
