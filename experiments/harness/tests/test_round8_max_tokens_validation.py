"""Round 8 small fix tests for kfw9c3c6 (Event #277 / Kiro 8daykkzt must-fix):
1. reserve_for_request rejects -1, 0, -100000, True, "16" with ValueError,
   appending 0 lines and leaving snapshot().total_spent_cny unchanged.
2. Safety net: reserved_cost_cny <= 0 is rejected without writing to ledger.
3. CLI --max-completion-tokens, --min-completion-tokens, and batch JSONL fields
   with <= 0 / bool / str exit non-zero (and != 3) with error on stderr.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from experiments.harness import __main__ as cli_main
from experiments.harness.config import (
    PROVIDER_HUAWEI_MAAS,
    BudgetConfig,
    PricingConfig,
    ProviderPrice,
)
from experiments.harness.ledger import BudgetLedger, parse_usage

SYNTH_R8_KEY = "".join(["r8-kfw9c3c6", "-synth-", "key-000000000000"])


class TestRound8MaxTokensValidation(unittest.TestCase):
    def _seed_ledger(self, ledger_path: Path) -> tuple[BudgetLedger, int, Decimal]:
        budget = BudgetConfig(
            total_cap_cny=Decimal("10.00"),
            single_run_cap_cny=Decimal("5.00"),
            stop_ratio=Decimal("0.80"),
            experiment_caps_cny={"EXP-0": Decimal("0.20")},
        )
        ledger = BudgetLedger(ledger_path, budget, PricingConfig.default())
        res = ledger.reserve_for_request(
            "EXP-0",
            "seed-run",
            PROVIDER_HUAWEI_MAAS,
            [{"role": "user", "content": "hi"}],
            16,
        )
        ledger.settle_reservation(
            res, parse_usage({"prompt_tokens": 10, "completion_tokens": 10})
        )
        line_count = len(ledger_path.read_text(encoding="utf-8").splitlines())
        spent = ledger.snapshot().total_spent_cny
        return ledger, line_count, spent

    def test_r8_1_reserve_rejects_neg1_zero_neg100000_true_str16_without_mutating_ledger(
        self,
    ) -> None:
        cases: list[tuple[str, object]] = [
            ("neg_1", -1),
            ("zero", 0),
            ("neg_100000", -100000),
            ("bool_true", True),
            ("str_16", "16"),
        ]
        for label, bad_val in cases:
            with self.subTest(case=label, val=bad_val), tempfile.TemporaryDirectory() as tmp:
                ledger_path = Path(tmp) / "ledger.jsonl"
                ledger, lines_before, spent_before = self._seed_ledger(ledger_path)

                with self.assertRaises(ValueError):
                    ledger.reserve_for_request(
                        "EXP-0",
                        f"bad-{label}",
                        PROVIDER_HUAWEI_MAAS,
                        [{"role": "user", "content": "hi"}],
                        bad_val,  # type: ignore[arg-type]
                    )

                lines_after = len(ledger_path.read_text(encoding="utf-8").splitlines())
                self.assertEqual(lines_after, lines_before, f"{label}: ledger must have no new lines")
                self.assertEqual(
                    ledger.snapshot().total_spent_cny,
                    spent_before,
                    f"{label}: snapshot total_spent_cny must remain unchanged",
                )

    def test_r8_2_reserved_cost_non_positive_safety_net_rejects_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"
            # Even if a misconfigured budget allows effective_max=0 with 0 input cost,
            # the reserved_cost_cny > 0 safety net must reject without writing to ledger.
            budget = BudgetConfig(
                total_cap_cny=Decimal("10.00"),
                single_run_cap_cny=Decimal("0.000001"),
                min_completion_tokens=0,
                experiment_caps_cny={"EXP-0": Decimal("5.00")},
            )
            ledger = BudgetLedger(ledger_path, budget, PricingConfig.default())

            with self.assertRaises(ValueError):
                ledger.reserve_for_request(
                    "EXP-0",
                    "zero-cost",
                    PROVIDER_HUAWEI_MAAS,
                    [],
                    16,
                )
            self.assertFalse(ledger_path.exists())
            self.assertEqual(ledger.snapshot().total_spent_cny, Decimal("0"))

    def test_r8_3_cli_flags_zero_and_neg5_exit_nonzero_not_3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "cfg.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "ledger_path": str(tmp_path / "ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                    }
                ),
                encoding="utf-8",
            )
            cli_cases = [
                ("--max-completion-tokens", "0"),
                ("--max-completion-tokens", "-5"),
                ("--min-completion-tokens", "0"),
                ("--min-completion-tokens", "-5"),
            ]
            with patch.dict(os.environ, {"DEEPSEEK_API_KEY": SYNTH_R8_KEY}, clear=False):
                for flag, val in cli_cases:
                    with self.subTest(flag=flag, val=val):
                        out_buf = io.StringIO()
                        err_buf = io.StringIO()
                        with redirect_stdout(out_buf), redirect_stderr(err_buf):
                            rc = cli_main.main(
                                [
                                    "run",
                                    "--config",
                                    str(cfg_file),
                                    flag,
                                    val,
                                    "--experiment",
                                    "EXP-0",
                                    "--prompt",
                                    "hi",
                                ]
                            )
                        self.assertNotEqual(rc, 0)
                        self.assertNotEqual(rc, 3)
                        self.assertTrue(err_buf.getvalue().strip())

    def test_r8_4_cli_batch_jsonl_invalid_max_or_min_tokens_exits_nonzero_not_3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger_path = tmp_path / "ledger.jsonl"
            cfg_file = tmp_path / "cfg.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "ledger_path": str(ledger_path),
                        "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                    }
                ),
                encoding="utf-8",
            )
            batch_cases = [
                ("max_zero", {"run_id": "b1", "messages": [{"role": "user", "content": "hi"}], "max_completion_tokens": 0}),
                ("max_neg5", {"run_id": "b2", "messages": [{"role": "user", "content": "hi"}], "max_completion_tokens": -5}),
                ("max_neg100000", {"run_id": "b3", "messages": [{"role": "user", "content": "hi"}], "max_completion_tokens": -100000}),
                ("max_bool", {"run_id": "b4", "messages": [{"role": "user", "content": "hi"}], "max_completion_tokens": True}),
                ("max_str", {"run_id": "b5", "messages": [{"role": "user", "content": "hi"}], "max_completion_tokens": "16"}),
                ("min_zero", {"run_id": "b6", "messages": [{"role": "user", "content": "hi"}], "min_completion_tokens": 0}),
                ("min_neg5", {"run_id": "b7", "messages": [{"role": "user", "content": "hi"}], "min_completion_tokens": -5}),
            ]
            with patch.dict(os.environ, {"DEEPSEEK_API_KEY": SYNTH_R8_KEY}, clear=False):
                for label, task in batch_cases:
                    with self.subTest(case=label):
                        batch_file = tmp_path / f"{label}.jsonl"
                        batch_file.write_text(json.dumps(task) + "\n", encoding="utf-8")
                        out_buf = io.StringIO()
                        err_buf = io.StringIO()
                        with redirect_stdout(out_buf), redirect_stderr(err_buf):
                            rc = cli_main.main(
                                [
                                    "run",
                                    "--config",
                                    str(cfg_file),
                                    "--experiment",
                                    "EXP-0",
                                    "--batch-jsonl",
                                    str(batch_file),
                                    "--skip-balance-check",
                                ]
                            )
                        self.assertNotEqual(rc, 0)
                        self.assertNotEqual(rc, 3)
                        self.assertTrue(err_buf.getvalue().strip())
                        self.assertFalse(ledger_path.exists())


if __name__ == "__main__":
    unittest.main()
