"""Tests for v0.1.2 hardening (Items 1-9 from 7ug4a9sw / Kiro 4gz7ss2m & 8daykkzt)."""

from __future__ import annotations

import base64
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
    DEFAULT_INPUT_TOKEN_FIXED_OVERHEAD,
    DEFAULT_INPUT_TOKEN_PER_MESSAGE_OVERHEAD,
    DEFAULT_MAX_CRASH_REPAIR_DISCARD_BYTES,
    PROVIDER_HUAWEI_MAAS,
    BudgetConfig,
    ConfigError,
    PricingConfig,
    load_config,
)
from experiments.harness.fakeds import FakeDSServer
from experiments.harness.ledger import (
    MAX_CRASH_REPAIR_DISCARD_BYTES,
    MAX_LEDGER_COST_CNY,
    BudgetLedger,
    BudgetStoppedError,
    LedgerCorruptionError,
    _validate_ledger_record,
    estimate_input_tokens,
    verify_jsonl_file,
)
from experiments.harness.rawlog import RawLogger, recalculate_from_rawlog
from experiments.harness.redactor import (
    REDACTED_PLACEHOLDER,
    MaskedSecret,
    SecretRedactor,
    _derive_variants,
)
from experiments.harness.runner import ExperimentRunner


def _synth_key_with_urlsafe_b64_diff() -> str:
    """Dynamically construct a synthetic key whose bytes produce '+' and '/' in
    standard Base64 (thus '-' and '_' in urlsafe_b64encode), with mixed case.
    """
    # Bytes '>>>???' -> standard b64 'Pj4+Pz8/' vs urlsafe 'Pj4-Pz8_'
    parts = [
        "SynV012",
        ">>>???",
        "AlphaBeta",
        ">>>???",
        "GammaDelta",
        "987654",
    ]
    return "".join(parts)


class TestV012Hardening(unittest.TestCase):
    # ------------------------------------------------------------------
    # Item 1: 14-case malformed ledger records (verify=corrupted & snapshot raises LedgerCorruptionError)
    # ------------------------------------------------------------------
    def test_v012_item1_14_malformed_ledger_records_caught_by_verify_and_snapshot(self) -> None:
        cases: list[tuple[str, dict[str, object]]] = [
            (
                "01_orphan_settle_missing_run_id",
                {
                    "entry_type": "settle",
                    "reservation_id": "res-orphan-1",
                    "experiment_id": "EXP-0",
                    "actual_cost_cny": "0.01",
                },
            ),
            (
                "02_orphan_settle_empty_run_id",
                {
                    "entry_type": "settle",
                    "reservation_id": "res-orphan-2",
                    "experiment_id": "EXP-0",
                    "run_id": "   ",
                    "actual_cost_cny": "0.01",
                },
            ),
            (
                "03_reserve_non_str_reservation_id",
                {
                    "entry_type": "reserve",
                    "reservation_id": 12345,
                    "experiment_id": "EXP-0",
                    "run_id": "r1",
                    "reserved_cost_cny": "0.01",
                },
            ),
            (
                "04_reserve_empty_experiment_id",
                {
                    "entry_type": "reserve",
                    "reservation_id": "res-4",
                    "experiment_id": "",
                    "run_id": "r1",
                    "reserved_cost_cny": "0.01",
                },
            ),
            (
                "05_reserve_non_str_run_id",
                {
                    "entry_type": "reserve",
                    "reservation_id": "res-5",
                    "experiment_id": "EXP-0",
                    "run_id": ["r1"],
                    "reserved_cost_cny": "0.01",
                },
            ),
            (
                "06_reserve_negative_cost",
                {
                    "entry_type": "reserve",
                    "reservation_id": "res-6",
                    "experiment_id": "EXP-0",
                    "run_id": "r1",
                    "reserved_cost_cny": "-0.01",
                },
            ),
            (
                "07_reserve_cost_above_1e6_cap",
                {
                    "entry_type": "reserve",
                    "reservation_id": "res-7",
                    "experiment_id": "EXP-0",
                    "run_id": "r1",
                    "reserved_cost_cny": str(MAX_LEDGER_COST_CNY + Decimal("0.01")),
                },
            ),
            (
                "08_settle_negative_actual_cost",
                {
                    "entry_type": "settle",
                    "reservation_id": "res-8",
                    "experiment_id": "EXP-0",
                    "run_id": "r1",
                    "actual_cost_cny": "-0.0001",
                },
            ),
            (
                "09_settle_actual_cost_above_1e6",
                {
                    "entry_type": "settle",
                    "reservation_id": "res-9",
                    "experiment_id": "EXP-0",
                    "run_id": "r1",
                    "actual_cost_cny": "1000001",
                },
            ),
            (
                "10_settle_negative_reserved_cost",
                {
                    "entry_type": "settle",
                    "reservation_id": "res-10",
                    "experiment_id": "EXP-0",
                    "run_id": "r1",
                    "actual_cost_cny": "0.01",
                    "reserved_cost_cny": "-1",
                },
            ),
            (
                "11_settle_bool_reserved_cost",
                {
                    "entry_type": "settle",
                    "reservation_id": "res-11",
                    "experiment_id": "EXP-0",
                    "run_id": "r1",
                    "actual_cost_cny": "0.01",
                    "reserved_cost_cny": True,
                },
            ),
            (
                "12_release_empty_reservation_id",
                {
                    "entry_type": "release",
                    "reservation_id": "",
                    "experiment_id": "EXP-0",
                    "run_id": "r1",
                },
            ),
            (
                "13_run_outcome_non_str_status",
                {
                    "entry_type": "run_outcome",
                    "experiment_id": "EXP-0",
                    "run_id": "r1",
                    "status": True,
                },
            ),
            (
                "14_unknown_entry_type",
                {
                    "entry_type": "rogue_entry",
                    "reservation_id": "res-14",
                    "experiment_id": "EXP-0",
                    "run_id": "r1",
                },
            ),
        ]
        self.assertEqual(len(cases), 14)

        budget = BudgetConfig(experiment_caps_cny={"EXP-0": Decimal("10.00")})
        pricing = PricingConfig.default()

        for name, record in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                ledger_path = Path(tmp) / "ledger.jsonl"
                ledger_path.write_text(
                    json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8"
                )
                rep = verify_jsonl_file(ledger_path, check_ledger_schema=True)
                self.assertEqual(rep["status"], "corrupted", f"{name}: {rep}")
                self.assertEqual(len(rep["corrupted_lines"]), 1)

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main.main(["verify", "--ledger", str(ledger_path)])
                self.assertEqual(rc, 1, f"{name}: verify CLI should return 1")

                ledger = BudgetLedger(ledger_path, budget, pricing)
                with self.assertRaises(LedgerCorruptionError, msg=f"{name} must raise LedgerCorruptionError"):
                    ledger.snapshot()

    def test_v012_item1_valid_ledger_with_all_known_entry_types_passes_verify_and_snapshot(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"
            records = [
                {
                    "entry_type": "reserve",
                    "reservation_id": "r1",
                    "experiment_id": "EXP-0",
                    "run_id": "run-1",
                    "reserved_cost_cny": "0.02",
                },
                {
                    "entry_type": "settle",
                    "reservation_id": "r1",
                    "experiment_id": "EXP-0",
                    "run_id": "run-1",
                    "actual_cost_cny": "0.01",
                    "reserved_cost_cny": "0.02",
                },
                {
                    "entry_type": "settle",
                    "reservation_id": "r-orphan",
                    "experiment_id": "EXP-0",
                    "run_id": "run-orphan",
                    "actual_cost_cny": "0.005",
                },
                {
                    "entry_type": "reserve",
                    "reservation_id": "r2",
                    "experiment_id": "EXP-0",
                    "run_id": "run-2",
                    "reserved_cost_cny": "0.02",
                },
                {
                    "entry_type": "release",
                    "reservation_id": "r2",
                    "experiment_id": "EXP-0",
                    "run_id": "run-2",
                    "actual_cost_cny": "0",
                },
                {
                    "entry_type": "run_outcome",
                    "experiment_id": "EXP-0",
                    "run_id": "run-1",
                    "status": "ok",
                },
                {
                    "entry_type": "crash_repair",
                    "discarded_bytes": 12,
                },
            ]
            ledger_path.write_text(
                "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main.main(["verify", "--ledger", str(ledger_path)])
            self.assertEqual(rc, 0)

            ledger = BudgetLedger(
                ledger_path,
                BudgetConfig(experiment_caps_cny={"EXP-0": Decimal("10.00")}),
                PricingConfig.default(),
            )
            snap = ledger.snapshot()
            self.assertEqual(snap.total_spent_cny, Decimal("0.015"))
            self.assertEqual(snap.completed_runs_by_exp.get("EXP-0"), 1)

    # ------------------------------------------------------------------
    # Item 2: Per-branch parameterized schema validation tests
    # ------------------------------------------------------------------
    def test_v012_item2_validate_ledger_record_every_branch(self) -> None:
        branch_cases: list[tuple[str, dict[str, object], set[str] | None, bool]] = [
            # entry_type checks
            ("etype_missing", {}, None, False),
            ("etype_non_str", {"entry_type": 42}, None, False),
            ("etype_unknown", {"entry_type": "other"}, None, False),
            ("etype_crash_repair_ok", {"entry_type": "crash_repair"}, None, True),
            # reserve branches
            ("reserve_missing_res_id", {"entry_type": "reserve", "experiment_id": "E", "run_id": "R", "reserved_cost_cny": "0.1"}, None, False),
            ("reserve_missing_exp_id", {"entry_type": "reserve", "reservation_id": "1", "run_id": "R", "reserved_cost_cny": "0.1"}, None, False),
            ("reserve_missing_run_id", {"entry_type": "reserve", "reservation_id": "1", "experiment_id": "E", "reserved_cost_cny": "0.1"}, None, False),
            ("reserve_cost_missing", {"entry_type": "reserve", "reservation_id": "1", "experiment_id": "E", "run_id": "R"}, None, False),
            ("reserve_cost_bool", {"entry_type": "reserve", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "reserved_cost_cny": False}, None, False),
            ("reserve_cost_not_decimal", {"entry_type": "reserve", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "reserved_cost_cny": "abc"}, None, False),
            ("reserve_cost_nan", {"entry_type": "reserve", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "reserved_cost_cny": "NaN"}, None, False),
            ("reserve_cost_inf", {"entry_type": "reserve", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "reserved_cost_cny": "Infinity"}, None, False),
            ("reserve_cost_neg", {"entry_type": "reserve", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "reserved_cost_cny": "-0.001"}, None, False),
            ("reserve_cost_over_cap", {"entry_type": "reserve", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "reserved_cost_cny": "1000000.1"}, None, False),
            ("reserve_cost_boundary_zero_ok", {"entry_type": "reserve", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "reserved_cost_cny": "0"}, None, True),
            ("reserve_cost_boundary_1e6_ok", {"entry_type": "reserve", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "reserved_cost_cny": "1000000"}, None, True),
            # settle branches
            ("settle_missing_res_id", {"entry_type": "settle", "experiment_id": "E", "actual_cost_cny": "0.1"}, set(), False),
            ("settle_missing_exp_id", {"entry_type": "settle", "reservation_id": "1", "actual_cost_cny": "0.1"}, set(), False),
            ("settle_orphan_missing_run_id", {"entry_type": "settle", "reservation_id": "1", "experiment_id": "E", "actual_cost_cny": "0.1"}, set(), False),
            ("settle_matched_without_run_id_ok", {"entry_type": "settle", "reservation_id": "1", "experiment_id": "E", "actual_cost_cny": "0.1"}, {"1"}, True),
            ("settle_bad_explicit_run_id", {"entry_type": "settle", "reservation_id": "1", "experiment_id": "E", "run_id": "", "actual_cost_cny": "0.1"}, {"1"}, False),
            ("settle_actual_cost_bool", {"entry_type": "settle", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "actual_cost_cny": True}, set(), False),
            ("settle_actual_cost_neg", {"entry_type": "settle", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "actual_cost_cny": "-0.1"}, set(), False),
            ("settle_actual_cost_over_cap", {"entry_type": "settle", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "actual_cost_cny": "1000001"}, set(), False),
            ("settle_reserved_cost_invalid", {"entry_type": "settle", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "actual_cost_cny": "0.1", "reserved_cost_cny": "NaN"}, set(), False),
            ("settle_reserved_cost_neg", {"entry_type": "settle", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "actual_cost_cny": "0.1", "reserved_cost_cny": "-1"}, set(), False),
            # release branches
            ("release_missing_res_id", {"entry_type": "release", "experiment_id": "E"}, set(), False),
            ("release_missing_exp_id", {"entry_type": "release", "reservation_id": "1"}, set(), False),
            ("release_orphan_missing_run_id", {"entry_type": "release", "reservation_id": "1", "experiment_id": "E"}, set(), False),
            ("release_bad_actual_cost", {"entry_type": "release", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "actual_cost_cny": "-1"}, set(), False),
            ("release_bad_reserved_cost", {"entry_type": "release", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "reserved_cost_cny": "Inf"}, set(), False),
            ("release_valid_ok", {"entry_type": "release", "reservation_id": "1", "experiment_id": "E", "run_id": "R", "actual_cost_cny": "0"}, set(), True),
            # run_outcome branches
            ("outcome_missing_exp_id", {"entry_type": "run_outcome", "run_id": "R", "status": "ok"}, None, False),
            ("outcome_missing_run_id", {"entry_type": "run_outcome", "experiment_id": "E", "status": "ok"}, None, False),
            ("outcome_missing_status", {"entry_type": "run_outcome", "experiment_id": "E", "run_id": "R"}, None, False),
            ("outcome_empty_status", {"entry_type": "run_outcome", "experiment_id": "E", "run_id": "R", "status": ""}, None, False),
            ("outcome_valid_ok", {"entry_type": "run_outcome", "experiment_id": "E", "run_id": "R", "status": "ok"}, None, True),
        ]
        for name, rec, seen, expect_ok in branch_cases:
            with self.subTest(branch=name):
                err = _validate_ledger_record(rec, seen_reserve_ids=seen)
                if expect_ok:
                    self.assertIsNone(err, f"{name} unexpectedly failed: {err}")
                else:
                    self.assertIsNotNone(err, f"{name} unexpectedly passed")

    # ------------------------------------------------------------------
    # Item 3: recalc error handling (bad JSON / non-dict / invalid UTF-8 -> line number, exit 1, no traceback)
    # ------------------------------------------------------------------
    def test_v012_item3_recalc_reports_line_number_and_exits_1_without_traceback(self) -> None:
        valid_line = json.dumps({"experiment_id": "EXP-0", "run_id": "r1", "status": "ok"}).encode("utf-8") + b"\n"
        corrupt_cases = [
            ("bad_json", valid_line + b"{broken json line\n"),
            ("non_dict", valid_line + b"[1, 2, 3]\n"),
            ("invalid_utf8", valid_line + b'{"run_id":"\xff\xfe"}\n'),
        ]
        for name, payload in corrupt_cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                rawlog_path = Path(tmp) / "rawlog.jsonl"
                rawlog_path.write_bytes(payload)

                with self.assertRaises(LedgerCorruptionError) as ctx:
                    recalculate_from_rawlog(rawlog_path, PricingConfig.default())
                self.assertIn("第 2 行", str(ctx.exception))

                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    rc = cli_main.main(["recalc", "--rawlog", str(rawlog_path)])
                self.assertEqual(rc, 1)
                self.assertIn("第 2 行", err_buf.getvalue())
                self.assertIn("verify", err_buf.getvalue())
                self.assertNotIn("Traceback", err_buf.getvalue())
                self.assertNotIn("Traceback", out_buf.getvalue())

    # ------------------------------------------------------------------
    # Item 4: Explicit UTF-8 decode error tests for snapshot() and verify
    # ------------------------------------------------------------------
    def test_v012_item4_utf8_decode_error_in_snapshot_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "ledger.jsonl"
            line1 = (
                json.dumps(
                    {
                        "entry_type": "reserve",
                        "reservation_id": "r1",
                        "experiment_id": "EXP-0",
                        "run_id": "run-1",
                        "reserved_cost_cny": "0.01",
                    }
                ).encode("utf-8")
                + b"\n"
            )
            line2_bad_utf8 = b'{"entry_type":"settle","reservation_id":"\x80\xff\xfe"}\n'
            ledger_path.write_bytes(line1 + line2_bad_utf8)

            rep = verify_jsonl_file(ledger_path, check_ledger_schema=True)
            self.assertEqual(rep["status"], "corrupted")
            self.assertEqual(len(rep["corrupted_lines"]), 1)
            self.assertEqual(rep["corrupted_lines"][0]["line"], 2)
            self.assertIn("UTF-8", rep["corrupted_lines"][0]["error"])

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main.main(["verify", "--ledger", str(ledger_path)])
            self.assertEqual(rc, 1)

            ledger = BudgetLedger(
                ledger_path,
                BudgetConfig(experiment_caps_cny={"EXP-0": Decimal("10.00")}),
                PricingConfig.default(),
            )
            with self.assertRaises(LedgerCorruptionError) as ctx:
                ledger.snapshot()
            self.assertIn("第 2 行", str(ctx.exception))
            self.assertIn("UTF-8", str(ctx.exception))

    # ------------------------------------------------------------------
    # Item 5: Redactor strong exact-equality assertions (kill IGNORECASE / half-split / urlsafe-b64 / left-'=')
    # ------------------------------------------------------------------
    def test_v012_item5_redactor_exact_equality_kills_mutations(self) -> None:
        key = _synth_key_with_urlsafe_b64_diff()
        redactor = SecretRedactor([key])

        # 1. Exact equality on uppercase and lowercase -> kills removing re.IGNORECASE
        self.assertEqual(redactor.redact_text(key.upper()), REDACTED_PLACEHOLDER)
        self.assertEqual(redactor.redact_text(key.lower()), REDACTED_PLACEHOLDER)

        # 2. Half-split normalized patterns with case-flip + zero-width / '-' gap
        # -> kills removing patterns for secret[:mid] and secret[mid:]
        mid = len(key) // 2
        left_half_obf = "\u200b".join(key[:mid].upper())
        right_half_obf = "-".join(key[mid:].lower())
        self.assertEqual(redactor.redact_text(left_half_obf), REDACTED_PLACEHOLDER)
        self.assertEqual(redactor.redact_text(right_half_obf), REDACTED_PLACEHOLDER)

        # 3. URL-safe Base64 (contains '-' and '_' where standard b64 has '+' and '/')
        # -> kills removing base64.urlsafe_b64encode
        std_b64 = base64.b64encode(key.encode("utf-8")).decode("ascii")
        url_b64 = base64.urlsafe_b64encode(key.encode("utf-8")).decode("ascii")
        self.assertNotEqual(std_b64, url_b64)
        self.assertEqual(redactor.redact_text(url_b64), REDACTED_PLACEHOLDER)

        # Offset-aligned urlsafe Base64 (Basic auth with arbitrary username prefix)
        url_b64_offset = base64.urlsafe_b64encode(
            f"u:{key}".encode("utf-8")
        ).decode("ascii")
        self.assertEqual(redactor.redact_text(url_b64_offset), REDACTED_PLACEHOLDER)

        # 4. Left-expansion excluding '=' -> token=<b64> preserves 'token='
        self.assertEqual(
            redactor.redact_text(f"token={url_b64_offset}"),
            f"token={REDACTED_PLACEHOLDER}",
        )

    # ------------------------------------------------------------------
    # Item 6: Default 1 MiB threshold pinned + configurable max_crash_repair_discard_bytes
    # ------------------------------------------------------------------
    def test_v012_item6_crash_repair_threshold_default_and_configurable(self) -> None:
        # Pin default 1 MiB threshold
        self.assertEqual(MAX_CRASH_REPAIR_DISCARD_BYTES, 1024 * 1024)
        self.assertEqual(DEFAULT_MAX_CRASH_REPAIR_DISCARD_BYTES, 1024 * 1024)
        self.assertEqual(BudgetConfig().max_crash_repair_discard_bytes, 1024 * 1024)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "cfg.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "budget": {
                            "max_crash_repair_discard_bytes": 4096,
                        }
                    }
                ),
                encoding="utf-8",
            )
            # Precedence: CLI > file > env > default
            cfg_env = load_config(
                env={"DEEPSEEK_MAX_CRASH_REPAIR_DISCARD_BYTES": "2048"}
            )
            self.assertEqual(cfg_env.budget.max_crash_repair_discard_bytes, 2048)

            cfg_file_only = load_config(
                config_file=cfg_file,
                env={"DEEPSEEK_MAX_CRASH_REPAIR_DISCARD_BYTES": "2048"},
            )
            self.assertEqual(cfg_file_only.budget.max_crash_repair_discard_bytes, 4096)

            cfg_cli = load_config(
                cli_args={"max_crash_repair_discard_bytes": 512},
                config_file=cfg_file,
                env={"DEEPSEEK_MAX_CRASH_REPAIR_DISCARD_BYTES": "2048"},
            )
            self.assertEqual(cfg_cli.budget.max_crash_repair_discard_bytes, 512)

            with self.assertRaises(ConfigError):
                load_config(cli_args={"max_crash_repair_discard_bytes": 0}, env={})

            # End-to-end: ledger + rawlog + verify + recalc honor custom threshold
            ledger_path = tmp_path / "ledger.jsonl"
            valid_rec = (
                json.dumps(
                    {
                        "entry_type": "reserve",
                        "reservation_id": "r1",
                        "experiment_id": "EXP-0",
                        "run_id": "run-1",
                        "reserved_cost_cny": "0.01",
                    }
                ).encode("utf-8")
                + b"\n"
            )
            tail_300 = b'{"partial":"' + (b"x" * 288)
            ledger_path.write_bytes(valid_rec + tail_300)

            small_budget = BudgetConfig(
                max_crash_repair_discard_bytes=256,
                experiment_caps_cny={"EXP-0": Decimal("10.00")},
            )
            ledger_small = BudgetLedger(ledger_path, small_budget, PricingConfig.default())
            with self.assertRaises(LedgerCorruptionError):
                ledger_small.snapshot()

            rep_small = verify_jsonl_file(
                ledger_path, max_discard_bytes=256, check_ledger_schema=True
            )
            self.assertEqual(rep_small["status"], "corrupted")

            rep_big = verify_jsonl_file(
                ledger_path, max_discard_bytes=512, check_ledger_schema=True
            )
            self.assertEqual(rep_big["status"], "warning_trailing_unterminated")

            rawlog_path = tmp_path / "rawlog.jsonl"
            rawlog_path.write_bytes(
                b'{"experiment_id":"EXP-0","run_id":"r1","status":"ok"}\n' + tail_300
            )
            with self.assertRaises(LedgerCorruptionError):
                recalculate_from_rawlog(
                    rawlog_path, PricingConfig.default(), max_discard_bytes=256
                )
            rl_small = RawLogger(
                rawlog_path, SecretRedactor(), max_discard_bytes=256
            )
            with self.assertRaises(LedgerCorruptionError):
                rl_small.append({"experiment_id": "EXP-0", "run_id": "r2"})

    # ------------------------------------------------------------------
    # Item 7: _derive_variants("") returns 3-tuple ([], [], [])
    # ------------------------------------------------------------------
    def test_v012_item7_derive_variants_empty_returns_three_tuple(self) -> None:
        variants, patterns, b64_inners = _derive_variants("")
        self.assertEqual(variants, [])
        self.assertEqual(patterns, [])
        self.assertEqual(b64_inners, [])

    # ------------------------------------------------------------------
    # Item 8: Event #270 input token fixed + per-message overhead
    # ------------------------------------------------------------------
    def test_v012_item8_short_prompt_input_overhead_prevents_false_over_reservation(self) -> None:
        self.assertEqual(DEFAULT_INPUT_TOKEN_FIXED_OVERHEAD, 64)
        self.assertEqual(DEFAULT_INPUT_TOKEN_PER_MESSAGE_OVERHEAD, 8)

        # 7 Chinese chars: base=7, overhead=64+8=72 -> total=79 >= 35
        short_msgs = [{"role": "user", "content": "请用一句话回复"}]
        est = estimate_input_tokens(short_msgs)
        self.assertEqual(est, 79)
        self.assertGreaterEqual(est, 35)

        # Multi-message overhead scales by +8 per additional message
        multi_msgs = [
            {"role": "system", "content": ""},
            {"role": "user", "content": "请用一句话回复"},
            {"role": "assistant", "content": ""},
            {"role": "user", "content": ""},
        ]
        self.assertEqual(estimate_input_tokens(multi_msgs), 7 + 64 + 4 * 8)

        # Empty messages & no tools -> 0
        self.assertEqual(estimate_input_tokens([]), 0)

        # Real Huawei MaaS scenario: 7 Chinese chars, server reports prompt_tokens=35, completion_tokens=16
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            scenario = {
                "type": "normal_huawei",
                "usage": {
                    "prompt_tokens": 35,
                    "completion_tokens": 16,
                    "total_tokens": 51,
                },
            }
            with FakeDSServer(scenarios=[scenario], loop=False) as srv:
                cfg = load_config(
                    cli_args={
                        "provider": PROVIDER_HUAWEI_MAAS,
                        "base_url": srv.base_url,
                        "allow_insecure_local": True,
                        "max_completion_tokens": 16,
                        "ledger_path": str(tmp_path / "ledger.jsonl"),
                        "rawlog_path": str(tmp_path / "rawlog.jsonl"),
                    },
                    env={},
                )
                runner = ExperimentRunner(cfg, MaskedSecret(_synth_key_with_urlsafe_b64_diff()))
                res = runner.run_single("EXP-0", "short-7cjk", short_msgs)
                self.assertEqual(res.status, "ok")

                # Reserved input cost must be >= cost of 35 input tokens + 16 output tokens
                cost_35_in_16_out = (Decimal(35) * Decimal("2") + Decimal(16) * Decimal("8")) / Decimal("1000000")
                ledger_lines = [
                    json.loads(line)
                    for line in (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
                ]
                reserve_rec = next(r for r in ledger_lines if r["entry_type"] == "reserve")
                settle_rec = next(r for r in ledger_lines if r["entry_type"] == "settle")
                self.assertGreaterEqual(Decimal(reserve_rec["reserved_cost_cny"]), cost_35_in_16_out)
                self.assertFalse(settle_rec["over_reservation"])
                self.assertEqual(runner.ledger.snapshot().over_reservations_by_exp.get("EXP-0", 0), 0)

        # Config override & validation
        cfg_custom = load_config(
            env={
                "DEEPSEEK_INPUT_TOKEN_FIXED_OVERHEAD": "128",
                "DEEPSEEK_INPUT_TOKEN_PER_MESSAGE_OVERHEAD": "16",
            }
        )
        self.assertEqual(cfg_custom.budget.input_token_fixed_overhead, 128)
        self.assertEqual(cfg_custom.budget.input_token_per_message_overhead, 16)
        with self.assertRaises(ConfigError):
            BudgetConfig.from_dict({"input_token_fixed_overhead": -1})
        with self.assertRaises(ConfigError):
            BudgetConfig.from_dict({"input_token_per_message_overhead": -1})


    # ------------------------------------------------------------------
    # Item 9 (Event #283 / Kiro 8daykkzt Suggestions 1-3):
    # Boundary tests for 1023 stop / 1024 send, requested == max_affordable,
    # and --min-completion-tokens <= 0 validation.
    # ------------------------------------------------------------------
    def test_v012_item9_affordable_1023_stops_and_1024_sends(self) -> None:
        """Exact boundary: affordable=1023 (<1024) stops; affordable=1024 (>=1024) sends."""
        pricing = PricingConfig.default()  # huawei_maas output = 8 CNY / 1M tokens
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # 1023 tokens * 8 / 1_000_000 = 0.008184 CNY -> max_affordable == 1023
            budget_1023 = BudgetConfig(
                total_cap_cny=Decimal("100"),
                total_safety_margin=Decimal("0"),
                single_run_cap_cny=Decimal("10"),
                stop_ratio=Decimal("1.0"),
                min_completion_tokens=1024,
                experiment_caps_cny={"EXP-0": Decimal("0.008184")},
            )
            ledger_1023 = BudgetLedger(tmp_path / "l1023.jsonl", budget_1023, pricing)
            with self.assertRaises(BudgetStoppedError):
                ledger_1023.reserve_for_request(
                    experiment_id="EXP-0",
                    run_id="r-1023",
                    provider=PROVIDER_HUAWEI_MAAS,
                    model="deepseek-v3.2",
                    max_tokens_param="max_completion_tokens",
                    messages=[],
                    requested_max_completion_tokens=4096,
                )

            # 1024 tokens * 8 / 1_000_000 = 0.008192 CNY -> max_affordable == 1024
            budget_1024 = BudgetConfig(
                total_cap_cny=Decimal("100"),
                total_safety_margin=Decimal("0"),
                single_run_cap_cny=Decimal("10"),
                stop_ratio=Decimal("1.0"),
                min_completion_tokens=1024,
                experiment_caps_cny={"EXP-0": Decimal("0.008192")},
            )
            ledger_1024 = BudgetLedger(tmp_path / "l1024.jsonl", budget_1024, pricing)
            res_1024 = ledger_1024.reserve_for_request(
                experiment_id="EXP-0",
                run_id="r-1024",
                provider=PROVIDER_HUAWEI_MAAS,
                model="deepseek-v3.2",
                max_tokens_param="max_completion_tokens",
                messages=[],
                requested_max_completion_tokens=4096,
            )
            self.assertEqual(res_1024.effective_max_completion_tokens, 1024)
            self.assertTrue(res_1024.was_shrunk)

    def test_v012_item9_requested_equals_max_affordable_below_min_still_sends(self) -> None:
        """When requested_max_completion_tokens == max_affordable (< min_completion_tokens),
        budget did NOT shrink the request, so it must be sent with was_shrunk=False."""
        pricing = PricingConfig.default()  # huawei_maas output = 8 CNY / 1M tokens
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 500 tokens * 8 / 1_000_000 = 0.004000 CNY -> max_affordable == 500
            budget_500 = BudgetConfig(
                total_cap_cny=Decimal("100"),
                total_safety_margin=Decimal("0"),
                single_run_cap_cny=Decimal("10"),
                stop_ratio=Decimal("1.0"),
                min_completion_tokens=1024,
                experiment_caps_cny={"EXP-0": Decimal("0.004000")},
            )
            ledger_500 = BudgetLedger(tmp_path / "l500.jsonl", budget_500, pricing)
            res_500 = ledger_500.reserve_for_request(
                experiment_id="EXP-0",
                run_id="r-500",
                provider=PROVIDER_HUAWEI_MAAS,
                model="deepseek-v3.2",
                max_tokens_param="max_completion_tokens",
                messages=[],
                requested_max_completion_tokens=500,
            )
            self.assertEqual(res_500.effective_max_completion_tokens, 500)
            self.assertFalse(res_500.was_shrunk)

    def test_v012_item9_min_completion_tokens_zero_and_negative_rejected(self) -> None:
        """--min-completion-tokens 0 and negative values must fail config & CLI (exit != 0, != 3)."""
        for bad_val in (0, -5):
            with self.assertRaises(ConfigError):
                BudgetConfig.from_dict({"min_completion_tokens": bad_val})
            with self.assertRaises(ConfigError):
                load_config(cli_args={"min_completion_tokens": bad_val}, env={})

            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = cli_main.main(
                    [
                        "run",
                        "--experiment",
                        "EXP-0",
                        "--prompt",
                        "ping",
                        "--min-completion-tokens",
                        str(bad_val),
                    ]
                )
            self.assertNotEqual(rc, 0)
            self.assertNotEqual(rc, 3)
            self.assertEqual(rc, 2)
            self.assertIn("min_completion_tokens", err_buf.getvalue())

if __name__ == "__main__":
    unittest.main()
