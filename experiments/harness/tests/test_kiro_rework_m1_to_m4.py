"""Tests for Kiro Round-3 rework items M1-M4 (updated for Round-4 N1 & S3-new)."""

from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from experiments.harness.config import (
    PROVIDER_DEEPSEEK,
    PROVIDER_HUAWEI_MAAS,
    BudgetConfig,
    PricingConfig,
    load_config,
)
from experiments.harness.dsclient import DSClient
from experiments.harness.fakeds import FakeDSServer
from experiments.harness.ledger import (
    CONSERVATIVE_SETTLEMENT_NOTE,
    BudgetLedger,
    BudgetStoppedError,
    LedgerCorruptionError,
    parse_usage,
)
from experiments.harness.rawlog import recalculate_from_rawlog
from experiments.harness.redactor import MaskedSecret, SecretRedactor
from experiments.harness.retry import RetryPolicy
from experiments.harness.runner import ExperimentRunner


class TestKiroReworkM1ToM4(unittest.TestCase):
    def test_m1_redirect_blocked_no_auth_leak_and_conservative_settle(self) -> None:
        """M1: 302 redirect to a second server must NEVER be followed, must NEVER
        leak Authorization, and must settle conservatively at reserved cost.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(scenarios=["normal_huawei"]) as srv2:
                redirect_target = f"{srv2.base_url}/chat/completions"
                with FakeDSServer(
                    scenarios=[{"type": "redirect_302", "location": redirect_target}],
                    loop=False,
                ) as srv1:
                    cfg = load_config(
                        cli_args={
                            "provider": PROVIDER_HUAWEI_MAAS,
                            "base_url": srv1.base_url,
                            "allow_insecure_local": True,
                            "max_completion_tokens": 2048,
                            "ledger_path": str(tmp_path / "ledger.jsonl"),
                            "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                        },
                        env={},
                    )
                    secret_val = "m1-redirect-secret-token-000000000000"
                    runner = ExperimentRunner(
                        config=cfg,
                        api_key=MaskedSecret(secret_val),
                        retry_policy=RetryPolicy(max_consecutive_failures=3, base_delay_seconds=0),
                    )
                    res = runner.run_single(
                        "EXP-0", "m1-redir", [{"role": "user", "content": "hi"}]
                    )
                    self.assertEqual(res.status, "failed")
                    self.assertEqual(res.attempts, 1)
                    # Second server must NEVER have received any request or Authorization header
                    self.assertEqual(len(srv2.state.recorded_requests), 0)

                    # Conservatively settled at reserved cost (NOT 0)
                    expected_reserved = Decimal("0.016530")
                    self.assertEqual(res.total_cost_cny, expected_reserved)
                    self.assertEqual(
                        runner.ledger.snapshot().total_spent_cny, expected_reserved
                    )

                    ledger_text = (tmp_path / "ledger.jsonl").read_text(encoding="utf-8")
                    rawlog_text = (tmp_path / "rawlog.jsonl").read_text(encoding="utf-8")
                    self.assertIn(CONSERVATIVE_SETTLEMENT_NOTE, ledger_text)
                    self.assertNotIn(secret_val, ledger_text)
                    self.assertNotIn(secret_val, rawlog_text)

                    audit = recalculate_from_rawlog(
                        tmp_path / "rawlog.jsonl", PricingConfig.default()
                    )
                    self.assertEqual(audit.total_cost_cny, expected_reserved)
                    self.assertEqual(audit.cost_diff_cny, Decimal("0"))

    def test_m2_max_tokens_param_auto_select_env_override_and_mutually_exclusive(self) -> None:
        """M2: api.deepseek.com auto-selects max_tokens; Huawei defaults to
        max_completion_tokens; DEEPSEEK_MAX_TOKENS_PARAM overrides; never both.
        """
        # 1. api.deepseek.com -> max_tokens
        ds_cfg = load_config(cli_args={"provider": PROVIDER_DEEPSEEK}, env={})
        self.assertEqual(ds_cfg.max_tokens_param, "max_tokens")
        ds_client = DSClient(ds_cfg, MaskedSecret("k"), SecretRedactor())
        ds_payload = ds_client.build_chat_payload([{"role": "user", "content": "hi"}], 2048)
        self.assertEqual(ds_payload.get("max_tokens"), 2048)
        self.assertNotIn("max_completion_tokens", ds_payload)

        # 2. Huawei MaaS -> max_completion_tokens
        hw_cfg = load_config(cli_args={"provider": PROVIDER_HUAWEI_MAAS}, env={})
        self.assertEqual(hw_cfg.max_tokens_param, "max_completion_tokens")
        hw_client = DSClient(hw_cfg, MaskedSecret("k"), SecretRedactor())
        hw_payload = hw_client.build_chat_payload([{"role": "user", "content": "hi"}], 2048)
        self.assertEqual(hw_payload.get("max_completion_tokens"), 2048)
        self.assertNotIn("max_tokens", hw_payload)

        # 3. Environment variable override + verify wire payload against FakeDSServer
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(scenarios=["normal_deepseek"]) as srv:
                cfg_override = load_config(
                    cli_args={
                        "provider": PROVIDER_DEEPSEEK,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "max_completion_tokens": 1500,
                        "ledger_path": str(tmp_path / "ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                    },
                    env={"DEEPSEEK_MAX_TOKENS_PARAM": "max_tokens"},
                )
                self.assertEqual(cfg_override.max_tokens_param, "max_tokens")
                runner = ExperimentRunner(
                    cfg_override, MaskedSecret("m2-wire-key-0000000000000000")
                )
                res = runner.run_single("EXP-0", "m2-wire", [{"role": "user", "content": "hi"}])
                self.assertEqual(res.status, "ok")
                rec = srv.state.recorded_requests[-1]
                self.assertEqual(rec["max_tokens"], 1500)
                self.assertIsNone(rec["max_completion_tokens"])

    def test_m2_server_ignores_output_cap_stops_experiment_immediately_and_bills_actual(self) -> None:
        """M2 + S3-new: If response completion_tokens > requested cap, bill actual usage,
        include the settled triggering RunResult in BatchResult.results, flag
        over_reservation, and immediately stop the experiment.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Request cap = 1024, server ignores it and returns completion_tokens = 5000
            ignore_cap_scenario = {
                "type": "normal_huawei",
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 5000,
                    "prompt_tokens_details": {"cached_tokens": 0},
                    "completion_tokens_details": {"reasoning_tokens": 1000},
                },
            }
            with FakeDSServer(scenarios=[ignore_cap_scenario, "normal_huawei"], loop=False) as srv:
                cfg = load_config(
                    cli_args={
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "max_completion_tokens": 1024,
                        "ledger_path": str(tmp_path / "ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                    },
                    env={},
                )
                runner = ExperimentRunner(
                    cfg, MaskedSecret("m2-cap-key-0000000000000000")
                )
                tasks = [
                    {"run_id": "cap-1", "messages": [{"role": "user", "content": "hi"}]},
                    {"run_id": "cap-2", "messages": [{"role": "user", "content": "hi"}]},
                ]
                batch = runner.run_batch("EXP-0", tasks)
                self.assertTrue(batch.stopped_by_budget)
                # S3-new: triggering settled RunResult is preserved in BatchResult.results
                self.assertEqual(len(batch.results), 1)
                self.assertEqual(batch.results[0].run_id, "cap-1")
                self.assertEqual(batch.results[0].status, "ok")
                # Server must have been called ONLY ONCE (experiment stopped immediately!)
                self.assertEqual(len(srv.state.recorded_requests), 1)
                assert batch.budget_report is not None
                self.assertIn("completion_tokens", batch.budget_report.reason)

                # Ledger must have billed the exact actual usage: (100*2 + 5000*8)/1e6 = 0.040200
                expected_actual = Decimal("0.040200")
                self.assertEqual(runner.ledger.snapshot().total_spent_cny, expected_actual)
                self.assertIn("EXP-0", runner.ledger.snapshot().cap_exceeded_experiments)

                # Subsequent call on same experiment after restart must also be blocked
                runner2 = ExperimentRunner(
                    cfg, MaskedSecret("m2-cap-key-0000000000000000")
                )
                with self.assertRaises(BudgetStoppedError):
                    runner2.run_single("EXP-0", "cap-3", [{"role": "user", "content": "hi"}])

                # Audit recalculation must match ledger to the exact penny
                audit = recalculate_from_rawlog(
                    tmp_path / "rawlog.jsonl", PricingConfig.default()
                )
                self.assertEqual(audit.total_cost_cny, expected_actual)
                self.assertEqual(audit.cost_diff_cny, Decimal("0"))
                self.assertEqual(audit.over_reservations, 1)

    def test_m3_n1_trailing_partial_line_quarantined_and_subsequent_cycles_succeed(self) -> None:
        """M3 + N1: Trailing partial line from crash is quarantined to sibling .crash-*
        file and truncated inside FileLock before read, keeping open reserve counted
        and allowing subsequent reserve/settle cycles to succeed cleanly.
        """
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"
            budget = BudgetConfig(
                total_cap_cny=Decimal("10.00"),
                single_run_cap_cny=Decimal("5.00"),
                stop_ratio=Decimal("0.80"),
                min_completion_tokens=1024,
                experiment_caps_cny={"EXP-0": Decimal("5.00")},
            )
            ledger = BudgetLedger(ledger_path, budget, PricingConfig.default())
            r1 = ledger.reserve_for_request(
                "EXP-0", "crash-r1", PROVIDER_HUAWEI_MAAS, [{"role": "user", "content": "hi"}], 2048
            )
            partial = b'{"entry_type":"settle","reservation_id":"' + r1.reservation_id.encode()[:8]
            with open(ledger_path, "ab") as f:
                f.write(partial)

            # Restart: read-only snapshot reports trailing partial bytes without mutating files
            restarted = BudgetLedger(ledger_path, budget, PricingConfig.default())
            snap = restarted.snapshot()
            self.assertEqual(snap.total_spent_cny, r1.reserved_cost_cny)
            self.assertEqual(snap.trailing_partial_bytes, len(partial))
            self.assertEqual(list(Path(tmp).glob("ledger.jsonl.crash-*")), [])

            # Subsequent write path quarantines & truncates trailing partial line cleanly
            r2 = restarted.reserve_for_request(
                "EXP-0", "clean-r2", PROVIDER_HUAWEI_MAAS, [{"role": "user", "content": "hi"}], 1024
            )
            crash_files = list(Path(tmp).glob("ledger.jsonl.crash-*"))
            self.assertEqual(len(crash_files), 1)
            self.assertEqual(crash_files[0].read_bytes(), partial)
            restarted.settle_reservation(
                r2,
                parse_usage({"prompt_tokens": 10, "completion_tokens": 10}),
            )
            snap2 = restarted.snapshot()
            self.assertGreater(snap2.total_spent_cny, r1.reserved_cost_cny)

    def test_m3_midfile_corrupted_json_refuses_to_start(self) -> None:
        """M3: Any corrupted JSON line not at EOF must raise LedgerCorruptionError."""
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"
            ledger_path.write_text(
                '{"entry_type":"reserve","reservation_id":"r1","experiment_id":"EXP-0","run_id":"1","provider":"huawei_maas","reserved_cost_cny":"0.01"}\n'
                '{"entry_type":"settle", BROKEN_JSON\n'
                '{"entry_type":"reserve","reservation_id":"r2","experiment_id":"EXP-0","run_id":"2","provider":"huawei_maas","reserved_cost_cny":"0.01"}\n',
                encoding="utf-8",
            )
            ledger = BudgetLedger(ledger_path, BudgetConfig(), PricingConfig.default())
            with self.assertRaises(LedgerCorruptionError):
                ledger.snapshot()
            with self.assertRaises(LedgerCorruptionError):
                ledger.reserve_for_request(
                    "EXP-0", "r3", PROVIDER_HUAWEI_MAAS, [{"role": "user", "content": "hi"}], 1024
                )

    def test_m4_drop_connection_conservative_settle_and_shrunk_cap_sent_over_wire(self) -> None:
        """M4: Mid-response socket drop settles conservatively, and dynamically shrunk
        max_completion_tokens is actually transmitted in the HTTP request payload.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 1. Socket drop mid-response -> conservatively settled at reserved cost
            with FakeDSServer(scenarios=["drop_connection"], loop=False) as srv:
                cfg = load_config(
                    cli_args={
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "max_completion_tokens": 2048,
                        "ledger_path": str(tmp_path / "drop_ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "drop_rawlog.jsonl"),
                    },
                    env={},
                )
                runner = ExperimentRunner(
                    cfg,
                    MaskedSecret("m4-drop-key-0000000000000000"),
                    retry_policy=RetryPolicy(max_consecutive_failures=1, base_delay_seconds=0),
                )
                res = runner.run_single("EXP-0", "drop-1", [{"role": "user", "content": "hi"}])
                self.assertEqual(res.status, "failed")
                self.assertEqual(res.total_cost_cny, Decimal("0.016530"))
                self.assertEqual(
                    runner.ledger.snapshot().total_spent_cny, Decimal("0.016530")
                )
                audit = recalculate_from_rawlog(
                    tmp_path / "drop_rawlog.jsonl", PricingConfig.default()
                )
                self.assertEqual(audit.total_cost_cny, Decimal("0.016530"))
                self.assertEqual(audit.cost_diff_cny, Decimal("0"))

            # 2. Dynamically shrunk max_completion_tokens is actually sent over the wire
            with FakeDSServer(scenarios=["normal_huawei"]) as srv:
                cfg_file = tmp_path / "shrink_cfg.json"
                cfg_file.write_text(
                    json.dumps(
                        {
                            "provider": PROVIDER_HUAWEI_MAAS,
                            "base_url": srv.base_url,
                            "allow_insecure_local": True,
                            "max_completion_tokens": 8192,
                            "ledger_path": str(tmp_path / "shrink_ledger.jsonl"),
                            "rawlog_path": str(tmp_path / "shrink_rawlog.jsonl"),
                            "budget": {
                                "total_cap_cny": "10.00",
                                "single_run_cap_cny": "0.020",
                                "stop_ratio": "0.80",
                                "min_completion_tokens": 1024,
                                "experiment_caps_cny": {"EXP-0": "1.00"},
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                cfg_shrink = load_config(config_file=cfg_file, env={})
                runner_s = ExperimentRunner(
                    cfg_shrink, MaskedSecret("m4-shrink-key-0000000000000000")
                )
                res_s = runner_s.run_single(
                    "EXP-0", "shrink-1", [{"role": "user", "content": "你好"}]
                )
                self.assertEqual(res_s.status, "ok")
                self.assertTrue(res_s.was_shrunk)
                sent_cap = srv.state.recorded_requests[-1]["max_completion_tokens"]
                self.assertEqual(sent_cap, res_s.effective_max_completion_tokens)
                self.assertLess(sent_cap, 8192)
                self.assertGreaterEqual(sent_cap, 1024)


if __name__ == "__main__":
    unittest.main()
