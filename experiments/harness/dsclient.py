"""Stdlib-only OpenAI-compatible HTTP client for Huawei MaaS and DeepSeek."""

from __future__ import annotations

import http.client
import json
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Sequence

from .config import (
    PROVIDER_DEEPSEEK,
    PROVIDER_HUAWEI_MAAS,
    HarnessConfig,
)
from .redactor import MaskedSecret, SecretRedactor

_MALFORMED_BODY_EXCERPT_LIMIT = 512


class DSClientError(RuntimeError):
    """Base client error; messages are always redacted."""


class DSHTTPError(DSClientError):
    """Non-2xx HTTP error with redacted body and optional parsed usage."""

    def __init__(
        self,
        status_code: int,
        message: str,
        redacted_body: str,
        usage: Mapping[str, Any] | None = None,
    ) -> None:
        self.status_code = status_code
        self.redacted_body = redacted_body
        self.usage = dict(usage) if isinstance(usage, Mapping) else None
        super().__init__(message)


class DSTransportError(DSClientError):
    """Network / timeout / malformed-200 error.

    ``request_sent_unknown`` is True whenever the request may already have
    reached the server (timeout, disconnect while reading, malformed 200 body)
    and False ONLY when we can prove the request was never transmitted (DNS
    failure, connection refused).
    """

    def __init__(
        self,
        message: str,
        is_timeout: bool = False,
        request_sent_unknown: bool = True,
    ) -> None:
        self.is_timeout = is_timeout
        self.request_sent_unknown = request_sent_unknown
        super().__init__(message)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Blocks all HTTP 3xx redirects so Authorization headers can never leak."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"HTTP redirect ({code}) blocked to prevent Authorization header leak",
            headers,
            fp,
        )


def _is_definitely_unsent(reason: Any) -> bool:
    """Return True only for errors proving the HTTP request was never sent."""
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror))


def _extract_error_usage(err_json: Any) -> Mapping[str, Any] | None:
    """Extract usage dict from top-level ``usage`` or nested ``error.usage``."""
    if not isinstance(err_json, Mapping):
        return None
    if isinstance(err_json.get("usage"), Mapping):
        return err_json["usage"]
    nested = err_json.get("error")
    if isinstance(nested, Mapping) and isinstance(nested.get("usage"), Mapping):
        return nested["usage"]
    return None


@dataclass(frozen=True)
class BalanceCheckResult:
    """Result of pre-batch balance check."""

    provider: str
    supported: bool
    is_available: bool | None
    balance_cny: Decimal | None
    message: str


def _parse_sse_stream(raw_lines: Sequence[bytes]) -> dict[str, Any]:
    """Reassemble an OpenAI-compatible SSE stream into a unified completion dict."""
    resp_id: str | None = None
    resp_model: str | None = None
    system_fingerprint: str | None = None
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls_map: dict[int, dict[str, Any]] = {}
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None

    for raw_line in raw_lines:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line or not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        chunk = json.loads(payload)
        if not isinstance(chunk, dict):
            raise ValueError("SSE data chunk must be a JSON object")
        if chunk.get("id") and resp_id is None:
            resp_id = chunk["id"]
        if chunk.get("model"):
            resp_model = chunk["model"]
        if "system_fingerprint" in chunk:
            system_fingerprint = chunk["system_fingerprint"]
        if isinstance(chunk.get("usage"), Mapping):
            usage = dict(chunk["usage"])

        choices = chunk.get("choices")
        if choices is not None:
            if not isinstance(choices, list):
                raise ValueError("SSE chunk 'choices' must be a list")
            for choice in choices:
                if not isinstance(choice, Mapping):
                    raise ValueError("SSE choice entry must be a JSON object")
                delta = choice.get("delta")
                if delta is not None and not isinstance(delta, Mapping):
                    raise ValueError("SSE choice 'delta' must be a JSON object")
                delta = delta or {}
                if delta.get("content"):
                    content_parts.append(str(delta["content"]))
                if delta.get("reasoning_content"):
                    reasoning_parts.append(str(delta["reasoning_content"]))
                tool_calls = delta.get("tool_calls")
                if tool_calls is not None:
                    if not isinstance(tool_calls, list):
                        raise ValueError("SSE delta 'tool_calls' must be a list")
                    for tc in tool_calls:
                        if not isinstance(tc, Mapping):
                            raise ValueError("SSE tool_call entry must be a JSON object")
                        idx = int(tc.get("index", 0))
                        entry = tool_calls_map.setdefault(
                            idx,
                            {
                                "id": tc.get("id", ""),
                                "type": tc.get("type", "function"),
                                "function": {"name": "", "arguments": ""},
                            },
                        )
                        if tc.get("id"):
                            entry["id"] = tc["id"]
                        fn = tc.get("function")
                        if fn is not None and not isinstance(fn, Mapping):
                            raise ValueError("SSE tool_call 'function' must be a JSON object")
                        fn = fn or {}
                        if fn.get("name"):
                            entry["function"]["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            entry["function"]["arguments"] += str(fn["arguments"])
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]

    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(content_parts),
    }
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls_map:
        message["tool_calls"] = [
            tool_calls_map[k] for k in sorted(tool_calls_map.keys())
        ]

    result: dict[str, Any] = {
        "id": resp_id,
        "object": "chat.completion",
        "model": resp_model,
        "system_fingerprint": system_fingerprint,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
    }
    if usage is not None:
        result["usage"] = usage
    return result


class DSClient:
    """OpenAI-compatible client for Huawei ModelArts MaaS and DeepSeek."""

    def __init__(
        self,
        config: HarnessConfig,
        api_key: MaskedSecret,
        redactor: SecretRedactor,
    ) -> None:
        self.config = config
        self._api_key = api_key
        self.redactor = redactor
        self.redactor.add_secret(api_key)
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

    def __repr__(self) -> str:
        return (
            f"DSClient(provider={self.config.provider!r}, "
            f"base_url={self.config.base_url!r}, model={self.config.model!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()

    def build_chat_payload(
        self,
        messages: Sequence[Mapping[str, Any]],
        max_completion_tokens: int,
        tools: Sequence[Mapping[str, Any]] | None = None,
        tool_choice: Any = None,
        stream: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": [dict(m) for m in messages],
            self.config.max_tokens_param: int(max_completion_tokens),
        }
        if self.config.thinking:
            payload["thinking"] = {"type": self.config.thinking}
        if tools is not None:
            payload["tools"] = [dict(t) for t in tools]
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        if stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        return payload

    def chat_completions(
        self,
        messages: Sequence[Mapping[str, Any]],
        max_completion_tokens: int | None = None,
        tools: Sequence[Mapping[str, Any]] | None = None,
        tool_choice: Any = None,
        stream: bool = False,
        timeout: float | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Execute POST {base_url}/chat/completions without following redirects.

        Returns ``(request_payload, response_json)`` both redacted.
        """
        eff_max = (
            self.config.max_completion_tokens
            if max_completion_tokens is None
            else max_completion_tokens
        )
        payload = self.build_chat_payload(
            messages=messages,
            max_completion_tokens=eff_max,
            tools=tools,
            tool_choice=tool_choice,
            stream=stream,
        )
        url = f"{self.config.base_url}/chat/completions"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key.reveal()}",
        }
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        eff_timeout = self.config.timeout_seconds if timeout is None else timeout

        try:
            with self._opener.open(req, timeout=eff_timeout) as resp:
                content_type = (resp.headers.get("Content-Type") or "").lower()
                if stream or "text/event-stream" in content_type:
                    lines = resp.readlines()
                    try:
                        parsed = _parse_sse_stream(lines)
                    except Exception as exc:
                        raw_excerpt = b"".join(lines).decode("utf-8", errors="replace")[
                            :_MALFORMED_BODY_EXCERPT_LIMIT
                        ]
                        redacted_excerpt = self.redactor.redact_text(raw_excerpt)
                        raise DSTransportError(
                            self.redactor.redact_text(
                                f"Malformed HTTP 200 SSE response: {exc}; body={redacted_excerpt}"
                            ),
                            is_timeout=False,
                            request_sent_unknown=True,
                        ) from None
                else:
                    body = resp.read().decode("utf-8", errors="replace")
                    try:
                        parsed = json.loads(body)
                        if not isinstance(parsed, dict):
                            raise ValueError("HTTP 200 JSON body must be an object")
                    except Exception as exc:
                        redacted_excerpt = self.redactor.redact_text(
                            body[:_MALFORMED_BODY_EXCERPT_LIMIT]
                        )
                        raise DSTransportError(
                            self.redactor.redact_text(
                                f"Malformed HTTP 200 JSON response: {exc}; body={redacted_excerpt}"
                            ),
                            is_timeout=False,
                            request_sent_unknown=True,
                        ) from None
        except urllib.error.HTTPError as exc:
            raw_body = ""
            try:
                raw_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                raw_body = ""
            redacted_body = self.redactor.redact_text(raw_body)
            usage = None
            try:
                err_json = json.loads(raw_body)
                usage = _extract_error_usage(err_json)
            except Exception:
                pass
            detail = redacted_body or self.redactor.redact_text(str(exc.reason))
            msg = self.redactor.redact_text(
                f"HTTP {exc.code} from {self.config.base_url}: {detail}"
            )
            raise DSHTTPError(
                status_code=exc.code,
                message=msg,
                redacted_body=redacted_body,
                usage=usage,
            ) from None
        except (TimeoutError, socket.timeout) as exc:
            msg = self.redactor.redact_text(f"Request timeout: {exc}")
            raise DSTransportError(
                msg, is_timeout=True, request_sent_unknown=True
            ) from None
        except urllib.error.URLError as exc:
            is_to = isinstance(exc.reason, (TimeoutError, socket.timeout))
            unsent = _is_definitely_unsent(exc.reason)
            msg = self.redactor.redact_text(f"Transport error: {exc.reason}")
            raise DSTransportError(
                msg, is_timeout=is_to, request_sent_unknown=not unsent
            ) from None
        except (http.client.HTTPException, ConnectionError, OSError) as exc:
            unsent = _is_definitely_unsent(exc)
            msg = self.redactor.redact_text(f"Transport error: {exc}")
            raise DSTransportError(
                msg, is_timeout=False, request_sent_unknown=not unsent
            ) from None

        return self.redactor.redact_obj(payload), self.redactor.redact_obj(parsed)

    def get_balance(self, timeout: float = 15.0) -> BalanceCheckResult:
        """Check provider balance: DeepSeek GET /user/balance; Huawei MaaS reminder."""
        if self.config.provider == PROVIDER_HUAWEI_MAAS:
            return BalanceCheckResult(
                provider=PROVIDER_HUAWEI_MAAS,
                supported=False,
                is_available=None,
                balance_cny=None,
                message=(
                    "华为云 ModelArts MaaS 不提供在线余额查询接口，"
                    "请前往华为云费用中心核对账户可用余额。"
                ),
            )

        url = f"{self.config.base_url}/user/balance"
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._api_key.reveal()}",
        }
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError("Balance JSON body must be an object")
        except urllib.error.HTTPError as exc:
            raw_body = ""
            try:
                raw_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            redacted_body = self.redactor.redact_text(raw_body)
            detail = redacted_body or self.redactor.redact_text(str(exc.reason))
            raise DSHTTPError(
                status_code=exc.code,
                message=self.redactor.redact_text(
                    f"Balance HTTP {exc.code}: {detail}"
                ),
                redacted_body=redacted_body,
            ) from None
        except (
            TimeoutError,
            socket.timeout,
            urllib.error.URLError,
            http.client.HTTPException,
            ConnectionError,
            OSError,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            raise DSTransportError(
                self.redactor.redact_text(f"Balance transport error: {exc}"),
                is_timeout=isinstance(exc, (TimeoutError, socket.timeout)),
            ) from None

        cny_balance: Decimal | None = None
        for info in data.get("balance_infos") or []:
            if str(info.get("currency", "")).upper() == "CNY":
                cny_balance = Decimal(str(info.get("total_balance", "0")))
                break
        is_avail = bool(data.get("is_available", False))
        return BalanceCheckResult(
            provider=PROVIDER_DEEPSEEK,
            supported=True,
            is_available=is_avail,
            balance_cny=cny_balance,
            message=f"DeepSeek 账户可用={is_avail}, CNY 余额={cny_balance}",
        )
