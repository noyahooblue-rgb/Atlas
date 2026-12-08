"""Round-7 small fix tests (Event #223): explicit small max_completion_tokens
must not be blocked by min_completion_tokens when budget is sufficient, plus
--min-completion-tokens CLI override.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from experiments.harness import __main__ as cli_main
from experiments.harness.config import (
    PROVIDER_DEEPSEEK,
    PROVIDER_HUAWEI_MAAS,
    PricingConfig,
    load_config,
)
from experiments.harness.fakeds import FakeDSServer
from experiments.harness.ledger import BudgetStoppedError
from experiments.harness.redactor import MaskedSecret
from experiments.harness.runner import ExperimentRunner

SYNTH_R7_KEY = "R7TestKey-" + "".join(f"{i:02x}" for i in range(16))


class TestRound7ExplicitSmallCap(unittest.TestCase):
    def test_r7_1_explicit_small_cap_16_allowed_on_huawei_and_deepseek(self) -> None:
        """Case 1: With sufficient budget, explicit max_completion_tokens=16 is sent
        unchanged as max_completion_tokens=16 (Huawei) and max_tokens=16 (DeepSeek).
        """
        for provider, scenario, expected_param, absent_param in (
            (PROVIDER_HUAWEI_MAAS, "normal_huawei", "max_completion_tokens", "max_tokens"),
            (PROVIDER_DEEPSEEK, "normal_deepseek", "max_tokens", "max_completion_tokens"),
        ):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                small_sc = {
                    "type": scenario,
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 12,
                        "total_tokens": 22,
                    },
                }
                with FakeDSServer(scenarios=[small_sc], loop=False) as srv:
                    cfg = load_config(
                        cli_args={
                            "provider": provider,
                            "base_url": srv.base_url,
                            "allow_insecure_local": True,
                            "max_completion_tokens": 16,
                            "max_tokens_param": expected_param,
                            "ledger_path": str(tmp_path / "ledger.jsonl"),
                            "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                        },
                        env={},
                    )
                    runner = ExperimentRunner(cfg, MaskedSecret(SYNTH_R7_KEY))
                    res = runner.run_single(
                        "EXP-0", f"small-16-{provider}", [{"role": "user", "content": "hi"}]
                    )
                    self.assertEqual(res.status, "ok")
                    self.assertFalse(res.was_shrunk)
                    self.assertEqual(res.effective_max_completion_tokens, 16)
                    rec = srv.state.recorded_requests[-1]
                    self.assertEqual(rec[expected_param], 16)
                    self.assertIsNone(rec[absent_param])

    def test_r7_2_large_request_4096_shrunk_below_1024_stops_by_budget(self) -> None:
        """Case 2: Requesting 4096 when budget only affords ~500 (< 1024) must stop."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "cfg.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "base_url": "http://127.0.0.1:18080/v1",
                        "allow_insecure_local": True,
                        "max_completion_tokens": 4096,
                        "ledger_path": str(tmp_path / "ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                        "budget": {
                            "total_cap_cny": "10.00",
                            "single_run_cap_cny": "0.004146",  # affords 500 output tokens
                            "stop_ratio": "0.80",
                            "min_completion_tokens": 1024,
                            "experiment_caps_cny": {"EXP-0": "5.00"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(config_file=cfg_file, env={})
            runner = ExperimentRunner(cfg, MaskedSecret(SYNTH_R7_KEY))
            with self.assertRaises(BudgetStoppedError) as ctx:
                runner.run_single("EXP-0", "shrink-stop", [{"role": "user", "content": "hi"}])
            self.assertIn("动态下调后 max_completion_tokens=", ctx.exception.report.reason)
            self.assertIn("小于最小阈值 1024", ctx.exception.report.reason)

    def test_r7_3_large_request_4096_shrunk_to_2000_sends_2000(self) -> None:
        """Case 3: Requesting 4096 when budget affords 2000 (>= 1024) shrinks to 2000."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(scenarios=["normal_huawei"], loop=False) as srv:
                cfg_file = tmp_path / "cfg.json"
                cfg_file.write_text(
                    json.dumps(
                        {
                            "provider": PROVIDER_HUAWEI_MAAS,
                            "base_url": srv.base_url,
                            "allow_insecure_local": True,
                            "max_completion_tokens": 4096,
                            "ledger_path": str(tmp_path / "ledger.jsonl"),
                            "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                            "budget": {
                                "total_cap_cny": "10.00",
                                "single_run_cap_cny": "0.016146",  # affords exactly 2000 output tokens
                                "stop_ratio": "0.80",
                                "min_completion_tokens": 1024,
                                "experiment_caps_cny": {"EXP-0": "5.00"},
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                cfg = load_config(config_file=cfg_file, env={})
                runner = ExperimentRunner(cfg, MaskedSecret(SYNTH_R7_KEY))
                res = runner.run_single("EXP-0", "shrink-2000", [{"role": "user", "content": "hi"}])
                self.assertEqual(res.status, "ok")
                self.assertTrue(res.was_shrunk)
                self.assertEqual(res.effective_max_completion_tokens, 2000)
                self.assertEqual(srv.state.recorded_requests[-1]["max_completion_tokens"], 2000)

    def test_r7_4_cli_min_completion_tokens_override_takes_effect(self) -> None:
        """Case 4: CLI --min-completion-tokens overrides budget.min_completion_tokens."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(scenarios=["normal_huawei"], loop=True) as srv:
                cfg_file = tmp_path / "cfg.json"
                cfg_file.write_text(
                    json.dumps(
                        {
                            "provider": PROVIDER_HUAWEI_MAAS,
                            "base_url": srv.base_url,
                            "allow_insecure_local": True,
                            "max_completion_tokens": 4096,
                            "ledger_path": str(tmp_path / "ledger.jsonl"),
                            "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                            "budget": {
                                "total_cap_cny": "10.00",
                                "single_run_cap_cny": "0.004146",  # affords 500 output tokens
                                "stop_ratio": "0.80",
                                "min_completion_tokens": 1024,
                                "experiment_caps_cny": {"EXP-0": "5.00"},
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                with patch.dict(os.environ, {"DEEPSEEK_API_KEY": SYNTH_R7_KEY}, clear=False):
                    # Without override (min=1024): 500 < 1024 -> exit 3 (budget stopped)
                    buf_stop = io.StringIO()
                    with redirect_stdout(buf_stop):
                        rc_stop = cli_main.main(
                            [
                                "run",
                                "--config",
                                str(cfg_file),
                                "--experiment",
                                "EXP-0",
                                "--run-id",
                                "cli-min-stop",
                                "--prompt",
                                "hi",
                            ]
                        )
                    self.assertEqual(rc_stop, 3)

                    # With --min-completion-tokens 256: 500 >= 256 -> succeeds with shrunk cap 500
                    buf_ok = io.StringIO()
                    with redirect_stdout(buf_ok):
                        rc_ok = cli_main.main(
                            [
                                "run",
                                "--config",
                                str(cfg_file),
                                "--min-completion-tokens",
                                "256",
                                "--experiment",
                                "EXP-0",
                                "--run-id",
                                "cli-min-ok",
                                "--prompt",
                                "hi",
                            ]
                        )
                    self.assertEqual(rc_ok, 0, f"Unexpected failure: {buf_ok.getvalue()}")
                    payload = json.loads(buf_ok.getvalue())
                    self.assertEqual(payload["effective_max_completion_tokens"], 500)
                    self.assertEqual(srv.state.recorded_requests[-1]["max_completion_tokens"], 500)


if __name__ == "__main__":
    unittest.main()
