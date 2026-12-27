"""TOML configuration for quant_cross.

The whole behaviour of the package is driven by one TOML file: which models
are used, how strict the risk engine is and which execution adapter is
allowed to run. Secrets are never stored here - the config only names the
environment variables that hold the API keys.

Default risk values follow the trading desk mandate (see docs/quant-cross.md
for the rationale):

* 0.25 % of equity risked per trade
* -1.0 % daily loss limit, -2.0 % weekly, -4.0 % monthly drawdown (breaker)
* max 3 concurrent positions, max 1.5 % aggregated open risk
* max 1 position per correlation group
* confidence threshold 0.6 (below that a model abstains)
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .errors import ConfigError

VALID_PROVIDERS = ("openai", "mock")
VALID_MODES = ("dryrun", "demo")

#: Bar duration per timeframe, used to turn ``valid_until`` (TTL in bars) into
#: a time window.
TIMEFRAME_MINUTES: Dict[str, int] = {
    "M1": 1,
    "M5": 5,
    "M15": 15,
    "M30": 30,
    "H1": 60,
    "H4": 240,
    "D1": 1440,
    "W1": 10080,
    "MN1": 43200,
}


@dataclass
class GeneralConfig:
    symbol: str = "EURUSD"
    timeframe: str = "H1"
    log_dir: str = "logs"
    context: str = ""
    asof: str = ""

    @property
    def bar_minutes(self) -> int:
        return TIMEFRAME_MINUTES.get(self.timeframe.upper(), 60)


@dataclass
class LLMSettings:
    """Connection settings for one LLM leg of the cross validation."""

    name: str
    provider: str = "mock"
    base_url: str = "https://api.openai.com/v1"
    model: str = ""
    api_key_env: str = ""
    temperature: float = 0.0
    timeout: float = 60.0
    mock_response: Optional[str] = None
    mock_response_file: Optional[str] = None
    mock_response_files: List[str] = field(default_factory=list)


@dataclass
class RiskConfig:
    """Hard limits enforced before any order intent is produced."""

    risk_per_trade_pct: float = 0.25
    max_daily_loss_pct: float = 1.0
    max_weekly_loss_pct: float = 2.0
    max_monthly_drawdown_pct: float = 4.0
    max_open_positions: int = 3
    max_open_risk_pct: float = 1.5
    max_positions_per_correlation_group: int = 1
    min_confidence: float = 0.6
    max_trades_per_round: int = 1


@dataclass
class CrossConfig:
    """Rules used to decide whether the two models agree."""

    require_agreement: bool = True
    max_sl_deviation_pct: float = 0.30
    max_rationale_similarity: float = 0.90
    adversarial_review: bool = False
    reviewer: Optional[str] = None


@dataclass
class ExecutionConfig:
    """Which adapter is allowed to place orders, and under which guards."""

    mode: str = "dryrun"
    live: bool = False
    i_understand_live_risk: bool = False
    #: Path to the owner's written authorization for live trading. The third
    #: gate: ``live = true`` needs BOTH the acknowledgement above AND this
    #: file (it must exist and contain the authorization marker).
    live_authorization_file: str = ""
    comment: str = "quant_cross"
    magic: int = 20251223
    deviation: int = 20
    login_env: str = "LOGIN"
    password_env: str = "PASSWORD"
    server_env: str = "SERVER"
    path_env: str = "MT5_PATH"


@dataclass
class AccountConfig:
    """Static account snapshot used by the dry-run pipeline.

    The demo adapter replaces this with live numbers read from the terminal.
    """

    equity: float = 10000.0
    open_positions: int = 0
    open_risk_pct: float = 0.0
    open_correlation_groups: List[str] = field(default_factory=list)
    daily_loss_pct: float = 0.0
    weekly_loss_pct: float = 0.0
    monthly_drawdown_pct: float = 0.0


@dataclass
class PricingConfig:
    """Optional price series used to replay a dry-run offline."""

    price_series: Dict[str, List[float]] = field(default_factory=dict)


@dataclass
class BreakerConfig:
    """Monthly drawdown breaker. Clearing it requires a human."""

    enabled: bool = True
    state_file: str = "logs/breaker_state.json"


@dataclass
class DemoGateConfig:
    """Gate that must be satisfied before any real (demo) environment."""

    enabled: bool = True
    skip_allowed: bool = False
    allow_unseasoned: bool = False
    min_signals: int = 50
    min_weeks: int = 4
    require_positive: bool = True
    stats_dir: str = "logs/quant_cross"


@dataclass
class InstrumentProfile:
    """Engine side instrument reference.

    The model may only *name* a profile (``instrument_meta_ref``); every
    number in this table is owned by the engine.
    """

    symbol: str
    tick_size: float = 0.00001
    contract_size: float = 100000.0
    value_per_point: float = 1.0
    min_volume: float = 0.01
    volume_step: float = 0.01
    digits: int = 5
    atr: float = 0.002
    entry_price: Optional[float] = None


@dataclass
class AppConfig:
    general: GeneralConfig = field(default_factory=GeneralConfig)
    llm: Dict[str, LLMSettings] = field(default_factory=dict)
    risk: RiskConfig = field(default_factory=RiskConfig)
    cross: CrossConfig = field(default_factory=CrossConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    account: AccountConfig = field(default_factory=AccountConfig)
    pricing: PricingConfig = field(default_factory=PricingConfig)
    breaker: BreakerConfig = field(default_factory=BreakerConfig)
    demo_gate: DemoGateConfig = field(default_factory=DemoGateConfig)
    instruments: Dict[str, InstrumentProfile] = field(default_factory=dict)
    source_path: Optional[str] = None

    @property
    def model_names(self) -> List[str]:
        return list(self.llm.keys())


def _as_float(value: Any, name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be a number, got {value!r}") from exc


def _as_int(value: Any, name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be an integer, got {value!r}") from exc


def _section(data: Dict[str, Any], name: str) -> Dict[str, Any]:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] must be a table")
    return value


def _build_llm_settings(data: Dict[str, Any]) -> Dict[str, LLMSettings]:
    settings: Dict[str, LLMSettings] = {}
    for name, raw in data.items():
        if not isinstance(raw, dict):
            raise ConfigError(f"[llm.{name}] must be a table")
        provider = str(raw.get("provider", "mock")).lower()
        if provider not in VALID_PROVIDERS:
            raise ConfigError(
                f"[llm.{name}] provider must be one of {VALID_PROVIDERS}, got {provider!r}"
            )
        api_key_env = str(raw.get("api_key_env", ""))
        if provider == "openai" and not api_key_env:
            raise ConfigError(f"[llm.{name}] api_key_env is required for the openai provider")
        settings[name] = LLMSettings(
            name=name,
            provider=provider,
            base_url=str(raw.get("base_url", "https://api.openai.com/v1")),
            model=str(raw.get("model", "")),
            api_key_env=api_key_env,
            temperature=_as_float(raw.get("temperature", 0.0), f"[llm.{name}] temperature"),
            timeout=_as_float(raw.get("timeout", 60.0), f"[llm.{name}] timeout"),
            mock_response=raw.get("mock_response"),
            mock_response_file=raw.get("mock_response_file"),
            mock_response_files=[str(item) for item in raw.get("mock_response_files", [])],
        )
    return settings


def _build_risk_config(raw: Dict[str, Any]) -> RiskConfig:
    config = RiskConfig(
        risk_per_trade_pct=_as_float(
            raw.get("risk_per_trade_pct", 0.25), "[risk] risk_per_trade_pct"
        ),
        max_daily_loss_pct=_as_float(
            raw.get("max_daily_loss_pct", 1.0), "[risk] max_daily_loss_pct"
        ),
        max_weekly_loss_pct=_as_float(
            raw.get("max_weekly_loss_pct", 2.0), "[risk] max_weekly_loss_pct"
        ),
        max_monthly_drawdown_pct=_as_float(
            raw.get("max_monthly_drawdown_pct", 4.0), "[risk] max_monthly_drawdown_pct"
        ),
        max_open_positions=_as_int(raw.get("max_open_positions", 3), "[risk] max_open_positions"),
        max_open_risk_pct=_as_float(raw.get("max_open_risk_pct", 1.5), "[risk] max_open_risk_pct"),
        max_positions_per_correlation_group=_as_int(
            raw.get("max_positions_per_correlation_group", 1),
            "[risk] max_positions_per_correlation_group",
        ),
        min_confidence=_as_float(raw.get("min_confidence", 0.6), "[risk] min_confidence"),
        max_trades_per_round=_as_int(
            raw.get("max_trades_per_round", 1), "[risk] max_trades_per_round"
        ),
    )
    for name, value in (
        ("risk_per_trade_pct", config.risk_per_trade_pct),
        ("max_daily_loss_pct", config.max_daily_loss_pct),
        ("max_weekly_loss_pct", config.max_weekly_loss_pct),
        ("max_monthly_drawdown_pct", config.max_monthly_drawdown_pct),
        ("max_open_risk_pct", config.max_open_risk_pct),
    ):
        if value <= 0:
            raise ConfigError(f"[risk] {name} must be > 0")
    if config.max_open_positions < 1:
        raise ConfigError("[risk] max_open_positions must be >= 1")
    if config.max_positions_per_correlation_group < 1:
        raise ConfigError("[risk] max_positions_per_correlation_group must be >= 1")
    if config.max_trades_per_round < 1:
        raise ConfigError("[risk] max_trades_per_round must be >= 1")
    if not 0 <= config.min_confidence <= 1:
        raise ConfigError("[risk] min_confidence must be in [0, 1]")
    return config


def _build_execution_config(raw: Dict[str, Any]) -> ExecutionConfig:
    mode = str(raw.get("mode", "dryrun")).lower()
    if mode not in VALID_MODES:
        raise ConfigError(f"[execution] mode must be one of {VALID_MODES}, got {mode!r}")
    return ExecutionConfig(
        mode=mode,
        live=bool(raw.get("live", False)),
        i_understand_live_risk=bool(raw.get("i_understand_live_risk", False)),
        live_authorization_file=str(raw.get("live_authorization_file", "")),
        comment=str(raw.get("comment", "quant_cross")),
        magic=_as_int(raw.get("magic", 20251223), "[execution] magic"),
        deviation=_as_int(raw.get("deviation", 20), "[execution] deviation"),
        login_env=str(raw.get("login_env", "LOGIN")),
        password_env=str(raw.get("password_env", "PASSWORD")),
        server_env=str(raw.get("server_env", "SERVER")),
        path_env=str(raw.get("path_env", "MT5_PATH")),
    )


def _build_instruments(raw: Dict[str, Any]) -> Dict[str, InstrumentProfile]:
    instruments: Dict[str, InstrumentProfile] = {}
    for name, values in raw.items():
        if not isinstance(values, dict):
            raise ConfigError(f"[instruments.{name}] must be a table")
        profile = InstrumentProfile(
            symbol=str(values.get("symbol", name)),
            tick_size=_as_float(values.get("tick_size", 0.00001), f"[instruments.{name}] tick_size"),
            contract_size=_as_float(
                values.get("contract_size", 100000.0), f"[instruments.{name}] contract_size"
            ),
            value_per_point=_as_float(
                values.get("value_per_point", 1.0), f"[instruments.{name}] value_per_point"
            ),
            min_volume=_as_float(values.get("min_volume", 0.01), f"[instruments.{name}] min_volume"),
            volume_step=_as_float(
                values.get("volume_step", 0.01), f"[instruments.{name}] volume_step"
            ),
            digits=_as_int(values.get("digits", 5), f"[instruments.{name}] digits"),
            atr=_as_float(values.get("atr", 0.002), f"[instruments.{name}] atr"),
            entry_price=(
                _as_float(values["entry_price"], f"[instruments.{name}] entry_price")
                if "entry_price" in values
                else None
            ),
        )
        if profile.tick_size <= 0 or profile.contract_size <= 0 or profile.value_per_point <= 0:
            raise ConfigError(
                f"[instruments.{name}] tick_size, contract_size and value_per_point must be > 0"
            )
        if profile.min_volume <= 0 or profile.volume_step <= 0:
            raise ConfigError(f"[instruments.{name}] min_volume and volume_step must be > 0")
        if profile.atr <= 0:
            raise ConfigError(f"[instruments.{name}] atr must be > 0")
        instruments[name] = profile
    return instruments


def config_from_dict(data: Dict[str, Any], *, source_path: Optional[str] = None) -> AppConfig:
    """Build an :class:`AppConfig` from a decoded TOML mapping."""
    general_raw = _section(data, "general")
    general = GeneralConfig(
        symbol=str(general_raw.get("symbol", "EURUSD")),
        timeframe=str(general_raw.get("timeframe", "H1")),
        log_dir=str(general_raw.get("log_dir", "logs")),
        context=str(general_raw.get("context", "")),
        asof=str(general_raw.get("asof", "")),
    )
    if general.timeframe.upper() not in TIMEFRAME_MINUTES:
        raise ConfigError(
            f"[general] timeframe {general.timeframe!r} is not supported "
            f"(known: {', '.join(TIMEFRAME_MINUTES)})"
        )

    llm_settings = _build_llm_settings(_section(data, "llm"))
    if len(llm_settings) < 2:
        raise ConfigError("[llm] must configure at least two models for cross validation")

    risk = _build_risk_config(_section(data, "risk"))

    cross_raw = _section(data, "cross")
    cross = CrossConfig(
        require_agreement=bool(cross_raw.get("require_agreement", True)),
        max_sl_deviation_pct=_as_float(
            cross_raw.get("max_sl_deviation_pct", 0.30), "[cross] max_sl_deviation_pct"
        ),
        max_rationale_similarity=_as_float(
            cross_raw.get("max_rationale_similarity", 0.90), "[cross] max_rationale_similarity"
        ),
        adversarial_review=bool(cross_raw.get("adversarial_review", False)),
        reviewer=cross_raw.get("reviewer"),
    )
    if cross.adversarial_review:
        if not cross.reviewer:
            raise ConfigError("[cross] reviewer must be set when adversarial_review is enabled")
        if cross.reviewer not in llm_settings:
            raise ConfigError(f"[cross] reviewer {cross.reviewer!r} is not a configured model")

    execution = _build_execution_config(_section(data, "execution"))

    account_raw = _section(data, "account")
    account = AccountConfig(
        equity=_as_float(account_raw.get("equity", 10000.0), "[account] equity"),
        open_positions=_as_int(account_raw.get("open_positions", 0), "[account] open_positions"),
        open_risk_pct=_as_float(account_raw.get("open_risk_pct", 0.0), "[account] open_risk_pct"),
        open_correlation_groups=[
            str(g) for g in account_raw.get("open_correlation_groups", [])
        ],
        daily_loss_pct=_as_float(account_raw.get("daily_loss_pct", 0.0), "[account] daily_loss_pct"),
        weekly_loss_pct=_as_float(
            account_raw.get("weekly_loss_pct", 0.0), "[account] weekly_loss_pct"
        ),
        monthly_drawdown_pct=_as_float(
            account_raw.get("monthly_drawdown_pct", 0.0), "[account] monthly_drawdown_pct"
        ),
    )

    pricing_raw = _section(data, "pricing")
    series_raw = pricing_raw.get("price_series", {}) or {}
    if not isinstance(series_raw, dict):
        raise ConfigError("[pricing] price_series must be a table of symbol -> [prices]")
    pricing = PricingConfig(
        price_series={
            str(symbol): [_as_float(price, f"[pricing] price_series.{symbol}") for price in prices]
            for symbol, prices in series_raw.items()
        }
    )

    breaker_raw = _section(data, "breaker")
    breaker = BreakerConfig(
        enabled=bool(breaker_raw.get("enabled", True)),
        state_file=str(breaker_raw.get("state_file", "logs/breaker_state.json")),
    )

    gate_raw = _section(data, "demo_gate")
    demo_gate = DemoGateConfig(
        enabled=bool(gate_raw.get("enabled", True)),
        skip_allowed=bool(gate_raw.get("skip_allowed", False)),
        allow_unseasoned=bool(gate_raw.get("allow_unseasoned", False)),
        min_signals=_as_int(gate_raw.get("min_signals", 50), "[demo_gate] min_signals"),
        min_weeks=_as_int(gate_raw.get("min_weeks", 4), "[demo_gate] min_weeks"),
        require_positive=bool(gate_raw.get("require_positive", True)),
        stats_dir=str(gate_raw.get("stats_dir", "logs/quant_cross")),
    )

    instruments = _build_instruments(_section(data, "instruments"))
    if not instruments:
        raise ConfigError("[instruments] must define at least one engine side instrument profile")

    return AppConfig(
        general=general,
        llm=llm_settings,
        risk=risk,
        cross=cross,
        execution=execution,
        account=account,
        pricing=pricing,
        breaker=breaker,
        demo_gate=demo_gate,
        instruments=instruments,
        source_path=source_path,
    )


def load_config(path: str | Path) -> AppConfig:
    """Load and validate the TOML configuration at ``path``."""
    config_path = Path(path)
    if not config_path.exists():
        raise ConfigError(f"config file not found: {config_path}")
    try:
        with config_path.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {config_path}: {exc}") from exc
    return config_from_dict(data, source_path=str(config_path))
