"""Tests for Decimal billing, dynamic token cap, 80% circuit breaker,
M1-M4 safeguards, restart persistence, crash recovery, and multi-process concurrency.
"""

from __future__ import annotations

import json
import multiprocessing
import socket
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from experiments.harness.config import (
    PROVIDER_DEEPSEEK,
    PROVIDER_HUAWEI_MAAS,
    BudgetConfig,
    PricingConfig,
    load_config,
)
from experiments.harness.fakeds import HUAWEI_SMOKE_USAGE, FakeDSServer
from experiments.harness.ledger import (
    CONSERVATIVE_SETTLEMENT_NOTE,
    UNKNOWN_USAGE_WARNING,
    BudgetLedger,
    BudgetStoppedError,
    calculate_cost_cny,
    estimate_input_tokens,
    is_peak_utc,
    parse_usage,
)
from experiments.harness.rawlog import recalculate_from_rawlog
from experiments.harness.redactor import MaskedSecret
from experiments.harness.retry import RetryPolicy
from experiments.harness.runner import ExperimentRunner


def _mp_worker(
    base_url: str,
    ledger_path: str,
    rawlog_path: str,
    worker_id: int,
    runs_per_worker: int,
    exp_cap_str: str,
    total_cap_str: str,
    result_queue: "multiprocessing.Queue[tuple[int, int, bool]]",
) -> None:
    """Top-level worker function (Windows spawn-compatible) for concurrency test."""
    cfg = load_config(
        cli_args={
            "provider": PROVIDER_HUAWEI_MAAS,
            "base_url": base_url,
            "allow_insecure_local": True,
            "max_completion_tokens": 2048,
            "ledger_path": ledger_path,
            "rawlog_path": rawlog_path,
        },
        env={},
    )
    tight_budget = BudgetConfig(
        total_cap_cny=Decimal(total_cap_str),
        single_run_cap_cny=Decimal("1.00"),
        stop_ratio=Decimal("0.80"),
        min_completion_tokens=1024,
        experiment_caps_cny={"EXP-0": Decimal(exp_cap_str)},
    )
    cfg = type(cfg)(**{**cfg.__dict__, "budget": tight_budget})
    runner = ExperimentRunner(
        config=cfg,
        api_key=MaskedSecret("concurrent-test-key-0000000000000000"),
        retry_policy=RetryPolicy(max_consecutive_failures=1, base_delay_seconds=0),
    )
    ok_count = 0
    stopped = False
    for i in range(runs_per_worker):
        try:
            res = runner.run_single(
                experiment_id="EXP-0",
                run_id=f"w{worker_id}-r{i}",
                messages=[{"role": "user", "content": "并发测试"}],
            )
            if res.status == "ok":
                ok_count += 1
        except BudgetStoppedError:
            stopped = True
            break
    result_queue.put((worker_id, ok_count, stopped))


class TestBillingMathAndUsage(unittest.TestCase):
    def test_huawei_smoke_receipt_exact_decimal_no_reasoning_double_bill(self) -> None:
        pricing = PricingConfig.default()
        parsed = parse_usage(HUAWEI_SMOKE_USAGE)
        self.assertEqual(parsed.schema, "huawei_maas")
        self.assertEqual(parsed.miss_tokens, 35)
        self.assertEqual(parsed.hit_tokens, 0)
        self.assertEqual(parsed.output_tokens, 17)
        self.assertEqual(parsed.reasoning_tokens, 14)
        self.assertIsNone(parsed.warning)

        # Manual: (35 * 2.00 + 0 * 0.04 + 17 * 8.00) / 1_000_000 = 206 / 1_000_000
        cost, _ = calculate_cost_cny(parsed, pricing, PROVIDER_HUAWEI_MAAS)
        self.assertEqual(cost, Decimal("0.000206"))

    def test_huawei_cached_tokens_exact_decimal(self) -> None:
        pricing = PricingConfig.default()
        usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 500,
            "prompt_tokens_details": {"cached_tokens": 400},
            "completion_tokens_details": {"reasoning_tokens": 150},
        }
        parsed = parse_usage(usage)
        cost, _ = calculate_cost_cny(parsed, pricing, PROVIDER_HUAWEI_MAAS)
        # (600 * 2.00 + 400 * 0.04 + 500 * 8.00) / 1_000_000 = 5216 / 1_000_000
        self.assertEqual(cost, Decimal("0.005216"))
        self.assertEqual(parsed.reasoning_tokens, 150)

    def test_deepseek_peak_and_off_peak_via_clock(self) -> None:
        pricing = PricingConfig.default()
        usage = {
            "prompt_cache_hit_tokens": 400,
            "prompt_cache_miss_tokens": 600,
            "completion_tokens": 500,
        }
        parsed = parse_usage(usage)
        self.assertEqual(parsed.schema, "deepseek")

        peak_dt = datetime(2026, 12, 7, 2, 30, tzinfo=timezone.utc)
        self.assertTrue(is_peak_utc(peak_dt))
        peak_cost, peak_flag = calculate_cost_cny(
            parsed, pricing, PROVIDER_DEEPSEEK, now_utc=peak_dt
        )
        self.assertTrue(peak_flag)
        self.assertEqual(peak_cost, Decimal("0.005280"))

        off_dt = datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc)
        self.assertFalse(is_peak_utc(off_dt))
        off_cost, off_flag = calculate_cost_cny(
            parsed, pricing, PROVIDER_DEEPSEEK, now_utc=off_dt
        )
        self.assertFalse(off_flag)
        self.assertEqual(off_cost, Decimal("0.002640"))

        sat_dt = datetime(2026, 12, 12, 2, 30, tzinfo=timezone.utc)
        self.assertFalse(is_peak_utc(sat_dt))

    def test_unknown_usage_falls_back_to_highest_rate_with_warning(self) -> None:
        pricing = PricingConfig.default()
        parsed = parse_usage({"weird_field": 999}, fallback_input_tokens=300)
        self.assertEqual(parsed.warning, UNKNOWN_USAGE_WARNING)
        self.assertEqual(parsed.miss_tokens, 300)
        off_dt = datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc)
        cost, _ = calculate_cost_cny(parsed, pricing, PROVIDER_DEEPSEEK, now_utc=off_dt)
        self.assertEqual(cost, Decimal("0.000600"))

    def test_estimate_input_tokens_rule(self) -> None:
        est_zero = estimate_input_tokens(
            [{"role": "user", "content": "测试中文abcdefg"}],
            fixed_overhead=0,
            per_message_overhead=0,
        )
        self.assertEqual(est_zero, 7)
        est_default = estimate_input_tokens([{"role": "user", "content": "测试中文abcdefg"}])
        self.assertEqual(est_default, 7 + 64 + 8)


class TestReworkSafeguardsM1ToM4(unittest.TestCase):
    def test_m1_timeout_settles_conservatively_at_reserved_cost_and_unsent_releases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 1. Timeout must settle at reserved_cost_cny (NOT 0!)
            with FakeDSServer(scenarios=[{"type": "timeout", "delay": 0.4}], loop=False) as srv:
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
                    api_key=MaskedSecret("m1-timeout-key-0000000000000000"),
                    retry_policy=RetryPolicy(max_consecutive_failures=1, base_delay_seconds=0),
                )
                res = runner.run_single("EXP-0", "m1-to", [{"role": "user", "content": "超时测试"}])
                self.assertEqual(res.status, "failed")
                # est_input = 4 (4 CJK chars) -> 4*2/1e6 = 0.000008
                # max_completion = 2048 -> 2048*8/1e6 = 0.016384 => reserved = 0.016392
                expected_reserved = Decimal("0.016536")
                self.assertEqual(res.total_cost_cny, expected_reserved)
                self.assertEqual(runner.ledger.snapshot().total_spent_cny, expected_reserved)

                ledger_lines = [
                    json.loads(line)
                    for line in (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
                ]
                settle_rec = next(r for r in ledger_lines if r["entry_type"] == "settle")
                self.assertEqual(settle_rec["settlement_note"], CONSERVATIVE_SETTLEMENT_NOTE)
                self.assertTrue(settle_rec["conservative_settlement"])

                audit = recalculate_from_rawlog(
                    tmp_path / "rawlog.jsonl", PricingConfig.default()
                )
                self.assertEqual(audit.total_cost_cny, expected_reserved)
                self.assertEqual(audit.cost_diff_cny, Decimal("0"))

            # 2. Connection refused (definitely unsent) -> released (0 cost)
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            closed_port = sock.getsockname()[1]
            sock.close()

            cfg_refused = load_config(
                cli_args={
                    "provider": PROVIDER_HUAWEI_MAAS,
                    "base_url": f"http://127.0.0.1:{closed_port}/v2",
                    "allow_insecure_local": True,
                    "max_completion_tokens": 2048,
                    "ledger_path": str(tmp_path / "ledger_refused.jsonl"),
                    "rawlog_path": str(tmp_path / "rawlog_refused.jsonl"),
                },
                env={},
            )
            runner_refused = ExperimentRunner(
                config=cfg_refused,
                api_key=MaskedSecret("m1-refused-key-0000000000000000"),
                retry_policy=RetryPolicy(max_consecutive_failures=1, base_delay_seconds=0),
            )
            res_ref = runner_refused.run_single(
                "EXP-0", "m1-ref", [{"role": "user", "content": "hi"}]
            )
            self.assertEqual(res_ref.status, "failed")
            self.assertEqual(res_ref.total_cost_cny, Decimal("0"))
            self.assertEqual(runner_refused.ledger.snapshot().total_spent_cny, Decimal("0"))

            # 3. HTTP 401 without usage -> released (0 cost)
            with FakeDSServer(scenarios=[{"type": "echo_auth_error", "status": 401}], loop=False) as srv:
                cfg_401 = load_config(
                    cli_args={
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "ledger_path": str(tmp_path / "ledger_401.jsonl"),
                        "rawlog_path": str(tmp_path / "rawlog_401.jsonl"),
                    },
                    env={},
                )
                runner_401 = ExperimentRunner(
                    config=cfg_401,
                    api_key=MaskedSecret("m1-401-key-0000000000000000"),
                    retry_policy=RetryPolicy(max_consecutive_failures=1, base_delay_seconds=0),
                )
                res_401 = runner_401.run_single(
                    "EXP-0", "m1-401", [{"role": "user", "content": "hi"}]
                )
                self.assertEqual(res_401.status, "failed")
                self.assertEqual(res_401.total_cost_cny, Decimal("0"))
                self.assertEqual(runner_401.ledger.snapshot().total_spent_cny, Decimal("0"))

    def test_m2_unknown_or_empty_usage_floors_at_reserved_cost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            scenarios = [
                {"type": "unknown_usage", "usage": {}},
                {"type": "unknown_usage", "usage": {"total_tokens": 50}},
            ]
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
                    api_key=MaskedSecret("m2-key-0000000000000000"),
                )
                # est_input for "hi" = 1 -> 0.000002; 2048*8/1e6 = 0.016384 => reserved = 0.016386
                expected_reserved = Decimal("0.016386")

                r_empty = runner.run_single("EXP-0", "m2-empty", [{"role": "user", "content": "hi"}])
                self.assertEqual(r_empty.status, "ok")
                assert r_empty.usage is not None
                self.assertEqual(r_empty.usage.warning, UNKNOWN_USAGE_WARNING)
                self.assertGreaterEqual(r_empty.total_cost_cny, expected_reserved)

                r_total = runner.run_single("EXP-0", "m2-total", [{"role": "user", "content": "hi"}])
                self.assertEqual(r_total.status, "ok")
                assert r_total.usage is not None
                self.assertEqual(r_total.usage.warning, UNKNOWN_USAGE_WARNING)
                self.assertGreaterEqual(r_total.total_cost_cny, expected_reserved)

                audit = recalculate_from_rawlog(
                    tmp_path / "rawlog.jsonl", PricingConfig.default()
                )
                self.assertEqual(audit.cost_diff_cny, Decimal("0"))
                self.assertEqual(audit.total_cost_cny, runner.ledger.snapshot().total_spent_cny)

    def test_m3_over_reservation_flag_2pct_margin_and_3_strike_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Model returns huge completion_tokens (10000) despite max_completion_tokens=1024
            # Reserved for 1024 tokens ~ 0.008194 CNY; actual = (100*2 + 10000*8)/1e6 = 0.0802 CNY
            over_scenario = {
                "type": "normal_huawei",
                "usage": {
                    "prompt_tokens": 50000,
                    "completion_tokens": 1000,
                    "prompt_tokens_details": {"cached_tokens": 0},
                    "completion_tokens_details": {"reasoning_tokens": 200},
                },
            }
            with FakeDSServer(scenarios=[over_scenario], loop=True) as srv:
                cfg_file = tmp_path / "cfg.json"
                cfg_file.write_text(
                    json.dumps(
                        {
                            "provider": PROVIDER_HUAWEI_MAAS,
                            "base_url": srv.base_url,
                            "allow_insecure_local": True,
                            "max_completion_tokens": 1024,
                            "ledger_path": str(tmp_path / "ledger.jsonl"),
                            "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                            "budget": {
                                "total_cap_cny": "10.00",
                                "single_run_cap_cny": "5.00",
                                "stop_ratio": "0.80",
                                "min_completion_tokens": 1024,
                                "total_safety_margin": "0.02",
                                "max_over_reservations_per_exp": 3,
                                "experiment_caps_cny": {"EXP-0": "5.00"},
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                cfg = load_config(config_file=cfg_file, env={})
                runner = ExperimentRunner(
                    config=cfg, api_key=MaskedSecret("m3-key-0000000000000000")
                )

                # First 3 calls succeed and each records over_reservation=True
                for i in range(3):
                    res = runner.run_single(
                        "EXP-0", f"over-{i}", [{"role": "user", "content": "hi"}]
                    )
                    self.assertEqual(res.status, "ok")

                # 4th call must be stopped by 3-strike over-reservation breaker!
                with self.assertRaises(BudgetStoppedError) as ctx:
                    runner.run_single("EXP-0", "over-3", [{"role": "user", "content": "hi"}])
                self.assertIn("超预扣", str(ctx.exception))
                self.assertEqual(ctx.exception.report.over_reservation_count, 3)

                # Verify ledger & rawlog both flagged over_reservation=True and positive over_reservation_cny
                ledger_settles = [
                    json.loads(line)
                    for line in (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
                    if json.loads(line).get("entry_type") == "settle"
                ]
                self.assertEqual(len(ledger_settles), 3)
                for s in ledger_settles:
                    self.assertTrue(s["over_reservation"])
                    self.assertGreater(Decimal(s["over_reservation_cny"]), Decimal("0"))

                raw_ok = [
                    json.loads(line)
                    for line in (tmp_path / "rawlog.jsonl").read_text(encoding="utf-8").splitlines()
                    if json.loads(line).get("status") == "ok"
                ]
                self.assertEqual(len(raw_ok), 3)
                for r in raw_ok:
                    self.assertTrue(r["over_reservation"])
                    self.assertGreater(Decimal(r["over_reservation_cny"]), Decimal("0"))

            # Verify 2% total safety margin (effective_total_cap = total_cap * 0.98)
            budget_margin = BudgetConfig(
                total_cap_cny=Decimal("1.00"),  # effective hard line = 0.98
                single_run_cap_cny=Decimal("5.00"),
                stop_ratio=Decimal("0.99"),
                min_completion_tokens=1024,
                total_safety_margin=Decimal("0.02"),
                experiment_caps_cny={"EXP-0": Decimal("5.00")},
            )
            self.assertEqual(budget_margin.effective_total_cap(), Decimal("0.98"))
            ledger_m = BudgetLedger(
                tmp_path / "ledger_margin.jsonl", budget_margin, PricingConfig.default()
            )
            # Pre-populate 0.98 spent via direct reserve/settle
            r0 = ledger_m.reserve_for_request(
                "EXP-0", "fill", PROVIDER_HUAWEI_MAAS, [{"role": "user", "content": "a"}], 1024
            )
            ledger_m.settle_reservation(
                r0,
                parse_usage({"prompt_tokens": 490000, "completion_tokens": 0}),  # 490000*2/1e6 = 0.98
            )
            with self.assertRaises(BudgetStoppedError) as ctx_m:
                ledger_m.reserve_for_request(
                    "EXP-0", "after-98", PROVIDER_HUAWEI_MAAS, [{"role": "user", "content": "a"}], 1024
                )
            self.assertIn("安全硬线", str(ctx_m.exception))

    def test_m4_single_run_cap_isolated_by_experiment_id_and_run_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"
            budget = BudgetConfig(
                total_cap_cny=Decimal("10.00"),
                single_run_cap_cny=Decimal("0.05"),
                stop_ratio=Decimal("0.80"),
                min_completion_tokens=1024,
                experiment_caps_cny={"EXP-0": Decimal("5.00"), "EXP-2": Decimal("5.00")},
            )
            ledger = BudgetLedger(ledger_path, budget, PricingConfig.default())

            # Spend entire single_run_cap (0.05) on (EXP-0, run-1)
            r0 = ledger.reserve_for_request(
                "EXP-0", "run-1", PROVIDER_HUAWEI_MAAS, [{"role": "user", "content": "hi"}], 1024
            )
            ledger.settle_reservation(
                r0, parse_usage({"prompt_tokens": 0, "completion_tokens": 6250})  # 0.05 CNY
            )

            # Another call on (EXP-0, run-1) must be blocked by single_run_cap
            with self.assertRaises(BudgetStoppedError):
                ledger.reserve_for_request(
                    "EXP-0", "run-1", PROVIDER_HUAWEI_MAAS, [{"role": "user", "content": "hi"}], 1024
                )

            # Same run_id="run-1" under DIFFERENT experiment EXP-2 must succeed!
            r2 = ledger.reserve_for_request(
                "EXP-2", "run-1", PROVIDER_HUAWEI_MAAS, [{"role": "user", "content": "hi"}], 1024
            )
            self.assertEqual(r2.experiment_id, "EXP-2")
            self.assertEqual(r2.run_id, "run-1")


class TestDynamicCapCircuitBreakerAndDurability(unittest.TestCase):
    def test_dynamic_max_completion_tokens_shrink_and_stop_below_1024(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"
            pricing = PricingConfig.default()
            budget = BudgetConfig(
                total_cap_cny=Decimal("10.00"),
                single_run_cap_cny=Decimal("0.020"),
                stop_ratio=Decimal("0.80"),
                min_completion_tokens=1024,
                experiment_caps_cny={"EXP-0": Decimal("1.00")},
            )
            ledger = BudgetLedger(ledger_path, budget, pricing)

            res = ledger.reserve_for_request(
                experiment_id="EXP-0",
                run_id="r1",
                provider=PROVIDER_HUAWEI_MAAS,
                messages=[{"role": "user", "content": "你好"}],
                requested_max_completion_tokens=8192,
            )
            self.assertTrue(res.was_shrunk)
            self.assertGreaterEqual(res.effective_max_completion_tokens, 1024)
            self.assertLess(res.effective_max_completion_tokens, 8192)
            self.assertLessEqual(res.reserved_cost_cny, Decimal("0.020"))
            ledger.release_reservation(res, "test_cleanup")

            tight_budget = BudgetConfig(
                total_cap_cny=Decimal("10.00"),
                single_run_cap_cny=Decimal("0.005"),
                stop_ratio=Decimal("0.80"),
                min_completion_tokens=1024,
                experiment_caps_cny={"EXP-0": Decimal("1.00")},
            )
            tight_ledger = BudgetLedger(ledger_path, tight_budget, pricing)
            with self.assertRaises(BudgetStoppedError) as ctx:
                tight_ledger.reserve_for_request(
                    experiment_id="EXP-0",
                    run_id="r2",
                    provider=PROVIDER_HUAWEI_MAAS,
                    messages=[{"role": "user", "content": "你好"}],
                    requested_max_completion_tokens=4096,
                )
            self.assertIn("预算停止", str(ctx.exception))
            self.assertIn("1024", str(ctx.exception))

    def test_100_run_batch_stops_at_80_percent_and_persists_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            scenario = {
                "type": "normal_huawei",
                "usage": {
                    "prompt_tokens": 10000,
                    "completion_tokens": 10000,
                    "prompt_tokens_details": {"cached_tokens": 0},
                    "completion_tokens_details": {"reasoning_tokens": 2000},
                },
            }
            with FakeDSServer(scenarios=[scenario], loop=True) as srv:
                cfg_file = tmp_path / "cfg.json"
                cfg_file.write_text(
                    json.dumps(
                        {
                            "provider": PROVIDER_HUAWEI_MAAS,
                            "base_url": srv.base_url,
                            "allow_insecure_local": True,
                            "max_completion_tokens": 12000,
                            "ledger_path": str(tmp_path / "ledger.jsonl"),
                            "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                            "budget": {
                                "total_cap_cny": "2.00",
                                "single_run_cap_cny": "1.00",
                                "stop_ratio": "0.80",
                                "min_completion_tokens": 1024,
                                "experiment_caps_cny": {"EXP-0": "2.00"},
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                cfg = load_config(config_file=cfg_file, env={})
                runner1 = ExperimentRunner(
                    config=cfg,
                    api_key=MaskedSecret("batch-test-key-0000000000000000"),
                )
                tasks = [
                    {"run_id": f"r-{i}", "messages": [{"role": "user", "content": "hi"}]}
                    for i in range(100)
                ]
                batch = runner1.run_batch("EXP-0", tasks)
                self.assertTrue(batch.stopped_by_budget)
                assert batch.budget_report is not None
                self.assertIn("预算停止报告", batch.budget_report.format_text())
                self.assertGreater(len(batch.results), 0)
                self.assertLess(len(batch.results), 100)
                snap1 = runner1.ledger.snapshot()
                self.assertLessEqual(snap1.experiment_spent_cny["EXP-0"], Decimal("1.60"))
                self.assertLessEqual(snap1.total_spent_cny, Decimal("1.96"))

                runner2 = ExperimentRunner(
                    config=cfg,
                    api_key=MaskedSecret("batch-test-key-0000000000000000"),
                )
                snap2 = runner2.ledger.snapshot()
                self.assertEqual(snap2.total_spent_cny, snap1.total_spent_cny)
                with self.assertRaises(BudgetStoppedError):
                    runner2.run_single(
                        "EXP-0",
                        "after-restart",
                        [{"role": "user", "content": "hi"}],
                    )

    def test_crash_recovery_after_reserve_and_after_rawlog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger_path = tmp_path / "ledger.jsonl"
            rawlog_path = tmp_path / "rawlog.jsonl"
            pricing = PricingConfig.default()
            budget = BudgetConfig(
                total_cap_cny=Decimal("10.00"),
                single_run_cap_cny=Decimal("5.00"),
                stop_ratio=Decimal("0.80"),
                min_completion_tokens=1024,
                experiment_caps_cny={"EXP-0": Decimal("5.00")},
            )
            ledger = BudgetLedger(ledger_path, budget, pricing)

            res_a = ledger.reserve_for_request(
                experiment_id="EXP-0",
                run_id="crash-before-log",
                provider=PROVIDER_HUAWEI_MAAS,
                messages=[{"role": "user", "content": "hello"}],
                requested_max_completion_tokens=2048,
            )
            res_b = ledger.reserve_for_request(
                experiment_id="EXP-0",
                run_id="crash-after-log",
                provider=PROVIDER_HUAWEI_MAAS,
                messages=[{"role": "user", "content": "hello"}],
                requested_max_completion_tokens=2048,
            )
            rawlog_path.write_text(
                json.dumps(
                    {
                        "reservation_id": res_b.reservation_id,
                        "experiment_id": "EXP-0",
                        "run_id": "crash-after-log",
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "cost_cny": "0.000206",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            restarted = BudgetLedger(ledger_path, budget, pricing)
            reconciled = restarted.reconcile_from_rawlog(rawlog_path)
            self.assertEqual(reconciled, 1)

            snap = restarted.snapshot()
            expected_total = res_a.reserved_cost_cny + Decimal("0.000206")
            self.assertEqual(snap.total_spent_cny, expected_total)
            self.assertIn(res_a.reservation_id, snap.open_reservations)
            self.assertNotIn(res_b.reservation_id, snap.open_reservations)

    def test_multiprocess_concurrent_locking_never_overspends(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger_path = str(tmp_path / "ledger.jsonl")
            rawlog_path = str(tmp_path / "rawlog.jsonl")
            scenario = {
                "type": "normal_huawei",
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 2000,
                    "prompt_tokens_details": {"cached_tokens": 0},
                    "completion_tokens_details": {"reasoning_tokens": 100},
                },
            }
            with FakeDSServer(scenarios=[scenario], loop=True) as srv:
                q: "multiprocessing.Queue[tuple[int, int, bool]]" = multiprocessing.Queue()
                procs = [
                    multiprocessing.Process(
                        target=_mp_worker,
                        args=(
                            srv.base_url,
                            ledger_path,
                            rawlog_path,
                            wid,
                            10,
                            "0.25",
                            "0.25",
                            q,
                        ),
                    )
                    for wid in range(4)
                ]
                for p in procs:
                    p.start()
                for p in procs:
                    p.join(timeout=30)
                    self.assertEqual(p.exitcode, 0)

                results = [q.get(timeout=5) for _ in procs]
                total_ok = sum(r[1] for r in results)
                any_stopped = any(r[2] for r in results)
                self.assertGreater(total_ok, 0)
                self.assertTrue(any_stopped)

                ledger = BudgetLedger(
                    ledger_path,
                    BudgetConfig(
                        total_cap_cny=Decimal("0.25"),
                        single_run_cap_cny=Decimal("1.00"),
                        stop_ratio=Decimal("0.80"),
                        min_completion_tokens=1024,
                        experiment_caps_cny={"EXP-0": Decimal("0.25")},
                    ),
                    PricingConfig.default(),
                )
                snap = ledger.snapshot()
                self.assertLessEqual(snap.experiment_spent_cny["EXP-0"], Decimal("0.20"))
                self.assertLessEqual(snap.total_spent_cny, Decimal("0.245"))


if __name__ == "__main__":
    unittest.main()
