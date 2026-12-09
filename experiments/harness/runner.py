"""Experiment runner combining client, retry, ledger circuit-breaker, and raw logging."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping, Sequence

from .config import HarnessConfig
from .dsclient import BalanceCheckResult, DSClient, DSHTTPError, DSTransportError
from .ledger import (
    BudgetLedger,
    BudgetReport,
    BudgetStoppedError,
    ParsedUsage,
    SettlementResult,
    parse_usage,
    validate_positive_int_tokens,
)
from .rawlog import RawLogger
from .redactor import MaskedSecret, SecretRedactor
from .retry import RetryPolicy

# HTTP status codes where the server explicitly rejected the request before billing.
_EXPLICIT_UNBILLED_HTTP_CODES = frozenset({400, 401, 402, 403, 404, 413, 422})


@dataclass(frozen=True)
class RunResult:
    """Outcome of a single experiment run."""

    experiment_id: str
    run_id: str
    status: str  # "ok" | "failed" | "budget_stopped"
    attempts: int
    total_cost_cny: Decimal
    effective_max_completion_tokens: int | None = None
    was_shrunk: bool = False
    response: dict[str, Any] | None = None
    usage: ParsedUsage | None = None
    error: str | None = None
    budget_report: BudgetReport | None = None


@dataclass(frozen=True)
class BatchResult:
    """Outcome of a batch of runs for an experiment."""

    experiment_id: str
    results: list[RunResult]
    stopped_by_budget: bool
    budget_report: BudgetReport | None
    balance_check: BalanceCheckResult | None = None
    warnings: list[str] = field(default_factory=list)


class ExperimentRunner:
    """Orchestrates pre-batch checks, guarded requests, retries, and raw logs."""

    def __init__(
        self,
        config: HarnessConfig,
        api_key: MaskedSecret,
        clock: Callable[[], datetime] | None = None,
        retry_policy: RetryPolicy | None = None,
        extra_secrets: Sequence[str | MaskedSecret] = (),
    ) -> None:
        self.config = config
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.redactor = SecretRedactor([api_key, *extra_secrets])
        self.client = DSClient(config=config, api_key=api_key, redactor=self.redactor)
        self.ledger = BudgetLedger(
            ledger_path=config.ledger_path,
            budget=config.budget,
            pricing=config.pricing,
            clock=self._clock,
        )
        self.rawlog = RawLogger(
            rawlog_path=config.rawlog_path,
            redactor=self.redactor,
            max_discard_bytes=config.budget.max_crash_repair_discard_bytes,
        )
        self.retry_policy = retry_policy or RetryPolicy(
            max_consecutive_failures=config.max_retries,
            base_delay_seconds=config.retry_base_delay,
        )
        # Reconcile any crashed-after-rawlog reservations on startup; unlogged
        # reservations remain counted at their conservative pre-reserved cost.
        self.reconciled_on_startup = self.ledger.reconcile_from_rawlog(
            config.rawlog_path
        )

    def pre_batch_check(self, experiment_id: str) -> tuple[BalanceCheckResult, BudgetReport]:
        """Verify ledger remaining budget and provider balance before starting a batch."""
        report = self.ledger.build_report(experiment_id, reason="批前预算检查")
        balance = self.client.get_balance()
        if balance.supported:
            if not balance.is_available or balance.balance_cny is None:
                stop_report = self.ledger.build_report(
                    experiment_id,
                    reason="预算停止：DeepSeek 账户不可用或余额读取失败",
                )
                raise BudgetStoppedError(stop_report)
            if balance.balance_cny < report.experiment_remaining_to_stop_cny:
                stop_report = self.ledger.build_report(
                    experiment_id,
                    reason=(
                        f"预算停止：DeepSeek 余额 {balance.balance_cny} CNY "
                        f"低于实验剩余可用预算 {report.experiment_remaining_to_stop_cny} CNY"
                    ),
                )
                raise BudgetStoppedError(stop_report)
        return balance, report

    def run_single(
        self,
        experiment_id: str,
        run_id: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
        tool_choice: Any = None,
        max_completion_tokens: int | None = None,
        min_completion_tokens: int | None = None,
        stream: bool = False,
    ) -> RunResult:
        """Execute a single run with dynamic budget cap, retries, and raw logging."""
        req_max = validate_positive_int_tokens(
            self.config.max_completion_tokens
            if max_completion_tokens is None
            else max_completion_tokens,
            "max_completion_tokens",
        )
        req_min = (
            validate_positive_int_tokens(min_completion_tokens, "min_completion_tokens")
            if min_completion_tokens is not None
            else None
        )
        consecutive_failures = 0
        total_run_cost = Decimal("0")
        last_error: str | None = None
        last_eff_max: int | None = None
        last_shrunk = False

        while True:
            attempt = consecutive_failures + 1
            try:
                reservation = self.ledger.reserve_for_request(
                    experiment_id=experiment_id,
                    run_id=run_id,
                    provider=self.config.provider,
                    messages=messages,
                    requested_max_completion_tokens=req_max,
                    tools=tools,
                    model=self.config.model,
                    max_tokens_param=self.config.max_tokens_param,
                    min_completion_tokens=req_min,
                )
            except BudgetStoppedError as exc:
                self.rawlog.append(
                    {
                        "timestamp_utc": self._clock().isoformat(),
                        "experiment_id": experiment_id,
                        "run_id": run_id,
                        "attempt": attempt,
                        "status": "budget_stopped",
                        "provider": self.config.provider,
                        "base_url": self.config.base_url,
                        "request_model": self.config.model,
                        "max_tokens_param": self.config.max_tokens_param,
                        "error": exc.report.reason,
                        "budget_report": exc.report.to_dict(),
                    }
                )
                raise

            last_eff_max = reservation.effective_max_completion_tokens
            last_shrunk = reservation.was_shrunk
            attempt_ts = self._clock()

            try:
                req_payload, resp_json = self.client.chat_completions(
                    messages=messages,
                    max_completion_tokens=reservation.effective_max_completion_tokens,
                    tools=tools,
                    tool_choice=tool_choice,
                    stream=stream,
                )
            except (DSHTTPError, DSTransportError) as exc:
                consecutive_failures += 1
                last_error = self.redactor.redact_exception(exc)
                parsed_err_usage: ParsedUsage | None = None
                settlement: SettlementResult | None = None
                action: str  # "settle_usage" | "release" | "settle_conservative"
                action_reason = ""

                # S2-new: HTTP 3xx MUST always settle conservatively and ignore any body usage.
                if isinstance(exc, DSHTTPError) and 300 <= exc.status_code < 400:
                    settlement = self.ledger.compute_conservative_settlement(
                        reservation, now_utc=attempt_ts
                    )
                    action = "settle_conservative"
                    action_reason = f"http_{exc.status_code}_redirect_blocked"
                elif isinstance(exc, DSHTTPError) and exc.usage is not None:
                    parsed_err_usage = parse_usage(
                        exc.usage, fallback_input_tokens=reservation.est_input_tokens
                    )
                    settlement = self.ledger.compute_settlement(
                        reservation, parsed_err_usage, now_utc=attempt_ts
                    )
                    action = "settle_usage"
                elif (
                    isinstance(exc, DSHTTPError)
                    and exc.status_code in _EXPLICIT_UNBILLED_HTTP_CODES
                ):
                    action = "release"
                    action_reason = f"http_{exc.status_code}_unbilled"
                elif isinstance(exc, DSTransportError) and not exc.request_sent_unknown:
                    action = "release"
                    action_reason = "transport_definitely_unsent"
                else:
                    # Timeout, disconnect, malformed 200, 5xx/429 without usage:
                    # settle conservatively at reserved cost.
                    settlement = self.ledger.compute_conservative_settlement(
                        reservation, now_utc=attempt_ts
                    )
                    action = "settle_conservative"
                    action_reason = f"attempt_{attempt}_uncertain_error"

                will_retry = (
                    self.retry_policy.is_retryable(exc)
                    and consecutive_failures < self.retry_policy.max_consecutive_failures
                )
                status = "retry_error" if will_retry else "failed"

                # S1-new + S7: Write rawlog BEFORE ledger settle so crash recovery can reconcile.
                self.rawlog.append(
                    {
                        "timestamp_utc": attempt_ts.isoformat(),
                        "experiment_id": experiment_id,
                        "run_id": run_id,
                        "reservation_id": reservation.reservation_id,
                        "attempt": attempt,
                        "status": status,
                        "provider": self.config.provider,
                        "base_url": self.config.base_url,
                        "request_model": self.config.model,
                        "max_tokens_param": self.config.max_tokens_param,
                        "est_input_tokens": reservation.est_input_tokens,
                        "effective_max_completion_tokens": reservation.effective_max_completion_tokens,
                        "http_status": exc.status_code if isinstance(exc, DSHTTPError) else None,
                        "error": last_error,
                        "response": (
                            {"usage": exc.usage, "body": exc.redacted_body}
                            if action == "settle_usage" and isinstance(exc, DSHTTPError)
                            else None
                        ),
                        "usage": (
                            {
                                "hit_tokens": parsed_err_usage.hit_tokens,
                                "miss_tokens": parsed_err_usage.miss_tokens,
                                "output_tokens": parsed_err_usage.output_tokens,
                                "reasoning_tokens": parsed_err_usage.reasoning_tokens,
                                "schema": parsed_err_usage.schema,
                                "warning": parsed_err_usage.warning,
                            }
                            if parsed_err_usage is not None
                            else None
                        ),
                        "reserved_cost_cny": str(reservation.reserved_cost_cny),
                        "cost_cny": (
                            str(settlement.actual_cost_cny)
                            if settlement is not None
                            else None
                        ),
                        "over_reservation": (
                            settlement.over_reservation if settlement is not None else False
                        ),
                        "over_reservation_cny": (
                            str(settlement.over_reservation_cny)
                            if settlement is not None
                            else "0"
                        ),
                        "completion_cap_exceeded": (
                            settlement.completion_cap_exceeded
                            if settlement is not None
                            else False
                        ),
                        "conservative_settlement": (
                            settlement.conservative_settlement
                            if settlement is not None
                            else False
                        ),
                        "settlement_note": (
                            settlement.settlement_note if settlement is not None else None
                        ),
                        "is_peak_utc": (
                            settlement.is_peak_utc if settlement is not None else None
                        ),
                    }
                )

                if action == "settle_usage" and parsed_err_usage is not None:
                    settlement = self.ledger.settle_reservation(
                        reservation, parsed_err_usage, now_utc=attempt_ts
                    )
                    total_run_cost += settlement.actual_cost_cny
                elif action == "release":
                    self.ledger.release_reservation(reservation, reason=action_reason)
                else:
                    settlement = self.ledger.settle_conservative_reservation(
                        reservation, reason=action_reason, now_utc=attempt_ts
                    )
                    total_run_cost += settlement.actual_cost_cny

                if will_retry:
                    self.retry_policy.wait(consecutive_failures)
                    continue

                self.ledger.record_run_outcome(experiment_id, run_id, "failed")
                return RunResult(
                    experiment_id=experiment_id,
                    run_id=run_id,
                    status="failed",
                    attempts=attempt,
                    total_cost_cny=total_run_cost,
                    effective_max_completion_tokens=last_eff_max,
                    was_shrunk=last_shrunk,
                    error=last_error,
                )

            # Successful HTTP 200 response
            parsed = parse_usage(
                resp_json.get("usage"),
                fallback_input_tokens=reservation.est_input_tokens,
            )
            settlement = self.ledger.compute_settlement(
                reservation, parsed, now_utc=attempt_ts
            )

            # S1-new + S7: Write rawlog BEFORE ledger settle so reconcile_from_rawlog is live.
            self.rawlog.append(
                {
                    "timestamp_utc": attempt_ts.isoformat(),
                    "experiment_id": experiment_id,
                    "run_id": run_id,
                    "reservation_id": reservation.reservation_id,
                    "attempt": attempt,
                    "status": "ok",
                    "provider": self.config.provider,
                    "base_url": self.config.base_url,
                    "request_model": self.config.model,
                    "max_tokens_param": self.config.max_tokens_param,
                    "response_model": resp_json.get("model"),
                    "system_fingerprint": resp_json.get("system_fingerprint"),
                    "est_input_tokens": reservation.est_input_tokens,
                    "effective_max_completion_tokens": reservation.effective_max_completion_tokens,
                    "request": req_payload,
                    "response": resp_json,
                    "usage": {
                        "hit_tokens": parsed.hit_tokens,
                        "miss_tokens": parsed.miss_tokens,
                        "output_tokens": parsed.output_tokens,
                        "reasoning_tokens": parsed.reasoning_tokens,
                        "schema": parsed.schema,
                        "warning": parsed.warning,
                    },
                    "reserved_cost_cny": str(settlement.reserved_cost_cny),
                    "cost_cny": str(settlement.actual_cost_cny),
                    "over_reservation": settlement.over_reservation,
                    "over_reservation_cny": str(settlement.over_reservation_cny),
                    "completion_cap_exceeded": settlement.completion_cap_exceeded,
                    "conservative_settlement": settlement.conservative_settlement,
                    "settlement_note": settlement.settlement_note,
                    "is_peak_utc": settlement.is_peak_utc,
                }
            )
            settlement = self.ledger.settle_reservation(
                reservation, parsed, now_utc=attempt_ts
            )
            total_run_cost += settlement.actual_cost_cny
            self.ledger.record_run_outcome(experiment_id, run_id, "ok")

            if settlement.completion_cap_exceeded:
                stop_report = self.ledger.build_report(
                    experiment_id,
                    reason=(
                        f"预算停止：服务端返回 completion_tokens={parsed.output_tokens} "
                        f"超过本次请求上限 {reservation.effective_max_completion_tokens} "
                        f"(容差 {self.config.budget.cap_exceeded_tolerance})，已按实际用量入账并立即停止"
                    ),
                )
                trigger_res = RunResult(
                    experiment_id=experiment_id,
                    run_id=run_id,
                    status="ok",
                    attempts=attempt,
                    total_cost_cny=total_run_cost,
                    effective_max_completion_tokens=last_eff_max,
                    was_shrunk=last_shrunk,
                    response=resp_json,
                    usage=parsed,
                    budget_report=stop_report,
                )
                raise BudgetStoppedError(stop_report, triggering_result=trigger_res)

            return RunResult(
                experiment_id=experiment_id,
                run_id=run_id,
                status="ok",
                attempts=attempt,
                total_cost_cny=total_run_cost,
                effective_max_completion_tokens=last_eff_max,
                was_shrunk=last_shrunk,
                response=resp_json,
                usage=parsed,
            )

    def run_batch(
        self,
        experiment_id: str,
        tasks: Sequence[Mapping[str, Any]],
        check_balance: bool = True,
    ) -> BatchResult:
        """Execute a batch of tasks, stopping cleanly on budget circuit-breaker."""
        balance_check: BalanceCheckResult | None = None
        if check_balance:
            try:
                balance_check, _ = self.pre_batch_check(experiment_id)
            except BudgetStoppedError as exc:
                return BatchResult(
                    experiment_id=experiment_id,
                    results=[],
                    stopped_by_budget=True,
                    budget_report=exc.report,
                    balance_check=None,
                )
            except (DSHTTPError, DSTransportError) as exc:
                err_msg = self.redactor.redact_exception(exc)
                stop_report = self.ledger.build_report(
                    experiment_id,
                    reason=f"批前余额检查失败（已中止批次）: {err_msg}",
                )
                return BatchResult(
                    experiment_id=experiment_id,
                    results=[],
                    stopped_by_budget=True,
                    budget_report=stop_report,
                    balance_check=None,
                    warnings=[err_msg],
                )

        results: list[RunResult] = []
        warnings: list[str] = []
        for idx, task in enumerate(tasks):
            run_id = str(task.get("run_id") or f"{experiment_id}-run-{idx + 1:04d}")
            messages = task["messages"]
            tools = task.get("tools")
            tool_choice = task.get("tool_choice")
            max_tokens = task.get("max_completion_tokens")
            if max_tokens is not None:
                max_tokens = validate_positive_int_tokens(
                    max_tokens, "max_completion_tokens"
                )
            min_tokens = task.get("min_completion_tokens")
            if min_tokens is not None:
                min_tokens = validate_positive_int_tokens(
                    min_tokens, "min_completion_tokens"
                )
            stream = bool(task.get("stream", False))
            try:
                res = self.run_single(
                    experiment_id=experiment_id,
                    run_id=run_id,
                    messages=messages,
                    tools=tools,
                    tool_choice=tool_choice,
                    max_completion_tokens=max_tokens,
                    min_completion_tokens=min_tokens,
                    stream=stream,
                )
                results.append(res)
                if res.usage and res.usage.warning:
                    warnings.append(f"{run_id}: {res.usage.warning}")
            except BudgetStoppedError as exc:
                if exc.triggering_result is not None:
                    results.append(exc.triggering_result)
                return BatchResult(
                    experiment_id=experiment_id,
                    results=results,
                    stopped_by_budget=True,
                    budget_report=exc.report,
                    balance_check=balance_check,
                    warnings=warnings,
                )

        final_report = self.ledger.build_report(experiment_id, reason="批次完成")
        return BatchResult(
            experiment_id=experiment_id,
            results=results,
            stopped_by_budget=False,
            budget_report=final_report,
            balance_check=balance_check,
            warnings=warnings,
        )
