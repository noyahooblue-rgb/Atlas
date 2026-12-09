"""CLI entry point for the experiment harness (`python -m experiments.harness`)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

from .config import ConfigError, PricingConfig, load_api_key, load_config
from .fakeds import FakeDSServer
from .ledger import (
    MAX_CRASH_REPAIR_DISCARD_BYTES,
    BudgetStoppedError,
    LedgerCorruptionError,
    validate_positive_int_tokens,
    verify_jsonl_file,
)
from .rawlog import recalculate_from_rawlog
from .runner import ExperimentRunner


def _add_common_config_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", help="Path to JSON config file")
    parser.add_argument("--provider", choices=("huawei_maas", "deepseek"))
    parser.add_argument("--base-url", dest="base_url")
    parser.add_argument("--model")
    parser.add_argument("--thinking", choices=("enabled", "disabled"))
    parser.add_argument("--max-completion-tokens", dest="max_completion_tokens", type=int)
    parser.add_argument(
        "--min-completion-tokens",
        dest="min_completion_tokens",
        type=int,
        help="Override budget.min_completion_tokens threshold for budget-driven cap shrinking",
    )
    parser.add_argument(
        "--max-crash-repair-discard-bytes",
        dest="max_crash_repair_discard_bytes",
        type=int,
        help="Override max trailing partial bytes allowed during crash repair (default: 1048576)",
    )
    parser.add_argument(
        "--max-tokens-param",
        dest="max_tokens_param",
        choices=("max_completion_tokens", "max_tokens"),
    )
    parser.add_argument(
        "--allow-insecure-local",
        dest="allow_insecure_local",
        action="store_true",
        default=None,
        help="Explicitly opt in to http://127.0.0.1 or http://localhost",
    )
    parser.add_argument(
        "--allow-custom-host",
        dest="allow_custom_host",
        action="store_true",
        default=None,
        help="Explicitly opt in to HTTPS hosts outside the default provider allowlist",
    )
    parser.add_argument("--timeout", dest="timeout_seconds", type=float)
    parser.add_argument("--ledger", dest="ledger_path")
    parser.add_argument("--rawlog", dest="rawlog_path")
    parser.add_argument("--pricing", dest="pricing_file")


def _extract_cli_overrides(ns: argparse.Namespace) -> dict[str, Any]:
    keys = (
        "provider",
        "base_url",
        "model",
        "thinking",
        "max_completion_tokens",
        "min_completion_tokens",
        "max_crash_repair_discard_bytes",
        "max_tokens_param",
        "allow_insecure_local",
        "allow_custom_host",
        "timeout_seconds",
        "ledger_path",
        "rawlog_path",
        "pricing_file",
    )
    return {k: getattr(ns, k) for k in keys if getattr(ns, k, None) is not None}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m experiments.harness",
        description="Experiment harness for Huawei MaaS / DeepSeek with billing circuit-breaker",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run a single prompt or JSONL batch")
    _add_common_config_args(p_run)
    p_run.add_argument("--experiment", required=True, help="Experiment ID (e.g. EXP-0)")
    p_run.add_argument("--run-id", help="Run ID for single prompt")
    p_run.add_argument("--prompt", help="Single user prompt text")
    p_run.add_argument("--batch-jsonl", help="Path to JSONL file of tasks")
    p_run.add_argument("--stream", action="store_true", help="Use SSE streaming")
    p_run.add_argument(
        "--skip-balance-check",
        action="store_true",
        help="Skip pre-batch balance check",
    )

    p_bal = sub.add_parser("balance", help="Check ledger status and provider balance")
    _add_common_config_args(p_bal)
    p_bal.add_argument("--experiment", default="EXP-0")

    p_rec = sub.add_parser("recalc", help="Independently recalculate totals from rawlog (read-only)")
    p_rec.add_argument("--rawlog", required=True, help="Path to rawlog.jsonl")
    p_rec.add_argument("--pricing", help="Optional path to pricing JSON")
    p_rec.add_argument(
        "--max-crash-repair-discard-bytes",
        dest="max_crash_repair_discard_bytes",
        type=int,
        default=None,
        help="Override max trailing partial bytes threshold (default: 1048576)",
    )

    p_ver = sub.add_parser("verify", help="Read-only integrity check for ledger/rawlog JSONL")
    p_ver.add_argument("--ledger", required=True, help="Path to ledger.jsonl")
    p_ver.add_argument("--rawlog", help="Optional path to rawlog.jsonl")
    p_ver.add_argument(
        "--max-crash-repair-discard-bytes",
        dest="max_crash_repair_discard_bytes",
        type=int,
        default=None,
        help="Override max trailing partial bytes threshold (default: 1048576)",
    )

    p_fake = sub.add_parser("fakeds", help="Start local fake server on 127.0.0.1")
    p_fake.add_argument("--port", type=int, default=18080)
    p_fake.add_argument(
        "--scenario",
        default="huawei_smoke_receipt",
        help="Comma-separated scenario names",
    )
    p_fake.add_argument("--balance-cny", default="1000.00")

    args = parser.parse_args(argv)

    def _resolve_discard_limit(cli_val: int | None) -> int:
        if cli_val is not None:
            return cli_val
        env_val = os.environ.get("DEEPSEEK_MAX_CRASH_REPAIR_DISCARD_BYTES", "").strip()
        if env_val:
            return int(env_val)
        return MAX_CRASH_REPAIR_DISCARD_BYTES

    if args.command == "verify":
        max_discard = _resolve_discard_limit(args.max_crash_repair_discard_bytes)
        out: dict[str, Any] = {
            "ledger": verify_jsonl_file(
                args.ledger,
                max_discard_bytes=max_discard,
                check_ledger_schema=True,
            )
        }
        if args.rawlog:
            out["rawlog"] = verify_jsonl_file(
                args.rawlog,
                max_discard_bytes=max_discard,
            )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        statuses = [v["status"] for v in out.values()]
        if "corrupted" in statuses:
            return 1
        if "missing" in statuses:
            return 3
        if "warning_trailing_unterminated" in statuses:
            return 2
        return 0

    if args.command == "recalc":
        pricing = (
            PricingConfig.from_file(args.pricing)
            if args.pricing
            else PricingConfig.default()
        )
        max_discard = _resolve_discard_limit(args.max_crash_repair_discard_bytes)
        try:
            summary = recalculate_from_rawlog(
                args.rawlog, pricing, max_discard_bytes=max_discard
            )
        except LedgerCorruptionError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
        return 0 if summary.cost_diff_cny == 0 else 2

    if args.command == "fakeds":
        scenarios = [s.strip() for s in args.scenario.split(",") if s.strip()]
        server = FakeDSServer(
            scenarios=scenarios,
            port=args.port,
            balance_cny=args.balance_cny,
        )
        server.start()
        print(f"FakeDSServer listening at {server.base_url} (scenarios={scenarios})")
        try:
            while True:
                import time

                time.sleep(1.0)
        except KeyboardInterrupt:
            server.stop()
        return 0

    try:
        cfg = load_config(
            cli_args=_extract_cli_overrides(args),
            config_file=args.config,
        )
        api_key = load_api_key()
    except (ConfigError, ValueError, OSError) as exc:
        print(f"配置参数错误: {exc}", file=sys.stderr)
        return 2
    runner = ExperimentRunner(config=cfg, api_key=api_key)

    if args.command == "balance":
        try:
            bal, rep = runner.pre_batch_check(args.experiment)
        except BudgetStoppedError as exc:
            print(exc.report.format_text())
            return 3
        print(bal.message)
        print(rep.format_text())
        return 0

    if args.command == "run":
        if args.batch_jsonl:
            try:
                raw_lines = Path(args.batch_jsonl).read_text(encoding="utf-8").splitlines()
                tasks: list[dict[str, Any]] = []
                for line_no, raw_line in enumerate(raw_lines, start=1):
                    if not raw_line.strip():
                        continue
                    try:
                        task = json.loads(raw_line)
                    except json.JSONDecodeError as exc:
                        raise ConfigError(
                            f"批量 JSONL 第 {line_no} 行 JSON 格式错误: {exc}"
                        ) from exc
                    if not isinstance(task, dict):
                        raise ConfigError(f"批量 JSONL 第 {line_no} 行必须是 JSON 对象")
                    for tok_field in ("max_completion_tokens", "min_completion_tokens"):
                        if tok_field in task and task[tok_field] is not None:
                            validate_positive_int_tokens(
                                task[tok_field], f"批量 JSONL 第 {line_no} 行 {tok_field}"
                            )
                    tasks.append(task)
            except (ConfigError, ValueError, OSError) as exc:
                print(f"参数校验失败: {exc}", file=sys.stderr)
                return 2

            try:
                batch = runner.run_batch(
                    experiment_id=args.experiment,
                    tasks=tasks,
                    check_balance=not args.skip_balance_check,
                )
            except Exception as exc:
                err_msg = runner.redactor.redact_exception(exc)
                print(f"批量运行中途出错: {err_msg}", file=sys.stderr)
                report = runner.ledger.build_report(
                    args.experiment,
                    reason=f"批量运行中途出错: {type(exc).__name__}",
                )
                print(report.format_text())
                return 1
            if batch.balance_check:
                print(batch.balance_check.message)
            if batch.budget_report:
                print(batch.budget_report.format_text())
            return 3 if batch.stopped_by_budget else 0

        if not args.prompt:
            parser.error("Either --prompt or --batch-jsonl is required")
        run_id = args.run_id or f"{args.experiment}-single"
        try:
            res = runner.run_single(
                experiment_id=args.experiment,
                run_id=run_id,
                messages=[{"role": "user", "content": args.prompt}],
                stream=args.stream,
            )
        except BudgetStoppedError as exc:
            print(exc.report.format_text())
            return 3
        print(
            json.dumps(
                {
                    "experiment_id": res.experiment_id,
                    "run_id": res.run_id,
                    "status": res.status,
                    "attempts": res.attempts,
                    "total_cost_cny": str(res.total_cost_cny),
                    "effective_max_completion_tokens": res.effective_max_completion_tokens,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if res.status == "ok" else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
