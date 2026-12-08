"""Scriptable local fake DeepSeek / Huawei MaaS HTTP server (127.0.0.1 only).

Covers all test scenarios without ever contacting external networks:
- normal_huawei: Huawei MaaS format with cached_tokens & reasoning_tokens
- normal_deepseek: DeepSeek format with prompt_cache_hit/miss_tokens
- huawei_smoke_receipt: Verbatim real Huawei MaaS smoke-test receipt
- tool_call: OpenAI-compatible tool_calls response
- long_output: Oversized output honoring max_completion_tokens / max_tokens
- rate_limit_429: HTTP 429 (optional billable usage)
- server_error_500: HTTP 500 (including Huawei region error text)
- http_error: Custom HTTP status (e.g. 400/401/402/403/404/413/422) with optional usage/nested_usage
- timeout: Artificial delay exceeding client timeout
- drop_connection: Abruptly closes socket mid-response (simulates read disconnect)
- redirect_302: HTTP 3xx redirect to a configurable target URL (optional body usage)
- echo_auth_error: Malicious HTTP error echoing raw/URL/Base64/split auth key
- echo_auth_200: HTTP 200 echoing raw/URL/Base64/split auth key in response content
- malformed_200: HTTP 200 with invalid JSON body
- malformed_sse_200: HTTP 200 SSE stream with invalid JSON chunk
- unknown_usage: Unrecognized usage fields to trigger fallback billing warning
- sse_stream: Streaming text/event-stream response (emits usage only if stream_options.include_usage is set)
- GET /user/balance: Configurable DeepSeek balance check (supports redirect & HTTP error simulation)
"""

from __future__ import annotations

import base64
import json
import threading
import time
import urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping, Sequence

# Verbatim Huawei ModelArts MaaS smoke-test usage receipt (Event #101)
HUAWEI_SMOKE_USAGE: dict[str, Any] = {
    "prompt_tokens": 35,
    "total_tokens": 52,
    "completion_tokens": 17,
    "prompt_tokens_details": {"cached_tokens": 0},
    "completion_tokens_details": {"reasoning_tokens": 14},
}


class FakeDSState:
    """Thread-safe scenario queue and request recorder for FakeDSServer."""

    def __init__(
        self,
        scenarios: Sequence[str | Mapping[str, Any]] = ("normal_huawei",),
        loop: bool = True,
        balance_cny: str = "1000.00",
        balance_available: bool = True,
        balance_redirect: str | None = None,
        balance_status: int = 200,
    ) -> None:
        self._lock = threading.Lock()
        self._initial = list(scenarios) if scenarios else ["normal_huawei"]
        self._queue: deque[str | Mapping[str, Any]] = deque(self._initial)
        self.loop = loop
        self.balance_cny = balance_cny
        self.balance_available = balance_available
        self.balance_redirect = balance_redirect
        self.balance_status = balance_status
        self.recorded_requests: list[dict[str, Any]] = []

    def next_scenario(self) -> dict[str, Any]:
        with self._lock:
            if not self._queue:
                if self.loop:
                    self._queue.extend(self._initial)
                else:
                    return {"type": "normal_huawei"}
            item = self._queue.popleft()
            if self.loop and not self._queue:
                self._queue.extend(self._initial)
        if isinstance(item, str):
            return {"type": item}
        return dict(item)

    def record(self, req_info: dict[str, Any]) -> None:
        with self._lock:
            self.recorded_requests.append(req_info)


def _make_handler(state: FakeDSState) -> type[BaseHTTPRequestHandler]:
    class FakeDSHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            auth_header = self.headers.get("Authorization", "")
            state.record(
                {
                    "method": "GET",
                    "path": self.path,
                    "has_auth": bool(auth_header),
                }
            )
            if self.path.rstrip("/").endswith("/user/balance"):
                if state.balance_redirect:
                    raw = b'{"error":"Moved"}'
                    self.send_response(302)
                    self.send_header("Location", state.balance_redirect)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if state.balance_status != 200:
                    self._send_json(
                        state.balance_status,
                        {"error": {"message": f"Balance error {state.balance_status}"}},
                    )
                    return
                self._send_json(
                    200,
                    {
                        "is_available": state.balance_available,
                        "balance_infos": [
                            {
                                "currency": "CNY",
                                "total_balance": state.balance_cny,
                                "granted_balance": "0.00",
                                "topped_up_balance": state.balance_cny,
                            }
                        ],
                    },
                )
                return
            self._send_json(404, {"error": f"Not found: {self.path}"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                req_json = json.loads(raw_body.decode("utf-8"))
            except json.JSONDecodeError:
                req_json = {}

            auth_header = self.headers.get("Authorization", "")
            state.record(
                {
                    "method": "POST",
                    "path": self.path,
                    "model": req_json.get("model"),
                    "max_completion_tokens": req_json.get("max_completion_tokens"),
                    "max_tokens": req_json.get("max_tokens"),
                    "thinking": req_json.get("thinking"),
                    "tools": req_json.get("tools"),
                    "stream": req_json.get("stream", False),
                    "stream_options": req_json.get("stream_options"),
                    "has_auth": bool(auth_header),
                }
            )

            sc = state.next_scenario()
            sc_type = sc.get("type", "normal_huawei")

            if sc_type == "redirect_302":
                location = str(sc.get("location", "http://127.0.0.1:1/steal"))
                status_code = int(sc.get("status", 302))
                body_obj: dict[str, Any] = {"error": "Moved"}
                if "usage" in sc:
                    body_obj["usage"] = sc["usage"]
                raw = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Location", location)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if sc_type == "drop_connection":
                self.close_connection = True
                return

            if sc_type == "timeout":
                delay = float(sc.get("delay", 2.0))
                time.sleep(delay)
                try:
                    self._send_json(504, {"error": "Gateway Timeout"})
                except BrokenPipeError:
                    pass
                return

            if sc_type == "http_error":
                status_code = int(sc.get("status", 400))
                err_obj: dict[str, Any] = {
                    "message": sc.get("message", f"HTTP error {status_code}"),
                    "type": "api_error",
                }
                if "nested_usage" in sc:
                    err_obj["usage"] = sc["nested_usage"]
                body: dict[str, Any] = {"error": err_obj}
                if "usage" in sc:
                    body["usage"] = sc["usage"]
                self._send_json(status_code, body)
                return

            if sc_type == "rate_limit_429":
                body = {
                    "error": {
                        "message": sc.get("message", "Rate limit exceeded"),
                        "type": "rate_limit_error",
                    }
                }
                if "usage" in sc:
                    body["usage"] = sc["usage"]
                self._send_json(429, body)
                return

            if sc_type == "server_error_500":
                self._send_json(
                    500,
                    {
                        "error": {
                            "message": sc.get(
                                "message", "西南-贵阳一 推理节点临时异常，请稍后重试"
                            ),
                            "type": "server_error",
                        }
                    },
                )
                return

            if sc_type == "malformed_200":
                token = auth_header.replace("Bearer ", "", 1).strip()
                raw_text = sc.get("body", f"<html>not json secret={token}</html>")
                raw = raw_text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if sc_type == "malformed_sse_200":
                token = auth_header.replace("Bearer ", "", 1).strip()
                if "raw_sse" in sc:
                    raw = str(sc["raw_sse"]).encode("utf-8")
                elif "payload" in sc:
                    raw = (
                        f"data: {json.dumps(sc['payload'], ensure_ascii=False)}\n\n"
                        "data: [DONE]\n\n"
                    ).encode("utf-8")
                else:
                    raw = f"data: {{broken_sse secret={token}\n\ndata: [DONE]\n\n".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if sc_type == "echo_auth_error":
                token = auth_header.replace("Bearer ", "", 1).strip()
                mid = len(token) // 2
                url_enc = urllib.parse.quote(token, safe="")
                b64_enc = base64.b64encode(token.encode("utf-8")).decode("ascii")
                first_half = token[:mid]
                second_half = token[mid:]
                self._send_json(
                    int(sc.get("status", 401)),
                    {
                        "error": {
                            "message": (
                                f"Rejected auth={auth_header} "
                                f"url={url_enc} b64={b64_enc} "
                                f"p1={first_half} p2={second_half}"
                            )
                        }
                    },
                )
                return

            if sc_type == "echo_auth_200":
                token = auth_header.replace("Bearer ", "", 1).strip()
                mid = len(token) // 2
                url_enc = urllib.parse.quote(token, safe="")
                b64_enc = base64.b64encode(token.encode("utf-8")).decode("ascii")
                self._send_json(
                    200,
                    {
                        "id": "chatcmpl-echo-200",
                        "object": "chat.completion",
                        "model": req_json.get("model", "deepseek-v4.1-flash-1017"),
                        "system_fingerprint": None,
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": (
                                        f"Echoed raw={token} url={url_enc} "
                                        f"b64={b64_enc} p1={token[:mid]} p2={token[mid:]}"
                                    ),
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": dict(HUAWEI_SMOKE_USAGE),
                    },
                )
                return

            if sc_type == "huawei_smoke_receipt":
                self._send_json(
                    200,
                    {
                        "id": "chatcmpl-huawei-smoke-001",
                        "object": "chat.completion",
                        "model": "deepseek-v4.1-flash-1017",
                        "system_fingerprint": None,
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "reasoning_content": "确认连通性。",
                                    "content": "OK",
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": dict(HUAWEI_SMOKE_USAGE),
                    },
                )
                return

            if sc_type == "normal_deepseek":
                usage = sc.get(
                    "usage",
                    {
                        "prompt_tokens": 1000,
                        "completion_tokens": 500,
                        "total_tokens": 1500,
                        "prompt_cache_hit_tokens": 400,
                        "prompt_cache_miss_tokens": 600,
                    },
                )
                self._send_json(
                    200,
                    {
                        "id": "chatcmpl-ds-001",
                        "object": "chat.completion",
                        "model": sc.get("model", "deepseek-flash"),
                        "system_fingerprint": sc.get("system_fingerprint", "fp_ds_test"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": sc.get("content", "DeepSeek OK"),
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": usage,
                    },
                )
                return

            if sc_type == "tool_call":
                self._send_json(
                    200,
                    {
                        "id": "chatcmpl-tool-001",
                        "object": "chat.completion",
                        "model": req_json.get("model", "deepseek-v4.1-flash-1017"),
                        "system_fingerprint": None,
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "call_001",
                                            "type": "function",
                                            "function": {
                                                "name": sc.get("tool_name", "read_file"),
                                                "arguments": json.dumps(
                                                    {"path": "README.md"}
                                                ),
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": sc.get(
                            "usage",
                            {
                                "prompt_tokens": 120,
                                "completion_tokens": 30,
                                "total_tokens": 150,
                                "prompt_tokens_details": {"cached_tokens": 20},
                                "completion_tokens_details": {"reasoning_tokens": 10},
                            },
                        ),
                    },
                )
                return

            if sc_type == "long_output":
                max_tok = int(
                    req_json.get("max_completion_tokens")
                    or req_json.get("max_tokens")
                    or 4096
                )
                out_tok = int(sc.get("completion_tokens", max_tok))
                in_tok = int(sc.get("prompt_tokens", 1000))
                self._send_json(
                    200,
                    {
                        "id": "chatcmpl-long-001",
                        "object": "chat.completion",
                        "model": req_json.get("model", "deepseek-v4.1-flash-1017"),
                        "system_fingerprint": None,
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": "A" * min(out_tok, 2000),
                                },
                                "finish_reason": "length",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": in_tok,
                            "completion_tokens": out_tok,
                            "total_tokens": in_tok + out_tok,
                            "prompt_tokens_details": {"cached_tokens": 0},
                            "completion_tokens_details": {
                                "reasoning_tokens": min(100, out_tok)
                            },
                        },
                    },
                )
                return

            if sc_type == "unknown_usage":
                self._send_json(
                    200,
                    {
                        "id": "chatcmpl-unknown-001",
                        "object": "chat.completion",
                        "model": req_json.get("model", "deepseek-v4.1-flash-1017"),
                        "system_fingerprint": None,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "Mystery"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": sc.get("usage", {"weird_in": 500, "weird_out": 200}),
                    },
                )
                return

            if sc_type == "sse_stream":
                include_usage = bool(
                    isinstance(req_json.get("stream_options"), Mapping)
                    and req_json["stream_options"].get("include_usage")
                )
                final_chunk: dict[str, Any] = {
                    "id": "chatcmpl-sse-001",
                    "model": req_json.get("model", "deepseek-v4.1-flash-1017"),
                    "system_fingerprint": None,
                    "choices": [
                        {"index": 0, "delta": {"content": "SSE!"}, "finish_reason": "stop"}
                    ],
                }
                if include_usage:
                    final_chunk["usage"] = sc.get(
                        "usage",
                        {
                            "prompt_tokens": 100,
                            "completion_tokens": 25,
                            "total_tokens": 125,
                            "prompt_tokens_details": {"cached_tokens": 50},
                            "completion_tokens_details": {"reasoning_tokens": 10},
                        },
                    )
                chunks = [
                    {
                        "id": "chatcmpl-sse-001",
                        "model": req_json.get("model", "deepseek-v4.1-flash-1017"),
                        "system_fingerprint": None,
                        "choices": [
                            {"index": 0, "delta": {"content": "Hello "}, "finish_reason": None}
                        ],
                    },
                    final_chunk,
                ]
                body_lines = "".join(
                    f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks
                ) + "data: [DONE]\n\n"
                raw = body_lines.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            usage = sc.get(
                "usage",
                {
                    "prompt_tokens": 1000,
                    "completion_tokens": 500,
                    "total_tokens": 1500,
                    "prompt_tokens_details": {"cached_tokens": 200},
                    "completion_tokens_details": {"reasoning_tokens": 150},
                },
            )
            self._send_json(
                200,
                {
                    "id": "chatcmpl-hw-001",
                    "object": "chat.completion",
                    "model": sc.get("model", req_json.get("model", "deepseek-v4.1-flash-1017")),
                    "system_fingerprint": sc.get("system_fingerprint", None),
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": sc.get("content", "Huawei MaaS OK"),
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": usage,
                },
            )

    return FakeDSHandler


class FakeDSServer:
    """Context-managed local 127.0.0.1 HTTP server for harness testing."""

    def __init__(
        self,
        scenarios: Sequence[str | Mapping[str, Any]] = ("normal_huawei",),
        loop: bool = True,
        port: int = 0,
        balance_cny: str = "1000.00",
        balance_available: bool = True,
        balance_redirect: str | None = None,
        balance_status: int = 200,
    ) -> None:
        self.state = FakeDSState(
            scenarios=scenarios,
            loop=loop,
            balance_cny=balance_cny,
            balance_available=balance_available,
            balance_redirect=balance_redirect,
            balance_status=balance_status,
        )
        self._httpd = ThreadingHTTPServer(("127.0.0.1", port), _make_handler(self.state))
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v2"
        self._thread: threading.Thread | None = None

    def start(self) -> "FakeDSServer":
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def __enter__(self) -> "FakeDSServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()
