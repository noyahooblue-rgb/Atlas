"""Decimal billing ledger, dual-provider usage parser, dynamic token cap,
cross-platform file locking, atomic reserve/settle, conservative fallback,
and crash-safe seek-from-end tail repair + read-only verification.
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, BinaryIO, Callable, Mapping, Sequence

from .config import (
    DEFAULT_INPUT_TOKEN_FIXED_OVERHEAD,
    DEFAULT_INPUT_TOKEN_PER_MESSAGE_OVERHEAD,
    DEFAULT_MAX_CRASH_REPAIR_DISCARD_BYTES,
    BudgetConfig,
    PricingConfig,
    ProviderPrice,
)

ONE_MILLION = Decimal("1000000")
UNKNOWN_USAGE_WARNING = "用量字段不认识"
CONSERVATIVE_SETTLEMENT_NOTE = "按预扣保守结算"
MAX_CRASH_REPAIR_DISCARD_BYTES = DEFAULT_MAX_CRASH_REPAIR_DISCARD_BYTES
KNOWN_LEDGER_ENTRY_TYPES = frozenset(
    {"reserve", "settle", "release", "run_outcome", "crash_repair"}
)
MAX_LEDGER_COST_CNY = Decimal("1000000")  # 1e6 CNY upper-bound sanity cap

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class LedgerCorruptionError(RuntimeError):
    """Raised when a corrupted or non-object JSON line is found in the ledger."""


def _is_windows_lock_contention(exc: OSError) -> bool:
    winerr = getattr(exc, "winerror", None)
    return exc.errno in (errno.EACCES, errno.EAGAIN) or winerr in (32, 33)


class FileLock:
    """Cross-platform advisory file lock (fcntl on POSIX, msvcrt on Windows)."""

    def __init__(self, lock_path: Path, timeout: float = 30.0) -> None:
        self.lock_path = lock_path
        self.timeout = timeout
        self._fd: int | None = None

    def __enter__(self) -> "FileLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        self._fd = fd
        if os.name == "nt":
            if os.fstat(fd).st_size == 0:
                try:
                    os.write(fd, b"0")
                except OSError:
                    # Another process may already hold a lock on byte 0.
                    pass
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if not _is_windows_lock_contention(exc):
                        os.close(fd)
                        self._fd = None
                        raise
                    if time.monotonic() >= deadline:
                        os.close(fd)
                        self._fd = None
                        raise TimeoutError(
                            f"Timed out acquiring lock {self.lock_path}"
                        )
                    time.sleep(0.01)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x3000 <= code <= 0x303F
        or 0xFF00 <= code <= 0xFFEF
    )


def _extract_text(obj: Any) -> str:
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, Mapping):
        parts: list[str] = []
        for k, v in obj.items():
            if k == "content" and isinstance(v, str):
                parts.append(v)
            elif k in ("content", "arguments", "name", "text"):
                parts.append(_extract_text(v))
            elif isinstance(v, (list, dict)):
                parts.append(_extract_text(v))
        return "".join(parts)
    if isinstance(obj, (list, tuple)):
        return "".join(_extract_text(item) for item in obj)
    return str(obj)


def estimate_input_tokens(
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None = None,
    *,
    fixed_overhead: int = DEFAULT_INPUT_TOKEN_FIXED_OVERHEAD,
    per_message_overhead: int = DEFAULT_INPUT_TOKEN_PER_MESSAGE_OVERHEAD,
) -> int:
    """Conservative input token estimate: CJK 1 char = 1 token, other 3 chars = 1 token,
    plus configurable chat-template fixed and per-message overhead.
    """
    text = _extract_text(messages)
    if tools:
        text += json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
    if not text and not messages:
        return 0
    cjk_count = sum(1 for ch in text if _is_cjk(ch))
    other_count = len(text) - cjk_count
    est_by_class = cjk_count + math.ceil(other_count / 3)
    est_flat = math.ceil(len(text) / 3)
    base = max(est_by_class, est_flat)
    overhead = max(0, fixed_overhead) + len(messages) * max(0, per_message_overhead)
    return base + overhead


def is_peak_utc(dt: datetime) -> bool:
    """DeepSeek peak hours: UTC Mon-Fri 01:00-04:00 and 06:00-10:00."""
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    if utc_dt.weekday() >= 5:
        return False
    hour = utc_dt.hour
    return (1 <= hour < 4) or (6 <= hour < 10)


@dataclass(frozen=True)
class ParsedUsage:
    """Normalized usage parsed from either Huawei MaaS or DeepSeek response."""

    hit_tokens: int
    miss_tokens: int
    output_tokens: int
    reasoning_tokens: int
    prompt_tokens: int
    total_tokens: int
    schema: str  # "huawei_maas" | "deepseek" | "unknown"
    warning: str | None = None


def validate_positive_int_tokens(
    value: Any, field: str = "requested_max_completion_tokens"
) -> int:
    """Require an int >= 1 and explicitly reject bool/str/float/None."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(
            f"{field} 必须是 >= 1 的整数（拒绝布尔值/负数/零/非整数），收到: {value!r}"
        )
    return value


def _nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int) and val >= 0:
        return val
    return None


def parse_usage(
    usage: Mapping[str, Any] | None,
    fallback_input_tokens: int = 0,
) -> ParsedUsage:
    """Parse Huawei MaaS or DeepSeek usage dict without double-billing reasoning_tokens."""
    if not isinstance(usage, Mapping) or not usage:
        return ParsedUsage(
            hit_tokens=0,
            miss_tokens=max(0, fallback_input_tokens),
            output_tokens=0,
            reasoning_tokens=0,
            prompt_tokens=max(0, fallback_input_tokens),
            total_tokens=max(0, fallback_input_tokens),
            schema="unknown",
            warning=UNKNOWN_USAGE_WARNING,
        )

    comp = _nonneg_int(usage.get("completion_tokens"))
    reasoning = 0
    comp_details = usage.get("completion_tokens_details")
    if isinstance(comp_details, Mapping):
        r = _nonneg_int(comp_details.get("reasoning_tokens"))
        if r is not None:
            reasoning = r

    # 1. DeepSeek explicit cache hit/miss schema
    ds_hit = _nonneg_int(usage.get("prompt_cache_hit_tokens"))
    ds_miss = _nonneg_int(usage.get("prompt_cache_miss_tokens"))
    if ds_hit is not None and ds_miss is not None and comp is not None:
        prompt_total = _nonneg_int(usage.get("prompt_tokens"))
        if prompt_total is None:
            prompt_total = ds_hit + ds_miss
        total_tok = _nonneg_int(usage.get("total_tokens"))
        if total_tok is None:
            total_tok = prompt_total + comp
        return ParsedUsage(
            hit_tokens=ds_hit,
            miss_tokens=ds_miss,
            output_tokens=comp,
            reasoning_tokens=reasoning,
            prompt_tokens=prompt_total,
            total_tokens=total_tok,
            schema="deepseek",
            warning=None,
        )

    # 2. Huawei ModelArts MaaS / OpenAI standard schema
    prompt = _nonneg_int(usage.get("prompt_tokens"))
    if prompt is not None and comp is not None:
        cached = 0
        prompt_details = usage.get("prompt_tokens_details")
        if isinstance(prompt_details, Mapping):
            c = _nonneg_int(prompt_details.get("cached_tokens"))
            if c is not None:
                cached = min(c, prompt)
        miss = max(0, prompt - cached)
        total_tok = _nonneg_int(usage.get("total_tokens"))
        if total_tok is None:
            total_tok = prompt + comp
        return ParsedUsage(
            hit_tokens=cached,
            miss_tokens=miss,
            output_tokens=comp,
            reasoning_tokens=reasoning,
            prompt_tokens=prompt,
            total_tokens=total_tok,
            schema="huawei_maas",
            warning=None,
        )

    # 3. Unknown / unrecognized usage fields -> conservative fallback at highest rate
    candidate_in = (
        _nonneg_int(usage.get("prompt_tokens"))
        or _nonneg_int(usage.get("input_tokens"))
        or _nonneg_int(usage.get("total_tokens"))
        or max(0, fallback_input_tokens)
    )
    candidate_out = _nonneg_int(usage.get("completion_tokens")) or _nonneg_int(
        usage.get("output_tokens")
    ) or 0
    return ParsedUsage(
        hit_tokens=0,
        miss_tokens=candidate_in,
        output_tokens=candidate_out,
        reasoning_tokens=reasoning,
        prompt_tokens=candidate_in,
        total_tokens=candidate_in + candidate_out,
        schema="unknown",
        warning=UNKNOWN_USAGE_WARNING,
    )


def calculate_cost_cny(
    parsed: ParsedUsage,
    pricing: PricingConfig,
    provider: str,
    now_utc: datetime | None = None,
) -> tuple[Decimal, bool]:
    """Compute exact CNY cost as Decimal. Returns ``(cost_cny, peak_flag)``."""
    price: ProviderPrice = pricing.get(provider)
    ts = now_utc or datetime.now(timezone.utc)
    peak = is_peak_utc(ts)

    if parsed.warning == UNKNOWN_USAGE_WARNING:
        miss_rate = max(price.miss_input_per_m, price.hit_input_per_m)
        hit_rate = miss_rate
        out_rate = price.output_per_m
    else:
        multiplier = Decimal("1")
        if price.peak_enabled and not peak:
            multiplier = price.off_peak_discount
        miss_rate = price.miss_input_per_m * multiplier
        hit_rate = price.hit_input_per_m * multiplier
        out_rate = price.output_per_m * multiplier

    cost = (
        Decimal(parsed.miss_tokens) * miss_rate
        + Decimal(parsed.hit_tokens) * hit_rate
        + Decimal(parsed.output_tokens) * out_rate
    ) / ONE_MILLION
    return cost, peak


@dataclass(frozen=True)
class SettlementResult:
    """Detailed result of settling a reservation."""

    actual_cost_cny: Decimal
    reserved_cost_cny: Decimal
    is_peak_utc: bool
    over_reservation: bool
    over_reservation_cny: Decimal
    completion_cap_exceeded: bool = False
    conservative_settlement: bool = False
    settlement_note: str | None = None


@dataclass(frozen=True)
class BudgetReport:
    """Structured budget status / stop report."""

    experiment_id: str
    reason: str
    total_spent_cny: Decimal
    total_cap_cny: Decimal
    total_remaining_cny: Decimal
    experiment_spent_cny: Decimal
    experiment_cap_cny: Decimal
    experiment_stop_line_cny: Decimal
    experiment_remaining_to_stop_cny: Decimal
    completed_runs: int
    failed_runs: int
    effective_total_cap_cny: Decimal | None = None
    over_reservation_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        eff_total = (
            self.effective_total_cap_cny
            if self.effective_total_cap_cny is not None
            else self.total_cap_cny
        )
        return {
            "report_type": "预算停止报告",
            "experiment_id": self.experiment_id,
            "reason": self.reason,
            "total_spent_cny": str(self.total_spent_cny),
            "total_cap_cny": str(self.total_cap_cny),
            "effective_total_cap_cny": str(eff_total),
            "total_remaining_cny": str(self.total_remaining_cny),
            "experiment_spent_cny": str(self.experiment_spent_cny),
            "experiment_cap_cny": str(self.experiment_cap_cny),
            "experiment_stop_line_cny": str(self.experiment_stop_line_cny),
            "experiment_remaining_to_stop_cny": str(
                self.experiment_remaining_to_stop_cny
            ),
            "completed_runs": self.completed_runs,
            "failed_runs": self.failed_runs,
            "over_reservation_count": self.over_reservation_count,
        }

    def format_text(self) -> str:
        eff_total = (
            self.effective_total_cap_cny
            if self.effective_total_cap_cny is not None
            else self.total_cap_cny
        )
        return (
            f"=== 预算停止报告 ({self.experiment_id}) ===\n"
            f"停止原因: {self.reason}\n"
            f"实验已花: {self.experiment_spent_cny} CNY / 停止线 {self.experiment_stop_line_cny} CNY "
            f"(实验上限 {self.experiment_cap_cny} CNY, 距停止线剩余 {self.experiment_remaining_to_stop_cny} CNY)\n"
            f"总计已花: {self.total_spent_cny} CNY / 硬线 {eff_total} CNY "
            f"(名义总上限 {self.total_cap_cny} CNY, 距硬线剩余 {self.total_remaining_cny} CNY)\n"
            f"已完成轮次: {self.completed_runs} (失败轮次: {self.failed_runs}, "
            f"超预扣次数: {self.over_reservation_count})"
        )


class BudgetStoppedError(RuntimeError):
    """Raised when a request is blocked by budget circuit-breaker rules."""

    def __init__(
        self, report: BudgetReport, triggering_result: Any = None
    ) -> None:
        self.report = report
        self.triggering_result = triggering_result
        super().__init__(report.format_text())


@dataclass(frozen=True)
class Reservation:
    """Pre-reserved worst-case budget slice for an in-flight request."""

    reservation_id: str
    experiment_id: str
    run_id: str
    provider: str
    est_input_tokens: int
    requested_max_completion_tokens: int
    effective_max_completion_tokens: int
    reserved_cost_cny: Decimal
    was_shrunk: bool
    model: str = ""
    max_tokens_param: str = ""


@dataclass(frozen=True)
class LedgerSnapshot:
    """Aggregated state reconstructed from ledger.jsonl."""

    total_spent_cny: Decimal
    experiment_spent_cny: dict[str, Decimal]
    run_spent_cny: dict[tuple[str, str], Decimal]
    completed_runs_by_exp: dict[str, int]
    failed_runs_by_exp: dict[str, int]
    over_reservations_by_exp: dict[str, int]
    cap_exceeded_experiments: frozenset[str]
    open_reservations: dict[str, dict[str, Any]]
    cap_exceeded_profiles: frozenset[tuple[str, str, str]] = frozenset()
    trailing_partial_bytes: int = 0


def _append_jsonl_fsync(path: Path, record: Mapping[str, Any]) -> None:
    """Append a single JSONL record with flush+fsync (caller handles crash-repair under lock)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


def _is_complete_json_object(raw: bytes) -> bool:
    if not raw or b"\x00" in raw:
        return False
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(obj, dict)


def _find_trailing_unterminated_slice(
    f: BinaryIO,
    file_size: int,
    max_discard_bytes: int,
) -> tuple[int, bytes] | None:
    """Seek to EOF to check the last byte; only scan backward if not ``\\n``.

    Returns ``None`` when the file is empty or cleanly ends with ``\\n``.
    Otherwise returns ``(good_len, trailing_bytes)`` where ``good_len`` is the
    byte offset immediately after the last ``\\n`` (or 0 if no ``\\n`` exists).
    Raises ``LedgerCorruptionError`` if the trailing slice exceeds
    ``max_discard_bytes``.
    """
    if file_size == 0:
        return None
    f.seek(file_size - 1)
    if f.read(1) == b"\n":
        return None

    chunk_size = 65536
    pos = file_size
    while pos > 0:
        step = min(chunk_size, pos)
        new_pos = pos - step
        f.seek(new_pos)
        buf = f.read(step)
        nl_idx = buf.rfind(b"\n")
        if nl_idx != -1:
            good_len = new_pos + nl_idx + 1
            discard_len = file_size - good_len
            if discard_len > max_discard_bytes:
                raise LedgerCorruptionError(
                    f"末尾残片大小 {discard_len} 字节超过安全上限 {max_discard_bytes} 字节，"
                    "拒绝静默截断，请先运行 verify 并人工核查"
                )
            f.seek(good_len)
            return good_len, f.read(discard_len)
        pos = new_pos
        if (file_size - pos) > max_discard_bytes:
            raise LedgerCorruptionError(
                f"末尾残片超过安全上限 {max_discard_bytes} 字节且未找到换行符，"
                "拒绝静默截断，请先运行 verify 并人工核查"
            )

    if file_size > max_discard_bytes:
        raise LedgerCorruptionError(
            f"非空文件大小 {file_size} 字节超过安全上限 {max_discard_bytes} 字节且无换行符，"
            "拒绝静默截断"
        )
    f.seek(0)
    return 0, f.read(file_size)


def repair_trailing_partial_line(
    path: Path,
    *,
    write_crash_record: bool = False,
    now_utc: datetime | None = None,
    max_discard_bytes: int = MAX_CRASH_REPAIR_DISCARD_BYTES,
) -> dict[str, Any] | None:
    """Seek-from-end crash repair for an unterminated trailing line (must hold FileLock).

    - O(1) seek to last byte when the file already ends with ``\\n`` (never reads
      the whole file).
    - If the trailing bytes form a complete valid JSON object missing only ``\\n``,
      appends ``\\n`` in place without discarding or quarantining.
    - If the trailing bytes are invalid/incomplete AND either no ``\\n`` exists in
      a non-empty file (would truncate to 0) OR the slice exceeds
      ``max_discard_bytes``, raises ``LedgerCorruptionError``.
    - Otherwise saves the trailing bytes verbatim to sibling
      ``<path.name>.crash-<UTC>``, truncates ``path`` to ``good_len`` + fsync,
      and (when ``write_crash_record=True``) appends a ``crash_repair`` record.
    """
    if not path.exists():
        return None

    with open(path, "r+b") as pf:
        pf.seek(0, os.SEEK_END)
        file_size = pf.tell()
        found = _find_trailing_unterminated_slice(pf, file_size, max_discard_bytes)
        if found is None:
            return None

        good_len, trailing = found
        if _is_complete_json_object(trailing):
            pf.seek(0, os.SEEK_END)
            pf.write(b"\n")
            pf.flush()
            os.fsync(pf.fileno())
            return {
                "entry_type": "newline_repair",
                "repaired_bytes": len(trailing),
            }

        if good_len == 0:
            raise LedgerCorruptionError(
                "非空账本/日志未找到任何换行符且末尾内容非合法 JSON 对象，"
                "拒绝截断为 0 字节，请运行 verify 人工核查"
            )

        ts = now_utc or datetime.now(timezone.utc)
        ts_tag = ts.strftime("%Y%m%dT%H%M%S%fZ")
        crash_path = path.with_name(f"{path.name}.crash-{ts_tag}")
        suffix = 1
        while crash_path.exists():
            crash_path = path.with_name(f"{path.name}.crash-{ts_tag}-{suffix}")
            suffix += 1

        with open(crash_path, "wb") as cf:
            cf.write(trailing)
            cf.flush()
            os.fsync(cf.fileno())

        pf.truncate(good_len)
        pf.flush()
        os.fsync(pf.fileno())

    repair_rec = {
        "entry_type": "crash_repair",
        "timestamp_utc": ts.isoformat(),
        "discarded_bytes": len(trailing),
        "discarded_sha256": hashlib.sha256(trailing).hexdigest(),
        "crash_file": crash_path.name,
    }
    if write_crash_record:
        _append_jsonl_fsync(path, repair_rec)
    return repair_rec



def _check_nonempty_str(val: Any, field: str, etype: str) -> str | None:
    if not isinstance(val, str) or not val.strip():
        return f"{etype} 字段 {field} 必须是非空字符串"
    return None


def _check_finite_decimal(val: Any, field: str) -> str | None:
    if val is None or isinstance(val, bool):
        return f"字段 {field} 缺失或类型无效"
    try:
        d = Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return f"字段 {field} 不是合法数值: {val!r}"
    if not d.is_finite():
        return f"字段 {field} 不是有限数值: {val!r}"
    if d < Decimal("0"):
        return f"字段 {field} 不能为负数: {val!r}"
    if d > MAX_LEDGER_COST_CNY:
        return f"字段 {field} 超过合理上限 ({MAX_LEDGER_COST_CNY}): {val!r}"
    return None


def _validate_ledger_record(
    rec: Mapping[str, Any],
    *,
    seen_reserve_ids: Mapping[str, Any] | set[str] | frozenset[str] | None = None,
) -> str | None:
    """Validate entry_type, required non-empty string fields, and bounded non-negative
    Decimal amounts for ledger records.
    """
    etype = rec.get("entry_type")
    if not isinstance(etype, str) or etype not in KNOWN_LEDGER_ENTRY_TYPES:
        return f"未知或无效的 entry_type: {etype!r}"
    if etype == "reserve":
        for req in ("reservation_id", "experiment_id", "run_id"):
            err = _check_nonempty_str(rec.get(req), req, "reserve")
            if err:
                return err
        return _check_finite_decimal(rec.get("reserved_cost_cny"), "reserved_cost_cny")
    if etype == "settle":
        for req in ("reservation_id", "experiment_id"):
            err = _check_nonempty_str(rec.get(req), req, "settle")
            if err:
                return err
        if "run_id" in rec and rec["run_id"] is not None:
            err = _check_nonempty_str(rec.get("run_id"), "run_id", "settle")
            if err:
                return err
        if (
            seen_reserve_ids is not None
            and rec["reservation_id"] not in seen_reserve_ids
        ):
            err = _check_nonempty_str(rec.get("run_id"), "run_id", "settle")
            if err:
                return f"无对应 reserve 的 {err}"
        err = _check_finite_decimal(rec.get("actual_cost_cny"), "actual_cost_cny")
        if err:
            return err
        if rec.get("reserved_cost_cny") is not None:
            return _check_finite_decimal(rec["reserved_cost_cny"], "reserved_cost_cny")
        return None
    if etype == "release":
        for req in ("reservation_id", "experiment_id"):
            err = _check_nonempty_str(rec.get(req), req, "release")
            if err:
                return err
        if "run_id" in rec and rec["run_id"] is not None:
            err = _check_nonempty_str(rec.get("run_id"), "run_id", "release")
            if err:
                return err
        if (
            seen_reserve_ids is not None
            and rec["reservation_id"] not in seen_reserve_ids
        ):
            err = _check_nonempty_str(rec.get("run_id"), "run_id", "release")
            if err:
                return f"无对应 reserve 的 {err}"
        if rec.get("actual_cost_cny") is not None:
            err = _check_finite_decimal(rec["actual_cost_cny"], "actual_cost_cny")
            if err:
                return err
        if rec.get("reserved_cost_cny") is not None:
            return _check_finite_decimal(rec["reserved_cost_cny"], "reserved_cost_cny")
        return None
    if etype == "run_outcome":
        for req in ("experiment_id", "run_id", "status"):
            err = _check_nonempty_str(rec.get(req), req, "run_outcome")
            if err:
                return err
        return None
    return None


def verify_jsonl_file(
    path: str | Path,
    *,
    max_discard_bytes: int = MAX_CRASH_REPAIR_DISCARD_BYTES,
    check_ledger_schema: bool = False,
) -> dict[str, Any]:
    """Strictly read-only integrity check for ledger.jsonl or rawlog.jsonl."""
    p = Path(path)
    if not p.exists():
        return {
            "path": str(p),
            "exists": False,
            "ok": False,
            "status": "missing",
            "total_lines": 0,
            "valid_lines": 0,
            "corrupted_lines": [],
            "trailing_partial_bytes": 0,
            "trailing_missing_newline_valid_json": False,
            "error": "文件不存在，请检查路径是否正确",
        }

    corrupted_lines: list[dict[str, Any]] = []
    trailing_partial_bytes = 0
    trailing_missing_newline_valid = False
    file_level_error: str | None = None

    with open(p, "rb") as bf:
        bf.seek(0, os.SEEK_END)
        file_size = bf.tell()
        good_len = file_size
        try:
            found = _find_trailing_unterminated_slice(bf, file_size, max_discard_bytes)
        except LedgerCorruptionError as exc:
            found = None
            file_level_error = str(exc)

        if found is not None:
            g_len, trailing = found
            if _is_complete_json_object(trailing):
                trailing_missing_newline_valid = True
            elif g_len == 0:
                file_level_error = (
                    "非空文件未找到任何换行符且内容非合法 JSON 对象"
                )
            else:
                good_len = g_len
                trailing_partial_bytes = len(trailing)

    valid_lines = 0
    total_lines = 0
    seen_reserve_ids: set[str] = set()
    if file_level_error is None:
        with open(p, "rb") as bf:
            raw_prefix = bf.read(good_len)
        for idx, raw_line_bytes in enumerate(raw_prefix.split(b"\n"), start=1):
            if not raw_line_bytes.strip():
                continue
            total_lines += 1
            try:
                line = raw_line_bytes.decode("utf-8").strip()
            except UnicodeDecodeError as exc:
                corrupted_lines.append({"line": idx, "error": f"UTF-8 decode error: {exc}"})
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                corrupted_lines.append({"line": idx, "error": str(exc)})
                continue
            if not isinstance(rec, dict):
                corrupted_lines.append({"line": idx, "error": "JSON line is not an object"})
                continue
            if check_ledger_schema:
                schema_err = _validate_ledger_record(
                    rec, seen_reserve_ids=seen_reserve_ids
                )
                if schema_err is not None:
                    corrupted_lines.append({"line": idx, "error": schema_err})
                    continue
                if rec.get("entry_type") == "reserve":
                    seen_reserve_ids.add(rec["reservation_id"])
            valid_lines += 1

    ok = (
        file_level_error is None
        and not corrupted_lines
        and trailing_partial_bytes == 0
    )
    if file_level_error is not None or corrupted_lines:
        status = "corrupted"
    elif trailing_partial_bytes > 0 or trailing_missing_newline_valid:
        status = "warning_trailing_unterminated"
    else:
        status = "ok"

    return {
        "path": str(p),
        "exists": True,
        "ok": ok,
        "status": status,
        "total_lines": total_lines,
        "valid_lines": valid_lines,
        "corrupted_lines": corrupted_lines,
        "trailing_partial_bytes": trailing_partial_bytes,
        "trailing_missing_newline_valid_json": trailing_missing_newline_valid,
        "error": file_level_error,
    }


class BudgetLedger:
    """Durable, multi-process safe budget ledger with atomic reserve/settle."""

    def __init__(
        self,
        ledger_path: str | Path,
        budget: BudgetConfig,
        pricing: PricingConfig,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.ledger_path = Path(ledger_path)
        self.lock_path = Path(f"{self.ledger_path}.lock")
        self.budget = budget
        self.pricing = pricing
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _now(self) -> datetime:
        return self._clock()

    def _repair_unlocked(self) -> dict[str, Any] | None:
        return repair_trailing_partial_line(
            self.ledger_path,
            write_crash_record=True,
            now_utc=self._now(),
            max_discard_bytes=self.budget.max_crash_repair_discard_bytes,
        )

    def _read_snapshot_unlocked(self, *, repair: bool = False) -> LedgerSnapshot:
        reserves: dict[str, dict[str, Any]] = {}
        settled: dict[str, dict[str, Any]] = {}
        run_status: dict[tuple[str, str], str] = {}
        trailing_partial_bytes = 0

        if self.ledger_path.exists():
            if repair:
                self._repair_unlocked()
                with open(self.ledger_path, "rb") as bf:
                    raw_bytes = bf.read()
            else:
                # Strictly read-only path: NEVER truncate or write to disk.
                with open(self.ledger_path, "rb") as bf:
                    bf.seek(0, os.SEEK_END)
                    file_size = bf.tell()
                    found = _find_trailing_unterminated_slice(
                        bf, file_size, self.budget.max_crash_repair_discard_bytes
                    )
                    if found is None:
                        read_len = file_size
                    else:
                        g_len, trailing = found
                        if _is_complete_json_object(trailing):
                            read_len = file_size
                        elif g_len == 0:
                            raise LedgerCorruptionError(
                                "非空账本未找到任何换行符且内容非合法 JSON 对象，拒绝启动以防少记"
                            )
                        else:
                            read_len = g_len
                            trailing_partial_bytes = len(trailing)
                    bf.seek(0)
                    raw_bytes = bf.read(read_len)

            for idx, raw_line_bytes in enumerate(raw_bytes.split(b"\n")):
                if not raw_line_bytes.strip():
                    continue
                try:
                    line = raw_line_bytes.decode("utf-8").strip()
                except UnicodeDecodeError as exc:
                    raise LedgerCorruptionError(
                        f"账本第 {idx + 1} 行 UTF-8 解码失败，拒绝启动以防少记: {exc}"
                    ) from exc
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise LedgerCorruptionError(
                        f"账本第 {idx + 1} 行 JSON 损坏，拒绝启动以防少记: {exc}"
                    ) from exc
                if not isinstance(rec, dict):
                    raise LedgerCorruptionError(
                        f"账本第 {idx + 1} 行非 JSON 对象，拒绝启动以防少记"
                    )
                schema_err = _validate_ledger_record(rec, seen_reserve_ids=reserves)
                if schema_err is not None:
                    raise LedgerCorruptionError(
                        f"账本第 {idx + 1} 行字段无效，拒绝启动以防少记: {schema_err}"
                    )
                etype = rec.get("entry_type")
                if etype == "reserve":
                    reserves[rec["reservation_id"]] = rec
                elif etype in ("settle", "release"):
                    settled[rec["reservation_id"]] = rec
                elif etype == "run_outcome":
                    key = (str(rec["experiment_id"]), str(rec["run_id"]))
                    run_status[key] = str(rec["status"])

        total_spent = Decimal("0")
        exp_spent: dict[str, Decimal] = {}
        run_spent: dict[tuple[str, str], Decimal] = {}
        over_by_exp: dict[str, int] = {}
        cap_exceeded_exps: set[str] = set()
        cap_exceeded_profiles: set[tuple[str, str, str]] = set()
        open_res: dict[str, dict[str, Any]] = {}

        def _record_cap_exceeded(srec: Mapping[str, Any], res: Mapping[str, Any] | None) -> None:
            exp_id = str(srec["experiment_id"])
            cap_exceeded_exps.add(exp_id)
            prov = str(srec.get("provider") or (res.get("provider") if res else "") or "")
            mod = str(srec.get("model") or (res.get("model") if res else "") or "")
            param = str(
                srec.get("max_tokens_param")
                or (res.get("max_tokens_param") if res else "")
                or ""
            )
            if prov and mod and param:
                cap_exceeded_profiles.add((prov, mod, param))

        try:
            for res_id, res in reserves.items():
                exp_id = str(res["experiment_id"])
                run_id = str(res["run_id"])
                run_key = (exp_id, run_id)
                if res_id in settled:
                    srec = settled[res_id]
                    cost = Decimal(str(srec.get("actual_cost_cny", "0")))
                    if srec.get("over_reservation"):
                        over_by_exp[exp_id] = over_by_exp.get(exp_id, 0) + 1
                    if srec.get("completion_cap_exceeded"):
                        _record_cap_exceeded(srec, res)
                else:
                    cost = Decimal(str(res["reserved_cost_cny"]))
                    open_res[res_id] = res
                total_spent += cost
                exp_spent[exp_id] = exp_spent.get(exp_id, Decimal("0")) + cost
                run_spent[run_key] = run_spent.get(run_key, Decimal("0")) + cost

            for res_id, srec in settled.items():
                if res_id not in reserves:
                    exp_id = str(srec["experiment_id"])
                    run_id = str(srec["run_id"])
                    run_key = (exp_id, run_id)
                    cost = Decimal(str(srec.get("actual_cost_cny", "0")))
                    if srec.get("over_reservation"):
                        over_by_exp[exp_id] = over_by_exp.get(exp_id, 0) + 1
                    if srec.get("completion_cap_exceeded"):
                        _record_cap_exceeded(srec, None)
                    total_spent += cost
                    exp_spent[exp_id] = exp_spent.get(exp_id, Decimal("0")) + cost
                    run_spent[run_key] = run_spent.get(run_key, Decimal("0")) + cost
        except (KeyError, ValueError, TypeError, InvalidOperation) as exc:
            raise LedgerCorruptionError(
                f"账本回放失败（记录字段损坏），拒绝启动以防少记: {exc}"
            ) from exc

        completed_by_exp: dict[str, int] = {}
        failed_by_exp: dict[str, int] = {}
        for (exp_id, _run_id), st in run_status.items():
            if st == "ok":
                completed_by_exp[exp_id] = completed_by_exp.get(exp_id, 0) + 1
            elif st == "failed":
                failed_by_exp[exp_id] = failed_by_exp.get(exp_id, 0) + 1

        return LedgerSnapshot(
            total_spent_cny=total_spent,
            experiment_spent_cny=exp_spent,
            run_spent_cny=run_spent,
            completed_runs_by_exp=completed_by_exp,
            failed_runs_by_exp=failed_by_exp,
            over_reservations_by_exp=over_by_exp,
            cap_exceeded_experiments=frozenset(cap_exceeded_exps),
            open_reservations=open_res,
            cap_exceeded_profiles=frozenset(cap_exceeded_profiles),
            trailing_partial_bytes=trailing_partial_bytes,
        )

    def snapshot(self) -> LedgerSnapshot:
        """Strictly read-only snapshot; never truncates or mutates ledger.jsonl."""
        with FileLock(self.lock_path):
            return self._read_snapshot_unlocked(repair=False)

    def build_report(
        self, experiment_id: str, reason: str, snap: LedgerSnapshot | None = None
    ) -> BudgetReport:
        st = snap if snap is not None else self.snapshot()
        exp_cap = self.budget.experiment_cap(experiment_id)
        exp_stop = self.budget.experiment_stop_line(experiment_id)
        exp_spent = st.experiment_spent_cny.get(experiment_id, Decimal("0"))
        eff_total = self.budget.effective_total_cap()
        return BudgetReport(
            experiment_id=experiment_id,
            reason=reason,
            total_spent_cny=st.total_spent_cny,
            total_cap_cny=self.budget.total_cap_cny,
            effective_total_cap_cny=eff_total,
            total_remaining_cny=max(Decimal("0"), eff_total - st.total_spent_cny),
            experiment_spent_cny=exp_spent,
            experiment_cap_cny=exp_cap,
            experiment_stop_line_cny=exp_stop,
            experiment_remaining_to_stop_cny=max(Decimal("0"), exp_stop - exp_spent),
            completed_runs=st.completed_runs_by_exp.get(experiment_id, 0),
            failed_runs=st.failed_runs_by_exp.get(experiment_id, 0),
            over_reservation_count=st.over_reservations_by_exp.get(experiment_id, 0),
        )

    def reconcile_from_rawlog(self, rawlog_path: str | Path) -> int:
        """On startup, settle any open reservation whose response exists in rawlog.

        Recovers both exact actual cost (preventing under-billing when actual >
        reserved) and ``completion_cap_exceeded`` / profile flags.
        """
        rpath = Path(rawlog_path)
        if not rpath.exists():
            return 0

        with FileLock(self.lock_path):
            snap = self._read_snapshot_unlocked(repair=True)
            if not snap.open_reservations:
                return 0

            raw_by_res: dict[str, dict[str, Any]] = {}
            with FileLock(Path(f"{rpath}.lock")):
                with open(rpath, "r", encoding="utf-8", errors="replace") as f:
                    for raw_line in f:
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        rid = rec.get("reservation_id")
                        if rid in snap.open_reservations:
                            raw_by_res[rid] = rec

            reconciled = 0
            for rid, res in snap.open_reservations.items():
                raw_rec = raw_by_res.get(rid)
                if not raw_rec:
                    continue
                if raw_rec.get("cost_cny") is not None:
                    actual_cost = Decimal(str(raw_rec["cost_cny"]))
                    reserved_cost = Decimal(str(res["reserved_cost_cny"]))
                    cap_exceeded = bool(raw_rec.get("completion_cap_exceeded", False))
                    over_res = (actual_cost > reserved_cost) or cap_exceeded
                    over_cny = (
                        (actual_cost - reserved_cost)
                        if actual_cost > reserved_cost
                        else Decimal("0")
                    )
                    entry = {
                        "entry_type": "settle",
                        "timestamp_utc": self._now().isoformat(),
                        "reservation_id": rid,
                        "experiment_id": res["experiment_id"],
                        "run_id": res["run_id"],
                        "provider": res["provider"],
                        "model": raw_rec.get("request_model") or res.get("model", ""),
                        "max_tokens_param": raw_rec.get("max_tokens_param")
                        or res.get("max_tokens_param", ""),
                        "reserved_cost_cny": str(reserved_cost),
                        "actual_cost_cny": str(actual_cost),
                        "over_reservation": over_res,
                        "over_reservation_cny": str(over_cny),
                        "completion_cap_exceeded": cap_exceeded,
                        "conservative_settlement": bool(
                            raw_rec.get("conservative_settlement", False)
                        ),
                        "reconciled_from_rawlog": True,
                    }
                    _append_jsonl_fsync(self.ledger_path, entry)
                    reconciled += 1
            return reconciled

    def reserve_for_request(
        self,
        experiment_id: str,
        run_id: str,
        provider: str,
        messages: Sequence[Mapping[str, Any]],
        requested_max_completion_tokens: int,
        tools: Sequence[Mapping[str, Any]] | None = None,
        model: str = "",
        max_tokens_param: str = "",
        min_completion_tokens: int | None = None,
    ) -> Reservation:
        """Atomically check 3-tier budget caps (with 2% total safety margin,
        experiment & global profile output-cap-violation stop, and over-reservation
        breaker), dynamically shrink max_completion_tokens, and persist a worst-case
        reservation.
        """
        requested_max_completion_tokens = validate_positive_int_tokens(
            requested_max_completion_tokens, "requested_max_completion_tokens"
        )
        effective_min_tokens = (
            validate_positive_int_tokens(min_completion_tokens, "min_completion_tokens")
            if min_completion_tokens is not None
            else self.budget.min_completion_tokens
        )
        price = self.pricing.get(provider)
        est_input = estimate_input_tokens(
            messages,
            tools=tools,
            fixed_overhead=self.budget.input_token_fixed_overhead,
            per_message_overhead=self.budget.input_token_per_message_overhead,
        )
        worst_miss = max(price.miss_input_per_m, price.hit_input_per_m)
        worst_output = price.output_per_m
        input_worst_cost = (Decimal(est_input) * worst_miss) / ONE_MILLION

        with FileLock(self.lock_path):
            snap = self._read_snapshot_unlocked(repair=True)
            eff_total = self.budget.effective_total_cap()
            exp_stop = self.budget.experiment_stop_line(experiment_id)
            exp_spent = snap.experiment_spent_cny.get(experiment_id, Decimal("0"))
            run_spent = snap.run_spent_cny.get((experiment_id, run_id), Decimal("0"))
            exp_over_cnt = snap.over_reservations_by_exp.get(experiment_id, 0)

            profile_key = (provider, model, max_tokens_param)
            if experiment_id in snap.cap_exceeded_experiments or (
                model and max_tokens_param and profile_key in snap.cap_exceeded_profiles
            ):
                raise BudgetStoppedError(
                    self.build_report(
                        experiment_id,
                        "预算停止：服务端曾忽略输出上限（completion_tokens 超过请求上限），已全局/本实验停止",
                        snap,
                    )
                )
            if exp_over_cnt >= self.budget.max_over_reservations_per_exp:
                raise BudgetStoppedError(
                    self.build_report(
                        experiment_id,
                        f"预算停止：实验累计超预扣已达 {exp_over_cnt} 次（上限 {self.budget.max_over_reservations_per_exp} 次）",
                        snap,
                    )
                )
            if snap.total_spent_cny >= eff_total:
                raise BudgetStoppedError(
                    self.build_report(
                        experiment_id,
                        f"预算停止：已达总预算安全硬线 ({eff_total} CNY)",
                        snap,
                    )
                )
            if exp_spent >= exp_stop:
                raise BudgetStoppedError(
                    self.build_report(
                        experiment_id,
                        f"预算停止：实验已达 {int(self.budget.stop_ratio * 100)}% 熔断线",
                        snap,
                    )
                )
            if run_spent >= self.budget.single_run_cap_cny:
                raise BudgetStoppedError(
                    self.build_report(experiment_id, "预算停止：已达单次运行预算上限", snap)
                )

            rem_run = self.budget.single_run_cap_cny - run_spent
            rem_exp = exp_stop - exp_spent
            rem_total = eff_total - snap.total_spent_cny
            allowed_cost = min(rem_run, rem_exp, rem_total)

            rem_for_output = allowed_cost - input_worst_cost
            if rem_for_output <= Decimal("0"):
                raise BudgetStoppedError(
                    self.build_report(
                        experiment_id,
                        "预算停止：剩余预算不足以覆盖预估输入费用",
                        snap,
                    )
                )

            max_affordable = int((rem_for_output * ONE_MILLION) // worst_output)
            effective_max = min(requested_max_completion_tokens, max_affordable)
            if (
                max_affordable < requested_max_completion_tokens
                and effective_max < effective_min_tokens
            ):
                raise BudgetStoppedError(
                    self.build_report(
                        experiment_id,
                        f"预算停止：动态下调后 max_completion_tokens={effective_max} "
                        f"小于最小阈值 {effective_min_tokens}",
                        snap,
                    )
                )

            reserved_cost = (
                input_worst_cost
                + (Decimal(effective_max) * worst_output) / ONE_MILLION
            )
            if reserved_cost <= Decimal("0"):
                raise ValueError(
                    f"预扣金额必须大于 0（拒绝写入账本），当前计算值: {reserved_cost}"
                )
            res_id = uuid.uuid4().hex
            record = {
                "entry_type": "reserve",
                "timestamp_utc": self._now().isoformat(),
                "reservation_id": res_id,
                "experiment_id": experiment_id,
                "run_id": run_id,
                "provider": provider,
                "model": model,
                "max_tokens_param": max_tokens_param,
                "est_input_tokens": est_input,
                "requested_max_completion_tokens": requested_max_completion_tokens,
                "effective_max_completion_tokens": effective_max,
                "reserved_cost_cny": str(reserved_cost),
            }
            _append_jsonl_fsync(self.ledger_path, record)

            return Reservation(
                reservation_id=res_id,
                experiment_id=experiment_id,
                run_id=run_id,
                provider=provider,
                est_input_tokens=est_input,
                requested_max_completion_tokens=requested_max_completion_tokens,
                effective_max_completion_tokens=effective_max,
                reserved_cost_cny=reserved_cost,
                was_shrunk=effective_max < requested_max_completion_tokens,
                model=model,
                max_tokens_param=max_tokens_param,
            )

    def compute_settlement(
        self,
        reservation: Reservation,
        parsed_usage: ParsedUsage,
        now_utc: datetime | None = None,
    ) -> SettlementResult:
        """Pure settlement calculation (no disk write) so rawlog can be written first."""
        ts = now_utc or self._now()
        computed_cost, peak = calculate_cost_cny(
            parsed_usage, self.pricing, reservation.provider, now_utc=ts
        )
        settlement_note: str | None = None
        if parsed_usage.warning == UNKNOWN_USAGE_WARNING:
            actual_cost = max(computed_cost, reservation.reserved_cost_cny)
            if actual_cost > computed_cost:
                settlement_note = CONSERVATIVE_SETTLEMENT_NOTE
        else:
            actual_cost = computed_cost

        cap_limit = (
            reservation.effective_max_completion_tokens
            + self.budget.cap_exceeded_tolerance
        )
        cap_exceeded = parsed_usage.output_tokens > cap_limit
        over_res = (actual_cost > reservation.reserved_cost_cny) or cap_exceeded
        over_res_cny = max(Decimal("0"), actual_cost - reservation.reserved_cost_cny)

        return SettlementResult(
            actual_cost_cny=actual_cost,
            reserved_cost_cny=reservation.reserved_cost_cny,
            is_peak_utc=peak,
            over_reservation=over_res,
            over_reservation_cny=over_res_cny,
            completion_cap_exceeded=cap_exceeded,
            conservative_settlement=settlement_note is not None,
            settlement_note=settlement_note,
        )

    def compute_conservative_settlement(
        self,
        reservation: Reservation,
        now_utc: datetime | None = None,
    ) -> SettlementResult:
        """Pure conservative settlement calculation (no disk write)."""
        ts = now_utc or self._now()
        peak = is_peak_utc(ts)
        return SettlementResult(
            actual_cost_cny=reservation.reserved_cost_cny,
            reserved_cost_cny=reservation.reserved_cost_cny,
            is_peak_utc=peak,
            over_reservation=False,
            over_reservation_cny=Decimal("0"),
            completion_cap_exceeded=False,
            conservative_settlement=True,
            settlement_note=CONSERVATIVE_SETTLEMENT_NOTE,
        )

    def settle_reservation(
        self,
        reservation: Reservation,
        parsed_usage: ParsedUsage,
        now_utc: datetime | None = None,
    ) -> SettlementResult:
        """Settle a reservation with exact actual cost (applying conservative floor
        on unknown usage, flagging over-reservations, and flagging output-cap violations).
        """
        ts = now_utc or self._now()
        result = self.compute_settlement(reservation, parsed_usage, now_utc=ts)
        record = {
            "entry_type": "settle",
            "timestamp_utc": ts.isoformat(),
            "reservation_id": reservation.reservation_id,
            "experiment_id": reservation.experiment_id,
            "run_id": reservation.run_id,
            "provider": reservation.provider,
            "model": reservation.model,
            "max_tokens_param": reservation.max_tokens_param,
            "hit_tokens": parsed_usage.hit_tokens,
            "miss_tokens": parsed_usage.miss_tokens,
            "output_tokens": parsed_usage.output_tokens,
            "reasoning_tokens": parsed_usage.reasoning_tokens,
            "usage_schema": parsed_usage.schema,
            "warning": parsed_usage.warning,
            "is_peak_utc": result.is_peak_utc,
            "effective_max_completion_tokens": reservation.effective_max_completion_tokens,
            "reserved_cost_cny": str(result.reserved_cost_cny),
            "actual_cost_cny": str(result.actual_cost_cny),
            "over_reservation": result.over_reservation,
            "over_reservation_cny": str(result.over_reservation_cny),
            "completion_cap_exceeded": result.completion_cap_exceeded,
            "conservative_settlement": result.conservative_settlement,
            "settlement_note": result.settlement_note,
        }
        with FileLock(self.lock_path):
            self._repair_unlocked()
            _append_jsonl_fsync(self.ledger_path, record)

        return result

    def settle_conservative_reservation(
        self,
        reservation: Reservation,
        reason: str = CONSERVATIVE_SETTLEMENT_NOTE,
        now_utc: datetime | None = None,
    ) -> SettlementResult:
        """Settle an uncertain error (timeout, disconnect, redirect, 5xx/429 without usage)
        conservatively at the full reserved cost so the ledger never under-counts.
        """
        ts = now_utc or self._now()
        result = self.compute_conservative_settlement(reservation, now_utc=ts)
        record = {
            "entry_type": "settle",
            "timestamp_utc": ts.isoformat(),
            "reservation_id": reservation.reservation_id,
            "experiment_id": reservation.experiment_id,
            "run_id": reservation.run_id,
            "provider": reservation.provider,
            "model": reservation.model,
            "max_tokens_param": reservation.max_tokens_param,
            "is_peak_utc": result.is_peak_utc,
            "reserved_cost_cny": str(result.reserved_cost_cny),
            "actual_cost_cny": str(result.actual_cost_cny),
            "over_reservation": False,
            "over_reservation_cny": "0",
            "completion_cap_exceeded": False,
            "conservative_settlement": True,
            "settlement_note": CONSERVATIVE_SETTLEMENT_NOTE,
            "reason": reason,
        }
        with FileLock(self.lock_path):
            self._repair_unlocked()
            _append_jsonl_fsync(self.ledger_path, record)

        return result

    def release_reservation(self, reservation: Reservation, reason: str) -> None:
        """Release a reservation ONLY when the request definitely was not billed."""
        record = {
            "entry_type": "release",
            "timestamp_utc": self._now().isoformat(),
            "reservation_id": reservation.reservation_id,
            "experiment_id": reservation.experiment_id,
            "run_id": reservation.run_id,
            "provider": reservation.provider,
            "model": reservation.model,
            "max_tokens_param": reservation.max_tokens_param,
            "reserved_cost_cny": str(reservation.reserved_cost_cny),
            "actual_cost_cny": "0",
            "over_reservation": False,
            "over_reservation_cny": "0",
            "completion_cap_exceeded": False,
            "reason": reason,
        }
        with FileLock(self.lock_path):
            self._repair_unlocked()
            _append_jsonl_fsync(self.ledger_path, record)

    def record_run_outcome(
        self, experiment_id: str, run_id: str, status: str
    ) -> None:
        """Record final run status ('ok' or 'failed') for stop-report accounting."""
        record = {
            "entry_type": "run_outcome",
            "timestamp_utc": self._now().isoformat(),
            "experiment_id": experiment_id,
            "run_id": run_id,
            "status": status,
        }
        with FileLock(self.lock_path):
            self._repair_unlocked()
            _append_jsonl_fsync(self.ledger_path, record)
