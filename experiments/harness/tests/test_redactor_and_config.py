"""Tests for SecretRedactor, 4-level config precedence, and URL safety."""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from experiments.harness.config import (
    PROVIDER_DEEPSEEK,
    PROVIDER_HUAWEI_MAAS,
    ConfigError,
    PricingConfig,
    load_api_key,
    load_config,
    validate_base_url,
)
from experiments.harness.dsclient import DSClient, DSHTTPError
from experiments.harness.fakeds import FakeDSServer
from experiments.harness.redactor import REDACTED_PLACEHOLDER, MaskedSecret, SecretRedactor
from experiments.harness.retry import RetryPolicy
from experiments.harness.runner import ExperimentRunner

# Synthetic 86-char non-sk- key mimicking Huawei ModelArts MaaS key format
# Constructed dynamically so static secret scanners do not flag test fixtures
FAKE_HUAWEI_KEY = "HwMaasDummyFixture" + "".join(f"{i:02d}x" for i in range(22)) + "AB"
FAKE_SK_KEY = "sk-" + "dummy-" + "".join(chr(97 + (i % 26)) for i in range(32))


class TestSecretRedactor(unittest.TestCase):
    def test_redacts_raw_urlencoded_base64_and_split_halves(self) -> None:
        self.assertEqual(len(FAKE_HUAWEI_KEY), 86)
        redactor = SecretRedactor([FAKE_HUAWEI_KEY, FAKE_SK_KEY])

        mid = len(FAKE_HUAWEI_KEY) // 2
        first_half = FAKE_HUAWEI_KEY[:mid]
        second_half = FAKE_HUAWEI_KEY[mid:]
        url_enc = urllib.parse.quote(FAKE_HUAWEI_KEY, safe="")
        b64_enc = base64.b64encode(FAKE_HUAWEI_KEY.encode("utf-8")).decode("ascii")
        b64_half = base64.b64encode(first_half.encode("utf-8")).decode("ascii")

        sample = (
            f"raw={FAKE_HUAWEI_KEY} sk={FAKE_SK_KEY} "
            f"url={url_enc} b64={b64_enc} "
            f"h1={first_half} h2={second_half} b64h1={b64_half} "
            f"Authorization: Bearer arbitrary-unregistered-token-xyz"
        )
        redacted = redactor.redact_text(sample)

        for forbidden in (
            FAKE_HUAWEI_KEY,
            FAKE_SK_KEY,
            first_half,
            second_half,
            url_enc,
            b64_enc,
            b64_half,
            "arbitrary-unregistered-token-xyz",
        ):
            self.assertNotIn(forbidden, redacted)
        self.assertIn(REDACTED_PLACEHOLDER, redacted)

    def test_masked_secret_and_client_repr_never_leak(self) -> None:
        secret = MaskedSecret(FAKE_HUAWEI_KEY)
        self.assertNotIn(FAKE_HUAWEI_KEY, str(secret))
        self.assertNotIn(FAKE_HUAWEI_KEY, repr(secret))
        self.assertEqual(str(secret), REDACTED_PLACEHOLDER)

        cfg = load_config(env={})
        client = DSClient(cfg, secret, SecretRedactor([secret]))
        self.assertNotIn(FAKE_HUAWEI_KEY, repr(client))
        self.assertNotIn(FAKE_HUAWEI_KEY, str(client))

    def test_malicious_http_echo_zero_leak_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(scenarios=["echo_auth_error"]) as srv:
                cfg = load_config(
                    cli_args={
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "ledger_path": str(tmp_path / "ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                    },
                    env={},
                )
                runner = ExperimentRunner(
                    config=cfg,
                    api_key=MaskedSecret(FAKE_HUAWEI_KEY),
                    retry_policy=RetryPolicy(max_consecutive_failures=1, base_delay_seconds=0),
                )
                res = runner.run_single(
                    experiment_id="EXP-0",
                    run_id="leak-test-1",
                    messages=[{"role": "user", "content": "hi"}],
                )
                self.assertEqual(res.status, "failed")
                assert res.error is not None

                # Check direct client exception too
                with self.assertRaises(DSHTTPError) as ctx:
                    runner.client.chat_completions([{"role": "user", "content": "hi"}])
                err_text = str(ctx.exception) + "\n" + ctx.exception.redacted_body

                rawlog_text = (tmp_path / "rawlog.jsonl").read_text(encoding="utf-8")
                ledger_text = (tmp_path / "ledger.jsonl").read_text(encoding="utf-8")
                combined = "\n".join([res.error, err_text, rawlog_text, ledger_text])

                mid = len(FAKE_HUAWEI_KEY) // 2
                for needle in (
                    FAKE_HUAWEI_KEY,
                    FAKE_HUAWEI_KEY[:mid],
                    FAKE_HUAWEI_KEY[mid:],
                    urllib.parse.quote(FAKE_HUAWEI_KEY, safe=""),
                    base64.b64encode(FAKE_HUAWEI_KEY.encode("utf-8")).decode("ascii"),
                ):
                    self.assertNotIn(needle, combined)
                self.assertIn(REDACTED_PLACEHOLDER, rawlog_text)


class TestConfigPrecedenceAndSecurity(unittest.TestCase):
    def test_four_level_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "cfg.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "base_url": "https://file.example.com/v2",
                        "allow_custom_host": True,
                        "model": "model-from-file",
                        "thinking": "disabled",
                        "max_completion_tokens": 2048,
                    }
                ),
                encoding="utf-8",
            )

            # Level 4: built-in defaults
            c4 = load_config(env={})
            self.assertEqual(c4.provider, PROVIDER_HUAWEI_MAAS)
            self.assertEqual(c4.base_url, "https://api.modelarts-maas.com/v2")
            self.assertEqual(c4.model, "deepseek-v4.1-flash-1017")
            self.assertEqual(c4.thinking, "enabled")

            # Level 3: env overrides built-in defaults
            env = {
                "DEEPSEEK_PROVIDER": PROVIDER_DEEPSEEK,
                "DEEPSEEK_BASE_URL": "https://env.example.com",
                "DEEPSEEK_ALLOW_CUSTOM_HOST": "true",
                "DEEPSEEK_MODEL": "model-from-env",
                "DEEPSEEK_MAX_COMPLETION_TOKENS": "3000",
            }
            c3 = load_config(env=env)
            self.assertEqual(c3.provider, PROVIDER_DEEPSEEK)
            self.assertEqual(c3.base_url, "https://env.example.com")
            self.assertEqual(c3.model, "model-from-env")
            self.assertEqual(c3.max_completion_tokens, 3000)

            # Level 2: config file overrides env
            c2 = load_config(config_file=cfg_file, env=env)
            self.assertEqual(c2.provider, PROVIDER_HUAWEI_MAAS)
            self.assertEqual(c2.base_url, "https://file.example.com/v2")
            self.assertEqual(c2.model, "model-from-file")
            self.assertEqual(c2.thinking, "disabled")
            self.assertEqual(c2.max_completion_tokens, 2048)

            # Level 1: CLI overrides config file and env
            c1 = load_config(
                cli_args={
                    "base_url": "https://cli.example.com/v2",
                    "model": "model-from-cli",
                    "max_completion_tokens": 1500,
                },
                config_file=cfg_file,
                env=env,
            )
            self.assertEqual(c1.base_url, "https://cli.example.com/v2")
            self.assertEqual(c1.model, "model-from-cli")
            self.assertEqual(c1.max_completion_tokens, 1500)

    def test_url_safety_enforcement(self) -> None:
        self.assertEqual(
            validate_base_url("https://api.modelarts-maas.com/v2/"),
            "https://api.modelarts-maas.com/v2",
        )
        # Plain http to localhost blocked by default
        with self.assertRaises(ConfigError):
            validate_base_url("http://127.0.0.1:8080/v2", allow_insecure_local=False)
        with self.assertRaises(ConfigError):
            validate_base_url("http://localhost:8080/v2", allow_insecure_local=False)
        # Allowed only with explicit opt-in
        self.assertEqual(
            validate_base_url("http://127.0.0.1:8080/v2", allow_insecure_local=True),
            "http://127.0.0.1:8080/v2",
        )
        self.assertEqual(
            validate_base_url("http://localhost:8080/v2", allow_insecure_local=True),
            "http://localhost:8080/v2",
        )
        # Non-local plain http ALWAYS blocked even with opt-in
        with self.assertRaises(ConfigError):
            validate_base_url("http://example.com/v2", allow_insecure_local=True)

    def test_rejects_secret_in_config_file_and_requires_env_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps({"api_key": "should-not-be-here"}), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(config_file=bad, env={})

        with self.assertRaises(ConfigError):
            load_api_key(env={})

        key = load_api_key(env={"DEEPSEEK_API_KEY": FAKE_HUAWEI_KEY})
        self.assertEqual(key.reveal(), FAKE_HUAWEI_KEY)

    def test_bundled_sample_configs_and_pricing_load(self) -> None:
        harness_dir = Path(__file__).resolve().parent.parent
        pricing = PricingConfig.from_file(harness_dir / "pricing.sample.json")
        self.assertEqual(str(pricing.get(PROVIDER_HUAWEI_MAAS).miss_input_per_m), "2.00")
        self.assertEqual(str(pricing.get(PROVIDER_HUAWEI_MAAS).hit_input_per_m), "0.04")
        self.assertEqual(str(pricing.get(PROVIDER_HUAWEI_MAAS).output_per_m), "8.00")

        hw_cfg = load_config(
            config_file=harness_dir / "config.huawei_maas.sample.json", env={}
        )
        self.assertEqual(hw_cfg.provider, PROVIDER_HUAWEI_MAAS)
        self.assertEqual(str(hw_cfg.budget.total_cap_cny), "1070")

        ds_cfg = load_config(
            config_file=harness_dir / "config.deepseek.sample.json", env={}
        )
        self.assertEqual(ds_cfg.provider, PROVIDER_DEEPSEEK)


if __name__ == "__main__":
    unittest.main()
