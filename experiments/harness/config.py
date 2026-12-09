"""Configuration loader with 4-level precedence, URL safety, pricing, and budgets."""

from __future__ import annotations

import json
import os
import urllib.parse
from dataclasses import replace, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from .redactor import MaskedSecret

PROVIDER_HUAWEI_MAAS = "huawei_maas"
PROVIDER_DEEPSEEK = "deepseek"
VALID_PROVIDERS = (PROVIDER_HUAWEI_MAAS, PROVIDER_DEEPSEEK)
VALID_THINKING = ("enabled", "disabled")
VALID_MAX_TOKENS_PARAMS = ("max_completion_tokens", "max_tokens")
DEFAULT_ALLOWED_HTTPS_HOSTS = frozenset({"api.deepseek.com", "api.modelarts-maas.com"})
DEFAULT_MAX_CRASH_REPAIR_DISCARD_BYTES = 1024 * 1024  # 1 MiB safety limit
DEFAULT_INPUT_TOKEN_FIXED_OVERHEAD = 64
DEFAULT_INPUT_TOKEN_PER_MESSAGE_OVERHEAD = 8

PROVIDER_DEFAULTS: dict[str, dict[str, Any]] = {
    PROVIDER_HUAWEI_MAAS: {
        "base_url": "https://api.modelarts-maas.com/v2",
        "model": "deepseek-v4.1-flash-1017",
        "thinking": "enabled",
        "max_completion_tokens": 4096,
    },
    PROVIDER_DEEPSEEK: {
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",
        "thinking": None,
        "max_completion_tokens": 4096,
    },
}

DEFAULT_EXPERIMENT_CAPS_CNY: dict[str, Decimal] = {
    "EXP-0": Decimal("35"),
    "EXP-2": Decimal("180"),
    "EXP-6": Decimal("105"),
    "EXP-3": Decimal("355"),
    "EXP-5": Decimal("395"),
}


class ConfigError(ValueError):
    """Raised when configuration is invalid or violates security policy."""

def _parse_positive_int_config(value: Any, field_name: str) -> int:
    """Strictly parse a positive integer config value; reject bool, null, float, and <= 0."""
    if value is None:
        raise ConfigError(f"{field_name} must be a positive integer, not null")
    if isinstance(value, bool):
        raise ConfigError(f"{field_name} must be a positive integer, not bool")
    if isinstance(value, float):
        raise ConfigError(f"{field_name} must be a positive integer, not float")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        stripped = value.strip()
        try:
            parsed = int(stripped)
        except ValueError as exc:
            raise ConfigError(
                f"{field_name} must be a positive integer, got {value!r}"
            ) from exc
    else:
        raise ConfigError(
            f"{field_name} must be a positive integer, got {type(value).__name__}"
        )
    if parsed <= 0:
        raise ConfigError(f"{field_name} must be positive")
    return parsed


def default_max_tokens_param_for_url(base_url: str) -> str:
    """Auto-select output cap parameter name by base_url host (trailing dot stripped)."""
    host = (urllib.parse.urlparse(base_url).hostname or "").lower().rstrip(".")
    if host == "api.deepseek.com":
        return "max_tokens"
    return "max_completion_tokens"


def default_max_tokens_param(provider: str, base_url: str) -> str:
    """Auto-select output cap parameter name by provider and base_url host.

    ``api.deepseek.com`` (with or without trailing dot) and provider ``deepseek``
    default to ``max_tokens``; Huawei ModelArts MaaS and other endpoints default
    to ``max_completion_tokens``.
    """
    host = (urllib.parse.urlparse(base_url).hostname or "").lower().rstrip(".")
    if host == "api.deepseek.com" or provider == PROVIDER_DEEPSEEK:
        return "max_tokens"
    return "max_completion_tokens"


@dataclass(frozen=True)
class ProviderPrice:
    """Per-million-token prices in CNY."""

    miss_input_per_m: Decimal
    hit_input_per_m: Decimal
    output_per_m: Decimal
    peak_enabled: bool = False
    off_peak_discount: Decimal = Decimal("1")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ProviderPrice":
        return cls(
            miss_input_per_m=Decimal(str(data["miss_input_per_m"])),
            hit_input_per_m=Decimal(str(data["hit_input_per_m"])),
            output_per_m=Decimal(str(data["output_per_m"])),
            peak_enabled=bool(data.get("peak_enabled", False)),
            off_peak_discount=Decimal(str(data.get("off_peak_discount", "1"))),
        )


@dataclass(frozen=True)
class PricingConfig:
    """Externalized pricing table for supported providers."""

    providers: dict[str, ProviderPrice]

    @classmethod
    def default(cls) -> "PricingConfig":
        return cls(
            providers={
                PROVIDER_HUAWEI_MAAS: ProviderPrice(
                    miss_input_per_m=Decimal("2.00"),
                    hit_input_per_m=Decimal("0.04"),
                    output_per_m=Decimal("8.00"),
                    peak_enabled=False,
                    off_peak_discount=Decimal("1"),
                ),
                PROVIDER_DEEPSEEK: ProviderPrice(
                    miss_input_per_m=Decimal("2.00"),
                    hit_input_per_m=Decimal("0.20"),
                    output_per_m=Decimal("8.00"),
                    peak_enabled=True,
                    off_peak_discount=Decimal("0.5"),
                ),
            }
        )

    @classmethod
    def from_file(cls, path: str | Path) -> "PricingConfig":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not raw:
            raise ConfigError("Pricing file must be a non-empty JSON object")
        providers_raw = raw.get("providers", raw)
        providers = {
            k: ProviderPrice.from_dict(v) for k, v in providers_raw.items()
        }
        return cls(providers=providers)

    def get(self, provider: str) -> ProviderPrice:
        if provider not in self.providers:
            raise ConfigError(f"Unknown provider in pricing config: {provider}")
        return self.providers[provider]


@dataclass(frozen=True)
class BudgetConfig:
    """Multi-tier budget circuit-breaker configuration (all amounts in CNY)."""

    total_cap_cny: Decimal = Decimal("1070")
    single_run_cap_cny: Decimal = Decimal("7")
    stop_ratio: Decimal = Decimal("0.80")
    min_completion_tokens: int = 1024
    total_safety_margin: Decimal = Decimal("0.02")
    max_over_reservations_per_exp: int = 3
    cap_exceeded_tolerance: int = 0
    max_crash_repair_discard_bytes: int = DEFAULT_MAX_CRASH_REPAIR_DISCARD_BYTES
    input_token_fixed_overhead: int = DEFAULT_INPUT_TOKEN_FIXED_OVERHEAD
    input_token_per_message_overhead: int = DEFAULT_INPUT_TOKEN_PER_MESSAGE_OVERHEAD
    experiment_caps_cny: dict[str, Decimal] = field(
        default_factory=lambda: dict(DEFAULT_EXPERIMENT_CAPS_CNY)
    )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BudgetConfig":
        caps_raw = data.get("experiment_caps_cny", DEFAULT_EXPERIMENT_CAPS_CNY)
        caps = {str(k): Decimal(str(v)) for k, v in caps_raw.items()}
        margin = Decimal(str(data.get("total_safety_margin", "0.02")))
        if margin < Decimal("0") or margin >= Decimal("1"):
            raise ConfigError("total_safety_margin must be in [0, 1)")
        max_over = int(data.get("max_over_reservations_per_exp", 3))
        if max_over <= 0:
            raise ConfigError("max_over_reservations_per_exp must be positive")
        if "min_completion_tokens" in data:
            min_tok = _parse_positive_int_config(
                data["min_completion_tokens"], "min_completion_tokens"
            )
        else:
            min_tok = 1024
        cap_tol = int(data.get("cap_exceeded_tolerance", 0))
        if cap_tol < 0:
            raise ConfigError("cap_exceeded_tolerance must be non-negative")
        max_discard = int(
            data.get(
                "max_crash_repair_discard_bytes",
                DEFAULT_MAX_CRASH_REPAIR_DISCARD_BYTES,
            )
        )
        if max_discard <= 0:
            raise ConfigError("max_crash_repair_discard_bytes must be positive")
        fixed_oh = int(
            data.get("input_token_fixed_overhead", DEFAULT_INPUT_TOKEN_FIXED_OVERHEAD)
        )
        if fixed_oh < 0:
            raise ConfigError("input_token_fixed_overhead must be non-negative")
        per_msg_oh = int(
            data.get(
                "input_token_per_message_overhead",
                DEFAULT_INPUT_TOKEN_PER_MESSAGE_OVERHEAD,
            )
        )
        if per_msg_oh < 0:
            raise ConfigError("input_token_per_message_overhead must be non-negative")
        return cls(
            total_cap_cny=Decimal(str(data.get("total_cap_cny", "1070"))),
            single_run_cap_cny=Decimal(str(data.get("single_run_cap_cny", "7"))),
            stop_ratio=Decimal(str(data.get("stop_ratio", "0.80"))),
            min_completion_tokens=min_tok,
            total_safety_margin=margin,
            max_over_reservations_per_exp=max_over,
            cap_exceeded_tolerance=cap_tol,
            max_crash_repair_discard_bytes=max_discard,
            input_token_fixed_overhead=fixed_oh,
            input_token_per_message_overhead=per_msg_oh,
            experiment_caps_cny=caps,
        )

    def effective_total_cap(self) -> Decimal:
        """Hard total ceiling with safety margin (default total_cap * 0.98)."""
        return self.total_cap_cny * (Decimal("1") - self.total_safety_margin)

    def experiment_cap(self, experiment_id: str) -> Decimal:
        if experiment_id not in self.experiment_caps_cny:
            raise ConfigError(
                f"Experiment {experiment_id!r} not configured in budget.experiment_caps_cny"
            )
        return self.experiment_caps_cny[experiment_id]

    def experiment_stop_line(self, experiment_id: str) -> Decimal:
        return self.experiment_cap(experiment_id) * self.stop_ratio


@dataclass(frozen=True)
class HarnessConfig:
    """Resolved runtime configuration for the experiment harness."""

    provider: str
    base_url: str
    model: str
    thinking: str | None
    max_completion_tokens: int
    allow_insecure_local: bool
    timeout_seconds: float
    ledger_path: Path
    rawlog_path: Path
    pricing: PricingConfig
    budget: BudgetConfig
    max_tokens_param: str = "max_completion_tokens"
    allow_custom_host: bool = False
    max_retries: int = 3
    retry_base_delay: float = 1.0


def validate_base_url(
    base_url: str,
    allow_insecure_local: bool = False,
    allow_custom_host: bool = False,
) -> str:
    """Validate base_url:
    - Reject embedded userinfo (username/password) unconditionally.
    - Reject invalid or out-of-range port numbers (e.g. ``:abc``, ``:0``, ``:99999``).
    - HTTPS only by default, restricted to ``DEFAULT_ALLOWED_HTTPS_HOSTS`` unless
      ``allow_custom_host=True`` (misconfiguration guardrail).
    - Plain HTTP to ``localhost``/``127.0.0.1``/``::1`` only when
      ``allow_insecure_local=True``.
    """
    if not base_url or not isinstance(base_url, str):
        raise ConfigError("base_url must be a non-empty string")
    cleaned = base_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError(
            "base_url must not contain embedded userinfo (username/password)"
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(f"Invalid port in base_url {base_url!r}: {exc}") from None
    if port is not None and not (1 <= port <= 65535):
        raise ConfigError(f"Port out of range (1-65535) in base_url: {port}")

    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().rstrip(".")

    if scheme == "https":
        if not host:
            raise ConfigError(f"Invalid https base_url (missing host): {base_url}")
        if not allow_custom_host and host not in DEFAULT_ALLOWED_HTTPS_HOSTS:
            raise ConfigError(
                f"HTTPS host {host!r} is not in the default allowlist "
                f"{sorted(DEFAULT_ALLOWED_HTTPS_HOSTS)}; pass --allow-custom-host "
                "or set allow_custom_host=true to opt in."
            )
        return cleaned

    if scheme == "http":
        if host in ("127.0.0.1", "localhost", "::1"):
            if allow_insecure_local:
                return cleaned
            raise ConfigError(
                "Plain HTTP to localhost/127.0.0.1 is blocked by default; "
                "pass --allow-insecure-local or set allow_insecure_local=true to opt in."
            )
        raise ConfigError(
            f"Insecure HTTP is forbidden for non-local host {host!r}; use https://."
        )

    raise ConfigError(f"Unsupported URL scheme {scheme!r}; use https://.")


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def load_api_key(env: Mapping[str, str] | None = None) -> MaskedSecret:
    """Read API key strictly from DEEPSEEK_API_KEY environment variable."""
    source = os.environ if env is None else env
    key = source.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise ConfigError(
            "DEEPSEEK_API_KEY environment variable is required and was not set."
        )
    return MaskedSecret(key)


def load_config(
    cli_args: Mapping[str, Any] | None = None,
    config_file: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> HarnessConfig:
    """Resolve configuration with strict 4-level precedence:

    1. CLI arguments (``cli_args``)
    2. Config file (``config_file``)
    3. Environment variables (``DEEPSEEK_*``)
    4. Built-in provider defaults
    """
    cli = dict(cli_args or {})
    source_env = os.environ if env is None else env
    file_cfg: dict[str, Any] = {}

    if config_file is not None:
        cfg_path = Path(config_file)
        file_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(file_cfg, dict):
            raise ConfigError("Config file root must be a JSON object")
        for forbidden_key in ("api_key", "DEEPSEEK_API_KEY", "secret", "token"):
            if forbidden_key in file_cfg:
                raise ConfigError(
                    f"Secrets must never be stored in config files (found {forbidden_key!r}); "
                    "use DEEPSEEK_API_KEY environment variable instead."
                )

    def _pick(key: str, env_key: str | None, default: Any) -> Any:
        if cli.get(key) is not None:
            return cli[key]
        if key in file_cfg and file_cfg[key] is not None:
            return file_cfg[key]
        if env_key and source_env.get(env_key) not in (None, ""):
            return source_env[env_key]
        return default

    provider = str(_pick("provider", "DEEPSEEK_PROVIDER", PROVIDER_HUAWEI_MAAS)).strip()
    if provider not in VALID_PROVIDERS:
        raise ConfigError(
            f"Unsupported provider {provider!r}; expected one of {VALID_PROVIDERS}"
        )

    defaults = PROVIDER_DEFAULTS[provider]
    base_url_raw = str(_pick("base_url", "DEEPSEEK_BASE_URL", defaults["base_url"]))
    model = str(_pick("model", "DEEPSEEK_MODEL", defaults["model"]))
    thinking_raw = _pick("thinking", "DEEPSEEK_THINKING", defaults["thinking"])
    if thinking_raw is not None:
        thinking = str(thinking_raw).strip()
        if thinking not in VALID_THINKING:
            raise ConfigError(
                f"Invalid thinking value {thinking!r}; expected one of {VALID_THINKING}"
            )
    else:
        thinking = None

    if (
        cli.get("max_completion_tokens") is None
        and "max_completion_tokens" in file_cfg
        and file_cfg["max_completion_tokens"] is None
    ):
        raise ConfigError("max_completion_tokens must be a positive integer, not null")
    max_comp_raw = _pick(
        "max_completion_tokens",
        "DEEPSEEK_MAX_COMPLETION_TOKENS",
        defaults["max_completion_tokens"],
    )
    max_completion_tokens = _parse_positive_int_config(
        max_comp_raw, "max_completion_tokens"
    )

    allow_insecure_local = _parse_bool(
        _pick("allow_insecure_local", "DEEPSEEK_ALLOW_INSECURE_LOCAL", False)
    )
    allow_custom_host = _parse_bool(
        _pick("allow_custom_host", "DEEPSEEK_ALLOW_CUSTOM_HOST", False)
    )
    base_url = validate_base_url(
        base_url_raw,
        allow_insecure_local=allow_insecure_local,
        allow_custom_host=allow_custom_host,
    )

    auto_max_tokens_param = default_max_tokens_param(provider, base_url)
    max_tokens_param = str(
        _pick("max_tokens_param", "DEEPSEEK_MAX_TOKENS_PARAM", auto_max_tokens_param)
    ).strip()
    if max_tokens_param not in VALID_MAX_TOKENS_PARAMS:
        raise ConfigError(
            f"Invalid max_tokens_param {max_tokens_param!r}; "
            f"expected one of {VALID_MAX_TOKENS_PARAMS}"
        )

    timeout_seconds = float(
        _pick("timeout_seconds", "DEEPSEEK_TIMEOUT_SECONDS", 60.0)
    )
    ledger_path = Path(
        str(_pick("ledger_path", "DEEPSEEK_LEDGER_PATH", "harness_data/ledger.jsonl"))
    )
    rawlog_path = Path(
        str(_pick("rawlog_path", "DEEPSEEK_RAWLOG_PATH", "harness_data/rawlog.jsonl"))
    )

    pricing_file = _pick("pricing_file", "DEEPSEEK_PRICING_FILE", None)
    if pricing_file is not None:
        pricing = PricingConfig.from_file(pricing_file)
    elif "pricing" in file_cfg and isinstance(file_cfg["pricing"], dict):
        providers_raw = file_cfg["pricing"].get("providers", file_cfg["pricing"])
        pricing = PricingConfig(
            providers={k: ProviderPrice.from_dict(v) for k, v in providers_raw.items()}
        )
    else:
        pricing = PricingConfig.default()

    budget_raw = file_cfg.get("budget")
    if isinstance(budget_raw, dict):
        budget = BudgetConfig.from_dict(budget_raw)
    else:
        budget = BudgetConfig()

    if cli.get("min_completion_tokens") is not None:
        cli_min_tokens = _parse_positive_int_config(
            cli["min_completion_tokens"], "min_completion_tokens"
        )
        budget = replace(budget, min_completion_tokens=cli_min_tokens)

    if cli.get("max_crash_repair_discard_bytes") is not None:
        val_discard = int(cli["max_crash_repair_discard_bytes"])
        if val_discard <= 0:
            raise ConfigError("max_crash_repair_discard_bytes must be positive")
        budget = replace(budget, max_crash_repair_discard_bytes=val_discard)
    elif (
        not (isinstance(budget_raw, dict) and "max_crash_repair_discard_bytes" in budget_raw)
        and source_env.get("DEEPSEEK_MAX_CRASH_REPAIR_DISCARD_BYTES") not in (None, "")
    ):
        val_discard = int(source_env["DEEPSEEK_MAX_CRASH_REPAIR_DISCARD_BYTES"])
        if val_discard <= 0:
            raise ConfigError("max_crash_repair_discard_bytes must be positive")
        budget = replace(budget, max_crash_repair_discard_bytes=val_discard)

    if (
        not (isinstance(budget_raw, dict) and "input_token_fixed_overhead" in budget_raw)
        and source_env.get("DEEPSEEK_INPUT_TOKEN_FIXED_OVERHEAD") not in (None, "")
    ):
        val_fixed = int(source_env["DEEPSEEK_INPUT_TOKEN_FIXED_OVERHEAD"])
        if val_fixed < 0:
            raise ConfigError("input_token_fixed_overhead must be non-negative")
        budget = replace(budget, input_token_fixed_overhead=val_fixed)

    if (
        not (isinstance(budget_raw, dict) and "input_token_per_message_overhead" in budget_raw)
        and source_env.get("DEEPSEEK_INPUT_TOKEN_PER_MESSAGE_OVERHEAD") not in (None, "")
    ):
        val_per_msg = int(source_env["DEEPSEEK_INPUT_TOKEN_PER_MESSAGE_OVERHEAD"])
        if val_per_msg < 0:
            raise ConfigError("input_token_per_message_overhead must be non-negative")
        budget = replace(budget, input_token_per_message_overhead=val_per_msg)

    max_retries = int(_pick("max_retries", "DEEPSEEK_MAX_RETRIES", 3))
    retry_base_delay = float(_pick("retry_base_delay", "DEEPSEEK_RETRY_BASE_DELAY", 1.0))

    return HarnessConfig(
        provider=provider,
        base_url=base_url,
        model=model,
        thinking=thinking,
        max_completion_tokens=max_completion_tokens,
        allow_insecure_local=allow_insecure_local,
        timeout_seconds=timeout_seconds,
        ledger_path=ledger_path,
        rawlog_path=rawlog_path,
        pricing=pricing,
        budget=budget,
        max_tokens_param=max_tokens_param,
        allow_custom_host=allow_custom_host,
        max_retries=max_retries,
        retry_base_delay=retry_base_delay,
    )
