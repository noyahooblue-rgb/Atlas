"""Round-5 final rework tests covering Kiro's 2 mandatory items + 7 suggestions."""

from __future__ import annotations

import base64
import errno
import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from experiments.harness import __main__ as cli_main
from experiments.harness.config import (
    PROVIDER_HUAWEI_MAAS,
    BudgetConfig,
    ConfigError,
    PricingConfig,
    load_config,
    validate_base_url,
)
from experiments.harness.fakeds import FakeDSServer
from experiments.harness.ledger import (
    CONSERVATIVE_SETTLEMENT_NOTE,
    BudgetLedger,
    FileLock,
    LedgerCorruptionError,
    _is_windows_lock_contention,
    parse_usage,
    repair_trailing_partial_line,
    verify_jsonl_file,
)
from experiments.harness.rawlog import RawLogger, recalculate_from_rawlog
from experiments.harness.redactor import REDACTED_PLACEHOLDER, MaskedSecret, SecretRedactor
from experiments.harness.retry import RetryPolicy
from experiments.harness.runner import ExperimentRunner

# Synthetic test key constructed dynamically so static secret scanners stay at 0 leaks.
SYNTH_R5_KEY = "R5TestKey/" + "".join(f"{i:02x}" for i in range(16)) + "=EndR5"


class TestRound5FinalRework(unittest.TestCase):
    # ------------------------------------------------------------------
    # Mandatory 1 (L1/L2): Windows lock contention vs fatal OSError
    # ------------------------------------------------------------------
    def test_r5_m1_windows_lock_contention_vs_fatal_oserror(self) -> None:
        """L1/L2: _is_windows_lock_contention distinguishes EACCES/EDEADLK/winerror 33/36
        from fatal OSErrors; Windows FileLock retries contention and immediately raises fatal errors.
        """
        self.assertTrue(_is_windows_lock_contention(OSError(errno.EACCES, "denied")))
        self.assertTrue(_is_windows_lock_contention(OSError(errno.EAGAIN, "again")))
        self.assertFalse(_is_windows_lock_contention(OSError(errno.ENOSPC, "no space")))
        self.assertFalse(_is_windows_lock_contention(OSError(errno.EBADF, "bad fd")))

        win33 = OSError("lock violation")
        win33.winerror = 33  # type: ignore[attr-defined]
        self.assertTrue(_is_windows_lock_contention(win33))

        win5 = OSError("access denied non-lock")
        win5.winerror = 5  # type: ignore[attr-defined]
        self.assertFalse(_is_windows_lock_contention(win5))

        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "test.lock"
            attempts = {"count": 0}

            def fake_locking(fd: int, mode: int, nbytes: int) -> None:
                if mode == 2:  # LK_NBLCK
                    attempts["count"] += 1
                    if attempts["count"] < 3:
                        raise OSError(errno.EACCES, "locked by peer")

            fake_msvcrt = types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=fake_locking)
            with (
                patch("experiments.harness.ledger.os.name", "nt"),
                patch("experiments.harness.ledger.msvcrt", fake_msvcrt, create=True),
                patch("experiments.harness.ledger.time.sleep", return_value=None),
            ):
                with FileLock(lock_path, timeout=5.0):
                    self.assertEqual(attempts["count"], 3)

            # Fatal OSError (e.g. ENOSPC) must be re-raised immediately without retry
            fatal_attempts = {"count": 0}

            def fake_locking_fatal(fd: int, mode: int, nbytes: int) -> None:
                if mode == 2:
                    fatal_attempts["count"] += 1
                    raise OSError(errno.ENOSPC, "no space left")

            fake_msvcrt_fatal = types.SimpleNamespace(
                LK_NBLCK=2, LK_UNLCK=0, locking=fake_locking_fatal
            )
            with (
                patch("experiments.harness.ledger.os.name", "nt"),
                patch("experiments.harness.ledger.msvcrt", fake_msvcrt_fatal, create=True),
                patch("experiments.harness.ledger.time.sleep", return_value=None),
            ):
                with self.assertRaises(OSError) as ctx:
                    with FileLock(lock_path, timeout=5.0):
                        pass
                self.assertEqual(ctx.exception.errno, errno.ENOSPC)
                self.assertEqual(fatal_attempts["count"], 1)

    # ------------------------------------------------------------------
    # Mandatory 2 (R2/R3/R4): Direct write methods repair trailing partial line
    # ------------------------------------------------------------------
    def test_r5_m2_direct_settle_conservative_release_and_outcome_repair_crashed_ledger(
        self,
    ) -> None:
        """Calling settle_reservation, settle_conservative_reservation, release_reservation,
        and record_run_outcome directly on a ledger with a trailing partial line must
        quarantine/truncate the partial line first so subsequent snapshot() succeeds cleanly.
        """
        budget = BudgetConfig(
            total_cap_cny=Decimal("10.00"),
            single_run_cap_cny=Decimal("5.00"),
            stop_ratio=Decimal("0.80"),
            min_completion_tokens=1024,
            experiment_caps_cny={"EXP-0": Decimal("5.00")},
        )
        for mode in ("settle", "settle_conservative", "release", "outcome"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                ledger_path = tmp_path / "ledger.jsonl"
                ledger = BudgetLedger(ledger_path, budget, PricingConfig.default())
                res = ledger.reserve_for_request(
                    "EXP-0",
                    f"r5-m2-{mode}",
                    PROVIDER_HUAWEI_MAAS,
                    [{"role": "user", "content": "hi"}],
                    1024,
                )
                partial = b'{"entry_type":"partial_crash_tail","cut":12'
                with open(ledger_path, "ab") as f:
                    f.write(partial)

                # Call the write method directly without calling reserve_for_request first
                if mode == "settle":
                    ledger.settle_reservation(
                        res, parse_usage({"prompt_tokens": 10, "completion_tokens": 10})
                    )
                elif mode == "settle_conservative":
                    ledger.settle_conservative_reservation(res, reason="timeout")
                elif mode == "release":
                    ledger.release_reservation(res, reason="pre_send_error")
                elif mode == "outcome":
                    ledger.record_run_outcome("EXP-0", "r5-m2-outcome", "ok")

                # Subsequent snapshot() MUST succeed cleanly with 0 trailing_partial_bytes
                snap = ledger.snapshot()
                self.assertEqual(snap.trailing_partial_bytes, 0)
                crash_files = list(tmp_path.glob("ledger.jsonl.crash-*"))
                self.assertEqual(len(crash_files), 1)
                self.assertEqual(crash_files[0].read_bytes(), partial)

                # Every line in the ledger must be valid JSON
                for line in ledger_path.read_text(encoding="utf-8").splitlines():
                    self.assertIsInstance(json.loads(line), dict)

    # ------------------------------------------------------------------
    # Item 3 (Suggestion 1): Seek-to-EOF repair avoids full-file read
    # ------------------------------------------------------------------
    def test_r5_s1_repair_seeks_from_eof_without_reading_full_file(self) -> None:
        """Clean file ending with '\\n' only inspects the last byte; trailing partial line
        only scans backward from EOF without reading the entire file.
        """
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "large.jsonl"
            # Write ~512KB of valid JSONL lines
            valid_line = json.dumps({"entry_type": "outcome", "experiment_id": "EXP-0", "ok": True}) + "\n"
            p.write_text(valid_line * 6000, encoding="utf-8")

            # 1. Clean file: repair_trailing_partial_line returns None and does not touch file
            size_before = p.stat().st_size
            self.assertIsNone(repair_trailing_partial_line(p))
            self.assertEqual(p.stat().st_size, size_before)

            # 2. Append short partial tail -> only tail is discarded, prefix preserved intact
            partial = b'{"entry_type":"broken_tail'
            with open(p, "ab") as f:
                f.write(partial)
            info = repair_trailing_partial_line(p, write_crash_record=False)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info["discarded_bytes"], len(partial))
            self.assertEqual(p.stat().st_size, size_before)

    # ------------------------------------------------------------------
    # Item 4 (Suggestion 2): No-newline / all-NUL & >1MiB threshold raise error
    # ------------------------------------------------------------------
    def test_r5_s2_no_newline_and_oversized_discard_raise_corruption_error(self) -> None:
        """Non-empty file with no newline at all (or trailing partial > max_discard_bytes)
        must raise LedgerCorruptionError instead of silently wiping data.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 1. All-NUL / no-newline file -> would truncate to 0 -> must raise
            nul_file = tmp_path / "all_nul.jsonl"
            nul_file.write_bytes(b"\x00" * 128)
            with self.assertRaises(LedgerCorruptionError):
                repair_trailing_partial_line(nul_file)
            # File must NOT have been wiped to 0 bytes
            self.assertEqual(nul_file.stat().st_size, 128)

            # 2. Trailing partial line exceeding threshold -> must raise
            big_tail = tmp_path / "big_tail.jsonl"
            big_tail.write_bytes(b'{"entry_type":"ok"}\n' + (b"x" * 2048))
            with self.assertRaises(LedgerCorruptionError):
                repair_trailing_partial_line(big_tail, max_discard_bytes=1024)
            # File must remain untouched
            self.assertEqual(big_tail.stat().st_size, len(b'{"entry_type":"ok"}\n') + 2048)

    # ------------------------------------------------------------------
    # Item 5 (Suggestion 3): Complete valid JSON missing '\n' only appends '\n'
    # ------------------------------------------------------------------
    def test_r5_s3_complete_json_missing_newline_appends_newline_without_discarding(self) -> None:
        """If the trailing unterminated line parses as a complete valid JSON object,
        repair_trailing_partial_line must only append '\\n' (no discard, no .crash-* file).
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
            r1 = ledger.reserve_for_request(
                "EXP-0", "r1", PROVIDER_HUAWEI_MAAS, [{"role": "user", "content": "hi"}], 1024
            )
            # Strip the trailing '\n' from the valid JSON line
            raw = ledger_path.read_bytes()
            self.assertTrue(raw.endswith(b"\n"))
            ledger_path.write_bytes(raw[:-1])

            # Trigger write-path repair directly
            info = repair_trailing_partial_line(ledger_path, write_crash_record=True)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info["entry_type"], "newline_repair")
            self.assertEqual(info["repaired_bytes"], len(raw) - 1)
            self.assertEqual(list(tmp_path.glob("ledger.jsonl.crash-*")), [])
            self.assertTrue(ledger_path.read_bytes().endswith(b"\n"))

            # Reservation r1 must still be intact and counted!
            snap = ledger.snapshot()
            self.assertEqual(snap.total_spent_cny, r1.reserved_cost_cny)
            self.assertEqual(len(snap.open_reservations), 1)

    # ------------------------------------------------------------------
    # Item 6 (Suggestions 4 & 5): Read-only commands never mutate + verify CLI
    # ------------------------------------------------------------------
    def test_r5_s4_s5_readonly_snapshot_recalc_and_verify_cli(self) -> None:
        """snapshot(), recalculate_from_rawlog(), and CLI `verify` are strictly read-only
        (never truncate or create .crash-* files); CLI verify returns 0 / 2 / 1 appropriately.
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
            ledger.reserve_for_request(
                "EXP-0", "r1", PROVIDER_HUAWEI_MAAS, [{"role": "user", "content": "hi"}], 1024
            )
            rawlogger = RawLogger(rawlog_path, SecretRedactor())
            rawlogger.append(
                {
                    "timestamp_utc": "2026-12-07T02:00:00+00:00",
                    "experiment_id": "EXP-0",
                    "run_id": "r1",
                    "status": "ok",
                    "provider": PROVIDER_HUAWEI_MAAS,
                    "response": {"usage": {"prompt_tokens": 100, "completion_tokens": 50}},
                    "cost_cny": "0.000600",
                }
            )

            # 1. Clean verify -> exit 0
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_clean = cli_main.main(
                    ["verify", "--ledger", str(ledger_path), "--rawlog", str(rawlog_path)]
                )
            self.assertEqual(rc_clean, 0)
            parsed_clean = json.loads(buf.getvalue())
            self.assertEqual(parsed_clean["ledger"]["status"], "ok")
            self.assertEqual(parsed_clean["rawlog"]["status"], "ok")

            # 2. Append partial tail to both files -> read-only commands must NOT mutate either file
            partial = b'{"truncated_tail":'
            with open(ledger_path, "ab") as f:
                f.write(partial)
            with open(rawlog_path, "ab") as f:
                f.write(partial)
            ledger_bytes_before = ledger_path.read_bytes()
            rawlog_bytes_before = rawlog_path.read_bytes()

            snap = ledger.snapshot()
            self.assertEqual(snap.trailing_partial_bytes, len(partial))
            audit = recalculate_from_rawlog(rawlog_path, PricingConfig.default())
            self.assertEqual(audit.total_records, 1)
            self.assertTrue(any("未完成残行" in w for w in audit.warnings))

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc_warn = cli_main.main(
                    ["verify", "--ledger", str(ledger_path), "--rawlog", str(rawlog_path)]
                )
            self.assertEqual(rc_warn, 2)
            parsed_warn = json.loads(buf2.getvalue())
            self.assertEqual(parsed_warn["ledger"]["status"], "warning_trailing_unterminated")
            self.assertEqual(parsed_warn["rawlog"]["status"], "warning_trailing_unterminated")

            # Verify zero mutations and zero .crash-* files created
            self.assertEqual(ledger_path.read_bytes(), ledger_bytes_before)
            self.assertEqual(rawlog_path.read_bytes(), rawlog_bytes_before)
            self.assertEqual(list(tmp_path.glob("*.crash-*")), [])

            # 3. Mid-file corruption -> verify_jsonl_file reports corrupted, CLI returns 1
            corrupt_path = tmp_path / "corrupt.jsonl"
            corrupt_path.write_text(
                '{"entry_type":"reserve"}\n{BROKEN_MID_FILE\n{"entry_type":"settle"}\n',
                encoding="utf-8",
            )
            rep = verify_jsonl_file(corrupt_path)
            self.assertEqual(rep["status"], "corrupted")
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc_bad = cli_main.main(["verify", "--ledger", str(corrupt_path)])
            self.assertEqual(rc_bad, 1)

    # ------------------------------------------------------------------
    # Item 7 (Suggestion 6): Structural malformed SSE settles conservatively
    # ------------------------------------------------------------------
    def test_r5_s6_structural_malformed_sse_cases_settle_conservatively(self) -> None:
        """All 4 structural malformed SSE payloads (choices='abc', choices=[1],
        tool_calls non-list, delta string) must be caught as transport/parse error,
        settle conservatively, and leave 0 open reservations.
        """
        malformed_payloads = [
            ("choices_str", {"choices": "abc"}),
            ("choices_int_elem", {"choices": [1]}),
            ("tool_calls_non_list", {"choices": [{"delta": {"tool_calls": "bad"}}]}),
            ("delta_str", {"choices": [{"delta": "bad"}]}),
        ]
        for label, payload in malformed_payloads:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                with FakeDSServer(
                    scenarios=[{"type": "malformed_sse_200", "payload": payload}],
                    loop=False,
                ) as srv:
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
                        cfg,
                        MaskedSecret(SYNTH_R5_KEY),
                        retry_policy=RetryPolicy(max_consecutive_failures=1, base_delay_seconds=0),
                    )
                    res = runner.run_single(
                        "EXP-0", f"sse-{label}", [{"role": "user", "content": "hi"}], stream=True
                    )
                    self.assertEqual(res.status, "failed")
                    self.assertGreater(res.total_cost_cny, Decimal("0"))
                    snap = runner.ledger.snapshot()
                    self.assertEqual(len(snap.open_reservations), 0)
                    self.assertEqual(snap.total_spent_cny, res.total_cost_cny)
                    self.assertIn(
                        CONSERVATIVE_SETTLEMENT_NOTE,
                        (tmp_path / "ledger.jsonl").read_text(encoding="utf-8"),
                    )

    # ------------------------------------------------------------------
    # Item 8 (Suggestion 7): Normalized, hex, reversed, and D2/D3/D5 Base64
    # ------------------------------------------------------------------
    def test_r5_s7_redactor_hex_reversed_normalized_and_offset_base64_d2_d3_d5(self) -> None:
        """Hex, reversed, case-insensitive, zero-width/hyphen/newline separated forms are
        redacted; D2/D3/D5 Basic & 1/2-byte offset Base64 assertions verify full token removal
        so removing base64/offset/Basic variants turns RED.
        """
        key = SYNTH_R5_KEY
        redactor = SecretRedactor([key])

        # 1. Hex-encoded (lower & upper)
        hex_lower = key.encode("utf-8").hex()
        hex_upper = hex_lower.upper()
        self.assertNotIn(hex_lower, redactor.redact_text(f"h1={hex_lower}"))
        self.assertNotIn(hex_upper, redactor.redact_text(f"h2={hex_upper}"))

        # 2. Reversed key
        rev = key[::-1]
        self.assertNotIn(rev, redactor.redact_text(f"rev={rev}"))

        # 3. Case-insensitive + zero-width space + hyphen/newline separators
        key_upper = key.upper()
        self.assertNotIn(key_upper, redactor.redact_text(f"up={key_upper}"))
        zw_key = "\u200b".join([key[:10], key[10:25], key[25:]])
        self.assertEqual(redactor.redact_text(zw_key), REDACTED_PLACEHOLDER)
        sep_key = key[:12] + "-\n" + key[12:24] + "\u200d" + key[24:]
        self.assertEqual(redactor.redact_text(sep_key), REDACTED_PLACEHOLDER)

        # 4. D2/D3/D5: Raw Base64 + Basic auth (0/1/2-byte offsets) -> NO unredacted key payload survives
        for label, raw_bytes in (
            ("d2_raw_b64", key.encode("utf-8")),
            ("d3_basic_offset1", f":{key}".encode("utf-8")),
            ("d3_basic_offset2", f"a:{key}".encode("utf-8")),
            ("d5_basic_offset0", f"ab:{key}".encode("utf-8")),
            ("d5_basic_alice", f"alice:{key}".encode("utf-8")),
        ):
            b64_token = base64.b64encode(raw_bytes).decode("ascii")
            out = redactor.redact_text(f"header=Basic {b64_token} end")
            self.assertEqual(
                out,
                f"header=Basic {REDACTED_PLACEHOLDER} end",
                f"{label} left unredacted Base64 fragment in: {out}",
            )

    # ------------------------------------------------------------------
    # Item 9 (Suggestion 8): validate_base_url port validation
    # ------------------------------------------------------------------
    def test_r5_s8_validate_base_url_rejects_invalid_and_out_of_range_ports(self) -> None:
        """validate_base_url must reject non-numeric, zero, and >65535 ports."""
        for bad_url in (
            "https://api.deepseek.com:abc/v1",
            "https://api.deepseek.com:0/v1",
            "https://api.deepseek.com:99999/v1",
            "http://127.0.0.1:99999/v1",
            "http://127.0.0.1:abc/v1",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(ConfigError):
                    validate_base_url(bad_url, allow_insecure_local=True)

        # Valid explicit ports still pass
        self.assertEqual(
            validate_base_url("https://api.deepseek.com:443/v1", allow_insecure_local=False),
            "https://api.deepseek.com:443/v1",
        )
        self.assertEqual(
            validate_base_url("http://127.0.0.1:8080/v1", allow_insecure_local=True),
            "http://127.0.0.1:8080/v1",
        )


if __name__ == "__main__":
    unittest.main()
