"""Round-6 rework tests for Kiro Round-5 mandatory fixes (1-2) and suggestions (1-2)."""

from __future__ import annotations

import base64
import io
import json
import random
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path

from experiments.harness import __main__ as cli_main
from experiments.harness.config import (
    PROVIDER_HUAWEI_MAAS,
    BudgetConfig,
    PricingConfig,
)
from experiments.harness.ledger import (
    BudgetLedger,
    LedgerCorruptionError,
    parse_usage,
)
from experiments.harness.rawlog import RawLogger, recalculate_from_rawlog
from experiments.harness.redactor import REDACTED_PLACEHOLDER, SecretRedactor

# 86-char synthetic key constructed dynamically so static scanners stay at 0 leaks.
SYNTH_86_KEY = "R6Key/" + "".join(f"{i:02x}" for i in range(38)) + "=End"


class TestRound6KiroFixes(unittest.TestCase):
    # ------------------------------------------------------------------
    # Mandatory 1: Byte-level b"\n" line splitting (U+2028 / U+2029 / U+0085)
    # ------------------------------------------------------------------
    def test_r6_m1_unicode_line_separators_u2028_u2029_u0085_in_ledger_and_rawlog(
        self,
    ) -> None:
        """Read-only ledger.snapshot(), rawlog recalculate_from_rawlog(), and CLI verify
        must split JSONL strictly on byte '\\n' so valid records containing raw
        U+2028, U+2029, or U+0085 are never split mid-line or marked corrupted.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger_path = tmp_path / "ledger.jsonl"
            rawlog_path = tmp_path / "rawlog.jsonl"
            budget = BudgetConfig(
                total_cap_cny=Decimal("10.00"),
                single_run_cap_cny=Decimal("5.00"),
                stop_ratio=Decimal("0.80"),
                min_completion_tokens=1024,
                experiment_caps_cny={"EXP-0": Decimal("5.00")},
            )
            ledger = BudgetLedger(ledger_path, budget, PricingConfig.default())
            tricky_run_id = "run\u2028sep\u2029para\u0085nel"
            res = ledger.reserve_for_request(
                "EXP-0",
                tricky_run_id,
                PROVIDER_HUAWEI_MAAS,
                [{"role": "user", "content": "hi"}],
                1024,
            )
            sr = ledger.settle_reservation(
                res, parse_usage({"prompt_tokens": 100, "completion_tokens": 50})
            )

            rawlogger = RawLogger(rawlog_path, SecretRedactor())
            rawlogger.append(
                {
                    "timestamp_utc": "2026-12-08T02:00:00+00:00",
                    "experiment_id": "EXP-0",
                    "run_id": tricky_run_id,
                    "status": "ok",
                    "provider": PROVIDER_HUAWEI_MAAS,
                    "response": {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "line1\u2028line2\u2029line3\u0085end",
                                }
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 100,
                            "completion_tokens": 50,
                            "prompt_tokens_details": {"cached_tokens": 0},
                        },
                    },
                    "cost_cny": str(sr.actual_cost_cny),
                }
            )

            # 1. ledger.snapshot() (read-only) must succeed cleanly
            snap = ledger.snapshot()
            self.assertEqual(snap.total_spent_cny, sr.actual_cost_cny)
            self.assertEqual(snap.trailing_partial_bytes, 0)

            # 2. recalculate_from_rawlog() (read-only) must succeed cleanly
            audit = recalculate_from_rawlog(rawlog_path, PricingConfig.default())
            self.assertEqual(audit.total_records, 1)
            self.assertEqual(audit.total_cost_cny, sr.actual_cost_cny)
            self.assertEqual(audit.cost_diff_cny, Decimal("0"))

            # 3. CLI verify must return 0 and ok for both ledger and rawlog
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main.main(
                    ["verify", "--ledger", str(ledger_path), "--rawlog", str(rawlog_path)]
                )
            self.assertEqual(rc, 0, f"verify failed: {buf.getvalue()}")
            out = json.loads(buf.getvalue())
            self.assertEqual(out["ledger"]["status"], "ok")
            self.assertEqual(out["rawlog"]["status"], "ok")

    # ------------------------------------------------------------------
    # Mandatory 2: Linear-time Base64 redaction (100K input < 2.0s)
    # ------------------------------------------------------------------
    def test_r6_m2_redactor_100k_alnum_and_base64_linear_time_under_2s(self) -> None:
        """redact_text must run in linear time without quadratic backtracking on
        long alphanumeric / Base64 strings (100K chars must complete well under 2s),
        while still redacting full Basic Base64 tokens.
        """
        self.assertEqual(len(SYNTH_86_KEY), 86)
        redactor = SecretRedactor([SYNTH_86_KEY])

        # Fast-fail guard for quadratic regression (20K chars already > 2s if quadratic)
        t0 = time.perf_counter()
        _ = redactor.redact_text("A" * 20_000)
        elapsed_20k = time.perf_counter() - t0
        self.assertLess(elapsed_20k, 1.0, f"20K 'A' took {elapsed_20k:.3f}s (quadratic!)")

        # Full 100K alphanumeric + 100K random Base64 timing assertions (< 2.0s)
        rng = random.Random(42)
        b64_alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=_- "
        rand_100k = "".join(rng.choice(b64_alphabet) for _ in range(100_000))

        t1 = time.perf_counter()
        out_a = redactor.redact_text("A" * 100_000)
        elapsed_100k_a = time.perf_counter() - t1
        self.assertEqual(len(out_a), 100_000)
        self.assertLess(elapsed_100k_a, 2.0, f"100K 'A' took {elapsed_100k_a:.3f}s")

        t2 = time.perf_counter()
        _ = redactor.redact_text(rand_100k)
        elapsed_100k_rand = time.perf_counter() - t2
        self.assertLess(
            elapsed_100k_rand, 2.0, f"100K random base64 took {elapsed_100k_rand:.3f}s"
        )

        # Functional check: Basic Base64 tokens across 0/1/2-byte offsets still fully redacted
        for user in ("", "a", "ab", "alice"):
            tok = base64.b64encode(f"{user}:{SYNTH_86_KEY}".encode("utf-8")).decode("ascii")
            res = redactor.redact_text(f"Authorization: Basic {tok} done")
            self.assertEqual(res, f"Authorization: Basic {REDACTED_PLACEHOLDER} done")

    # ------------------------------------------------------------------
    # Suggestion 1: CLI verify returns non-zero (3) on missing file
    # ------------------------------------------------------------------
    def test_r6_s1_verify_missing_file_returns_nonzero_exit_code(self) -> None:
        """verify --ledger on a nonexistent file must return non-zero exit code (3)
        and report status='missing', ok=False instead of silently returning 0.
        """
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nonexistent_ledger.jsonl"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main.main(["verify", "--ledger", str(missing)])
            self.assertEqual(rc, 3, f"Expected exit code 3 for missing file, got {rc}")
            out = json.loads(buf.getvalue())
            self.assertEqual(out["ledger"]["status"], "missing")
            self.assertFalse(out["ledger"]["ok"])

    # ------------------------------------------------------------------
    # Suggestion 2: verify & snapshot reject missing fields / invalid Decimal
    # ------------------------------------------------------------------
    def test_r6_s2_verify_and_snapshot_reject_missing_fields_and_invalid_decimal(
        self,
    ) -> None:
        """Records missing required fields or having non-Decimal cost must be flagged
        as corrupted by `verify --ledger` (exit 1) and raise LedgerCorruptionError
        in `BudgetLedger.snapshot()` (never raw KeyError or InvalidOperation).
        """
        cases = [
            ("settle_missing_fields", {"entry_type": "settle"}),
            ("reserve_missing_fields", {"entry_type": "reserve", "experiment_id": "EXP-0"}),
            (
                "reserve_bad_decimal",
                {
                    "entry_type": "reserve",
                    "reservation_id": "r1",
                    "experiment_id": "EXP-0",
                    "run_id": "1",
                    "provider": PROVIDER_HUAWEI_MAAS,
                    "reserved_cost_cny": "abc",
                },
            ),
            ("run_outcome_missing_fields", {"entry_type": "run_outcome", "experiment_id": "EXP-0"}),
        ]
        budget = BudgetConfig(
            total_cap_cny=Decimal("10.00"),
            single_run_cap_cny=Decimal("5.00"),
            stop_ratio=Decimal("0.80"),
            min_completion_tokens=1024,
            experiment_caps_cny={"EXP-0": Decimal("5.00")},
        )
        for label, record in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "bad_schema_ledger.jsonl"
                p.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")

                # 1. verify --ledger must return exit code 1 and status == 'corrupted'
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main.main(["verify", "--ledger", str(p)])
                self.assertEqual(rc, 1, f"{label}: verify returned {rc}: {buf.getvalue()}")
                out = json.loads(buf.getvalue())
                self.assertEqual(out["ledger"]["status"], "corrupted")

                # 2. snapshot() must raise LedgerCorruptionError (not KeyError / InvalidOperation)
                ledger = BudgetLedger(p, budget, PricingConfig.default())
                with self.assertRaises(LedgerCorruptionError):
                    ledger.snapshot()


if __name__ == "__main__":
    unittest.main()
