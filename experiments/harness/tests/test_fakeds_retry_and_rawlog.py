"""Tests for all FakeDSServer scenarios, retry billing/stop, rawlog audit, S2 mixed E2E, and CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from experiments.harness.config import (
    PROVIDER_DEEPSEEK,
    PROVIDER_HUAWEI_MAAS,
    PricingConfig,
    load_config,
)
from experiments.harness.fakeds import FakeDSServer
from experiments.harness.ledger import UNKNOWN_USAGE_WARNING, BudgetStoppedError
from experiments.harness.rawlog import recalculate_from_rawlog
from experiments.harness.redactor import MaskedSecret
from experiments.harness.retry import RetryPolicy
from experiments.harness.runner import ExperimentRunner


class TestFakeDSRetryAndRawlog(unittest.TestCase):
    def test_all_primary_fakeds_scenarios_and_independent_rawlog_audit(self) -> None:
        fixed_clock = lambda: datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
        scenarios = [
            "huawei_smoke_receipt",
            "normal_huawei",
            "tool_call",
            "long_output",
            "sse_stream",
            "unknown_usage",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(scenarios=scenarios, loop=False) as srv:
                cfg = load_config(
                    cli_args={
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "max_completion_tokens": 2048,
                        "ledger_path": str(tmp_path / "ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                    },
                    env={},
                )
                runner = ExperimentRunner(
                    config=cfg,
                    api_key=MaskedSecret("scenario-test-key-0000000000000000"),
                    clock=fixed_clock,
                    retry_policy=RetryPolicy(max_consecutive_failures=3, base_delay_seconds=0),
                )

                r1 = runner.run_single("EXP-0", "smoke", [{"role": "user", "content": "ping"}])
                self.assertEqual(r1.status, "ok")
                assert r1.response is not None and r1.usage is not None
                self.assertIsNone(r1.response["system_fingerprint"])
                self.assertEqual(r1.usage.reasoning_tokens, 14)
                self.assertEqual(r1.total_cost_cny, Decimal("0.000206"))

                r2 = runner.run_single("EXP-0", "normal", [{"role": "user", "content": "hi"}])
                self.assertEqual(r2.status, "ok")

                r3 = runner.run_single(
                    "EXP-0",
                    "tool",
                    [{"role": "user", "content": "read README"}],
                    tools=[
                        {
                            "type": "function",
                            "function": {"name": "read_file", "parameters": {}},
                        }
                    ],
                    tool_choice="auto",
                )
                self.assertEqual(r3.status, "ok")
                assert r3.response is not None
                self.assertEqual(
                    r3.response["choices"][0]["message"]["tool_calls"][0]["function"]["name"],
                    "read_file",
                )

                r4 = runner.run_single("EXP-0", "long", [{"role": "user", "content": "write"}])
                self.assertEqual(r4.status, "ok")
                assert r4.usage is not None
                self.assertEqual(r4.usage.output_tokens, 2048)

                r5 = runner.run_single(
                    "EXP-0",
                    "stream",
                    [{"role": "user", "content": "stream"}],
                    stream=True,
                )
                self.assertEqual(r5.status, "ok")
                assert r5.response is not None
                self.assertEqual(
                    r5.response["choices"][0]["message"]["content"], "Hello SSE!"
                )

                r6 = runner.run_single("EXP-0", "unknown", [{"role": "user", "content": "???"}])
                self.assertEqual(r6.status, "ok")
                assert r6.usage is not None
                self.assertEqual(r6.usage.warning, UNKNOWN_USAGE_WARNING)

                audit = recalculate_from_rawlog(
                    tmp_path / "rawlog.jsonl", PricingConfig.default()
                )
                self.assertEqual(audit.ok_runs, 6)
                self.assertEqual(audit.failed_runs, 0)
                self.assertEqual(audit.cost_diff_cny, Decimal("0"))
                self.assertEqual(
                    audit.total_cost_cny, runner.ledger.snapshot().total_spent_cny
                )
                self.assertGreater(audit.total_reasoning_tokens, 0)
                self.assertEqual(len(audit.warnings), 1)

    def test_retry_bills_429_and_500_conservatively_and_stops_after_3_failures(self) -> None:
        delays: list[float] = []
        policy = RetryPolicy(
            max_consecutive_failures=3,
            base_delay_seconds=0.5,
            sleep_fn=delays.append,
        )
        scenarios = [
            # Run 1: 429 (with usage) -> 500 (no usage -> M1 conservative settle!) -> 200 ok
            {
                "type": "rate_limit_429",
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 50,
                    "prompt_tokens_details": {"cached_tokens": 0},
                },
            },
            {"type": "server_error_500", "message": "西南-贵阳一 节点限流"},
            "huawei_smoke_receipt",
            # Run 2: 3 consecutive 500s -> stops run and marks failed (each conservatively settled)
            "server_error_500",
            "server_error_500",
            "server_error_500",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(scenarios=scenarios, loop=False) as srv:
                cfg = load_config(
                    cli_args={
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "max_completion_tokens": 2048,
                        "ledger_path": str(tmp_path / "ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                    },
                    env={},
                )
                runner = ExperimentRunner(
                    config=cfg,
                    api_key=MaskedSecret("retry-test-key-0000000000000000"),
                    retry_policy=policy,
                )

                # Reserved cost for "hi" (est 1+64+8=73 tokens) + 2048 output = 0.000146 + 0.016384 = 0.016530
                reserved_each = Decimal("0.016530")
                r1 = runner.run_single("EXP-0", "retry-ok", [{"role": "user", "content": "hi"}])
                self.assertEqual(r1.status, "ok")
                self.assertEqual(r1.attempts, 3)
                # 429 usage (0.000600) + 500 conservative (0.016386) + 200 smoke (0.000206)
                expected_r1 = Decimal("0.000600") + reserved_each + Decimal("0.000206")
                self.assertEqual(r1.total_cost_cny, expected_r1)
                self.assertEqual(delays[:2], [0.5, 1.0])

                r2 = runner.run_single("EXP-0", "retry-fail", [{"role": "user", "content": "hi"}])
                self.assertEqual(r2.status, "failed")
                self.assertEqual(r2.attempts, 3)
                self.assertEqual(r2.total_cost_cny, reserved_each * 3)
                assert r2.error is not None
                self.assertIn("西南-贵阳一", r2.error)

                audit = recalculate_from_rawlog(
                    tmp_path / "rawlog.jsonl", PricingConfig.default()
                )
                self.assertEqual(audit.ok_runs, 1)
                self.assertEqual(audit.failed_runs, 1)
                self.assertEqual(audit.cost_diff_cny, Decimal("0"))
                self.assertEqual(
                    audit.total_cost_cny, runner.ledger.snapshot().total_spent_cny
                )
                self.assertEqual(audit.total_cost_cny, expected_r1 + reserved_each * 3)

    def test_timeout_retries_and_bills_conservatively(self) -> None:
        scenarios = [
            {"type": "timeout", "delay": 0.4},
            {"type": "timeout", "delay": 0.4},
            {"type": "timeout", "delay": 0.4},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(scenarios=scenarios, loop=False) as srv:
                cfg = load_config(
                    cli_args={
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "max_completion_tokens": 2048,
                        "timeout_seconds": 0.1,
                        "ledger_path": str(tmp_path / "ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                    },
                    env={},
                )
                runner = ExperimentRunner(
                    config=cfg,
                    api_key=MaskedSecret("timeout-test-key-0000000000000000"),
                    retry_policy=RetryPolicy(max_consecutive_failures=3, base_delay_seconds=0),
                )
                res = runner.run_single("EXP-0", "to-1", [{"role": "user", "content": "hi"}])
                self.assertEqual(res.status, "failed")
                self.assertEqual(res.attempts, 3)
                self.assertEqual(res.total_cost_cny, Decimal("0.016530") * 3)
                self.assertEqual(
                    runner.ledger.snapshot().total_spent_cny, res.total_cost_cny
                )

    def test_s2_e2e_mixed_scenarios_until_80pct_breaker_and_exact_recalc(self) -> None:
        """S2: Mixed batch (timeout, 429, unknown usage, over-reservation, normal)
        until 80% circuit-breaker stops it, then verify recalc == ledger to the penny.
        """
        scenarios = [
            # 1. Normal Huawei reply
            {
                "type": "normal_huawei",
                "usage": {
                    "prompt_tokens": 2000,
                    "completion_tokens": 1500,
                    "prompt_tokens_details": {"cached_tokens": 500},
                    "completion_tokens_details": {"reasoning_tokens": 300},
                },
            },
            # 2. Timeout (M1 conservative settlement) -> followed by 200 ok on retry
            {"type": "timeout", "delay": 0.35},
            "huawei_smoke_receipt",
            # 3. 429 with usage -> 429 without usage (M1 conservative) -> 200 ok
            {
                "type": "rate_limit_429",
                "usage": {"prompt_tokens": 500, "completion_tokens": 200},
            },
            {"type": "rate_limit_429"},
            "huawei_smoke_receipt",
            # 4. Unknown usage: empty {} (M2 floored at reserved)
            {"type": "unknown_usage", "usage": {}},
            # 5. Unknown usage: only total_tokens (M2 floored at reserved)
            {"type": "unknown_usage", "usage": {"total_tokens": 80}},
            # 6. Over-reservation (1st occurrence, below 3-strike limit -> M3 logged)
            {
                "type": "normal_huawei",
                "usage": {
                    "prompt_tokens": 15000,
                    "completion_tokens": 1000,
                    "prompt_tokens_details": {"cached_tokens": 0},
                },
            },
            # 7. Over-reservation (2nd occurrence, still < 3 strikes)
            {
                "type": "normal_huawei",
                "usage": {
                    "prompt_tokens": 15000,
                    "completion_tokens": 1000,
                    "prompt_tokens_details": {"cached_tokens": 0},
                },
            },
            # 8+ Normal replies (actual <= reserved) to cleanly drive spend into the 80% stop line
            {
                "type": "normal_huawei",
                "usage": {
                    "prompt_tokens": 4,
                    "completion_tokens": 1000,
                    "prompt_tokens_details": {"cached_tokens": 0},
                },
            },
        ]
        # Repeat tail normal reply by appending plenty of normal replies
        scenarios.extend([scenarios[-1]] * 30)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(scenarios=scenarios, loop=False) as srv:
                cfg_file = tmp_path / "cfg.json"
                # EXP-0 cap = 0.40 -> 80% stop line = 0.32 CNY
                cfg_file.write_text(
                    json.dumps(
                        {
                            "provider": PROVIDER_HUAWEI_MAAS,
                            "base_url": srv.base_url,
                            "allow_insecure_local": True,
                            "max_completion_tokens": 2048,
                            "timeout_seconds": 0.1,
                            "ledger_path": str(tmp_path / "ledger.jsonl"),
                            "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                            "budget": {
                                "total_cap_cny": "1.00",
                                "single_run_cap_cny": "0.50",
                                "stop_ratio": "0.80",
                                "min_completion_tokens": 1024,
                                "total_safety_margin": "0.02",
                                "max_over_reservations_per_exp": 3,
                                "experiment_caps_cny": {"EXP-0": "0.40"},
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                cfg = load_config(config_file=cfg_file, env={})
                runner = ExperimentRunner(
                    config=cfg,
                    api_key=MaskedSecret("s2-e2e-key-0000000000000000"),
                    retry_policy=RetryPolicy(max_consecutive_failures=3, base_delay_seconds=0),
                )
                tasks = [
                    {"run_id": f"mix-{i}", "messages": [{"role": "user", "content": "混合压测"}]}
                    for i in range(30)
                ]
                batch = runner.run_batch("EXP-0", tasks)
                self.assertTrue(batch.stopped_by_budget)
                assert batch.budget_report is not None
                self.assertIn("预算停止报告", batch.budget_report.format_text())

                # Exact penny-for-penny verification: recalc(rawlog) == ledger total
                audit = recalculate_from_rawlog(
                    tmp_path / "rawlog.jsonl", PricingConfig.default()
                )
                ledger_total = runner.ledger.snapshot().total_spent_cny
                self.assertEqual(audit.cost_diff_cny, Decimal("0"))
                self.assertEqual(audit.total_cost_cny, ledger_total)
                self.assertGreaterEqual(audit.conservative_settlements, 3)
                self.assertEqual(audit.over_reservations, 2)
                self.assertGreaterEqual(len(audit.warnings), 2)

    def test_balance_check_huawei_reminder_and_deepseek_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(scenarios=["normal_huawei"]) as srv:
                hw_cfg = load_config(
                    cli_args={
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "ledger_path": str(tmp_path / "hw_ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "hw_rawlog.jsonl"),
                    },
                    env={},
                )
                hw_runner = ExperimentRunner(
                    hw_cfg, MaskedSecret("bal-hw-key-0000000000000000")
                )
                bal, _rep = hw_runner.pre_batch_check("EXP-0")
                self.assertFalse(bal.supported)
                self.assertIn("华为云费用中心", bal.message)

            with FakeDSServer(scenarios=["normal_deepseek"], balance_cny="10.00") as srv:
                ds_cfg = load_config(
                    cli_args={
                        "provider": PROVIDER_DEEPSEEK,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "ledger_path": str(tmp_path / "ds_ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "ds_rawlog.jsonl"),
                    },
                    env={},
                )
                ds_runner = ExperimentRunner(
                    ds_cfg, MaskedSecret("bal-ds-key-0000000000000000")
                )
                with self.assertRaises(BudgetStoppedError) as ctx:
                    ds_runner.pre_batch_check("EXP-0")
                self.assertIn("余额", str(ctx.exception))

            with FakeDSServer(scenarios=["normal_deepseek"], balance_cny="500.00") as srv:
                ds_cfg2 = load_config(
                    cli_args={
                        "provider": PROVIDER_DEEPSEEK,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "ledger_path": str(tmp_path / "ds_ledger2.jsonl"),
                        "rawlog_path": str(tmp_path / "ds_rawlog2.jsonl"),
                    },
                    env={},
                )
                ds_runner2 = ExperimentRunner(
                    ds_cfg2, MaskedSecret("bal-ds-key-0000000000000000")
                )
                bal2, _ = ds_runner2.pre_batch_check("EXP-0")
                self.assertTrue(bal2.supported)
                self.assertEqual(bal2.balance_cny, Decimal("500.00"))

    def test_cli_run_and_recalc_smoke(self) -> None:
        repo_root = Path(__file__).resolve().parents[3]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger_path = tmp_path / "cli_ledger.jsonl"
            rawlog_path = tmp_path / "cli_rawlog.jsonl"
            env = dict(os.environ)
            env["DEEPSEEK_API_KEY"] = "cli-smoke-key-0000000000000000"

            with FakeDSServer(scenarios=["huawei_smoke_receipt"]) as srv:
                run_proc = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "experiments.harness",
                        "run",
                        "--base-url",
                        srv.base_url,
                        "--allow-insecure-local",
                        "--ledger",
                        str(ledger_path),
                        "--rawlog",
                        str(rawlog_path),
                        "--experiment",
                        "EXP-0",
                        "--run-id",
                        "cli-001",
                        "--prompt",
                        "ping",
                    ],
                    cwd=str(repo_root),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(run_proc.returncode, 0, msg=run_proc.stderr)
                out = json.loads(run_proc.stdout)
                self.assertEqual(out["status"], "ok")
                self.assertEqual(out["total_cost_cny"], "0.000206")

            recalc_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "experiments.harness",
                    "recalc",
                    "--rawlog",
                    str(rawlog_path),
                ],
                cwd=str(repo_root),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(recalc_proc.returncode, 0, msg=recalc_proc.stderr)
            rec_out = json.loads(recalc_proc.stdout)
            self.assertEqual(Decimal(rec_out["cost_diff_cny"]), Decimal("0"))
            self.assertEqual(rec_out["total_cost_cny"], "0.000206")


if __name__ == "__main__":
    unittest.main()
