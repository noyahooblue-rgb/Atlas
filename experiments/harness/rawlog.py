"""Redacted raw JSONL logger and strictly read-only independent audit recalculator."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from .config import PricingConfig
from .ledger import (
    MAX_CRASH_REPAIR_DISCARD_BYTES,
    UNKNOWN_USAGE_WARNING,
    FileLock,
    LedgerCorruptionError,
    ParsedUsage,
    _append_jsonl_fsync,
    _find_trailing_unterminated_slice,
    _is_complete_json_object,
    calculate_cost_cny,
    parse_usage,
    repair_trailing_partial_line,
)
from .redactor import SecretRedactor


class RawLogger:
    """Appends redacted request/response records to JSONL with lock, crash-repair,
    and flush + fsync.
    """

    def __init__(
        self,
        rawlog_path: str | Path,
        redactor: SecretRedactor,
        *,
        max_discard_bytes: int = MAX_CRASH_REPAIR_DISCARD_BYTES,
    ) -> None:
        self.rawlog_path = Path(rawlog_path)
        self.lock_path = Path(f"{self.rawlog_path}.lock")
        self.redactor = redactor
        self.max_discard_bytes = max_discard_bytes

    def append(self, record: Mapping[str, Any]) -> dict[str, Any]:
        sanitized = self.redactor.redact_obj(dict(record))
        self.rawlog_path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(self.lock_path):
            repair_trailing_partial_line(
                self.rawlog_path,
                write_crash_record=False,
                max_discard_bytes=self.max_discard_bytes,
            )
            _append_jsonl_fsync(self.rawlog_path, sanitized)
        return sanitized


@dataclass(frozen=True)
class AuditSummary:
    """Independent statistics recomputed purely from rawlog.jsonl."""

    total_records: int
    billed_records: int
    total_cost_cny: Decimal
    recorded_cost_cny: Decimal
    cost_diff_cny: Decimal
    cost_by_experiment: dict[str, Decimal]
    cost_by_run: dict[str, Decimal]
    total_hit_tokens: int
    total_miss_tokens: int
    total_output_tokens: int
    total_reasoning_tokens: int
    ok_runs: int
    failed_runs: int
    conservative_settlements: int
    over_reservations: int
    warnings: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_records": self.total_records,
            "billed_records": self.billed_records,
            "total_cost_cny": str(self.total_cost_cny),
            "recorded_cost_cny": str(self.recorded_cost_cny),
            "cost_diff_cny": str(self.cost_diff_cny),
            "cost_by_experiment": {
                k: str(v) for k, v in self.cost_by_experiment.items()
            },
            "cost_by_run": {k: str(v) for k, v in self.cost_by_run.items()},
            "total_hit_tokens": self.total_hit_tokens,
            "total_miss_tokens": self.total_miss_tokens,
            "total_output_tokens": self.total_output_tokens,
            "total_reasoning_tokens": self.total_reasoning_tokens,
            "ok_runs": self.ok_runs,
            "failed_runs": self.failed_runs,
            "conservative_settlements": self.conservative_settlements,
            "over_reservations": self.over_reservations,
            "warnings": list(self.warnings),
        }


def recalculate_from_rawlog(
    rawlog_path: str | Path,
    pricing: PricingConfig,
    *,
    max_discard_bytes: int = MAX_CRASH_REPAIR_DISCARD_BYTES,
) -> AuditSummary:
    """Strictly read-only independent recalculation from rawlog.jsonl.

    Never truncates or modifies the evidence file; if an unterminated trailing
    partial line is present, it is reported in ``warnings`` and skipped in memory.
    """
    path = Path(rawlog_path)
    total_records = 0
    billed_records = 0
    total_cost = Decimal("0")
    recorded_cost = Decimal("0")
    cost_by_exp: dict[str, Decimal] = {}
    cost_by_run: dict[str, Decimal] = {}
    total_hit = 0
    total_miss = 0
    total_out = 0
    total_reasoning = 0
    conservative_count = 0
    over_res_count = 0
    run_final_status: dict[tuple[str, str], str] = {}
    warnings: list[str] = []

    if path.exists():
        with open(path, "rb") as bf:
            bf.seek(0, os.SEEK_END)
            file_size = bf.tell()
            found = _find_trailing_unterminated_slice(
                bf, file_size, max_discard_bytes
            )
            if found is None:
                read_len = file_size
            else:
                g_len, trailing = found
                if _is_complete_json_object(trailing):
                    read_len = file_size
                else:
                    read_len = g_len
                    warnings.append(
                        f"rawlog 末尾存在 {len(trailing)} 字节未完成残行（只读模式未截断）"
                    )
            bf.seek(0)
            raw_line_chunks = bf.read(read_len).split(b"\n")

        for idx, raw_line_bytes in enumerate(raw_line_chunks, start=1):
            if not raw_line_bytes.strip():
                continue
            try:
                line = raw_line_bytes.decode("utf-8").strip()
            except UnicodeDecodeError as exc:
                raise LedgerCorruptionError(
                    f"rawlog 第 {idx} 行 UTF-8 解码失败，请先运行 verify 检查: {exc}"
                ) from exc
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                raise LedgerCorruptionError(
                    f"rawlog 第 {idx} 行 JSON 损坏，请先运行 verify 检查: {exc}"
                ) from exc
            if not isinstance(rec, dict):
                raise LedgerCorruptionError(
                    f"rawlog 第 {idx} 行非 JSON 对象，请先运行 verify 检查"
                )
            total_records += 1
            exp_id = str(rec.get("experiment_id", ""))
            run_id = str(rec.get("run_id", ""))
            status = str(rec.get("status", ""))
            if status in ("ok", "failed"):
                run_final_status[(exp_id, run_id)] = status

            resp = rec.get("response")
            raw_usage = resp.get("usage") if isinstance(resp, Mapping) else None
            is_conservative = bool(rec.get("conservative_settlement", False))
            has_bill = (
                raw_usage is not None
                or rec.get("cost_cny") is not None
                or is_conservative
            )
            if not has_bill:
                continue

            billed_records += 1
            provider = str(rec["provider"])
            ts_str = rec.get("timestamp_utc")
            ts = (
                datetime.fromisoformat(ts_str)
                if isinstance(ts_str, str)
                else datetime.now(timezone.utc)
            )
            reserved_cny = (
                Decimal(str(rec["reserved_cost_cny"]))
                if rec.get("reserved_cost_cny") is not None
                else None
            )

            if is_conservative and raw_usage is None and reserved_cny is not None:
                recomputed = reserved_cny
                conservative_count += 1
            else:
                est_in = int(rec.get("est_input_tokens", 0))
                parsed: ParsedUsage = parse_usage(
                    raw_usage, fallback_input_tokens=est_in
                )
                recomputed, _peak = calculate_cost_cny(
                    parsed, pricing, provider, now_utc=ts
                )
                if parsed.warning == UNKNOWN_USAGE_WARNING:
                    warnings.append(f"{run_id}: {parsed.warning}")
                    if reserved_cny is not None:
                        if reserved_cny > recomputed:
                            conservative_count += 1
                        recomputed = max(recomputed, reserved_cny)
                total_hit += parsed.hit_tokens
                total_miss += parsed.miss_tokens
                total_out += parsed.output_tokens
                total_reasoning += parsed.reasoning_tokens

            if (reserved_cny is not None and recomputed > reserved_cny) or rec.get(
                "completion_cap_exceeded"
            ):
                over_res_count += 1

            total_cost += recomputed
            if rec.get("cost_cny") is not None:
                recorded_cost += Decimal(str(rec["cost_cny"]))
            cost_by_exp[exp_id] = cost_by_exp.get(exp_id, Decimal("0")) + recomputed
            cost_by_run[run_id] = cost_by_run.get(run_id, Decimal("0")) + recomputed

    ok_runs = sum(1 for st in run_final_status.values() if st == "ok")
    failed_runs = sum(1 for st in run_final_status.values() if st == "failed")
    return AuditSummary(
        total_records=total_records,
        billed_records=billed_records,
        total_cost_cny=total_cost,
        recorded_cost_cny=recorded_cost,
        cost_diff_cny=abs(total_cost - recorded_cost),
        cost_by_experiment=cost_by_exp,
        cost_by_run=cost_by_run,
        total_hit_tokens=total_hit,
        total_miss_tokens=total_miss,
        total_output_tokens=total_out,
        total_reasoning_tokens=total_reasoning,
        ok_runs=ok_runs,
        failed_runs=failed_runs,
        conservative_settlements=conservative_count,
        over_reservations=over_res_count,
        warnings=warnings,
    )
