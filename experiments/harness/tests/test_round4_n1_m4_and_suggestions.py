"""Round-4 rework tests: N1, M4 b-e (break-it -> RED), S1-new..S5-new, and S1..S8."""

from __future__ import annotations

import base64
import hashlib
import json
import multiprocessing
import tempfile
import time
import unittest
import urllib.parse
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from experiments.harness.config import (
    PROVIDER_DEEPSEEK,
    PROVIDER_HUAWEI_MAAS,
    BudgetConfig,
    ConfigError,
    PricingConfig,
    load_config,
    validate_base_url,
)
from experiments.harness.dsclient import DSClient, DSHTTPError
from experiments.harness.fakeds import FakeDSServer
from experiments.harness.ledger import (
    CONSERVATIVE_SETTLEMENT_NOTE,
    BudgetLedger,
    BudgetStoppedError,
    LedgerCorruptionError,
    calculate_cost_cny,
    is_peak_utc,
    parse_usage,
)
from experiments.harness.rawlog import RawLogger, recalculate_from_rawlog
from experiments.harness.redactor import REDACTED_PLACEHOLDER, MaskedSecret, SecretRedactor
from experiments.harness.retry import RetryPolicy
from experiments.harness.runner import ExperimentRunner

# Synthetic non-sk- key constructed dynamically so static scanners stay at 0 leaks.
SYNTH_KEY_WITH_SPECIAL = (
    "HwMaasTest/" + "".join(f"{i:02d}+" for i in range(20)) + "EndTail=99"
)
SYNTH_SK_KEY = "sk-" + "round4-" + "".join(chr(97 + (i % 26)) for i in range(28))


def _m4b_ledger_worker(args: tuple[str, int, float]) -> int:
    """12-process tight-loop reserve_for_request contention worker (Kiro repro)."""
    ledger_str, worker_id, start_at = args
    delay = start_at - time.time()
    if delay > 0:
        time.sleep(delay)
    budget = BudgetConfig(
        total_cap_cny=Decimal("0.20"),
        single_run_cap_cny=Decimal("0.05"),
        stop_ratio=Decimal("0.80"),
        min_completion_tokens=1024,
        total_safety_margin=Decimal("0"),
        experiment_caps_cny={"EXP-0": Decimal("0.20")},
    )
    ledger = BudgetLedger(Path(ledger_str), budget, PricingConfig.default())
    reserved_ok = 0
    for j in range(25):
        try:
            ledger.reserve_for_request(
                experiment_id="EXP-0",
                run_id=f"w{worker_id}-r{j}",
                provider=PROVIDER_HUAWEI_MAAS,
                messages=[{"role": "user", "content": "hi"}],
                requested_max_completion_tokens=1024,
            )
            reserved_ok += 1
        except BudgetStoppedError:
            break
    return reserved_ok


def _m4b_rawlog_worker(args: tuple[str, int]) -> int:
    """12-process large-payload (64KB) rawlog contention worker (exceeds buffered write size)."""
    rawlog_str, worker_id = args
    rawlog = RawLogger(Path(rawlog_str), SecretRedactor())
    payload_char = chr(65 + (worker_id % 26))
    payload = payload_char * 65536
    written = 0
    for j in range(12):
        rawlog.append(
            {
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "experiment_id": "EXP-0",
                "run_id": f"w{worker_id}-r{j}",
                "status": "ok",
                "provider": PROVIDER_HUAWEI_MAAS,
                "payload": payload,
            }
        )
        written += 1
    return written


class TestRound4N1AndM4BToE(unittest.TestCase):
    def test_n1_crash_partial_line_quarantine_and_5_reserve_settle_cycles(self) -> None:
        """N1: Crash partial line (and NUL tail) quarantined to sibling .crash-* file,
        5 consecutive reserve/settle cycles succeed, restart & read succeeds with
        total_spent >= real_spent, and mid-file bad/non-dict JSON still raises
        LedgerCorruptionError.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger_path = tmp_path / "ledger.jsonl"
            budget = BudgetConfig(
                total_cap_cny=Decimal("10.00"),
                single_run_cap_cny=Decimal("5.00"),
                stop_ratio=Decimal("0.80"),
                min_completion_tokens=1024,
                experiment_caps_cny={"EXP-0": Decimal("5.00")},
            )
            ledger = BudgetLedger(ledger_path, budget, PricingConfig.default())
            r0 = ledger.reserve_for_request(
                "EXP-0", "crash-r0", PROVIDER_HUAWEI_MAAS, [{"role": "user", "content": "hi"}], 2048
            )
            # Simulate hard crash leaving an incomplete trailing line without '\n'
            partial_bytes = b'{"entry_type":"settle","reservation_id":"' + r0.reservation_id.encode()[:10]
            with open(ledger_path, "ab") as f:
                f.write(partial_bytes)

            # Restart and run 5 consecutive reserve/settle cycles
            restarted = BudgetLedger(ledger_path, budget, PricingConfig.default())
            settled_sum = Decimal("0")
            for i in range(5):
                res = restarted.reserve_for_request(
                    "EXP-0",
                    f"cycle-{i}",
                    PROVIDER_HUAWEI_MAAS,
                    [{"role": "user", "content": "ping"}],
                    1024,
                )
                sr = restarted.settle_reservation(
                    res,
                    parse_usage({"prompt_tokens": 50, "completion_tokens": 25}),
                )
                settled_sum += sr.actual_cost_cny

            # Verify crash_repair audit entry & sibling .crash-* file
            crash_files = sorted(tmp_path.glob("ledger.jsonl.crash-*"))
            self.assertEqual(len(crash_files), 1)
            self.assertEqual(crash_files[0].read_bytes(), partial_bytes)

            entries = [
                json.loads(line)
                for line in ledger_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            repair_entries = [e for e in entries if e.get("entry_type") == "crash_repair"]
            self.assertEqual(len(repair_entries), 1)
            self.assertEqual(repair_entries[0]["discarded_bytes"], len(partial_bytes))
            self.assertEqual(
                repair_entries[0]["discarded_sha256"],
                hashlib.sha256(partial_bytes).hexdigest(),
            )
            self.assertEqual(repair_entries[0]["crash_file"], crash_files[0].name)

            # Restart again and verify total_spent == r0.reserved + 5 settled (>= real_spent)
            restarted2 = BudgetLedger(ledger_path, budget, PricingConfig.default())
            snap = restarted2.snapshot()
            expected_total = r0.reserved_cost_cny + settled_sum
            self.assertEqual(snap.total_spent_cny, expected_total)
            self.assertGreaterEqual(snap.total_spent_cny, settled_sum)

            # Simulate trailing NUL bytes from power loss -> read-only snapshot reports, write quarantines
            with open(ledger_path, "ab") as f:
                f.write(b"\x00\x00\x00\x00")
            after_nul_ledger = BudgetLedger(ledger_path, budget, PricingConfig.default())
            snap_after_nul = after_nul_ledger.snapshot()
            self.assertEqual(snap_after_nul.total_spent_cny, expected_total)
            self.assertEqual(snap_after_nul.trailing_partial_bytes, 4)
            self.assertEqual(len(list(tmp_path.glob("ledger.jsonl.crash-*"))), 1)
            r_nul = after_nul_ledger.reserve_for_request(
                "EXP-0", "after-nul", PROVIDER_HUAWEI_MAAS, [{"role": "user", "content": "ok"}], 1024
            )
            after_nul_ledger.release_reservation(r_nul, reason="cleanup")
            self.assertEqual(len(list(tmp_path.glob("ledger.jsonl.crash-*"))), 2)

            # Mid-file non-dict JSON line (S5-new) MUST still raise LedgerCorruptionError
            bad_ledger = tmp_path / "nondict_ledger.jsonl"
            bad_ledger.write_text(
                '{"entry_type":"reserve","reservation_id":"a","experiment_id":"EXP-0","run_id":"1","provider":"huawei_maas","reserved_cost_cny":"0.01"}\n'
                "[1, 2, 3]\n"
                '{"entry_type":"reserve","reservation_id":"b","experiment_id":"EXP-0","run_id":"2","provider":"huawei_maas","reserved_cost_cny":"0.01"}\n',
                encoding="utf-8",
            )
            with self.assertRaises(LedgerCorruptionError):
                BudgetLedger(bad_ledger, budget, PricingConfig.default()).snapshot()

    def test_n1_s5new_rawlog_crash_repair_and_recalc(self) -> None:
        """N1 + S5-new: Trailing partial line in rawlog.jsonl is quarantined to
        rawlog.jsonl.crash-* before append and recalculate_from_rawlog.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rawlog_path = tmp_path / "rawlog.jsonl"
            logger = RawLogger(rawlog_path, SecretRedactor())
            logger.append(
                {
                    "timestamp_utc": "2026-12-07T02:00:00+00:00",
                    "experiment_id": "EXP-0",
                    "run_id": "r1",
                    "status": "ok",
                    "provider": PROVIDER_HUAWEI_MAAS,
                    "response": {
                        "usage": {
                            "prompt_tokens": 100,
                            "completion_tokens": 50,
                            "prompt_tokens_details": {"cached_tokens": 0},
                        }
                    },
                    "cost_cny": "0.000600",
                }
            )
            partial = b'{"experiment_id":"EXP-0","truncated'
            with open(rawlog_path, "ab") as f:
                f.write(partial)

            # Next append repairs trailing partial line first
            logger.append(
                {
                    "timestamp_utc": "2026-12-07T02:01:00+00:00",
                    "experiment_id": "EXP-0",
                    "run_id": "r2",
                    "status": "ok",
                    "provider": PROVIDER_HUAWEI_MAAS,
                    "response": {
                        "usage": {
                            "prompt_tokens": 100,
                            "completion_tokens": 50,
                            "prompt_tokens_details": {"cached_tokens": 0},
                        }
                    },
                    "cost_cny": "0.000600",
                }
            )
            crash_files = list(tmp_path.glob("rawlog.jsonl.crash-*"))
            self.assertEqual(len(crash_files), 1)
            self.assertEqual(crash_files[0].read_bytes(), partial)

            audit = recalculate_from_rawlog(rawlog_path, PricingConfig.default())
            self.assertEqual(audit.total_records, 2)
            self.assertEqual(audit.cost_diff_cny, Decimal("0"))
            self.assertEqual(audit.total_cost_cny, Decimal("0.001200"))

    def test_m4b_multiprocess_ledger_and_rawlog_lock_contention(self) -> None:
        """M4-b (Round 5): 12 spawned processes in tight-loop reserve_for_request
        contending on 0.20 CNY cap (0.16 stop line, 0 safety margin) must NEVER
        overspend 0.16 CNY, and 12 processes writing 64KB rawlog lines must NEVER
        produce interleaved/corrupted JSONL lines.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger_path = tmp_path / "ledger.jsonl"
            rawlog_path = tmp_path / "rawlog.jsonl"
            ctx = multiprocessing.get_context("spawn")
            with ctx.Pool(processes=12) as pool:
                ledger_counts = pool.map(
                    _m4b_ledger_worker,
                    [(str(ledger_path), i, time.time() + 0.35) for i in range(12)],
                )
            with ctx.Pool(processes=12) as pool:
                rawlog_counts = pool.map(
                    _m4b_rawlog_worker,
                    [(str(rawlog_path), i) for i in range(12)],
                )

            # 1. Ledger: strict stop line <= 0.16 CNY and > 0
            budget = BudgetConfig(
                total_cap_cny=Decimal("0.20"),
                single_run_cap_cny=Decimal("0.05"),
                stop_ratio=Decimal("0.80"),
                min_completion_tokens=1024,
                total_safety_margin=Decimal("0"),
                experiment_caps_cny={"EXP-0": Decimal("0.20")},
            )
            snap = BudgetLedger(ledger_path, budget, PricingConfig.default()).snapshot()
            self.assertLessEqual(snap.total_spent_cny, Decimal("0.16"))
            self.assertGreater(snap.total_spent_cny, Decimal("0"))
            self.assertEqual(len(snap.open_reservations), sum(ledger_counts))
            self.assertEqual(snap.trailing_partial_bytes, 0)

            # 2. Rawlog: all 144 lines of 64KB payload must parse cleanly with zero corruption
            self.assertEqual(sum(rawlog_counts), 144)
            raw_lines = [
                line
                for line in rawlog_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(raw_lines), 144)
            for line in raw_lines:
                obj = json.loads(line)
                self.assertIsInstance(obj, dict)
                self.assertEqual(len(obj["payload"]), 65536)

    def test_m4c_redactor_each_defense_individually_verified(self) -> None:
        """M4-c + S3: Every individual redaction defense has its own targeted assertion
        that turns RED if that defense is removed.
        """
        key = SYNTH_KEY_WITH_SPECIAL
        self.assertGreaterEqual(len(key), 70)
        redactor = SecretRedactor([key])

        # 1. URL-encoded uppercase (%2F, %2B, %3D) and lowercase (%2f, %2b, %3d)
        url_upper = urllib.parse.quote(key, safe="")
        url_lower = url_upper.replace("%2F", "%2f").replace("%2B", "%2b").replace("%3D", "%3d")
        self.assertNotIn(url_upper, redactor.redact_text(f"u={url_upper}"))
        self.assertNotIn(url_lower, redactor.redact_text(f"l={url_lower}"))

        # 2. Split halves
        mid = len(key) // 2
        self.assertNotIn(key[:mid], redactor.redact_text(f"h1={key[:mid]}"))
        self.assertNotIn(key[mid:], redactor.redact_text(f"h2={key[mid:]}"))

        # 3. Three-way chunks
        third = len(key) // 3
        for chunk in (key[:third], key[third : 2 * third], key[2 * third :]):
            self.assertNotIn(chunk, redactor.redact_text(f"c={chunk}"))

        # 4. Prefix/suffix 12-char slices + sliding middle 12-char window (S3)
        self.assertNotIn(key[:12], redactor.redact_text(f"pre={key[:12]}"))
        self.assertNotIn(key[-12:], redactor.redact_text(f"suf={key[-12:]}"))
        mid_window = key[18:30]
        self.assertNotIn(mid_window, redactor.redact_text(f"mid={mid_window}"))

        # 5. Dict key containing secret
        obj_key_redacted = redactor.redact_obj({f"hdr-{key[:12]}": "val"})
        self.assertNotIn(key[:12], json.dumps(obj_key_redacted, ensure_ascii=False))

        # 6. Sensitive header keys (authorization, x-api-key, api_key)
        hdrs = redactor.redact_obj(
            {
                "Authorization": "unregistered-secret-1",
                "X-API-Key": "unregistered-secret-2",
                "api_key": "unregistered-secret-3",
            }
        )
        for v in hdrs.values():
            self.assertEqual(v, REDACTED_PLACEHOLDER)

        # 7. Unregistered sk- regex pattern
        self.assertNotIn(SYNTH_SK_KEY, redactor.redact_text(f"leaked {SYNTH_SK_KEY}"))

        # 8. S3: Basic auth with arbitrary username lengths (0, 1, 2 byte offset)
        for user in ("", "a", "ab", "abc", "alice"):
            b64_basic = base64.b64encode(f"{user}:{key}".encode("utf-8")).decode("ascii")
            out = redactor.redact_text(f"token={b64_basic}")
            self.assertIn(REDACTED_PLACEHOLDER, out)
            self.assertNotIn(b64_basic, out)

    def test_m4c_http_200_success_response_echoing_secret_redacted_e2e(self) -> None:
        """M4-c: Even on HTTP 200 success, if the server echoes the API key in
        response content, returned response and rawlog.jsonl must contain zero leaks.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(scenarios=["echo_auth_200"], loop=False) as srv:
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
                runner = ExperimentRunner(cfg, MaskedSecret(SYNTH_KEY_WITH_SPECIAL))
                res = runner.run_single("EXP-0", "echo-200", [{"role": "user", "content": "hi"}])
                self.assertEqual(res.status, "ok")
                assert res.response is not None

                combined = "\n".join(
                    [
                        json.dumps(res.response, ensure_ascii=False),
                        (tmp_path / "rawlog.jsonl").read_text(encoding="utf-8"),
                        (tmp_path / "ledger.jsonl").read_text(encoding="utf-8"),
                    ]
                )
                mid = len(SYNTH_KEY_WITH_SPECIAL) // 2
                for needle in (
                    SYNTH_KEY_WITH_SPECIAL,
                    SYNTH_KEY_WITH_SPECIAL[:mid],
                    SYNTH_KEY_WITH_SPECIAL[mid:],
                    urllib.parse.quote(SYNTH_KEY_WITH_SPECIAL, safe=""),
                    base64.b64encode(SYNTH_KEY_WITH_SPECIAL.encode("utf-8")).decode("ascii"),
                ):
                    self.assertNotIn(needle, combined)
                self.assertIn(REDACTED_PLACEHOLDER, combined)

    def test_m4d_streaming_sends_include_usage_and_bills_sse_usage(self) -> None:
        """M4-d: Streaming must send stream_options={'include_usage': True} and
        accurately bill SSE usage (turns RED if stream_options or SSE usage parsing is removed).
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(scenarios=["sse_stream"], loop=False) as srv:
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
                runner = ExperimentRunner(cfg, MaskedSecret("m4d-stream-key-000000000000"))
                res = runner.run_single(
                    "EXP-0", "sse-1", [{"role": "user", "content": "hi"}], stream=True
                )
                self.assertEqual(res.status, "ok")
                rec = srv.state.recorded_requests[-1]
                self.assertTrue(rec["stream"])
                self.assertEqual(rec["stream_options"], {"include_usage": True})

                # Exact SSE usage: 50 miss*2 + 50 hit*0.04 + 25 out*8 = 302 / 1e6 = 0.000302
                expected = Decimal("0.000302")
                self.assertEqual(res.total_cost_cny, expected)
                self.assertEqual(runner.ledger.snapshot().total_spent_cny, expected)
                assert res.usage is not None
                self.assertIsNone(res.usage.warning)
                self.assertEqual(res.usage.output_tokens, 25)
                self.assertEqual(res.usage.reasoning_tokens, 10)

                audit = recalculate_from_rawlog(
                    tmp_path / "rawlog.jsonl", PricingConfig.default()
                )
                self.assertEqual(audit.total_cost_cny, expected)
                self.assertEqual(audit.cost_diff_cny, Decimal("0"))
                self.assertEqual(audit.warnings, [])

    def test_m4e_4xx_never_retried_policy_and_e2e(self) -> None:
        """M4-e(1): 4xx errors (other than 429) must NEVER be retried."""
        policy = RetryPolicy(max_consecutive_failures=3, base_delay_seconds=0)
        for code in (400, 401, 402, 403, 404, 413, 422):
            self.assertFalse(
                policy.is_retryable(DSHTTPError(code, f"HTTP {code}", "")),
                msg=f"HTTP {code} must not be retryable",
            )
        self.assertTrue(policy.is_retryable(DSHTTPError(429, "HTTP 429", "")))
        self.assertTrue(policy.is_retryable(DSHTTPError(500, "HTTP 500", "")))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(
                scenarios=[{"type": "http_error", "status": 400}, "normal_huawei"],
                loop=False,
            ) as srv:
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
                    cfg, MaskedSecret("m4e-4xx-key-000000000000"), retry_policy=policy
                )
                res = runner.run_single("EXP-0", "bad-400", [{"role": "user", "content": "hi"}])
                self.assertEqual(res.status, "failed")
                self.assertEqual(res.attempts, 1)
                self.assertEqual(len(srv.state.recorded_requests), 1)

    def test_m4e_peak_off_peak_exact_utc_boundary_minutes(self) -> None:
        """M4-e(2): Exact UTC boundary minutes for DeepSeek peak/off-peak windows."""
        # 2026-12-07 is Monday; 2026-12-11 is Friday; 2026-12-12 is Saturday; 2026-12-13 is Sunday
        cases = [
            (datetime(2026, 12, 7, 0, 59, tzinfo=timezone.utc), False),
            (datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc), True),
            (datetime(2026, 12, 7, 3, 59, tzinfo=timezone.utc), True),
            (datetime(2026, 12, 7, 4, 0, tzinfo=timezone.utc), False),
            (datetime(2026, 12, 7, 5, 59, tzinfo=timezone.utc), False),
            (datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc), True),
            (datetime(2026, 12, 7, 9, 59, tzinfo=timezone.utc), True),
            (datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc), False),
            (datetime(2026, 12, 11, 9, 59, tzinfo=timezone.utc), True),
            (datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc), False),
            (datetime(2026, 12, 12, 2, 0, tzinfo=timezone.utc), False),
            (datetime(2026, 12, 13, 7, 0, tzinfo=timezone.utc), False),
        ]
        for dt, expected_peak in cases:
            self.assertEqual(
                is_peak_utc(dt),
                expected_peak,
                msg=f"Wrong peak flag for {dt.isoformat()}",
            )

    def test_m4e_deepseek_reasoning_tokens_not_double_billed(self) -> None:
        """M4-e(3): DeepSeek usage with completion_tokens_details.reasoning_tokens
        must NOT double-bill reasoning_tokens on top of completion_tokens.
        """
        usage = {
            "prompt_tokens": 500,
            "completion_tokens": 100,
            "total_tokens": 600,
            "prompt_cache_hit_tokens": 200,
            "prompt_cache_miss_tokens": 300,
            "completion_tokens_details": {"reasoning_tokens": 60},
        }
        parsed = parse_usage(usage)
        self.assertEqual(parsed.schema, "deepseek")
        self.assertEqual(parsed.output_tokens, 100)
        self.assertEqual(parsed.reasoning_tokens, 60)

        peak_ts = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
        cost, peak = calculate_cost_cny(
            parsed, PricingConfig.default(), PROVIDER_DEEPSEEK, now_utc=peak_ts
        )
        self.assertTrue(peak)
        # (300*2.00 + 200*0.20 + 100*8.00) / 1e6 = 1440 / 1e6 = 0.001440 (NOT 1920/1e6)
        self.assertEqual(cost, Decimal("0.001440"))


class TestRound4Suggestions(unittest.TestCase):
    def test_s1new_s7_rawlog_written_before_settle_reconciles_actual_and_cap_exceeded(self) -> None:
        """S1-new + S7: rawlog is persisted before ledger settle; crashing in between
        allows reconcile_from_rawlog on restart to recover BOTH exact actual cost
        (even when actual > reserved) AND completion_cap_exceeded.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            huge_usage = {
                "type": "normal_huawei",
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 5000,
                    "prompt_tokens_details": {"cached_tokens": 0},
                },
            }
            with FakeDSServer(scenarios=[huge_usage, "normal_huawei"], loop=False) as srv:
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
                runner = ExperimentRunner(cfg, MaskedSecret("s1new-key-000000000000"))
                # Simulate crash right after rawlog.append, before ledger.settle_reservation
                with patch.object(
                    runner.ledger,
                    "settle_reservation",
                    side_effect=RuntimeError("simulated crash before settle"),
                ):
                    with self.assertRaises(RuntimeError):
                        runner.run_single("EXP-0", "crash-mid", [{"role": "user", "content": "hi"}])

                # Before restart, ledger only has open reserve (0.008194 CNY)
                self.assertEqual(len(runner.ledger.snapshot().open_reservations), 1)
                self.assertEqual(
                    runner.ledger.snapshot().total_spent_cny, Decimal("0.008338")
                )

                # Restart reconciles from rawlog -> recovers 0.040200 CNY AND cap_exceeded!
                restarted = ExperimentRunner(cfg, MaskedSecret("s1new-key-000000000000"))
                self.assertEqual(restarted.reconciled_on_startup, 1)
                snap = restarted.ledger.snapshot()
                self.assertEqual(snap.total_spent_cny, Decimal("0.040200"))
                self.assertIn("EXP-0", snap.cap_exceeded_experiments)

                with self.assertRaises(BudgetStoppedError):
                    restarted.run_single("EXP-0", "after-reconcile", [{"role": "user", "content": "hi"}])

    def test_s2new_redirect_3xx_with_body_usage_still_settles_conservatively(self) -> None:
        """S2-new: HTTP 3xx must ignore any usage inside the 3xx response body and
        always settle conservatively at full reserved cost.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sc = {
                "type": "redirect_302",
                "location": "http://127.0.0.1:1/never",
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
            with FakeDSServer(scenarios=[sc], loop=False) as srv:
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
                runner = ExperimentRunner(cfg, MaskedSecret("s2new-key-000000000000"))
                res = runner.run_single("EXP-0", "redir-usage", [{"role": "user", "content": "hi"}])
                self.assertEqual(res.status, "failed")
                expected_reserved = Decimal("0.016530")
                self.assertEqual(res.total_cost_cny, expected_reserved)
                self.assertEqual(
                    runner.ledger.snapshot().total_spent_cny, expected_reserved
                )
                ledger_text = (tmp_path / "ledger.jsonl").read_text(encoding="utf-8")
                self.assertIn(CONSERVATIVE_SETTLEMENT_NOTE, ledger_text)

    def test_s3new_global_profile_stop_and_cap_exceeded_tolerance(self) -> None:
        """S3-new: Cap violation stops the same (provider, model, max_tokens_param)
        across experiments, and cap_exceeded_tolerance is respected.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 1. Global profile stop across experiments (EXP-0 triggers -> EXP-2 blocked)
            over_cap = {
                "type": "normal_huawei",
                "usage": {"prompt_tokens": 50, "completion_tokens": 2000},
            }
            with FakeDSServer(scenarios=[over_cap, "normal_huawei"], loop=False) as srv:
                cfg = load_config(
                    cli_args={
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "max_completion_tokens": 1024,
                        "ledger_path": str(tmp_path / "global_ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "global_rawlog.jsonl"),
                    },
                    env={},
                )
                runner = ExperimentRunner(cfg, MaskedSecret("s3new-key-000000000000"))
                batch = runner.run_batch(
                    "EXP-0",
                    [{"run_id": "g-1", "messages": [{"role": "user", "content": "hi"}]}],
                )
                self.assertTrue(batch.stopped_by_budget)
                self.assertEqual(len(batch.results), 1)
                self.assertEqual(len(srv.state.recorded_requests), 1)

                # Different experiment EXP-2 with same (provider, model, max_tokens_param) is blocked!
                with self.assertRaises(BudgetStoppedError):
                    runner.run_single("EXP-2", "g-2", [{"role": "user", "content": "hi"}])
                self.assertEqual(len(srv.state.recorded_requests), 1)

            # 2. Configurable cap_exceeded_tolerance = 5
            tol_scenarios = [
                {"type": "normal_huawei", "usage": {"prompt_tokens": 50, "completion_tokens": 1029}},
                {"type": "normal_huawei", "usage": {"prompt_tokens": 50, "completion_tokens": 1030}},
            ]
            with FakeDSServer(scenarios=tol_scenarios, loop=False) as srv:
                cfg_file = tmp_path / "tol_cfg.json"
                cfg_file.write_text(
                    json.dumps(
                        {
                            "provider": PROVIDER_HUAWEI_MAAS,
                            "base_url": srv.base_url,
                            "allow_insecure_local": True,
                            "max_completion_tokens": 1024,
                            "ledger_path": str(tmp_path / "tol_ledger.jsonl"),
                            "rawlog_path": str(tmp_path / "tol_rawlog.jsonl"),
                            "budget": {"cap_exceeded_tolerance": 5},
                        }
                    ),
                    encoding="utf-8",
                )
                cfg_tol = load_config(config_file=cfg_file, env={})
                runner_tol = ExperimentRunner(cfg_tol, MaskedSecret("s3tol-key-000000000000"))
                # 1029 <= 1024 + 5 -> allowed
                r_ok = runner_tol.run_single("EXP-0", "tol-1", [{"role": "user", "content": "hi"}])
                self.assertEqual(r_ok.status, "ok")
                # 1030 > 1024 + 5 -> stops immediately
                with self.assertRaises(BudgetStoppedError):
                    runner_tol.run_single("EXP-0", "tol-2", [{"role": "user", "content": "hi"}])

    def test_s4_and_s4new_url_userinfo_host_allowlist_provider_param_and_thinking(self) -> None:
        """S4 + S4-new: Block embedded userinfo, enforce HTTPS allowlist with opt-in,
        strip trailing dot, provider-based max_tokens auto-select, and send thinking
        whenever configured.
        """
        # Embedded userinfo ALWAYS rejected
        with self.assertRaises(ConfigError):
            validate_base_url("https://user:pass@api.deepseek.com")
        with self.assertRaises(ConfigError):
            validate_base_url(
                "https://user@api.deepseek.com", allow_custom_host=True
            )

        # Custom HTTPS host rejected by default, allowed with opt-in
        with self.assertRaises(ConfigError):
            validate_base_url("https://custom.gateway.example.com/v2")
        self.assertEqual(
            validate_base_url(
                "https://custom.gateway.example.com/v2", allow_custom_host=True
            ),
            "https://custom.gateway.example.com/v2",
        )

        # Trailing dot on api.deepseek.com. allowed & auto-selects max_tokens
        cfg_dot = load_config(
            cli_args={
                "provider": PROVIDER_HUAWEI_MAAS,
                "base_url": "https://api.deepseek.com./v1",
            },
            env={},
        )
        self.assertEqual(cfg_dot.max_tokens_param, "max_tokens")

        # Provider deepseek on local FakeDSServer auto-selects max_tokens (provider-aware)
        cfg_ds_local = load_config(
            cli_args={
                "provider": PROVIDER_DEEPSEEK,
                "base_url": "http://127.0.0.1:18080/v1",
                "allow_insecure_local": True,
                "thinking": "enabled",
            },
            env={},
        )
        self.assertEqual(cfg_ds_local.max_tokens_param, "max_tokens")
        payload = DSClient(cfg_ds_local, MaskedSecret("k"), SecretRedactor()).build_chat_payload(
            [{"role": "user", "content": "hi"}], 1024
        )
        self.assertEqual(payload["max_tokens"], 1024)
        self.assertEqual(payload["thinking"], {"type": "enabled"})

    def test_s5new_get_balance_redirect_blocked_no_auth_leak(self) -> None:
        """S5-new: GET /user/balance must block 3xx redirects without leaking auth."""
        with FakeDSServer(scenarios=["normal_deepseek"]) as srv2:
            with FakeDSServer(
                scenarios=["normal_deepseek"],
                balance_redirect=f"{srv2.base_url}/user/balance",
            ) as srv1:
                cfg = load_config(
                    cli_args={
                        "provider": PROVIDER_DEEPSEEK,
                        "base_url": srv1.base_url,
                        "allow_insecure_local": True,
                    },
                    env={},
                )
                client = DSClient(cfg, MaskedSecret("s5-bal-key-000000000000"), SecretRedactor())
                with self.assertRaises(DSHTTPError) as ctx:
                    client.get_balance()
                self.assertEqual(ctx.exception.status_code, 302)
                self.assertEqual(len(srv2.state.recorded_requests), 0)

    def test_s1_402_413_422_unbilled_release_and_nested_error_usage_billed(self) -> None:
        """S1: 402/413/422 without usage release reservation; nested error.usage is billed."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            scenarios = [
                {"type": "http_error", "status": 402},
                {"type": "http_error", "status": 413},
                {"type": "http_error", "status": 422},
                {
                    "type": "http_error",
                    "status": 422,
                    "nested_usage": {"prompt_tokens": 100, "completion_tokens": 50},
                },
            ]
            with FakeDSServer(scenarios=scenarios, loop=False) as srv:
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
                runner = ExperimentRunner(cfg, MaskedSecret("s1-err-key-000000000000"))
                for idx, code in enumerate((402, 413, 422)):
                    r = runner.run_single("EXP-0", f"unbilled-{code}", [{"role": "user", "content": "hi"}])
                    self.assertEqual(r.status, "failed")
                    self.assertEqual(r.total_cost_cny, Decimal("0"))
                self.assertEqual(runner.ledger.snapshot().total_spent_cny, Decimal("0"))

                # 422 with nested error.usage MUST be billed: (100*2 + 50*8)/1e6 = 0.000600
                r_nested = runner.run_single("EXP-0", "nested-422", [{"role": "user", "content": "hi"}])
                self.assertEqual(r_nested.status, "failed")
                self.assertEqual(r_nested.total_cost_cny, Decimal("0.000600"))
                self.assertEqual(runner.ledger.snapshot().total_spent_cny, Decimal("0.000600"))

    def test_s2_malformed_200_json_and_sse_settle_conservatively_without_crashing_batch(self) -> None:
        """S2: Malformed HTTP 200 JSON or SSE settles conservatively, redacts secret,
        and marks run failed without crashing run_batch.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            scenarios = ["malformed_200", "malformed_sse_200", "huawei_smoke_receipt"]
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
                    cfg,
                    MaskedSecret(SYNTH_KEY_WITH_SPECIAL),
                    retry_policy=RetryPolicy(max_consecutive_failures=1, base_delay_seconds=0),
                )
                tasks = [
                    {"run_id": "bad-json", "messages": [{"role": "user", "content": "hi"}]},
                    {"run_id": "bad-sse", "messages": [{"role": "user", "content": "hi"}], "stream": True},
                    {"run_id": "good-ok", "messages": [{"role": "user", "content": "hi"}]},
                ]
                batch = runner.run_batch("EXP-0", tasks)
                self.assertFalse(batch.stopped_by_budget)
                self.assertEqual([r.status for r in batch.results], ["failed", "failed", "ok"])
                expected_total = Decimal("0.016530") * 2 + Decimal("0.000206")
                self.assertEqual(runner.ledger.snapshot().total_spent_cny, expected_total)

                rawlog_text = (tmp_path / "rawlog.jsonl").read_text(encoding="utf-8")
                self.assertNotIn(SYNTH_KEY_WITH_SPECIAL, rawlog_text)
                self.assertIn(REDACTED_PLACEHOLDER, rawlog_text)

                audit = recalculate_from_rawlog(
                    tmp_path / "rawlog.jsonl", PricingConfig.default()
                )
                self.assertEqual(audit.total_cost_cny, expected_total)
                self.assertEqual(audit.cost_diff_cny, Decimal("0"))

    def test_s8_pre_batch_check_error_returns_clean_stopped_batch(self) -> None:
        """S8: HTTP/transport errors during pre_batch_check must return a clean
        stopped BatchResult rather than crashing with an unhandled exception.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with FakeDSServer(scenarios=["normal_deepseek"], balance_status=503) as srv:
                cfg = load_config(
                    cli_args={
                        "provider": PROVIDER_DEEPSEEK,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "ledger_path": str(tmp_path / "ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                    },
                    env={},
                )
                runner = ExperimentRunner(cfg, MaskedSecret("s8-bal-key-000000000000"))
                batch = runner.run_batch(
                    "EXP-0",
                    [{"run_id": "t1", "messages": [{"role": "user", "content": "hi"}]}],
                    check_balance=True,
                )
                self.assertTrue(batch.stopped_by_budget)
                self.assertEqual(batch.results, [])
                assert batch.budget_report is not None
                self.assertIn("503", batch.budget_report.reason)


if __name__ == "__main__":
    unittest.main()
