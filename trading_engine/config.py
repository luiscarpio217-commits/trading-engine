"""Configuration: dataclass defaults, YAML overrides, env-var credentials."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import time
from pathlib import Path
from typing import Any, Optional

import yaml


@dataclass
class EngineSettings:
    tickers: list[str] = field(default_factory=lambda: ["SPY", "QQQ", "AAPL", "TSLA", "NVDA"])
    scan_interval_seconds: int = 60
    manage_interval_seconds: int = 10
    db_path: str = "data/trading.db"
    csv_dir: str = "data"
    log_level: str = "INFO"
    # Where open positions and the paper account are saved after every manage
    # cycle and restored on startup, so multi-day holds survive a restart.
    # Empty = off (paper account resets to starting_cash on every start).
    state_path: str = ""


@dataclass
class DataSettings:
    # yfinance | alpaca. alpaca uses ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY
    # (free paper keys work) and falls back to yfinance per call on errors,
    # stale IEX data, or when the keys are missing. See data/alpaca_data.py.
    provider: str = "yfinance"
    alpaca_intraday_feed: str = "iex"
    alpaca_daily_feed: str = "sip"
    alpaca_quote_feed: str = "iex"
    alpaca_sip_delayed: bool = True      # free plan: no SIP data from the last 15 minutes
    alpaca_max_calls_per_minute: int = 180
    intraday_interval: str = "5m"
    intraday_lookback_days: int = 5
    daily_lookback_days: int = 120
    options_provider: str = "yfinance"        # yfinance | tradier
    max_chain_expiries: int = 3
    quote_cache_seconds: int = 10
    intraday_cache_seconds: int = 30
    daily_cache_seconds: int = 3600
    chain_cache_seconds: int = 300


@dataclass
class FilterSettings:
    market_hours_only: bool = True
    timezone: str = "America/New_York"
    session_start: str = "09:30"
    session_end: str = "16:00"
    eod_flatten: bool = True
    eod_flatten_time: str = "15:55"
    min_avg_daily_volume: float = 1_000_000
    earnings_blackout_days: int = 2

    def start_time(self) -> time:
        return _parse_hhmm(self.session_start)

    def end_time(self) -> time:
        return _parse_hhmm(self.session_end)

    def flatten_time(self) -> time:
        return _parse_hhmm(self.eod_flatten_time)


@dataclass
class TrailingSettings:
    """Trailing premium lock: arm after a gain, close on a retrace off the peak.

    Enabled only when BOTH values are set. Percentages are of entry premium
    (arm) and of the peak mark (giveback): arm_pct=50, giveback_pct=30 means
    "once the position is up 50%, close if the mark drops 30% from its high".
    """

    arm_pct: Optional[float] = None
    giveback_pct: Optional[float] = None

    @property
    def enabled(self) -> bool:
        return self.arm_pct is not None and self.giveback_pct is not None


@dataclass
class ProfitProtectionSettings:
    """Premium-based profit exits for option positions. Both off by default.

    take_profit_pct: close when the mark reaches entry premium * (1 + pct/100).
    trailing: see TrailingSettings. If both are configured, whichever
    condition triggers first closes the position ("take_profit" vs
    "trailing_lock" exit reasons in the journal).
    """

    take_profit_pct: Optional[float] = None
    trailing: TrailingSettings = field(default_factory=TrailingSettings)


@dataclass
class MomentumSettings:
    enabled: bool = True
    breakout_lookback: int = 20
    volume_multiple: float = 1.5
    rsi_min: float = 50.0
    rsi_max: float = 80.0
    atr_stop_multiple: float = 1.5
    reward_risk: float = 2.0
    allow_short: bool = True
    cooldown_minutes: int = 30
    min_dte: int = 1
    target_delta: float = 0.40
    profit_protection: ProfitProtectionSettings = field(default_factory=ProfitProtectionSettings)


@dataclass
class OptionsFlowSettings:
    enabled: bool = True
    max_dte: int = 14
    min_volume: int = 500
    min_premium: float = 0.10        # ignore sub-dime lottery tickets in the scan
    volume_oi_ratio: float = 2.0
    iv_multiple: float = 1.25
    moneyness_pct: float = 0.10
    dominance_ratio: float = 1.5
    stop_pct: float = 0.01
    reward_risk: float = 2.0
    cooldown_minutes: int = 60
    profit_protection: ProfitProtectionSettings = field(default_factory=ProfitProtectionSettings)


@dataclass
class StrategySettings:
    momentum_breakout: MomentumSettings = field(default_factory=MomentumSettings)
    options_flow: OptionsFlowSettings = field(default_factory=OptionsFlowSettings)


@dataclass
class RiskSettings:
    max_risk_per_trade_pct: float = 0.01       # fraction of equity risked per trade
    max_daily_loss_pct: float = 0.03           # daily loss auto-shutoff threshold
    sizing_method: str = "fixed_fractional"    # fixed_fractional | kelly
    kelly_multiplier: float = 0.5              # half-Kelly by default
    kelly_cap: float = 0.25                    # never risk more than this Kelly fraction
    kelly_min_trades: int = 20                 # history needed before Kelly kicks in
    max_open_positions: int = 5
    max_position_notional_pct: float = 0.20    # cap on position notional vs equity
    premium_stop_pct: float = 0.50             # option premium stop (fraction of entry premium)
    min_option_premium: float = 0.10           # never trade contracts cheaper than this
    max_option_contracts: int = 25             # hard cap on contracts per trade
    flatten_on_shutoff: bool = True


@dataclass
class PaperSettings:
    starting_cash: float = 100_000.0
    slippage_bps: float = 5.0


@dataclass
class AlpacaSettings:
    paper: bool = True
    key_id_env: str = "ALPACA_API_KEY_ID"
    secret_env: str = "ALPACA_API_SECRET_KEY"

    @property
    def key_id(self) -> str:
        return os.environ.get(self.key_id_env, "")

    @property
    def secret(self) -> str:
        return os.environ.get(self.secret_env, "")

    @property
    def base_url(self) -> str:
        return ("https://paper-api.alpaca.markets" if self.paper
                else "https://api.alpaca.markets")


@dataclass
class TradierSettings:
    sandbox: bool = True
    token_env: str = "TRADIER_ACCESS_TOKEN"
    account_env: str = "TRADIER_ACCOUNT_ID"

    @property
    def token(self) -> str:
        return os.environ.get(self.token_env, "")

    @property
    def account_id(self) -> str:
        return os.environ.get(self.account_env, "")

    @property
    def base_url(self) -> str:
        return ("https://sandbox.tradier.com/v1" if self.sandbox
                else "https://api.tradier.com/v1")


@dataclass
class ExecutionSettings:
    broker: str = "paper"                      # paper | alpaca | tradier
    trade_options: bool = True                 # express signals as option orders when possible
    order_type: str = "market"                 # market | limit
    limit_offset_bps: float = 10.0             # limit price offset from signal entry
    paper: PaperSettings = field(default_factory=PaperSettings)
    alpaca: AlpacaSettings = field(default_factory=AlpacaSettings)
    tradier: TradierSettings = field(default_factory=TradierSettings)


@dataclass
class WebSettings:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8000


@dataclass
class Edge2Settings:
    """EDGE2 gap/catalyst scanner as a discovery layer (paper trades only).

    When enabled, one scanner loop runs on the engine scheduler
    (single worker): scan_universe() every scan_interval_seconds, EDGE2
    outcome snapshots every outcome_update_seconds — the same cadence the
    original EDGE2 main.py thread used. Tables live in the engine's own
    SQLite DB. First flag of the day per ticker opens a paper trade tagged
    source='edge2'.
    """

    enabled: bool = False
    scan_interval_seconds: int = 60
    outcome_update_seconds: int = 300


@dataclass
class CopilotSettings:
    """Co-pilot mode: APEX paper trades every signal and texts Louis on Telegram.

    Louis places the real trades himself. For each APEX signal the engine
    opens a paper "shadow" position and sends a BUY alert (buy-up-to price,
    stop, target, share count for account_size_usd) with I'm in / Skip
    buttons. When the shadow position exits (stop, target, trailing stop,
    time stop) it sends a SELL alert. Also: a morning list before the open,
    a sell-by-the-close reminder on a position's last day, and "raise your
    stop" messages when the trailing stop moves up.

    Credentials come from the environment (never this file):
        TELEGRAM_BOT_TOKEN  from BotFather
        TELEGRAM_CHAT_ID    find it with: python -m trading_engine telegram-setup
    Missing credentials = alerts are logged but not sent.
    """

    enabled: bool = False
    token_env: str = "TELEGRAM_BOT_TOKEN"
    chat_id_env: str = "TELEGRAM_CHAT_ID"
    account_size_usd: float = 1_000.0     # Louis's real account, for share counts
    risk_per_trade_pct: float = 0.01      # lose at most 1% of the account if the stop hits
    max_position_pct: float = 0.25        # and never put more than 25% in one stock
    morning_list_time: str = "09:00"      # ET, weekdays
    morning_list_max: int = 10
    close_reminder_minutes: int = 15      # before eod_flatten_time on a position's last day
    trail_alert_min_move_pct: float = 1.0 # only text a new stop if it rose >= 1%
    poll_seconds: int = 5                 # how often to check for button taps
    state_path: str = "data/copilot.json"

    @property
    def token(self) -> str:
        return os.environ.get(self.token_env, "").strip()

    @property
    def chat_id(self) -> str:
        return os.environ.get(self.chat_id_env, "").strip()

    def morning_time(self) -> time:
        return _parse_hhmm(self.morning_list_time)


@dataclass
class ApexSettings:
    """APEX insider-buy watchlist -> short-term equity paper trades.

    APEX (separate repo) rewrites `watchlist_path` with stocks that had a
    recent high-scoring insider buy. When enabled, every scan checks those
    stocks with the insider_breakout strategy: buy when the price trades above
    the prior day's high (not more than max_chase_pct above it), the stock is
    within near_high_pct of its 52-week high, and it trades at least
    min_avg_dollar_volume a day. Positions are held up to max_hold_days
    trading sessions with a fixed % stop and target - the same rules
    scripts/backtest.py in APEX tests. Paper only, like EDGE2.
    """

    enabled: bool = False
    watchlist_path: str = "/opt/apex/data/watchlist.json"
    min_score: float = 50.0
    max_symbols: int = 30
    stale_after_minutes: int = 180      # warn when APEX stops updating the file
    max_hold_days: int = 5
    stop_pct: float = 0.06
    target_pct: float = 0.12
    max_chase_pct: float = 0.03
    near_high_pct: Optional[float] = 0.10   # None turns the 52-week-high check off
    high_lookback_days: int = 252
    min_daily_bars: int = 60
    min_price: float = 1.0
    max_price: float = 50.0
    min_avg_dollar_volume: float = 200_000.0
    # Skip stocks that trade more than this per day (20-day average), to stay
    # in the small names where APEX's backtest did best. None = no cap.
    max_avg_dollar_volume: Optional[float] = None
    cooldown_minutes: int = 390         # one attempt per stock per day
    # New entries only inside this ET window. A same-day trade that starts at
    # 3:50 has no room to work, so the default stops new entries at 3:30.
    entry_window_start: str = "09:30"
    entry_window_end: str = "15:30"
    # Trailing stop on the stock price (percent units, like profit_protection):
    # once a position is up trail_arm_pct, exit if it falls trail_giveback_pct
    # from its highest price. Both None = off. The backtest can test it with
    # --trail ARM,GIVEBACK before you turn it on here.
    trail_arm_pct: Optional[float] = None
    trail_giveback_pct: Optional[float] = None
    # Never-trade list (same idea as APEX's RESTRICTED_TICKERS): skipped even
    # if they show up in the watchlist file.
    restricted_tickers: list[str] = field(default_factory=list)
    copilot: CopilotSettings = field(default_factory=CopilotSettings)

    def window_start(self) -> time:
        return _parse_hhmm(self.entry_window_start)

    def window_end(self) -> time:
        return _parse_hhmm(self.entry_window_end)

    def restricted_set(self) -> set[str]:
        return {str(t).strip().upper() for t in (self.restricted_tickers or []) if str(t).strip()}

    def profit_protection(self) -> ProfitProtectionSettings:
        """The trailing stop expressed in the engine's profit-protection settings."""
        return ProfitProtectionSettings(trailing=TrailingSettings(
            arm_pct=self.trail_arm_pct, giveback_pct=self.trail_giveback_pct))


@dataclass
class Config:
    engine: EngineSettings = field(default_factory=EngineSettings)
    data: DataSettings = field(default_factory=DataSettings)
    filters: FilterSettings = field(default_factory=FilterSettings)
    strategies: StrategySettings = field(default_factory=StrategySettings)
    risk: RiskSettings = field(default_factory=RiskSettings)
    execution: ExecutionSettings = field(default_factory=ExecutionSettings)
    web: WebSettings = field(default_factory=WebSettings)
    edge2: Edge2Settings = field(default_factory=Edge2Settings)
    apex: ApexSettings = field(default_factory=ApexSettings)

    @classmethod
    def load(cls, path: Optional[str | Path] = None) -> "Config":
        """Build config from defaults, overridden by a YAML file if given."""
        cfg = cls()
        if path is None:
            return cfg
        raw = yaml.safe_load(Path(path).read_text()) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"Config file {path} must contain a mapping")
        _apply_overrides(cfg, raw)
        return cfg


def _parse_hhmm(value: str) -> time:
    hh, mm = value.strip().split(":")
    return time(int(hh), int(mm))


def _apply_overrides(obj: Any, overrides: dict) -> None:
    """Recursively apply a dict of overrides onto nested dataclasses."""
    valid = {f.name: f for f in fields(obj)}
    for key, value in overrides.items():
        if key not in valid:
            continue  # ignore unknown keys so configs stay forward-compatible
        current = getattr(obj, key)
        if is_dataclass(current) and isinstance(value, dict):
            _apply_overrides(current, value)
        else:
            setattr(obj, key, value)
