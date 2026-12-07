"""Secret redaction utilities for logs, exceptions, and HTTP error bodies.

Huawei ModelArts MaaS API keys are 86-character opaque strings that do NOT start
with ``sk-``. SecretRedactor therefore redacts by exact secret value (raw,
URL-encoded, Base64-encoded, and split/truncated halves) in addition to standard
Authorization Bearer header patterns.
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
    r"(Authorization\s*[:=]\s*[\"']?Bearer\s+)([^\s\"',;}\]]+)",
    re.IGNORECASE,
)
_SK_PATTERN = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")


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


def _derive_variants(secret: str) -> list[str]:
    """Generate raw, encoded, and split/truncated variants of a secret."""
    if not secret:
        return []

    variants: set[str] = {secret}

    def _add_encodings(val: str) -> None:
        if not val:
            return
        variants.add(val)
        q1 = urllib.parse.quote(val, safe="")
        q2 = urllib.parse.quote_plus(val)
        variants.add(q1)
        variants.add(q2)
        b64_std = base64.b64encode(val.encode("utf-8")).decode("ascii")
        b64_url = base64.urlsafe_b64encode(val.encode("utf-8")).decode("ascii")
        for b in (b64_std, b64_std.rstrip("="), b64_url, b64_url.rstrip("=")):
            if len(b) >= _MIN_SPLIT_LEN:
                variants.add(b)

    _add_encodings(secret)
    _add_encodings(f"Bearer {secret}")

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

    # Fixed prefix/suffix slices (12 chars) for truncated log excerpts.
    if len(secret) >= 24:
        _add_encodings(secret[:12])
        _add_encodings(secret[-12:])

    # Sort longest-first so full tokens are replaced before substrings.
    return sorted((v for v in variants if v), key=len, reverse=True)


class SecretRedactor:
    """Redacts registered secret values and auth headers to ``<已隐藏>``."""

    def __init__(self, secrets: Iterable[str | MaskedSecret] = ()) -> None:
        self._raw_secrets: list[str] = []
        self._variants: list[str] = []
        for s in secrets:
            self.add_secret(s)

    def add_secret(self, secret: str | MaskedSecret | None) -> None:
        if secret is None:
            return
        raw = secret.reveal() if isinstance(secret, MaskedSecret) else str(secret)
        if not raw or raw in self._raw_secrets:
            return
        self._raw_secrets.append(raw)
        combined: set[str] = set(self._variants)
        combined.update(_derive_variants(raw))
        self._variants = sorted(combined, key=len, reverse=True)

    def redact_text(self, text: str) -> str:
        if not text:
            return text
        out = text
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
