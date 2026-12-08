"""Secret redaction utilities for logs, exceptions, and HTTP error bodies.

Huawei ModelArts MaaS API keys are 86-character opaque strings that do NOT start
with ``sk-``. SecretRedactor therefore redacts by exact secret value (raw,
URL-encoded with upper/lowercase hex, Base64-encoded including Basic auth and
offset-aligned variants, hex, reversed, split/sliding slices, and separator/
zero-width/case-normalized forms) in addition to standard Authorization
Bearer/Basic header patterns.
"""

from __future__ import annotations

import base64
import re
import urllib.parse
from typing import Any, Iterable

REDACTED_PLACEHOLDER = "<已隐藏>"
_MIN_SPLIT_LEN = 8
_SENSITIVE_HEADER_KEYS = frozenset(
    {"authorization", "x-api-key", "api-key", "api_key", "proxy-authorization"}
)
_BEARER_PATTERN = re.compile(
    r"(Authorization\s*[:=]\s*[\"']?(?:Bearer|Basic)\s+)([^\s\"',;}\]]+)",
    re.IGNORECASE,
)
_SK_PATTERN = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")
_PCT_UPPER_PATTERN = re.compile(r"%[0-9A-F]{2}")
_OBFUSCATION_GAP = r"[\u200b-\u200f\u2060\ufeff\-\r\n]*"


class MaskedSecret:
    """Wrapper around a secret string that never leaks via str() or repr()."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError("Secret value must be a string")
        self._value = value

    def reveal(self) -> str:
        """Return the raw secret value. Use only when constructing HTTP headers."""
        return self._value

    def __bool__(self) -> bool:
        return bool(self._value)

    def __len__(self) -> int:
        return len(self._value)

    def __str__(self) -> str:
        return REDACTED_PLACEHOLDER

    def __repr__(self) -> str:
        return f"MaskedSecret({REDACTED_PLACEHOLDER!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, MaskedSecret):
            return self._value == other._value
        return False


def _lowercase_percent_hex(encoded: str) -> str:
    return _PCT_UPPER_PATTERN.sub(lambda m: m.group(0).lower(), encoded)


def _build_normalized_pattern(val: str) -> re.Pattern[str]:
    """Match ``val`` case-insensitively even when split by zero-width chars, ``-``, or newlines."""
    stripped = re.sub(_OBFUSCATION_GAP, "", val)
    if not stripped:
        stripped = val
    expr = _OBFUSCATION_GAP.join(re.escape(ch) for ch in stripped)
    return re.compile(expr, re.IGNORECASE)


_B64_LEFT_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/_-"
)
_B64_RIGHT_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=_-"
)


def _redact_b64_token_containing(text: str, inner: str) -> str:
    """O(N) linear-time replacement of any contiguous Base64 token containing ``inner``.

    Left expansion excludes ``=`` so ``key=<b64>`` preserves ``key=``.
    """
    pos = text.find(inner)
    if pos == -1:
        return text
    n = len(text)
    inner_len = len(inner)
    out_parts: list[str] = []
    last_emit = 0
    while pos != -1:
        left = pos
        while left > last_emit and text[left - 1] in _B64_LEFT_CHARS:
            left -= 1
        right = pos + inner_len
        while right < n and text[right] in _B64_RIGHT_CHARS:
            right += 1
        out_parts.append(text[last_emit:left])
        out_parts.append(REDACTED_PLACEHOLDER)
        last_emit = right
        pos = text.find(inner, right)
    out_parts.append(text[last_emit:])
    return "".join(out_parts)


def _derive_variants(secret: str) -> tuple[list[str], list[re.Pattern[str]], list[str]]:
    """Generate exact string variants and normalized/offset regex patterns for a secret."""
    if not secret:
        return [], [], []

    variants: set[str] = {secret}
    patterns: list[re.Pattern[str]] = []
    b64_inners: list[str] = []

    def _add_encodings(val: str) -> None:
        if not val:
            return
        variants.add(val)
        q1 = urllib.parse.quote(val, safe="")
        q2 = urllib.parse.quote_plus(val)
        for q in (q1, q2):
            variants.add(q)
            q_low = _lowercase_percent_hex(q)
            if q_low != q:
                variants.add(q_low)
        b64_std = base64.b64encode(val.encode("utf-8")).decode("ascii")
        b64_url = base64.urlsafe_b64encode(val.encode("utf-8")).decode("ascii")
        for b in (b64_std, b64_std.rstrip("="), b64_url, b64_url.rstrip("=")):
            if len(b) >= _MIN_SPLIT_LEN:
                variants.add(b)

    _add_encodings(secret)
    _add_encodings(f"Bearer {secret}")
    _add_encodings(f":{secret}")
    _add_encodings(f"user:{secret}")

    # Hex and reversed forms (Suggestion 7)
    raw_bytes = secret.encode("utf-8")
    hex_lower = raw_bytes.hex()
    if len(hex_lower) >= _MIN_SPLIT_LEN:
        variants.add(hex_lower)
        variants.add(hex_lower.upper())
    rev = secret[::-1]
    if len(rev) >= _MIN_SPLIT_LEN:
        _add_encodings(rev)

    # Offset-aligned Base64 inner slices (1-byte and 2-byte prefix alignment)
    # so Basic <any_user>:<secret> is caught regardless of username length.
    if len(raw_bytes) >= 12:
        for offset in (0, 1, 2):
            for encoder in (base64.b64encode, base64.urlsafe_b64encode):
                enc = encoder((b"A" * offset) + raw_bytes).decode("ascii").rstrip("=")
                rem = (offset + len(raw_bytes)) % 3
                start = 0 if offset == 0 else 4
                inner = enc[start : (len(enc) - 2 if rem != 0 else len(enc))]
                if len(inner) >= _MIN_SPLIT_LEN:
                    variants.add(inner)
                    if inner not in b64_inners:
                        b64_inners.append(inner)

    # Split halves (first half / second half) when >= 8 chars each.
    mid = len(secret) // 2
    if mid >= _MIN_SPLIT_LEN and (len(secret) - mid) >= _MIN_SPLIT_LEN:
        _add_encodings(secret[:mid])
        _add_encodings(secret[mid:])

    # Three-way splits for long keys (e.g. 86-char Huawei MaaS keys).
    third = len(secret) // 3
    if third >= _MIN_SPLIT_LEN:
        _add_encodings(secret[:third])
        _add_encodings(secret[third : 2 * third])
        _add_encodings(secret[2 * third :])

    # Fixed prefix/suffix + sliding 12-char windows for keys >= 24 chars.
    if len(secret) >= 24:
        for start in range(0, len(secret) - 12 + 1, 6):
            _add_encodings(secret[start : start + 12])
        _add_encodings(secret[-12:])

    # Normalized patterns (case-insensitive + zero-width / '-' / newline tolerant)
    # for full secret, reversed secret, hex, and split halves (>= 12 chars).
    if len(secret) >= 12:
        patterns.append(_build_normalized_pattern(secret))
        patterns.append(_build_normalized_pattern(rev))
        patterns.append(re.compile(re.escape(hex_lower), re.IGNORECASE))
        if mid >= 12 and (len(secret) - mid) >= 12:
            patterns.append(_build_normalized_pattern(secret[:mid]))
            patterns.append(_build_normalized_pattern(secret[mid:]))

    # Sort longest-first so full tokens are replaced before substrings.
    return sorted((v for v in variants if v), key=len, reverse=True), patterns, sorted(b64_inners, key=len, reverse=True)


class SecretRedactor:
    """Redacts registered secret values and auth headers to ``<已隐藏>``."""

    def __init__(self, secrets: Iterable[str | MaskedSecret] = ()) -> None:
        self._raw_secrets: list[str] = []
        self._variants: list[str] = []
        self._patterns: list[re.Pattern[str]] = []
        self._b64_inners: list[str] = []
        for s in secrets:
            self.add_secret(s)

    def add_secret(self, secret: str | MaskedSecret | None) -> None:
        if secret is None:
            return
        raw = secret.reveal() if isinstance(secret, MaskedSecret) else str(secret)
        if not raw or raw in self._raw_secrets:
            return
        self._raw_secrets.append(raw)
        new_variants, new_patterns, new_b64_inners = _derive_variants(raw)
        combined: set[str] = set(self._variants)
        combined.update(new_variants)
        self._variants = sorted(combined, key=len, reverse=True)
        self._patterns.extend(new_patterns)
        combined_b64 = set(self._b64_inners)
        combined_b64.update(new_b64_inners)
        self._b64_inners = sorted(combined_b64, key=len, reverse=True)

    def redact_text(self, text: str) -> str:
        if not text:
            return text
        out = text
        for inner in self._b64_inners:
            if inner in out:
                out = _redact_b64_token_containing(out, inner)
        for pat in self._patterns:
            out = pat.sub(REDACTED_PLACEHOLDER, out)
        for variant in self._variants:
            if variant in out:
                out = out.replace(variant, REDACTED_PLACEHOLDER)
        out = _BEARER_PATTERN.sub(rf"\1{REDACTED_PLACEHOLDER}", out)
        out = _SK_PATTERN.sub(REDACTED_PLACEHOLDER, out)
        return out

    def redact_obj(self, obj: Any) -> Any:
        if isinstance(obj, MaskedSecret):
            return REDACTED_PLACEHOLDER
        if isinstance(obj, str):
            return self.redact_text(obj)
        if isinstance(obj, dict):
            redacted: dict[Any, Any] = {}
            for k, v in obj.items():
                rk = self.redact_text(k) if isinstance(k, str) else k
                if isinstance(k, str) and k.strip().lower() in _SENSITIVE_HEADER_KEYS:
                    redacted[rk] = REDACTED_PLACEHOLDER
                else:
                    redacted[rk] = self.redact_obj(v)
            return redacted
        if isinstance(obj, list):
            return [self.redact_obj(item) for item in obj]
        if isinstance(obj, tuple):
            return [self.redact_obj(item) for item in obj]
        return obj

    def redact_exception(self, exc: BaseException) -> str:
        return self.redact_text(f"{type(exc).__name__}: {exc}")

    def __repr__(self) -> str:
        return f"SecretRedactor(secrets_count={len(self._raw_secrets)})"
