"""Daily, long-only ETF strategy tournament for historical research only."""

from __future__ import annotations

import csv
import json
import math
import statistics
import tempfile
import zipfile
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from research.strategy_registry import registry_snapshot, validate_experiment_declaration
from research.universes import resolve_universe, universe_metadata
from research.walk_forward import build_walk_forward_folds
from research.market_conditions import (
    LITERATURE_CROSS_ASSET_SYMBOLS,
    LITERATURE_LONG_WINDOW,
    causal_market_conditions,
    condition_scorecards,
    literature_momentum_state,
    literature_panic_rebound_hazard,
)
from research.market_state_episodes import STATE_DEFINITION, market_state_scorecards
from research.market_state_validation import (
    hierarchical_state_validation_outputs, state_validation_outputs,
)
from research.state_actionability import build_state_actionability_diagnostics
from research.downside_event_actionability import build_downside_event_diagnostics
from research.event_diagnostics import build_event_diagnostics
from research.breakout_opportunity_diagnostics import build_breakout_opportunity_diagnostics
from research.role_aware_evidence import build_role_aware_evidence
from research.isolated_strategy_diagnostics import (
    CONFIRMATION_WINDOWS,
    build_baseline_confirmation_sensitivity, build_baseline_era_recurrence,
    build_baseline_state_leaderboard, build_generation_candidate_map,
    build_defensive_baseline_comparisons, build_defensive_distinctness,
    build_locked_tactical_validation, iter_state_transition_timing,
    build_tactical_horizon_comparisons,
)
from research.daily_strategy_interface import DailyStrategyRegistry, DailyStrategySpec
from research.tier1_research_integrity import (
    ENGINE as GUARDED_ENGINE, audit_price_basis, cash_rebalance,
    validate_guarded_job,
)
from research.turning_point_cycles import (
    TURNING_POINT_CYCLE_DEFINITION,
    causal_turning_point_labels,
    turning_point_cycle_scorecards,
)


ARTIFACT_PROFILES = {
    "full": None,
    "forward_ledger": frozenset({
        "tier1_daily.csv",
        "tier1_manifest.json",
        "tier1_summary.json",
    }),
    "turning_point_forward": frozenset({
        "tier1_daily.csv",
        "tier1_manifest.json",
        "tier1_market_state_definition.json",
        "tier1_summary.json",
        "tier1_market_state_labels.csv",
        "tier1_turning_point_cycle_labels.csv",
    }),
}


UTC = timezone.utc
SECTOR_ETFS = ("XLC", "XLY", "XLP", "XLE", "XLF", "XLV", "XLI", "XLB", "XLRE", "XLK", "XLU")
LEGACY_STRATEGIES = (
    "SPY_BUY_HOLD", "VOL_MANAGED_SPY", "ETF_DUAL_MOMENTUM",
    "SECTOR_ETF_ROTATION",
)
ALLOCATION_BENCHMARK_SYMBOLS = (
    "QQQ", "IWM", "BIL", "SHY", "IEF", "TLT", "TIP", "GLD", "DBC",
    "VNQ", "EFA", "EEM", "XLC", "XLY", "XLP", "XLE", "XLF", "XLV",
    "XLI", "XLB", "XLRE", "XLK", "XLU", "MTUM", "QUAL", "VLUE",
    "USMV", "IWF", "IWD", "VIG", "SPLV",
)
ALLOCATION_BENCHMARK_STRATEGIES = tuple(
    f"{symbol}_BUY_HOLD" for symbol in ALLOCATION_BENCHMARK_SYMBOLS
)
STRATEGIES = LEGACY_STRATEGIES + (
    "GLOBAL_EQUITY_STATIC", "VALUE_QUALITY_STATIC", "MULTIFACTOR_STATIC",
    "LOW_VOLATILITY_EQUITY", "STATIC_INFLATION_AWARE",
    "CROSS_ASSET_DUAL_MOMENTUM",
    "DIVERSIFIED_TREND", "REGIME_BALANCED",
    "SECTOR_ROTATION_CONCENTRATED", "SECTOR_ROTATION_INV_VOL",
    "REGIME_ROUTED_SECTOR",
    "FACTOR_ETF_MOMENTUM", "INDUSTRY_ETF_MOMENTUM",
    "STATIC_MULTI_SLEEVE", "REGIME_MULTI_SLEEVE",
    "STATIC_60_30_10", "INVERSE_VOLATILITY_BALANCED",
    "SECTOR_SHORT_TERM_REVERSAL",
    "SECTOR_PRICE_BREAKOUT_20D", "MARKET_DIP_REBOUND_1D",
    "VOLATILITY_CONTRACTION_BREAKOUT",
    "DONCHIAN_TREND_BREAKOUT",
    "SECTOR_MOMENTUM_ACCELERATION",
    "BREADTH_THRUST_RECOVERY",
    "OVERSOLD_TREND_REBOUND",
    "BREADTH_DETERIORATION_DEFENSIVE",
    "EQUITY_TREND_DEFENSIVE",
    "DRAWDOWN_BRAKE",
    "VOLATILITY_SHOCK_DEFENSIVE",
    "TREND_PULLBACK_REBOUND",
    "FAILED_BREAKDOWN_RECOVERY",
    "DEFENSIVE_ASSET_BREAKOUT",
    "CROSS_ASSET_RELATIVE_MOMENTUM_DEFENSIVE",
    "LITERATURE_UP_LOW_VOL_RELATIVE_MOMENTUM",
    "LITERATURE_PANIC_REBOUND_GUARDED_MOMENTUM",
    "LITERATURE_12M_LONG_FLAT_TREND",
    "TREND_VOLATILITY_SCALED_EQUITY",
    "DEFENSIVE_TREND_PERSISTENCE",
    "BREADTH_DIVERGENCE_DEFENSIVE",
    "RELATIVE_STRENGTH_BREAKOUT",
    "CONFIRMED_CRASH_RECOVERY",
    "VOLUME_EXPANSION_BREAKOUT",
    "VOLATILITY_ADJUSTED_ACCELERATION_BREAKOUT",
    "OVERNIGHT_GAP_CONTINUATION",
    "CROSS_SECTIONAL_ABNORMAL_RETURN_BREAKOUT",
    "SECTOR_PARTICIPATION_BREAKOUT",
    "MARKET_CONFIRMED_SECTOR_BREAKOUT",
    "QQQ_BULL_TREND_LEADERSHIP",
    "QQQ_BULL_DECELERATION_EXPLORATORY",
    "BIL_RAW_BEAR_DETERIORATION",
    "BIL_THREE_DAY_BEAR_DETERIORATION",
    "BIL_RAW_TRANSITION_OR_BEAR_DETERIORATION",
    "TURNING_POINT_SLOW_EQUITY",
    "TURNING_POINT_FAST_EQUITY",
    "TURNING_POINT_MEDIUM_EQUITY",
    "TURNING_POINT_MEDIUM_ADAPTIVE_DEFENSE",
) + ALLOCATION_BENCHMARK_STRATEGIES
CROSS_ASSET_RISK = ("SPY", "QQQ", "IWM", "TLT", "IEF", "GLD", "DBC", "EFA", "EEM", "VNQ")
FACTOR_ETFS = ("MTUM", "QUAL", "VLUE", "USMV", "IWF", "IWD")
INDUSTRY_ETFS = ("XBI", "XRT", "XHB", "XME", "XOP", "KRE", "SMH", "IYT")
DEFENSIVE_ETFS = ("BIL", "IEF", "GLD")
BALANCED_ASSETS = ("SPY", "IEF", "GLD")
STRATEGY_REBALANCE_FREQUENCIES = {
    "GLOBAL_EQUITY_STATIC": "annual",
    "VALUE_QUALITY_STATIC": "quarterly",
    "MULTIFACTOR_STATIC": "quarterly",
    "LOW_VOLATILITY_EQUITY": "quarterly",
    "STATIC_INFLATION_AWARE": "quarterly",
    "SECTOR_SHORT_TERM_REVERSAL": "weekly",
    "SECTOR_PRICE_BREAKOUT_20D": "daily",
    "MARKET_DIP_REBOUND_1D": "daily",
    "VOLATILITY_CONTRACTION_BREAKOUT": "daily",
    "DONCHIAN_TREND_BREAKOUT": "daily",
    "SECTOR_MOMENTUM_ACCELERATION": "weekly",
    "BREADTH_THRUST_RECOVERY": "daily",
    "OVERSOLD_TREND_REBOUND": "daily",
    "BREADTH_DETERIORATION_DEFENSIVE": "daily",
    "EQUITY_TREND_DEFENSIVE": "weekly",
    "DRAWDOWN_BRAKE": "daily",
    "VOLATILITY_SHOCK_DEFENSIVE": "daily",
    "TREND_PULLBACK_REBOUND": "daily",
    "FAILED_BREAKDOWN_RECOVERY": "daily",
    "DEFENSIVE_ASSET_BREAKOUT": "daily",
    "CROSS_ASSET_RELATIVE_MOMENTUM_DEFENSIVE": "monthly",
    "LITERATURE_UP_LOW_VOL_RELATIVE_MOMENTUM": "monthly",
    "LITERATURE_PANIC_REBOUND_GUARDED_MOMENTUM": "monthly",
    "LITERATURE_12M_LONG_FLAT_TREND": "monthly",
    "TREND_VOLATILITY_SCALED_EQUITY": "weekly",
    "DEFENSIVE_TREND_PERSISTENCE": "weekly",
    "BREADTH_DIVERGENCE_DEFENSIVE": "weekly",
    "RELATIVE_STRENGTH_BREAKOUT": "daily",
    "CONFIRMED_CRASH_RECOVERY": "daily",
    "VOLUME_EXPANSION_BREAKOUT": "daily",
    "VOLATILITY_ADJUSTED_ACCELERATION_BREAKOUT": "daily",
    "OVERNIGHT_GAP_CONTINUATION": "daily",
    "CROSS_SECTIONAL_ABNORMAL_RETURN_BREAKOUT": "daily",
    "SECTOR_PARTICIPATION_BREAKOUT": "daily",
    "MARKET_CONFIRMED_SECTOR_BREAKOUT": "daily",
    "QQQ_BULL_TREND_LEADERSHIP": "daily",
    "QQQ_BULL_DECELERATION_EXPLORATORY": "daily",
    "BIL_RAW_BEAR_DETERIORATION": "daily",
    "BIL_THREE_DAY_BEAR_DETERIORATION": "daily",
    "BIL_RAW_TRANSITION_OR_BEAR_DETERIORATION": "daily",
    "TURNING_POINT_SLOW_EQUITY": "monthly",
    "TURNING_POINT_FAST_EQUITY": "monthly",
    "TURNING_POINT_MEDIUM_EQUITY": "monthly",
    "TURNING_POINT_MEDIUM_ADAPTIVE_DEFENSE": "monthly",
}


class MarketHistories(dict):
    """Close histories with causal OHLCV observations for newer concepts."""

    def __init__(self, symbols):
        super().__init__((symbol, []) for symbol in symbols)
        self.market_bars = {symbol: [] for symbol in symbols}


@dataclass(frozen=True)
class Tier1Config:
    initial_cash: float = 100000.0
    universe_name: str = "ETF_TIER1_RESEARCH"
    market_state_universe_name: str | None = None
    benchmark_symbol: str = "SPY"
    cash_proxy_symbol: str = "SHY"
    rebalance_frequency: str = "monthly"
    volatility_lookback_days: int = 60
    volatility_target_annualized: float = 0.12
    regime_high_volatility_annualized: float = 0.18
    trend_lookback_days: int = 200
    momentum_lookbacks_days: tuple[int, ...] = (21, 63, 126, 252)
    sector_holdings: int = 3
    cross_asset_holdings: int = 3
    factor_holdings: int = 2
    industry_holdings: int = 3
    no_trade_band: float = 0.02
    cost_ladder_bps: tuple[float, ...] = (1.0, 5.0, 10.0, 20.0)
    primary_cost_bps: float = 10.0
    discovery_end_date: str | None = None
    holdout_start_date: str | None = None
    strategy_names: tuple[str, ...] = LEGACY_STRATEGIES
    required_common_start_date: str | None = None
    minimum_common_coverage_pct: float = 99.0
    minimum_scored_sessions: int = 1
    rolling_window_sessions: int = 756
    walk_forward_train_sessions: int = 504
    walk_forward_test_sessions: int = 252
    walk_forward_step_sessions: int = 252
    hierarchical_state_validation: bool = False
    diagnostic_profile: str = "full"

    def __post_init__(self):
        if self.rebalance_frequency not in {"weekly", "monthly"}:
            raise ValueError("rebalance_frequency must be weekly or monthly")
        if (self.initial_cash <= 0 or self.sector_holdings < 1 or
                self.cross_asset_holdings < 1 or self.factor_holdings < 1 or
                self.industry_holdings < 1):
            raise ValueError("initial_cash and holding counts must be positive")
        if not self.momentum_lookbacks_days or min(self.momentum_lookbacks_days) < 2:
            raise ValueError("momentum lookbacks must contain positive multi-day windows")
        if self.regime_high_volatility_annualized <= 0:
            raise ValueError("regime high-volatility threshold must be positive")
        resolve_universe(self.universe_name)
        if self.market_state_universe_name:
            resolve_universe(self.market_state_universe_name)
        if bool(self.discovery_end_date) != bool(self.holdout_start_date):
            raise ValueError("discovery_end_date and holdout_start_date must be set together")
        if self.discovery_end_date and self.discovery_end_date >= self.holdout_start_date:
            raise ValueError("discovery_end_date must precede holdout_start_date")
        if not self.strategy_names:
            raise ValueError("strategy_names must not be empty")
        unknown_strategies = set(self.strategy_names) - set(STRATEGIES)
        if unknown_strategies:
            raise ValueError(f"unknown Tier 1 strategies: {sorted(unknown_strategies)}")
        if len(set(self.strategy_names)) != len(self.strategy_names):
            raise ValueError("strategy_names must not contain duplicates")
        if self.diagnostic_profile not in {"full", "baseline_core"}:
            raise ValueError("diagnostic_profile must be full or baseline_core")
        if not 0 < self.minimum_common_coverage_pct <= 100:
            raise ValueError("minimum_common_coverage_pct must be above zero and at most 100")
        for name in ("minimum_scored_sessions", "rolling_window_sessions",
                     "walk_forward_train_sessions", "walk_forward_test_sessions",
                     "walk_forward_step_sessions"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be positive")


def config_from_job(job: dict) -> Tier1Config:
    supplied = dict(job.get("tier1_config") or {})
    allowed = set(Tier1Config.__dataclass_fields__)
    unknown = set(supplied) - allowed
    if unknown:
        raise ValueError(f"unknown tier1_config fields: {sorted(unknown)}")
    for key in ("momentum_lookbacks_days", "cost_ladder_bps", "strategy_names"):
        if key in supplied:
            supplied[key] = tuple(supplied[key])
    return Tier1Config(**supplied)


def _timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("bar timestamps must include a timezone")
    return parsed.astimezone(UTC)


def load_daily_bars(path: str | Path, symbols: set[str], *,
                    daily_only: bool = False) -> tuple[list[str], dict[str, dict[str, dict[str, float]]]]:
    """Load daily bars or aggregate intraday bars into one OHLC row per UTC date."""
    aggregated: dict[tuple[str, str], dict[str, float]] = {}
    with Path(path).open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        required = {"timestamp", "symbol", "open", "high", "low", "close"}
        if not required.issubset(reader.fieldnames or ()):
            raise ValueError(f"bar CSV missing columns: {sorted(required - set(reader.fieldnames or ())) }")
        for row in reader:
            symbol = str(row["symbol"]).upper()
            if symbol not in symbols:
                continue
            ts = _timestamp(row["timestamp"]); day = ts.date().isoformat(); key = (day, symbol)
            values = {name: float(row[name]) for name in ("open", "high", "low", "close")}
            current = aggregated.get(key)
            if current is None:
                aggregated[key] = {**values, "first_ts": ts.timestamp(), "last_ts": ts.timestamp()}
            else:
                if daily_only:
                    raise ValueError(f"guarded historical data requires one daily bar: {symbol} {day}")
                current["high"] = max(current["high"], values["high"])
                current["low"] = min(current["low"], values["low"])
                if ts.timestamp() < current["first_ts"]:
                    current["open"] = values["open"]; current["first_ts"] = ts.timestamp()
                if ts.timestamp() > current["last_ts"]:
                    current["close"] = values["close"]; current["last_ts"] = ts.timestamp()
    data: dict[str, dict[str, dict[str, float]]] = defaultdict(dict)
    for (day, symbol), values in aggregated.items():
        data[day][symbol] = {key: values[key] for key in ("open", "high", "low", "close")}
    return sorted(data), dict(data)


def _validated_calendar(dates: list[str], bars: dict, symbols: tuple[str, ...],
                        config: Tier1Config) -> tuple[list[str], dict]:
    """Build a continuous common calendar and reject misleading coverage."""
    coverage = []
    for symbol in symbols:
        available = [day for day in dates if symbol in bars[day]]
        if not available:
            raise ValueError(f"historical dataset has no bars for {symbol}")
        coverage.append({"symbol": symbol, "first": available[0],
                         "last": available[-1], "rows": len(available)})
    common_start = max(row["first"] for row in coverage)
    common_end = min(row["last"] for row in coverage)
    if common_start > common_end:
        raise ValueError("historical symbols have no overlapping date range")
    if config.required_common_start_date and common_start > config.required_common_start_date:
        raise ValueError(
            "historical common coverage begins later than required: "
            f"{common_start} > {config.required_common_start_date}"
        )
    benchmark_dates = [
        day for day in dates if common_start <= day <= common_end
        and config.benchmark_symbol in bars[day]
    ]
    common_dates = [day for day in benchmark_dates if all(symbol in bars[day] for symbol in symbols)]
    common_pct = len(common_dates) / len(benchmark_dates) * 100 if benchmark_dates else 0.0
    if common_pct < config.minimum_common_coverage_pct:
        raise ValueError(
            "historical common-session coverage is below the configured minimum: "
            f"{common_pct:.4f}% < {config.minimum_common_coverage_pct:.4f}%"
        )
    warmup = max(
        max(config.momentum_lookbacks_days) + 1,
        config.trend_lookback_days,
        config.volatility_lookback_days + 1,
    )
    if "LITERATURE_UP_LOW_VOL_RELATIVE_MOMENTUM" in config.strategy_names:
        # Keep every Stage A cross-asset path on the same calendar and avoid
        # scoring the filter before its exact 36-month state exists.
        warmup = max(warmup, LITERATURE_LONG_WINDOW + 1)
    if len(common_dates) <= warmup:
        raise ValueError("insufficient common daily history after warm-up")
    scored_dates = common_dates[warmup:]
    if len(scored_dates) < config.minimum_scored_sessions:
        raise ValueError(
            f"only {len(scored_dates)} scored sessions remain after the {warmup}-session warm-up; "
            f"minimum is {config.minimum_scored_sessions}"
        )
    report = {
        "raw_start": dates[0], "raw_end": dates[-1],
        "common_start": common_start, "common_end": common_end,
        "common_session_count": len(common_dates),
        "benchmark_session_count": len(benchmark_dates),
        "common_coverage_pct": round(common_pct, 4),
        "warmup_sessions": warmup, "scored_start": scored_dates[0],
        "scored_end": scored_dates[-1], "scored_sessions": len(scored_dates),
        "symbols": coverage,
    }
    return common_dates, report


def _return(closes: list[float], days: int) -> float | None:
    return closes[-1] / closes[-days - 1] - 1.0 if len(closes) > days and closes[-days - 1] else None


def _trend_positive(closes: list[float], days: int) -> bool:
    return len(closes) > days and closes[-1] > statistics.fmean(closes[-days:])


def _rebalance_day(day: str, previous_day: str | None, frequency: str) -> bool:
    date = datetime.fromisoformat(day).date()
    if previous_day is None: return True
    if frequency == "daily": return True
    prior = datetime.fromisoformat(previous_day).date()
    if frequency == "weekly":
        return ((date.isocalendar().year, date.isocalendar().week) !=
                (prior.isocalendar().year, prior.isocalendar().week))
    if frequency == "monthly":
        return (date.year, date.month) != (prior.year, prior.month)
    if frequency == "quarterly":
        return (date.year, (date.month - 1) // 3) != (prior.year, (prior.month - 1) // 3)
    if frequency == "annual":
        return date.year != prior.year
    raise ValueError(f"unsupported rebalance frequency: {frequency}")


def _strategy_rebalance_frequency(name: str, config: Tier1Config) -> str:
    """Keep cadence part of each hypothesis without altering incumbents."""
    return _daily_strategy_registry().cadence(name, config.rebalance_frequency)


def _inverse_volatility_targets(roster: tuple[str, ...], histories: dict[str, list[float]],
                                lookback: int) -> dict[str, float]:
    inverse_volatility = {}
    for symbol in roster:
        closes = histories.get(symbol, [])
        returns = [
            closes[index] / closes[index - 1] - 1.0
            for index in range(max(1, len(closes) - lookback), len(closes))
            if closes[index - 1]
        ]
        if len(returns) < max(2, lookback // 2):
            continue
        volatility = statistics.stdev(returns)
        if volatility > 0:
            inverse_volatility[symbol] = 1.0 / volatility
    scale = sum(inverse_volatility.values())
    return ({symbol: value / scale for symbol, value in inverse_volatility.items()}
            if scale > 0 else {})


def _daily_volatility(closes: list[float], end: int, lookback: int = 20) -> float | None:
    if end < lookback or end > len(closes):
        return None
    values = closes[end - lookback:end]
    returns = [values[index] / values[index - 1] - 1 for index in range(1, len(values))
               if values[index - 1]]
    return statistics.stdev(returns) if len(returns) > 1 else None


def _return_correlation(first: list[float], second: list[float],
                        lookback: int = 60) -> float | None:
    if len(first) < lookback + 1 or len(second) < lookback + 1:
        return None
    first_returns = [
        first[index] / first[index - 1] - 1.0
        for index in range(len(first) - lookback, len(first))
    ]
    second_returns = [
        second[index] / second[index - 1] - 1.0
        for index in range(len(second) - lookback, len(second))
    ]
    first_vol = statistics.pstdev(first_returns)
    second_vol = statistics.pstdev(second_returns)
    if first_vol == 0.0 or second_vol == 0.0:
        return None
    first_mean = statistics.fmean(first_returns)
    second_mean = statistics.fmean(second_returns)
    covariance = statistics.fmean(
        (left - first_mean) * (right - second_mean)
        for left, right in zip(first_returns, second_returns)
    )
    return covariance / (first_vol * second_vol)


def _breadth(histories: dict[str, list[float]], offset: int = 0, lookback: int = 50) -> float | None:
    observations = []
    for symbol in SECTOR_ETFS:
        closes = histories.get(symbol, [])
        end = len(closes) - offset
        if end < lookback:
            continue
        observations.append(closes[end - 1] > statistics.fmean(closes[end - lookback:end]))
    return sum(observations) / len(observations) if observations else None


def _relative_momentum_defensive_targets(
    histories: dict[str, list[float]], config: Tier1Config,
) -> dict[str, float]:
    """Frozen incumbent target builder reused by Stage A wrappers."""
    def composite(symbol):
        values = [
            _return(histories.get(symbol, []), window)
            for window in (63, 126, 252)
        ]
        return statistics.fmean(values) if all(value is not None for value in values) else None

    defensive = [(composite(symbol), symbol) for symbol in DEFENSIVE_ETFS]
    defensive = [(score, symbol) for score, symbol in defensive if score is not None]
    defense_score, defense_symbol = max(defensive) if defensive else (0.0, config.cash_proxy_symbol)
    risk = [(composite(symbol), symbol) for symbol in CROSS_ASSET_RISK]
    risk = [
        (score, symbol) for score, symbol in risk
        if score is not None
        and score > max(0.0, defense_score)
        and _trend_positive(histories[symbol], config.trend_lookback_days)
    ]
    selected = [
        symbol for _, symbol in sorted(risk, reverse=True)[: config.cross_asset_holdings]
    ]
    return (
        {symbol: 1.0 / len(selected) for symbol in selected}
        if selected else {defense_symbol: 1.0}
    )


def _canonical_raw_trend_state(closes: list[float]) -> str | None:
    """Reproduce the frozen trend-state axis from close history only.

    The target is generated after the current close and filled at the next
    open, matching the state engine's use of information through t-1 for the
    session-t label.  This intentionally excludes volatility and breadth so
    each isolated strategy has a complete, auditable price-only rule.
    """
    if len(closes) <= 200 or len(closes) <= 63 or len(closes) <= 25:
        return None
    long_term = closes[-1] / statistics.fmean(closes[-200:]) - 1.0
    medium = _return(closes, 63)
    short = _return(closes, 20)
    prior_short = _return(closes[:-5], 20)
    if None in (medium, short, prior_short):
        return None
    acceleration = short - prior_short
    if long_term >= 0 and medium >= 0:
        return "BULL_ACCELERATING" if short >= 0 and acceleration >= 0 else "BULL_DECELERATING"
    if long_term < 0 and medium < 0:
        return "BEAR_DETERIORATING" if short < 0 and acceleration < 0 else "BEAR_RECOVERING"
    if short >= 0 and acceleration >= 0:
        return "TRANSITION_IMPROVING"
    if short < 0 and acceleration < 0:
        return "TRANSITION_DETERIORATING"
    return "TRANSITION_MIXED"


def _recent_raw_trend_states(closes: list[float], sessions: int) -> list[str | None]:
    return [
        _canonical_raw_trend_state(closes[: len(closes) - offset])
        for offset in range(sessions - 1, -1, -1)
    ]


def _legacy_targets(name: str, histories: dict[str, list[float]], config: Tier1Config) -> dict[str, float]:
    spy = histories.get(config.benchmark_symbol, [])
    if name == "SPY_BUY_HOLD": return {config.benchmark_symbol: 1.0}
    if name in {
        "QQQ_BULL_TREND_LEADERSHIP",
        "QQQ_BULL_DECELERATION_EXPLORATORY",
        "BIL_RAW_BEAR_DETERIORATION",
        "BIL_THREE_DAY_BEAR_DETERIORATION",
        "BIL_RAW_TRANSITION_OR_BEAR_DETERIORATION",
    }:
        state = _canonical_raw_trend_state(spy)
        default = {config.benchmark_symbol: 1.0}
        if name == "QQQ_BULL_TREND_LEADERSHIP":
            return {"QQQ": 1.0} if state in {
                "BULL_ACCELERATING", "BULL_DECELERATING"
            } else default
        if name == "QQQ_BULL_DECELERATION_EXPLORATORY":
            return {"QQQ": 1.0} if state == "BULL_DECELERATING" else default
        if name == "BIL_RAW_BEAR_DETERIORATION":
            return {"BIL": 1.0} if state == "BEAR_DETERIORATING" else default
        if name == "BIL_THREE_DAY_BEAR_DETERIORATION":
            states = _recent_raw_trend_states(spy, 3)
            return ({"BIL": 1.0}
                    if states == ["BEAR_DETERIORATING"] * 3 else default)
        return ({"BIL": 1.0}
                if state in {"TRANSITION_DETERIORATING", "BEAR_DETERIORATING"}
                else default)
    if name == "GLOBAL_EQUITY_STATIC":
        required = ("SPY", "EFA", "EEM")
        return ({"SPY": 0.60, "EFA": 0.30, "EEM": 0.10}
                if all(histories.get(symbol) for symbol in required)
                else {config.cash_proxy_symbol: 1.0})
    if name == "VALUE_QUALITY_STATIC":
        required = ("VLUE", "QUAL")
        return ({symbol: 0.50 for symbol in required}
                if all(histories.get(symbol) for symbol in required)
                else {config.cash_proxy_symbol: 1.0})
    if name == "MULTIFACTOR_STATIC":
        required = ("VLUE", "QUAL", "MTUM", "USMV")
        return ({symbol: 0.25 for symbol in required}
                if all(histories.get(symbol) for symbol in required)
                else {config.cash_proxy_symbol: 1.0})
    if name == "LOW_VOLATILITY_EQUITY":
        return ({"USMV": 1.0} if histories.get("USMV")
                else {config.cash_proxy_symbol: 1.0})
    if name in ALLOCATION_BENCHMARK_STRATEGIES:
        symbol = name.removesuffix("_BUY_HOLD")
        return ({symbol: 1.0} if histories.get(symbol)
                else {config.cash_proxy_symbol: 1.0})
    if name == "STATIC_INFLATION_AWARE":
        required = ("SPY", "IEF", "GLD", "DBC")
        return ({"SPY": 0.50, "IEF": 0.20, "GLD": 0.15, "DBC": 0.15}
                if all(histories.get(symbol) for symbol in required)
                else {config.cash_proxy_symbol: 1.0})
    if name == "STATIC_60_30_10":
        required = {symbol for symbol in BALANCED_ASSETS if histories.get(symbol)}
        return ({"SPY": 0.60, "IEF": 0.30, "GLD": 0.10}
                if required == set(BALANCED_ASSETS) else {config.cash_proxy_symbol: 1.0})
    if name == "INVERSE_VOLATILITY_BALANCED":
        targets = _inverse_volatility_targets(
            BALANCED_ASSETS, histories, config.volatility_lookback_days
        )
        return targets or {config.cash_proxy_symbol: 1.0}
    if name == "SECTOR_SHORT_TERM_REVERSAL":
        ranked = []
        for symbol in SECTOR_ETFS:
            short_return = _return(histories.get(symbol, []), 5)
            if short_return is not None:
                ranked.append((short_return, symbol))
        selected = [symbol for _, symbol in sorted(ranked)[:config.sector_holdings]]
        return ({symbol: 1.0 / len(selected) for symbol in selected}
                if selected else {config.cash_proxy_symbol: 1.0})
    if name == "SECTOR_PRICE_BREAKOUT_20D":
        breakouts = []
        for symbol in SECTOR_ETFS:
            closes = histories.get(symbol, [])
            if len(closes) < 21:
                continue
            prior_high = max(closes[-21:-1])
            if prior_high > 0 and closes[-1] > prior_high:
                breakouts.append((closes[-1] / prior_high - 1.0, symbol))
        if not breakouts:
            return {config.cash_proxy_symbol: 1.0}
        return {max(breakouts)[1]: 1.0}
    if name == "MARKET_DIP_REBOUND_1D":
        previous_return = _return(spy, 1)
        return ({config.benchmark_symbol: 1.0}
                if previous_return is not None and previous_return <= -0.02
                else {config.cash_proxy_symbol: 1.0})
    if name == "VOLATILITY_CONTRACTION_BREAKOUT":
        candidates = []
        for symbol in SECTOR_ETFS:
            closes = histories.get(symbol, [])
            if len(closes) < 273 or not _trend_positive(closes, 200):
                continue
            current_vol = _daily_volatility(closes, len(closes))
            # A fixed short/long realized-volatility ratio keeps the hypothesis
            # interpretable and avoids an expensive nested percentile scan.
            baseline_vol = _daily_volatility(closes, len(closes), 60)
            recent_breakout_strength = max(
                (closes[index] / max(closes[index-20:index]) - 1 for index in range(len(closes)-5, len(closes))),
                default=-1.0,
            )
            if (current_vol is not None and baseline_vol is not None
                    and current_vol <= baseline_vol * .60
                    and recent_breakout_strength > 0
                    and closes[-1] > statistics.fmean(closes[-10:])):
                candidates.append((recent_breakout_strength, symbol))
        return ({max(candidates)[1]: 1.0} if candidates
                else {config.cash_proxy_symbol: 1.0})
    if name == "DONCHIAN_TREND_BREAKOUT":
        candidates = []
        for symbol in SECTOR_ETFS:
            closes = histories.get(symbol, [])
            if len(closes) < 201 or not _trend_positive(closes, 200):
                continue
            strengths = [
                closes[index] / max(closes[index-55:index]) - 1
                for index in range(max(55, len(closes)-10), len(closes))
            ]
            strength = max(strengths, default=-1.0)
            if strength > 0 and closes[-1] > statistics.fmean(closes[-20:]):
                candidates.append((strength, symbol))
        return ({max(candidates)[1]: 1.0} if candidates
                else {config.cash_proxy_symbol: 1.0})
    if name == "SECTOR_MOMENTUM_ACCELERATION":
        candidates = []
        for symbol in SECTOR_ETFS:
            closes = histories.get(symbol, [])
            current = _return(closes, 20)
            prior = closes[-21] / closes[-41] - 1 if len(closes) > 40 and closes[-41] else None
            medium = _return(closes, 63)
            if (None not in (current, prior, medium) and current - prior >= .03
                    and medium > 0 and _trend_positive(closes, 200)):
                candidates.append((current - prior, symbol))
        selected = [symbol for _, symbol in sorted(candidates, reverse=True)[:config.sector_holdings]]
        return ({symbol: 1 / len(selected) for symbol in selected} if selected
                else {config.cash_proxy_symbol: 1.0})
    if name == "BREADTH_THRUST_RECOVERY":
        current_breadth = _breadth(histories)
        recent_prior = [_breadth(histories, offset=offset) for offset in range(5, 11)]
        thrust = (current_breadth is not None and current_breadth >= .65
                  and any(value is not None and value <= .35 for value in recent_prior))
        confirmed = len(spy) >= 20 and spy[-1] > statistics.fmean(spy[-20:])
        return ({config.benchmark_symbol: 1.0} if thrust and confirmed
                else {config.cash_proxy_symbol: 1.0})
    if name == "OVERSOLD_TREND_REBOUND":
        recent_five_day = [
            spy[index] / spy[index-5] - 1
            for index in range(max(5, len(spy)-5), len(spy)) if spy[index-5]
        ]
        reversal = len(spy) > 1 and spy[-1] > spy[-2]
        signal = (recent_five_day and min(recent_five_day) <= -.05 and reversal
                  and _trend_positive(spy, config.trend_lookback_days))
        return ({config.benchmark_symbol: 1.0} if signal
                else {config.cash_proxy_symbol: 1.0})
    if name == "BREADTH_DETERIORATION_DEFENSIVE":
        current_breadth, prior_breadth = _breadth(histories), _breadth(histories, offset=5)
        deterioration = (current_breadth is not None and prior_breadth is not None
                         and current_breadth <= .35 and prior_breadth >= .65)
        if not deterioration:
            return {config.benchmark_symbol: 1.0}
        defensive = [(_return(histories.get(symbol, []), 20), symbol) for symbol in DEFENSIVE_ETFS]
        defensive = [(score, symbol) for score, symbol in defensive if score is not None and score > 0]
        return ({max(defensive)[1]: 1.0} if defensive
                else {config.cash_proxy_symbol: 1.0})
    if name == "EQUITY_TREND_DEFENSIVE":
        long_trend = len(spy) >= 220 and spy[-1] > statistics.fmean(spy[-200:])
        intermediate_rising = (len(spy) >= 70
                               and statistics.fmean(spy[-50:]) > statistics.fmean(spy[-70:-20]))
        if long_trend and intermediate_rising:
            return {config.benchmark_symbol: 1.0}
        defensive = [(_return(histories.get(symbol, []), 63), symbol) for symbol in DEFENSIVE_ETFS]
        defensive = [(score, symbol) for score, symbol in defensive if score is not None and score > 0]
        return ({max(defensive)[1]: 1.0} if defensive
                else {config.cash_proxy_symbol: 1.0})
    if name == "DRAWDOWN_BRAKE":
        drawdown = spy[-1] / max(spy[-63:]) - 1.0 if len(spy) >= 63 else 0.0
        braking = (len(spy) >= 63 and drawdown <= -.08
                   and spy[-1] < statistics.fmean(spy[-20:]))
        return ({config.cash_proxy_symbol: 1.0} if braking
                else {config.benchmark_symbol: 1.0})
    if name == "VOLATILITY_SHOCK_DEFENSIVE":
        short_vol = _daily_volatility(spy, len(spy), 20)
        medium_vol = _daily_volatility(spy, len(spy), 60)
        risk_off = (short_vol is not None and medium_vol is not None
                    and short_vol >= medium_vol * 1.5
                    and (_return(spy, 20) or 0.0) < 0)
        if not risk_off:
            return {config.benchmark_symbol: 1.0}
        defensive = [(_return(histories.get(symbol, []), 20), symbol) for symbol in DEFENSIVE_ETFS]
        defensive = [(score, symbol) for score, symbol in defensive if score is not None and score > 0]
        return ({max(defensive)[1]: 1.0} if defensive
                else {config.cash_proxy_symbol: 1.0})
    if name == "TREND_PULLBACK_REBOUND":
        candidates = []
        for symbol in SECTOR_ETFS:
            closes = histories.get(symbol, [])
            pullback = _return(closes, 3)
            medium = _return(closes, 63)
            if (len(closes) >= 201 and pullback is not None and pullback <= -.03
                    and medium is not None and medium > 0
                    and closes[-1] > closes[-2]
                    and closes[-1] > statistics.fmean(closes[-50:])
                    and _trend_positive(closes, 200)):
                candidates.append((-pullback, symbol))
        return ({max(candidates)[1]: 1.0} if candidates
                else {config.cash_proxy_symbol: 1.0})
    if name == "FAILED_BREAKDOWN_RECOVERY":
        recovered = False
        if len(spy) >= 26 and _trend_positive(spy, config.trend_lookback_days):
            for index in range(len(spy) - 5, len(spy) - 1):
                prior_floor = min(spy[index - 20:index])
                if spy[index] < prior_floor and spy[-1] > prior_floor and spy[-1] > spy[-2]:
                    recovered = True
                    break
        return ({config.benchmark_symbol: 1.0} if recovered
                else {config.cash_proxy_symbol: 1.0})
    if name == "DEFENSIVE_ASSET_BREAKOUT":
        if len(spy) < 200 or spy[-1] >= statistics.fmean(spy[-200:]):
            return {config.cash_proxy_symbol: 1.0}
        candidates = []
        for symbol in DEFENSIVE_ETFS:
            closes = histories.get(symbol, [])
            if len(closes) >= 64 and closes[-1] > max(closes[-64:-1]):
                strength = _return(closes, 63)
                if strength is not None and strength > 0:
                    candidates.append((strength, symbol))
        return ({max(candidates)[1]: 1.0} if candidates
                else {config.cash_proxy_symbol: 1.0})
    if name == "CROSS_ASSET_RELATIVE_MOMENTUM_DEFENSIVE":
        return _relative_momentum_defensive_targets(histories, config)
    if name == "LITERATURE_UP_LOW_VOL_RELATIVE_MOMENTUM":
        # This filter is the exact predeclared 2x2 literature replication:
        # positive 36-month SPY return and 12-month realized volatility no
        # greater than 36-month realized volatility. Other cells hold SHY.
        if literature_momentum_state(spy) != "UP_LOW_RELATIVE_VOL":
            return {config.cash_proxy_symbol: 1.0}
        return _relative_momentum_defensive_targets(histories, config)
    if name == "LITERATURE_PANIC_REBOUND_GUARDED_MOMENTUM":
        # This is explicitly an ETF-engine adaptation, not a claim to
        # replicate the conditional-beta crash-management model in the paper.
        if literature_panic_rebound_hazard(histories, config.benchmark_symbol) is True:
            return {config.cash_proxy_symbol: 1.0}
        return _relative_momentum_defensive_targets(histories, config)
    if name == "LITERATURE_12M_LONG_FLAT_TREND":
        # Long-flat adaptation of a 12-month time-series trend signal. Each
        # asset retains a fixed 1/N risk slot; inactive slots remain in SHY so
        # a single positive asset cannot silently become a 100% concentration.
        selected = [
            symbol for symbol in CROSS_ASSET_RISK
            if (_return(histories.get(symbol, []), 252) or 0.0) > 0
        ]
        slot = 1.0 / len(CROSS_ASSET_RISK)
        targets = {symbol: slot for symbol in selected}
        cash_weight = 1.0 - slot * len(selected)
        if cash_weight > 0:
            targets[config.cash_proxy_symbol] = cash_weight
        return targets
    if name in {
        "TURNING_POINT_SLOW_EQUITY",
        "TURNING_POINT_FAST_EQUITY",
        "TURNING_POINT_MEDIUM_EQUITY",
        "TURNING_POINT_MEDIUM_ADAPTIVE_DEFENSE",
    }:
        # Long-flat ETF adaptation of Goulding, Harvey, and Mazzoleni's fixed
        # 12-month SLOW, 1-month FAST, and 50/50 MED signals. Signals use only
        # the completed close and the resulting target executes at the next
        # available open. The adaptation replaces short equity with defense.
        slow = _return(spy, 252)
        fast = _return(spy, 21)
        if slow is None or fast is None:
            return {config.cash_proxy_symbol: 1.0}
        slow_exposure = 1.0 if slow >= 0.0 else 0.0
        fast_exposure = 1.0 if fast >= 0.0 else 0.0
        if name == "TURNING_POINT_SLOW_EQUITY":
            equity_exposure = slow_exposure
        elif name == "TURNING_POINT_FAST_EQUITY":
            equity_exposure = fast_exposure
        else:
            equity_exposure = (slow_exposure + fast_exposure) / 2.0
        defensive_exposure = 1.0 - equity_exposure
        defensive_symbol = config.cash_proxy_symbol
        if name == "TURNING_POINT_MEDIUM_ADAPTIVE_DEFENSE" and defensive_exposure:
            ief = histories.get("IEF", [])
            stock_bond_correlation = _return_correlation(spy, ief, 60)
            ief_momentum = _return(ief, 63)
            if (stock_bond_correlation is not None and stock_bond_correlation < 0.0
                    and ief_momentum is not None and ief_momentum > 0.0):
                defensive_symbol = "IEF"
            else:
                alternatives = [
                    (_return(histories.get(symbol, []), 63), symbol)
                    for symbol in ("BIL", "GLD")
                ]
                positive = [
                    (score, symbol) for score, symbol in alternatives
                    if score is not None and score > 0.0
                ]
                defensive_symbol = max(positive)[1] if positive else "BIL"
        targets = {}
        if equity_exposure:
            targets[config.benchmark_symbol] = equity_exposure
        if defensive_exposure:
            targets[defensive_symbol] = (
                targets.get(defensive_symbol, 0.0) + defensive_exposure
            )
        return targets
    if name == "TREND_VOLATILITY_SCALED_EQUITY":
        if not _trend_positive(spy, config.trend_lookback_days):
            return {config.cash_proxy_symbol: 1.0}
        vol = _daily_volatility(spy, len(spy), config.volatility_lookback_days)
        annualized = vol * math.sqrt(252) if vol is not None else 0.0
        exposure = min(1.0, config.volatility_target_annualized / annualized) if annualized > 0 else 0.0
        return {config.benchmark_symbol: exposure, config.cash_proxy_symbol: 1.0 - exposure}
    if name == "DEFENSIVE_TREND_PERSISTENCE":
        if _trend_positive(spy, config.trend_lookback_days):
            return {config.benchmark_symbol: 1.0}
        candidates = []
        for symbol in DEFENSIVE_ETFS:
            closes = histories.get(symbol, [])
            short, medium = _return(closes, 63), _return(closes, 126)
            if short is not None and medium is not None and short > 0 and medium > 0:
                candidates.append((statistics.fmean((short, medium)), symbol))
        return ({max(candidates)[1]: 1.0} if candidates
                else {config.cash_proxy_symbol: 1.0})
    if name == "BREADTH_DIVERGENCE_DEFENSIVE":
        current, prior = _breadth(histories), _breadth(histories, offset=20)
        near_high = len(spy) >= 63 and spy[-1] >= max(spy[-63:]) * .98
        divergence = (current is not None and prior is not None
                      and prior - current >= .25 and near_high)
        return ({config.cash_proxy_symbol: 1.0} if divergence
                else {config.benchmark_symbol: 1.0})
    if name == "RELATIVE_STRENGTH_BREAKOUT":
        spy_return = _return(spy, 63)
        candidates = []
        for symbol in SECTOR_ETFS:
            closes = histories.get(symbol, [])
            strength = _return(closes, 63)
            if (len(closes) >= 201 and strength is not None and spy_return is not None
                    and strength - spy_return >= .03
                    and closes[-1] > max(closes[-56:-1])
                    and _trend_positive(closes, 200)):
                candidates.append((strength - spy_return, symbol))
        return ({max(candidates)[1]: 1.0} if candidates
                else {config.cash_proxy_symbol: 1.0})
    if name == "CONFIRMED_CRASH_RECOVERY":
        declines = [_return(spy[:index + 1], 10) for index in range(max(9, len(spy)-5), len(spy))]
        three_up = len(spy) >= 4 and all(spy[index] > spy[index-1] for index in range(len(spy)-2, len(spy)))
        breadth_now, breadth_prior = _breadth(histories), _breadth(histories, offset=5)
        recovering = (any(value is not None and value <= -.08 for value in declines)
                      and three_up and len(spy) >= 10 and spy[-1] > statistics.fmean(spy[-10:])
                      and breadth_now is not None and breadth_prior is not None
                      and breadth_now > breadth_prior)
        return ({config.benchmark_symbol: 1.0} if recovering
                else {config.cash_proxy_symbol: 1.0})
    if name == "VOLUME_EXPANSION_BREAKOUT":
        candidates = []
        market_bars = getattr(histories, "market_bars", {})
        for symbol in SECTOR_ETFS:
            closes, observations = histories.get(symbol, []), market_bars.get(symbol, [])
            if len(closes) < 201 or len(observations) < 21:
                continue
            prior_volume = [float(row.get("volume", 0)) for row in observations[-21:-1]]
            current_volume = float(observations[-1].get("volume", 0))
            prior_high = max(closes[-56:-1])
            if (prior_high > 0 and closes[-1] > prior_high and _trend_positive(closes, 200)
                    and prior_volume and statistics.fmean(prior_volume) > 0
                    and current_volume >= 2.0 * statistics.fmean(prior_volume)):
                candidates.append((current_volume / statistics.fmean(prior_volume), symbol))
        return ({max(candidates)[1]: 1.0} if candidates else {config.cash_proxy_symbol: 1.0})
    if name == "VOLATILITY_ADJUSTED_ACCELERATION_BREAKOUT":
        candidates = []
        for symbol in SECTOR_ETFS:
            closes = histories.get(symbol, [])
            vol, move = _daily_volatility(closes, len(closes), 20), _return(closes, 5)
            if (len(closes) >= 201 and vol and move is not None
                    and move >= 2.0 * vol * math.sqrt(5)
                    and closes[-1] > max(closes[-21:-1]) and _trend_positive(closes, 200)):
                candidates.append((move / (vol * math.sqrt(5)), symbol))
        return ({max(candidates)[1]: 1.0} if candidates else {config.cash_proxy_symbol: 1.0})
    if name == "OVERNIGHT_GAP_CONTINUATION":
        candidates = []
        market_bars = getattr(histories, "market_bars", {})
        for symbol in SECTOR_ETFS:
            closes, observations = histories.get(symbol, []), market_bars.get(symbol, [])
            if len(closes) < 201 or len(observations) < 21 or closes[-2] <= 0:
                continue
            today = observations[-1]
            opening, high, low = map(float, (today["open"], today["high"], today["low"]))
            gap = opening / closes[-2] - 1.0
            location = (closes[-1] - low) / (high - low) if high > low else 0.0
            prior_volume = [float(row.get("volume", 0)) for row in observations[-21:-1]]
            volume_ratio = (float(today.get("volume", 0)) / statistics.fmean(prior_volume)
                            if prior_volume and statistics.fmean(prior_volume) > 0 else 0.0)
            if gap >= .02 and location >= .70 and volume_ratio >= 1.5 and _trend_positive(closes, 200):
                candidates.append((gap + (closes[-1] / opening - 1.0), symbol))
        return ({max(candidates)[1]: 1.0} if candidates else {config.cash_proxy_symbol: 1.0})
    if name == "CROSS_SECTIONAL_ABNORMAL_RETURN_BREAKOUT":
        moves = [(_return(histories.get(symbol, []), 1), symbol) for symbol in SECTOR_ETFS]
        valid = [(move, symbol) for move, symbol in moves if move is not None]
        median = statistics.median(move for move, _ in valid) if valid else 0.0
        candidates = [(move - median, symbol) for move, symbol in valid
                      if move - median >= .02 and _trend_positive(histories[symbol], 200)]
        return ({max(candidates)[1]: 1.0} if candidates else {config.cash_proxy_symbol: 1.0})
    if name == "SECTOR_PARTICIPATION_BREAKOUT":
        breakouts = []
        for symbol in SECTOR_ETFS:
            closes = histories.get(symbol, [])
            if len(closes) >= 21 and closes[-1] > max(closes[-21:-1]):
                breakouts.append((closes[-1] / max(closes[-21:-1]) - 1.0, symbol))
        if len(breakouts) < 4:
            return {config.cash_proxy_symbol: 1.0}
        return {max(breakouts)[1]: 1.0}
    if name == "MARKET_CONFIRMED_SECTOR_BREAKOUT":
        market_confirmed = ((len(spy) >= 21 and spy[-1] > max(spy[-21:-1]))
                            or (_breadth(histories) or 0) >= .65)
        if not market_confirmed:
            return {config.cash_proxy_symbol: 1.0}
        candidates = []
        for symbol in SECTOR_ETFS:
            closes = histories.get(symbol, [])
            if (len(closes) >= 201 and closes[-1] > max(closes[-56:-1])
                    and _trend_positive(closes, 200)):
                candidates.append((closes[-1] / max(closes[-56:-1]) - 1.0, symbol))
        return ({max(candidates)[1]: 1.0} if candidates else {config.cash_proxy_symbol: 1.0})
    if name == "VOL_MANAGED_SPY":
        returns = [spy[i] / spy[i-1] - 1.0 for i in range(max(1, len(spy)-config.volatility_lookback_days), len(spy)) if spy[i-1]]
        if len(returns) < config.volatility_lookback_days // 2: return {config.cash_proxy_symbol: 1.0}
        vol = statistics.stdev(returns) * math.sqrt(252) if len(returns) > 1 else 0.0
        exposure = min(1.0, config.volatility_target_annualized / vol) if vol > 0 else 0.0
        return {config.benchmark_symbol: exposure, config.cash_proxy_symbol: 1.0 - exposure}
    lookbacks = config.momentum_lookbacks_days
    scores = {}
    candidates = [s for s in histories if s != config.cash_proxy_symbol]
    for symbol in candidates:
        values = [_return(histories[symbol], window) for window in lookbacks]
        if all(value is not None for value in values): scores[symbol] = statistics.fmean(values)
    if name == "ETF_DUAL_MOMENTUM":
        eligible = [(score, symbol) for symbol, score in scores.items() if score > 0 and _trend_positive(histories[symbol], config.trend_lookback_days)]
        if not eligible: return {config.cash_proxy_symbol: 1.0}
        symbol = max(eligible)[1]; return {symbol: 1.0}
    if name in {"CROSS_ASSET_DUAL_MOMENTUM", "DIVERSIFIED_TREND"}:
        eligible = [
            (scores[s], s) for s in CROSS_ASSET_RISK
            if s in scores and scores[s] > 0
            and _trend_positive(histories[s], config.trend_lookback_days)
        ]
        selected = [s for _, s in sorted(eligible, reverse=True)[:config.cross_asset_holdings]]
        if not selected:
            return {config.cash_proxy_symbol: 1.0}
        if name == "CROSS_ASSET_DUAL_MOMENTUM":
            return {s: 1.0 / len(selected) for s in selected}
        # Trend breadth deliberately ignores score magnitude after eligibility,
        # reducing concentration in a single recent winner.
        trend_eligible = [
            s for s in CROSS_ASSET_RISK if s in histories
            and _trend_positive(histories[s], config.trend_lookback_days)
        ]
        return {s: 1.0 / len(trend_eligible) for s in trend_eligible} if trend_eligible else {config.cash_proxy_symbol: 1.0}
    if name == "REGIME_BALANCED":
        risk_on = _trend_positive(spy, config.trend_lookback_days)
        if not risk_on:
            defensive = [s for s in ("IEF", "TLT", "GLD") if s in scores and scores[s] > 0]
            return ({s: 1.0 / len(defensive) for s in defensive}
                    if defensive else {config.cash_proxy_symbol: 1.0})
        eligible = [
            (scores[s], s) for s in ("SPY", "QQQ", "IWM", "EFA", "EEM", "VNQ")
            if s in scores and scores[s] > 0
            and _trend_positive(histories[s], config.trend_lookback_days)
        ]
        selected = [s for _, s in sorted(eligible, reverse=True)[:config.cross_asset_holdings]]
        return ({s: 0.8 / len(selected) for s in selected} | {config.cash_proxy_symbol: 0.2}
                if selected else {config.cash_proxy_symbol: 1.0})
    def ranked_targets(roster, count):
        ranked = [
            (scores[symbol], symbol) for symbol in roster
            if symbol in scores and scores[symbol] > 0
            and _trend_positive(histories[symbol], config.trend_lookback_days)
        ]
        chosen = [symbol for _, symbol in sorted(ranked, reverse=True)[:count]]
        return ({symbol: 1.0 / len(chosen) for symbol in chosen} if chosen else {})

    if name == "FACTOR_ETF_MOMENTUM":
        return ranked_targets(FACTOR_ETFS, config.factor_holdings)
    if name == "INDUSTRY_ETF_MOMENTUM":
        return ranked_targets(INDUSTRY_ETFS, config.industry_holdings)
    if name in {"STATIC_MULTI_SLEEVE", "REGIME_MULTI_SLEEVE"}:
        sleeves = [
            ranked_targets(SECTOR_ETFS, config.sector_holdings),
            ranked_targets(FACTOR_ETFS, config.factor_holdings),
            ranked_targets(INDUSTRY_ETFS, config.industry_holdings),
        ]
        sleeves = [sleeve for sleeve in sleeves if sleeve]
        risk = defaultdict(float)
        for sleeve in sleeves:
            for symbol, weight in sleeve.items():
                risk[symbol] += weight / len(sleeves)
        if name == "STATIC_MULTI_SLEEVE" or not risk:
            return dict(risk)
        recent = [
            spy[index] / spy[index - 1] - 1.0
            for index in range(max(1, len(spy) - config.volatility_lookback_days), len(spy))
            if spy[index - 1]
        ]
        volatility = statistics.stdev(recent) * math.sqrt(252) if len(recent) > 1 else float("inf")
        bull = _trend_positive(spy, config.trend_lookback_days)
        high_volatility = volatility > config.regime_high_volatility_annualized
        risk_weight = (1.0 if bull and not high_volatility else
                       0.5 if bull else 0.25 if not high_volatility else 0.0)
        defensive = ranked_targets(DEFENSIVE_ETFS, 1)
        defensive_weight = 1.0 - risk_weight if defensive else 0.0
        targets = {symbol: weight * risk_weight for symbol, weight in risk.items()}
        for symbol, weight in defensive.items():
            targets[symbol] = targets.get(symbol, 0.0) + weight * defensive_weight
        return {symbol: weight for symbol, weight in targets.items() if weight > 0}
    eligible = [(scores[s], s) for s in SECTOR_ETFS if s in scores and scores[s] > 0 and _trend_positive(histories[s], config.trend_lookback_days)]
    if name == "REGIME_ROUTED_SECTOR":
        selected = [symbol for _, symbol in sorted(eligible, reverse=True)[:config.sector_holdings]]
        if not selected:
            return {config.cash_proxy_symbol: 1.0}
        spy_returns = [
            spy[index] / spy[index - 1] - 1.0
            for index in range(max(1, len(spy) - config.volatility_lookback_days), len(spy))
            if spy[index - 1]
        ]
        realized_volatility = (
            statistics.stdev(spy_returns) * math.sqrt(252)
            if len(spy_returns) > 1 else float("inf")
        )
        bull = _trend_positive(spy, config.trend_lookback_days)
        high_volatility = realized_volatility > config.regime_high_volatility_annualized
        if not bull and high_volatility:
            return {config.cash_proxy_symbol: 1.0}
        risk_weight = 1.0 if bull else 0.5
        if high_volatility:
            risk_weight *= min(1.0, config.volatility_target_annualized / realized_volatility)
        targets = {symbol: risk_weight / len(selected) for symbol in selected}
        if risk_weight < 1.0:
            targets[config.cash_proxy_symbol] = 1.0 - risk_weight
        return targets
    if name == "SECTOR_ROTATION_CONCENTRATED":
        selected = [symbol for _, symbol in sorted(eligible, reverse=True)[:1]]
        return ({selected[0]: 1.0} if selected
                else {config.cash_proxy_symbol: 1.0})
    selected = [symbol for _, symbol in sorted(eligible, reverse=True)[:config.sector_holdings]]
    if not selected: return {config.cash_proxy_symbol: 1.0}
    if name == "SECTOR_ROTATION_INV_VOL":
        inverse_volatility = {}
        for symbol in selected:
            closes = histories[symbol]
            returns = [
                closes[index] / closes[index - 1] - 1.0
                for index in range(max(1, len(closes) - config.volatility_lookback_days), len(closes))
                if closes[index - 1]
            ]
            volatility = statistics.stdev(returns) if len(returns) > 1 else 0.0
            inverse_volatility[symbol] = 1.0 / volatility if volatility > 0 else 0.0
        scale = sum(inverse_volatility.values())
        if scale > 0:
            return {symbol: value / scale for symbol, value in inverse_volatility.items()}
    return {symbol: 1.0 / len(selected) for symbol in selected}


STRATEGY_CONCEPT_FAMILIES = {
    "SPY_BUY_HOLD": "passive_equity_benchmark",
    "GLOBAL_EQUITY_STATIC": "global_passive_equity",
    "VALUE_QUALITY_STATIC": "fixed_value_quality_equity",
    "MULTIFACTOR_STATIC": "fixed_value_quality_momentum_low_volatility",
    "LOW_VOLATILITY_EQUITY": "minimum_volatility_equity",
    "STATIC_INFLATION_AWARE": "strategic_inflation_aware_allocation",
    "STATIC_MULTI_SLEEVE": "static_multi_sleeve_momentum",
    "STATIC_60_30_10": "static_balanced_allocation",
    "INVERSE_VOLATILITY_BALANCED": "risk_balanced_allocation",
    "SECTOR_PRICE_BREAKOUT_20D": "price_breakout",
    "MARKET_DIP_REBOUND_1D": "market_mean_reversion",
    "VOLATILITY_CONTRACTION_BREAKOUT": "volatility_contraction_breakout",
    "DONCHIAN_TREND_BREAKOUT": "trend_filtered_price_breakout",
    "SECTOR_MOMENTUM_ACCELERATION": "momentum_acceleration",
    "BREADTH_THRUST_RECOVERY": "breadth_thrust_recovery",
    "OVERSOLD_TREND_REBOUND": "trend_filtered_oversold_rebound",
    "BREADTH_DETERIORATION_DEFENSIVE": "breadth_deterioration_defense",
    "EQUITY_TREND_DEFENSIVE": "multi_horizon_equity_trend_defense",
    "DRAWDOWN_BRAKE": "drawdown_triggered_equity_defense",
    "VOLATILITY_SHOCK_DEFENSIVE": "volatility_shock_equity_defense",
    "TREND_PULLBACK_REBOUND": "trend_filtered_sector_pullback_rebound",
    "FAILED_BREAKDOWN_RECOVERY": "trend_filtered_failed_breakdown_recovery",
    "DEFENSIVE_ASSET_BREAKOUT": "risk_off_defensive_asset_breakout",
    "CROSS_ASSET_RELATIVE_MOMENTUM_DEFENSIVE": "relative_momentum_with_defensive_hurdle",
    "LITERATURE_UP_LOW_VOL_RELATIVE_MOMENTUM": "literature_36m_trend_12m_relative_vol_momentum_filter",
    "LITERATURE_PANIC_REBOUND_GUARDED_MOMENTUM": "literature_informed_panic_rebound_momentum_guard_adaptation",
    "LITERATURE_12M_LONG_FLAT_TREND": "literature_12m_multi_asset_long_flat_trend",
    "TREND_VOLATILITY_SCALED_EQUITY": "trend_filtered_volatility_scaled_equity",
    "DEFENSIVE_TREND_PERSISTENCE": "risk_off_defensive_trend_persistence",
    "BREADTH_DIVERGENCE_DEFENSIVE": "market_high_breadth_divergence_defense",
    "RELATIVE_STRENGTH_BREAKOUT": "sector_relative_strength_breakout",
    "CONFIRMED_CRASH_RECOVERY": "multi_session_crash_recovery",
    "VOLUME_EXPANSION_BREAKOUT": "volume_confirmed_sector_breakout",
    "VOLATILITY_ADJUSTED_ACCELERATION_BREAKOUT": "volatility_adjusted_price_acceleration",
    "OVERNIGHT_GAP_CONTINUATION": "volume_confirmed_gap_continuation",
    "CROSS_SECTIONAL_ABNORMAL_RETURN_BREAKOUT": "cross_sectional_abnormal_return",
    "SECTOR_PARTICIPATION_BREAKOUT": "broad_sector_participation_breakout",
    "MARKET_CONFIRMED_SECTOR_BREAKOUT": "market_confirmed_sector_breakout",
    "QQQ_BULL_TREND_LEADERSHIP": "execution_aware_bull_trend_growth_leadership",
    "QQQ_BULL_DECELERATION_EXPLORATORY": "execution_aware_post_selection_bull_deceleration_growth",
    "BIL_RAW_BEAR_DETERIORATION": "execution_aware_first_signal_bear_deterioration_defense",
    "BIL_THREE_DAY_BEAR_DETERIORATION": "execution_aware_three_day_bear_deterioration_defense",
    "BIL_RAW_TRANSITION_OR_BEAR_DETERIORATION": "execution_aware_early_transition_deterioration_defense",
    "TURNING_POINT_SLOW_EQUITY": "literature_12m_slow_long_flat_equity",
    "TURNING_POINT_FAST_EQUITY": "literature_1m_fast_long_flat_equity",
    "TURNING_POINT_MEDIUM_EQUITY": "literature_50_50_slow_fast_long_flat_equity",
    "TURNING_POINT_MEDIUM_ADAPTIVE_DEFENSE": "literature_turning_point_equity_with_correlation_aware_defense_adaptation",
    "VOL_MANAGED_SPY": "volatility_managed_equity",
    "ETF_DUAL_MOMENTUM": "dual_momentum",
    "CROSS_ASSET_DUAL_MOMENTUM": "cross_asset_dual_momentum",
    "DIVERSIFIED_TREND": "diversified_time_series_trend",
    "REGIME_BALANCED": "rule_based_regime_allocation",
    "SECTOR_ROTATION_CONCENTRATED": "concentrated_sector_momentum",
    "SECTOR_ROTATION_INV_VOL": "risk_weighted_sector_momentum",
    "REGIME_ROUTED_SECTOR": "rule_based_regime_sector_rotation",
    "FACTOR_ETF_MOMENTUM": "factor_momentum",
    "INDUSTRY_ETF_MOMENTUM": "industry_momentum",
    "REGIME_MULTI_SLEEVE": "rule_based_regime_multi_sleeve",
    "SECTOR_SHORT_TERM_REVERSAL": "cross_sectional_mean_reversion",
    "SECTOR_ETF_ROTATION": "sector_momentum",
    **{
        f"{symbol}_BUY_HOLD": f"single_sleeve_{symbol.lower()}_benchmark"
        for symbol in ALLOCATION_BENCHMARK_SYMBOLS
    },
}


_STRATEGY_REGISTRY = DailyStrategyRegistry(
    DailyStrategySpec(
        name=name,
        concept_family=STRATEGY_CONCEPT_FAMILIES[name],
        rebalance_frequency=STRATEGY_REBALANCE_FREQUENCIES.get(name),
        target_builder=lambda context, strategy=name: _legacy_targets(
            strategy, context.histories, context.config
        ),
    )
    for name in STRATEGIES
)


def _daily_strategy_registry() -> DailyStrategyRegistry:
    return _STRATEGY_REGISTRY


def _targets(name: str, histories: dict[str, list[float]], config: Tier1Config) -> dict[str, float]:
    """Evaluate one strategy through the shared validated daily interface."""
    return _daily_strategy_registry().targets(name, histories, config)


def _max_drawdown(values: list[float]) -> float:
    peak = values[0]; worst = 0.0
    for value in values:
        peak = max(peak, value); worst = min(worst, value / peak - 1.0)
    return worst


def _metrics(daily: list[dict], initial: float) -> dict:
    equities = [initial] + [row["equity"] for row in daily]
    returns = [equities[i] / equities[i-1] - 1 for i in range(1, len(equities)) if equities[i-1]]
    years = len(returns) / 252.0
    total = equities[-1] / initial - 1.0
    cagr = (equities[-1] / initial) ** (1 / years) - 1 if years > 0 and equities[-1] > 0 else None
    volatility = statistics.stdev(returns) * math.sqrt(252) if len(returns) > 1 else 0.0
    sharpe = statistics.fmean(returns) / statistics.stdev(returns) * math.sqrt(252) if len(returns) > 1 and statistics.stdev(returns) else 0.0
    dd = _max_drawdown(equities)
    return {"total_return": total, "cagr": cagr, "annualized_volatility": volatility, "sharpe": sharpe, "max_drawdown": dd, "calmar": cagr / abs(dd) if cagr is not None and dd else None}


def _period_metrics(daily: list[dict], initial: float, start: str | None, end: str | None) -> dict:
    selected = [row for row in daily if (not start or row["date"] >= start) and (not end or row["date"] <= end)]
    if not selected:
        return {"total_return": None, "cagr": None, "annualized_volatility": None,
                "sharpe": None, "max_drawdown": None, "calmar": None,
                "session_count": 0}
    first_index = daily.index(selected[0])
    starting_equity = daily[first_index - 1]["equity"] if first_index else initial
    return {**_metrics(selected, starting_equity), "session_count": len(selected)}


def _simulate(name: str, dates: list[str], bars: dict, config: Tier1Config,
              cost_bps: float, scored_start: str, target_function=None, *,
              cash_only: bool = False) -> tuple[list[dict], list[dict]]:
    target_function = target_function or _targets
    symbols = resolve_universe(config.universe_name); histories = MarketHistories(symbols)
    cash = config.initial_cash; shares: dict[str, float] = {}; pending = None; daily=[]; trades=[]; previous_day=None
    panic_guard_active: bool | None = None
    for index, day in enumerate(dates):
        today=bars[day]
        unfilled_buy_notional = 0.0
        if pending is not None and cash_only:
            cash, shares, fills, unfilled_buy_notional = cash_rebalance(
                cash, shares, {s: row["open"] for s, row in today.items()},
                pending, cost_bps, config.no_trade_band,
            )
            trades.extend(
                {"date": day, "strategy": name, "symbol": symbol, "notional": notional,
                 "cost": fee, "cost_bps": cost_bps}
                for symbol, notional, fee in fills
            )
            pending = None
        elif pending is not None:
            equity_open = cash + sum(shares.get(s,0)*today.get(s,{"open":0})["open"] for s in shares)
            desired = {s: equity_open*w for s,w in pending.items() if s in today}
            current = {s: shares.get(s,0)*today.get(s,{"open":0})["open"] for s in set(shares)|set(desired)}
            for symbol in sorted(
                current,
                key=lambda s: (desired.get(s, 0) - current.get(s, 0), s),
            ):
                price=today.get(symbol,{}).get("open"); delta=desired.get(symbol,0)-current.get(symbol,0)
                if not price or abs(delta)/max(equity_open,1) < config.no_trade_band: continue
                fee=abs(delta)*cost_bps/10000; cash-=delta+fee; shares[symbol]=shares.get(symbol,0)+delta/price
                if abs(shares[symbol])<1e-10: shares.pop(symbol,None)
                trades.append({"date":day,"strategy":name,"symbol":symbol,"notional":delta,"cost":fee,"cost_bps":cost_bps})
            pending=None
        for symbol in symbols:
            if symbol in today:
                histories[symbol].append(today[symbol]["close"])
                histories.market_bars[symbol].append(today[symbol])
        equity=cash+sum(quantity*today.get(symbol,{"close":0})["close"] for symbol,quantity in shares.items())
        if day >= scored_start:
            daily.append({"date":day,"strategy":name,"cost_bps":cost_bps,"equity":equity,"cash":cash,"positions":len(shares)})
            if cash_only:
                daily[-1]["unfilled_buy_notional"] = unfilled_buy_notional
            scheduled_rebalance = _rebalance_day(
                day, previous_day, _strategy_rebalance_frequency(name, config)
            )
            guard_transition = False
            if name == "LITERATURE_PANIC_REBOUND_GUARDED_MOMENTUM":
                current_guard = literature_panic_rebound_hazard(
                    histories, config.benchmark_symbol
                ) is True
                guard_transition = (
                    panic_guard_active is not None
                    and current_guard != panic_guard_active
                )
                panic_guard_active = current_guard
            if scheduled_rebalance or guard_transition:
                pending=target_function(name,histories,config)
            previous_day=day
        elif index + 1 < len(dates) and dates[index + 1] == scored_start:
            # Compute the first target after the final warm-up close so the
            # first scored session receives the same next-open semantics.
            pending=target_function(name,histories,config)
            if name == "LITERATURE_PANIC_REBOUND_GUARDED_MOMENTUM":
                panic_guard_active = literature_panic_rebound_hazard(
                    histories, config.benchmark_symbol
                ) is True
    return daily,trades


def _rolling_scorecards(daily: list[dict], config: Tier1Config) -> list[dict]:
    selected = [row for row in daily if row["cost_bps"] == config.primary_cost_bps]
    by_strategy = {name: [r for r in selected if r["strategy"] == name]
                   for name in config.strategy_names}
    benchmark = by_strategy["SPY_BUY_HOLD"]
    dates = [row["date"] for row in benchmark]
    rows = []
    window, step = config.rolling_window_sessions, 63
    for end in range(window, len(dates) + 1, step):
        start_day, end_day = dates[end-window], dates[end-1]
        benchmark_metrics = _period_metrics(
            benchmark, config.initial_cash, start_day, end_day
        )
        for strategy, values in by_strategy.items():
            metrics = _period_metrics(values, config.initial_cash, start_day, end_day)
            rows.append({
                "strategy": strategy, "cost_bps": config.primary_cost_bps,
                "window_sessions": window, "start": start_day, "end": end_day,
                **metrics,
                "benchmark_return": benchmark_metrics["total_return"],
                "excess_return": metrics["total_return"] - benchmark_metrics["total_return"],
                "beat_benchmark": metrics["total_return"] > benchmark_metrics["total_return"],
            })
    return rows


def _cost_path_audit(scorecards: list[dict], trades: list[dict],
                     config: Tier1Config) -> list[dict]:
    """Explain cost-ladder path dependence instead of assuming monotonicity.

    Each cost level is a full independent portfolio simulation. Transaction
    costs can therefore move a later rebalance across the no-trade band. The
    audit records whether the sequence of trade decisions changed and flags a
    return increase at a higher cost for explicit review.
    """
    returns = {
        (row["strategy"], float(row["cost_bps"])): row["total_return"]
        for row in scorecards
    }
    decisions: dict[tuple[str, float], tuple[tuple[str, str, int], ...]] = {}
    for strategy in config.strategy_names:
        for cost in config.cost_ladder_bps:
            selected = [
                row for row in trades
                if row["strategy"] == strategy and float(row["cost_bps"]) == float(cost)
            ]
            decisions[(strategy, float(cost))] = tuple(
                (row["date"], row["symbol"], 1 if float(row["notional"]) > 0 else -1)
                for row in selected
            )
    rows = []
    for strategy in config.strategy_names:
        costs = sorted(float(value) for value in config.cost_ladder_bps)
        reference = decisions[(strategy, costs[0])]
        previous_return = None
        for cost in costs:
            total_return = returns[(strategy, cost)]
            path = decisions[(strategy, cost)]
            violation = (
                previous_return is not None and total_return > previous_return + 1e-12
            )
            rows.append({
                "strategy": strategy,
                "cost_bps": cost,
                "total_return": total_return,
                "trade_decisions": len(path),
                "decision_path_changed_vs_lowest_cost": path != reference,
                "return_increased_vs_lower_cost": violation,
                "cost_path_audit_required": violation or path != reference,
                "interpretation": (
                    "higher cost changed later no-trade-band decisions"
                    if path != reference else
                    "fixed trade-decision path across tested costs"
                ),
            })
            previous_return = total_return
    return rows


def _walk_forward_scorecards(daily: list[dict], config: Tier1Config) -> list[dict]:
    selected = [row for row in daily if row["cost_bps"] == config.primary_cost_bps]
    by_strategy = {name: [r for r in selected if r["strategy"] == name]
                   for name in config.strategy_names}
    benchmark = by_strategy["SPY_BUY_HOLD"]
    dates = [row["date"] for row in benchmark]
    folds = build_walk_forward_folds(
        dates, min_train_sessions=config.walk_forward_train_sessions,
        test_sessions=config.walk_forward_test_sessions,
        step_sessions=config.walk_forward_step_sessions, expanding=True,
    )
    rows = []
    for fold in folds:
        train_metrics = {}
        for strategy, values in by_strategy.items():
            train_metrics[strategy] = _period_metrics(
                values, config.initial_cash, fold.train_start, fold.train_end
            )
        ranked = sorted(
            config.strategy_names,
            key=lambda strategy: (
                train_metrics[strategy]["sharpe"],
                train_metrics[strategy]["total_return"],
            ), reverse=True,
        )
        benchmark_test = _period_metrics(
            benchmark, config.initial_cash, fold.test_start, fold.test_end
        )
        for strategy, values in by_strategy.items():
            test = _period_metrics(values, config.initial_cash, fold.test_start, fold.test_end)
            train = train_metrics[strategy]
            rows.append({
                "fold": fold.fold, "strategy": strategy,
                "train_start": fold.train_start, "train_end": fold.train_end,
                "test_start": fold.test_start, "test_end": fold.test_end,
                "train_rank": ranked.index(strategy) + 1,
                "selected_on_train": strategy == ranked[0],
                "train_return": train["total_return"], "train_sharpe": train["sharpe"],
                "test_return": test["total_return"], "test_sharpe": test["sharpe"],
                "test_max_drawdown": test["max_drawdown"],
                "benchmark_test_return": benchmark_test["total_return"],
                "test_excess_return": test["total_return"] - benchmark_test["total_return"],
                "beat_benchmark_in_test": test["total_return"] > benchmark_test["total_return"],
            })
    return rows


def _causal_market_regimes(dates: list[str], bars: dict, config: Tier1Config) -> dict[str, str]:
    """Classify each session from information known at the preceding close."""
    spy_closes = []
    prior_state = None
    regimes = {}
    for day in dates:
        if prior_state is not None:
            regimes[day] = prior_state
        close = float(bars[day][config.benchmark_symbol]["close"])
        spy_closes.append(close)
        bull = _trend_positive(spy_closes, config.trend_lookback_days)
        recent = [
            spy_closes[index] / spy_closes[index - 1] - 1.0
            for index in range(max(1, len(spy_closes) - config.volatility_lookback_days), len(spy_closes))
            if spy_closes[index - 1]
        ]
        volatility = statistics.stdev(recent) * math.sqrt(252) if len(recent) > 1 else float("inf")
        prior_state = ("BULL" if bull else "BEAR") + ("_HIGH_VOL" if volatility > config.regime_high_volatility_annualized else "_LOW_VOL")
    return regimes


def _regime_scorecards(daily: list[dict], dates: list[str], bars: dict,
                       config: Tier1Config) -> list[dict]:
    selected = [row for row in daily if row["cost_bps"] == config.primary_cost_bps]
    regimes = _causal_market_regimes(dates, bars, config)
    rows = []
    for strategy in config.strategy_names:
        values = sorted((row for row in selected if row["strategy"] == strategy), key=lambda row: row["date"])
        prior_equity = config.initial_cash
        grouped = defaultdict(list)
        for row in values:
            state = regimes.get(row["date"])
            if state:
                grouped[state].append(row["equity"] / prior_equity - 1.0)
            prior_equity = row["equity"]
        for state, returns in sorted(grouped.items()):
            total_return = math.prod(1.0 + value for value in returns) - 1.0
            volatility = statistics.stdev(returns) * math.sqrt(252) if len(returns) > 1 else 0.0
            sharpe = (statistics.fmean(returns) / statistics.stdev(returns) * math.sqrt(252)
                      if len(returns) > 1 and statistics.stdev(returns) else 0.0)
            rows.append({"strategy": strategy, "cost_bps": config.primary_cost_bps,
                         "regime": state, "sessions": len(returns),
                         "total_return": total_return,
                         "annualized_volatility": volatility, "sharpe": sharpe})
    return rows


def _pairwise_summary(period_scorecards: list[dict], rolling_scorecards: list[dict],
                      walk_forward_scorecards: list[dict], config: Tier1Config) -> list[dict]:
    """Compare adaptive candidates with both SPY and any static multi-sleeve baseline."""
    benchmarks = ["SPY_BUY_HOLD"]
    if "STATIC_MULTI_SLEEVE" in config.strategy_names:
        benchmarks.append("STATIC_MULTI_SLEEVE")
    primary = {
        row["strategy"]: row for row in period_scorecards
        if row["cost_bps"] == config.primary_cost_bps
        and row["period"] == ("holdout" if config.holdout_start_date else "full")
    }
    rolling = defaultdict(dict)
    for row in rolling_scorecards:
        rolling[(row["start"], row["end"])][row["strategy"]] = row["total_return"]
    walk_forward = defaultdict(dict)
    for row in walk_forward_scorecards:
        walk_forward[row["fold"]][row["strategy"]] = row["test_return"]
    result = []
    for strategy in config.strategy_names:
        for benchmark in benchmarks:
            if strategy == benchmark or strategy not in primary or benchmark not in primary:
                continue
            rolling_excess = [values[strategy] - values[benchmark] for values in rolling.values()
                              if strategy in values and benchmark in values]
            walk_excess = [values[strategy] - values[benchmark] for values in walk_forward.values()
                           if strategy in values and benchmark in values]
            strategy_return = primary[strategy].get("total_return")
            benchmark_return = primary[benchmark].get("total_return")
            holdout_sample_sufficient = (
                strategy_return is not None and benchmark_return is not None
                and int(primary[strategy].get("session_count") or 0) > 0
                and int(primary[benchmark].get("session_count") or 0) > 0
            )
            result.append({
                "strategy": strategy, "benchmark": benchmark,
                "cost_bps": config.primary_cost_bps,
                "holdout_sample_sufficient": holdout_sample_sufficient,
                "holdout_excess_return": (
                    strategy_return - benchmark_return
                    if holdout_sample_sufficient else None
                ),
                "rolling_windows": len(rolling_excess),
                "rolling_win_rate": sum(value > 0 for value in rolling_excess) / max(1, len(rolling_excess)),
                "rolling_average_excess_return": statistics.fmean(rolling_excess) if rolling_excess else None,
                "rolling_median_excess_return": statistics.median(rolling_excess) if rolling_excess else None,
                "walk_forward_folds": len(walk_excess),
                "walk_forward_win_rate": sum(value > 0 for value in walk_excess) / max(1, len(walk_excess)),
                "walk_forward_average_excess_return": statistics.fmean(walk_excess) if walk_excess else None,
            })
    return result


def _write_csv(bundle, name: str, rows):
    """Stream rows into ZIP so large diagnostics never exist twice in memory."""
    allowlist = getattr(bundle, "_artifact_allowlist", None)
    if allowlist is not None and name not in allowlist:
        return
    import io
    iterator = iter(rows)
    try:
        first = next(iterator)
    except StopIteration:
        bundle.writestr(name, "")
        return
    with bundle.open(name, "w", force_zip64=True) as raw:
        with io.TextIOWrapper(raw, encoding="utf-8", newline="") as stream:
            writer=csv.DictWriter(stream,fieldnames=list(first))
            writer.writeheader(); writer.writerow(first); writer.writerows(iterator)


def _write_text_artifact(bundle, name: str, value: str) -> None:
    allowlist = getattr(bundle, "_artifact_allowlist", None)
    if allowlist is None or name in allowlist:
        bundle.writestr(name, value)


def _append_csv(path: Path, rows: list[dict]) -> None:
    """Append rows to a disk spool without retaining every cost path in RAM."""
    if not rows:
        return
    exists = path.exists()
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        if not exists:
            writer.writeheader()
        writer.writerows(rows)


def _read_daily_spool(path: Path) -> list[dict]:
    """Load one cost path at a time for cost-sensitivity aggregation."""
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        row["cost_bps"] = float(row["cost_bps"])
        row["equity"] = float(row["equity"])
        row["cash"] = float(row["cash"])
        row["positions"] = int(row["positions"])
    return rows


def _promotion_gate_rows(period_scorecards: list[dict], config: Tier1Config,
                         promotion_period: str) -> list[dict]:
    """Build diagnostic gates while treating an empty future holdout as insufficient."""
    primary = {
        row["strategy"]: row for row in period_scorecards
        if row["cost_bps"] == config.primary_cost_bps
        and row["period"] == promotion_period
    }
    benchmark = primary["SPY_BUY_HOLD"]
    rows = []
    for strategy, row in sorted(primary.items()):
        if strategy == "SPY_BUY_HOLD":
            continue
        sample_sufficient = (
            int(row.get("session_count") or 0) > 0
            and int(benchmark.get("session_count") or 0) > 0
            and row.get("total_return") is not None
            and benchmark.get("total_return") is not None
        )
        beats = bool(
            sample_sufficient
            and row["total_return"] > benchmark["total_return"]
        )
        risk_improves = bool(
            sample_sufficient
            and (
                row["max_drawdown"] > benchmark["max_drawdown"]
                or row["sharpe"] > benchmark["sharpe"]
            )
        )
        rows.append({
            "strategy": strategy, "benchmark": "SPY_BUY_HOLD",
            "evaluation_period": promotion_period,
            "sample_sufficient_for_promotion": sample_sufficient,
            "net_excess_return": (
                row["total_return"] - benchmark["total_return"]
                if sample_sufficient else None
            ),
            "return_gate": beats, "risk_gate": risk_improves,
            "eligible_for_further_validation": (
                sample_sufficient and beats and risk_improves
            ),
            "paper_trading_approved": False,
        })
    return rows


def run_tier1_job(job: dict, bars_path: Path, archive_path: Path, source_sha256: str, progress_callback=None) -> Path:
    artifact_profile = str(job.get("artifact_profile") or "full")
    if artifact_profile not in ARTIFACT_PROFILES:
        raise ValueError(f"unsupported Tier 1 artifact profile: {artifact_profile}")
    basis = validate_guarded_job(job)
    guarded = basis is not None
    config=config_from_job(job); universe=resolve_universe(config.universe_name); symbols=set(universe)
    if guarded:
        if source_sha256.lower() != job["dataset_sha256"]["bars_csv"].lower():
            raise ValueError("guarded historical bars SHA-256 does not match the job declaration")
        costs = config.cost_ladder_bps
        if (not math.isfinite(config.initial_cash) or not 0 <= config.no_trade_band < 1
                or not costs or any(not 0 <= cost < 10000 for cost in costs)
                or len(set(costs)) != len(costs) or config.primary_cost_bps not in costs):
            raise ValueError("invalid guarded historical cash, band, or cost ladder")
    raw_dates,bars=load_daily_bars(bars_path,symbols,daily_only=guarded)
    integrity = None
    if guarded:
        if progress_callback:
            progress_callback({"stage": "checking_historical_price_basis"})
        integrity = {
            "price_basis": audit_price_basis(raw_dates, bars, universe, basis),
            "fill_policy": "cash-only; sell first; prorate eligible buys net of fees",
            "forward_ledger_eligible": False,
            "broker_orders_enabled": False,
            "paths": [],
        }
    dates,coverage=_validated_calendar(raw_dates,bars,universe,config)
    scored_start=coverage["scored_start"]
    # Full daily histories at every cost dominated peak memory for larger
    # tournaments. Spool the complete export and each cost path to disk, while
    # retaining only the primary-cost path used by downstream diagnostics.
    spool = tempfile.TemporaryDirectory(prefix="tier1-daily-")
    spool_root = Path(spool.name)
    all_daily_path = spool_root / "tier1_daily.csv"
    cost_daily_paths = {
        float(cost): spool_root / f"daily-{float(cost):g}bps.csv"
        for cost in config.cost_ladder_bps
    }
    all_daily=[]; all_trades=[]; scorecards=[]; period_scorecards=[]
    tasks=[(s,c) for c in config.cost_ladder_bps for s in config.strategy_names]
    for index,(strategy,cost) in enumerate(tasks,1):
        daily,trades=_simulate(strategy,dates,bars,config,float(cost),scored_start,cash_only=guarded); metrics=_metrics(daily,config.initial_cash)
        if integrity is not None:
            integrity["paths"].append({
                "strategy": strategy, "cost_bps": float(cost),
                "minimum_cash": min(row["cash"] for row in daily),
                "cash_scaled_sessions": sum(row["unfilled_buy_notional"] > 1e-8 for row in daily),
            })
        _append_csv(all_daily_path, daily)
        _append_csv(cost_daily_paths[float(cost)], daily)
        if float(cost) == float(config.primary_cost_bps):
            all_daily.extend(daily)
        all_trades.extend(trades)
        scorecards.append({"strategy":strategy,"cost_bps":float(cost),**metrics,"turnover":sum(abs(r["notional"]) for r in trades)/config.initial_cash,"trade_count":len(trades)})
        periods = [("full", None, None)]
        if config.discovery_end_date:
            periods.extend([
                ("discovery", None, config.discovery_end_date),
                ("holdout", config.holdout_start_date, None),
            ])
        for period, start, end in periods:
            period_scorecards.append({
                "strategy": strategy, "cost_bps": float(cost), "period": period,
                "period_start": start, "period_end": end,
                **_period_metrics(daily, config.initial_cash, start, end),
            })
        if progress_callback: progress_callback({"stage":"tier1_strategy_tournament","stage_completed_rows":index,"stage_total_rows":len(tasks),"stage_percent_complete":round(index/len(tasks)*100,2)})
    promotion_period = "holdout" if config.holdout_start_date else "full"
    primary={r["strategy"]:r for r in period_scorecards if r["cost_bps"]==config.primary_cost_bps and r["period"]==promotion_period}
    promotions=_promotion_gate_rows(period_scorecards,config,promotion_period)
    rolling_scorecards=_rolling_scorecards(all_daily,config)
    cost_path_audit=_cost_path_audit(scorecards,all_trades,config)
    walk_forward_scorecards=_walk_forward_scorecards(all_daily,config)
    regime_scorecards=_regime_scorecards(all_daily,dates,bars,config)
    turning_point_enabled = any(
        strategy.startswith("TURNING_POINT_") for strategy in config.strategy_names
    )
    turning_point_labels = []
    turning_point_episodes = []
    turning_point_attribution = []
    turning_point_episode_returns = []
    if turning_point_enabled:
        turning_point_labels = causal_turning_point_labels(
            dates, bars, config.benchmark_symbol, scored_start,
        )
        for cost in config.cost_ladder_bps:
            cost = float(cost)
            daily_at_cost = (
                all_daily if cost == float(config.primary_cost_bps)
                else _read_daily_spool(cost_daily_paths[cost])
            )
            (episodes, attribution, episode_returns) = turning_point_cycle_scorecards(
                daily_at_cost, turning_point_labels, config.initial_cash,
                benchmark_strategy="SPY_BUY_HOLD", cost_bps=cost,
            )
            if not turning_point_episodes:
                turning_point_episodes = episodes
            turning_point_attribution.extend(attribution)
            turning_point_episode_returns.extend(episode_returns)
    state_universe = resolve_universe(
        config.market_state_universe_name or config.universe_name
    )
    missing_state_symbols = sorted(set(state_universe) - set(universe))
    if missing_state_symbols:
        raise ValueError(
            "market-state universe must be contained in the strategy data universe: "
            f"{missing_state_symbols}"
        )
    literature_cross_asset_diagnostics = any(
        strategy in {
            "LITERATURE_UP_LOW_VOL_RELATIVE_MOMENTUM",
            "LITERATURE_PANIC_REBOUND_GUARDED_MOMENTUM",
            "LITERATURE_12M_LONG_FLAT_TREND",
        }
        for strategy in config.strategy_names
    )
    diagnostic_symbols: tuple[str, ...] = ()
    if literature_cross_asset_diagnostics:
        missing_diagnostic_symbols = sorted(
            set(LITERATURE_CROSS_ASSET_SYMBOLS) - set(universe)
        )
        if missing_diagnostic_symbols:
            raise ValueError(
                "literature Stage A cross-asset diagnostics require their frozen "
                f"roster in the strategy universe: {missing_diagnostic_symbols}"
            )
        diagnostic_symbols = LITERATURE_CROSS_ASSET_SYMBOLS
    market_conditions=causal_market_conditions(
        dates, bars, state_universe, benchmark=config.benchmark_symbol,
        diagnostic_symbols=diagnostic_symbols,
    )
    condition_rows,condition_pair_rows=condition_scorecards(
        all_daily,market_conditions,config.primary_cost_bps
    )
    state_labels,state_episodes,state_attribution,state_episode_returns=market_state_scorecards(
        all_daily,market_conditions,config.primary_cost_bps
    )
    (state_periods,state_inference,state_costs,state_transitions,state_folds,
     state_fold_recurrence,state_transition_horizons,state_survival)=state_validation_outputs(
        all_daily,market_conditions,config.cost_ladder_bps,config.primary_cost_bps,
        config.discovery_end_date,config.holdout_start_date,
        fold_sessions=config.walk_forward_test_sessions,
        progress_callback=progress_callback,
        daily_for_cost=lambda cost: _read_daily_spool(cost_daily_paths[float(cost)]),
    )
    (hierarchy_periods, hierarchy_inference, hierarchy_costs,
     hierarchy_folds, hierarchy_recurrence, hierarchy_survival) = ([], [], [], [], [], [])
    if config.hierarchical_state_validation:
        (hierarchy_periods,hierarchy_inference,hierarchy_costs,hierarchy_folds,
         hierarchy_recurrence,hierarchy_survival)=hierarchical_state_validation_outputs(
            all_daily,market_conditions,config.cost_ladder_bps,config.primary_cost_bps,
            config.discovery_end_date,config.holdout_start_date,
            fold_sessions=config.walk_forward_test_sessions,
            progress_callback=progress_callback,
            daily_for_cost=lambda cost: _read_daily_spool(cost_daily_paths[float(cost)]),
        )
    pairwise_summary=_pairwise_summary(period_scorecards,rolling_scorecards,walk_forward_scorecards,config)
    extended_diagnostics = config.diagnostic_profile == "full"
    (state_actionability_sessions, state_actionability_summary,
     state_actionability_segments, downside_event_sessions,
     downside_event_summary, downside_event_overlap, event_rows,
     event_summary, event_horizons, event_conditions, breakout_opportunities,
     breakout_opportunity_summary, evidence_matrix, tactical_comparisons,
     tactical_summary, baseline_leaderboard, defensive_comparisons,
     tactical_horizon_comparisons, tactical_horizon_summary,
     locked_tactical_validation, defensive_distinctness, baseline_era_details,
     baseline_era_recurrence, baseline_confirmation_sensitivity,
     generation_candidate_map) = ([],) * 25
    transition_timing_rows = ()
    if extended_diagnostics:
        (state_actionability_sessions, state_actionability_summary,
         state_actionability_segments) = build_state_actionability_diagnostics(
            all_daily, market_conditions, config.primary_cost_bps,
            benchmark_strategy="SPY_BUY_HOLD",
        )
        (downside_event_sessions, downside_event_summary,
         downside_event_overlap) = build_downside_event_diagnostics(
            all_daily, market_conditions, config.primary_cost_bps,
            benchmark_strategy="SPY_BUY_HOLD",
        )
        if progress_callback:
            progress_callback({"stage":"building_event_diagnostics","stage_completed_rows":0,
                               "stage_total_rows":len(config.strategy_names),"stage_percent_complete":0.0})
        event_rows,event_summary,event_horizons,event_conditions=build_event_diagnostics(
            dates, bars, config, scored_start, market_conditions, _targets
        )
        breakout_opportunities,breakout_opportunity_summary=build_breakout_opportunity_diagnostics(
            dates,bars,config,scored_start,state_labels,_targets,SECTOR_ETFS
        )
        if progress_callback:
            progress_callback({"stage":"building_event_diagnostics",
                               "stage_completed_rows":len(config.strategy_names),
                               "stage_total_rows":len(config.strategy_names),"stage_percent_complete":100.0})
        baseline_strategy = job.get("research_evaluation", {}).get(
            "baseline_strategy", "CROSS_ASSET_RELATIVE_MOMENTUM_DEFENSIVE"
        )
        if baseline_strategy not in config.strategy_names:
            baseline_strategy = "SPY_BUY_HOLD"
        evidence_matrix,tactical_comparisons,tactical_summary=build_role_aware_evidence(
            config,scorecards,period_scorecards,state_periods,state_survival,event_rows,
            state_labels,all_daily,STRATEGY_CONCEPT_FAMILIES,baseline_strategy
        )
        baseline_leaderboard=build_baseline_state_leaderboard(
            config,state_periods,state_survival,baseline_strategy
        )
        defensive_comparisons=build_defensive_baseline_comparisons(
            config,state_periods,state_costs,baseline_strategy
        )
        tactical_horizon_comparisons,tactical_horizon_summary=build_tactical_horizon_comparisons(
            config,event_rows,state_labels,all_daily,baseline_strategy
        )
        locked_tactical_validation=build_locked_tactical_validation(
            config,tactical_horizon_comparisons,
            job.get("research_evaluation",{}).get("locked_tactical_hypotheses",[])
        )
        defensive_distinctness=build_defensive_distinctness(
            config,all_daily,all_trades,state_labels
        )
        baseline_era_details,baseline_era_recurrence=build_baseline_era_recurrence(
            config,all_daily,state_labels
        )
        baseline_confirmation_sensitivity=build_baseline_confirmation_sensitivity(
            config,all_daily,market_conditions
        )
        generation_candidate_map=build_generation_candidate_map(
            config,baseline_confirmation_sensitivity,baseline_era_recurrence,
            locked_tactical_validation,defensive_comparisons
        )
        transition_timing_rows = iter_state_transition_timing(
            config, all_daily, market_conditions, progress_callback=progress_callback
        )
    declaration=validate_experiment_declaration(job.get("experiment"))
    manifest={"created_at":datetime.now(UTC).isoformat(),"engine":"tier1_etf_daily","source_path":str(bars_path),"source_sha256":source_sha256,"config":asdict(config),"coverage":coverage,"universe":universe_metadata(config.universe_name,tuple(sorted(symbols))),"market_state_universe":universe_metadata(config.market_state_universe_name or config.universe_name,state_universe),"hypothesis_registry":registry_snapshot(),"experiment":declaration,"execution_semantics":"warm-up excluded; signal at close and fill at next available open on validated common sessions","strategies":list(config.strategy_names),"daily_strategy_interface":{"version":1,"validation":"long-only finite weights, no leverage, universe membership","specifications":_daily_strategy_registry().snapshot(config.strategy_names)},"market_state_validation":{"version":5,"canonical_universe":config.market_state_universe_name or config.universe_name,"periods":"full, discovery, and untouched chronological holdout","fold_sessions":config.walk_forward_test_sessions,"uncertainty":"deterministic 2,000-draw whole-episode bootstrap","multiplicity":"Benjamini-Hochberg false-discovery-rate correction independently within each period and hierarchy level or transition horizon","transition_definition":"causally pending or newly confirmed state change; confirmation sensitivity at 1, 3, 5, and 10 sessions; post-confirmation horizons are 1, 2, 3, 5, and 10 sessions","confirmation_sensitivity_sessions":list(CONFIRMATION_WINDOWS),"cost_sensitivity_bps":list(config.cost_ladder_bps),"hierarchical_evidence":{"enabled":config.hierarchical_state_validation,"levels":["trend_volatility","trend_breadth","trend"],"effect":"diagnostic corroboration only; detailed labels remain preserved and no parent result authorizes routing"},"candidate_map_effect":"retains challengers and summarizes evidence only","survival_statuses":"insufficient, failed gates, historically promising, chronologically recurring, or cost robust awaiting forward validation","routing_effect":"none"},"promotion_policy":"diagnostic gate only; shadow approval requires untouched holdout and stability tests"}
    manifest["market_condition_diagnostics"] = {
        "cross_asset_trend_enabled": bool(diagnostic_symbols),
        "cross_asset_trend_symbols": list(diagnostic_symbols),
        "directional_magnitude": (
            "mean absolute lagged 252-session total return over the exact frozen roster"
        ),
        "correlation": (
            "mean pairwise correlation of lagged 60-session daily returns over the exact frozen roster"
        ),
        "bucket_method": "causal expanding-history quintiles",
        "canonical_market_state_effect": "none",
    }
    manifest["turning_point_cycle_diagnostics"] = {
        "enabled": turning_point_enabled,
        "definition": TURNING_POINT_CYCLE_DEFINITION,
        "canonical_market_state_effect": "none",
        "promotion_effect": "diagnostic only",
    }
    manifest["artifact_profile"] = artifact_profile
    if integrity is not None:
        manifest["engine"] = GUARDED_ENGINE
        manifest["research_integrity"] = integrity
        manifest["execution_semantics"] += "; cash-only execution with fees reserved"
    archive_path.parent.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(archive_path,"w",zipfile.ZIP_DEFLATED,compresslevel=1) as bundle:
        bundle._artifact_allowlist = ARTIFACT_PROFILES[artifact_profile]
        bundle.write(all_daily_path,arcname="tier1_daily.csv"); _write_csv(bundle,"tier1_trades.csv",all_trades); _write_csv(bundle,"tier1_cost_ladder_scorecard.csv",scorecards); _write_csv(bundle,"tier1_cost_path_audit.csv",cost_path_audit); _write_csv(bundle,"tier1_period_scorecard.csv",period_scorecards); _write_csv(bundle,"tier1_promotion_gates.csv",promotions); _write_csv(bundle,"tier1_rolling_window_scorecard.csv",rolling_scorecards); _write_csv(bundle,"tier1_walk_forward_scorecard.csv",walk_forward_scorecards); _write_csv(bundle,"tier1_regime_scorecard.csv",regime_scorecards); _write_csv(bundle,"tier1_turning_point_cycle_labels.csv",turning_point_labels); _write_csv(bundle,"tier1_turning_point_cycle_episodes.csv",turning_point_episodes); _write_csv(bundle,"tier1_turning_point_cycle_attribution.csv",turning_point_attribution); _write_csv(bundle,"tier1_turning_point_cycle_episode_returns.csv",turning_point_episode_returns); _write_csv(bundle,"tier1_market_conditions.csv",list(market_conditions.values())); _write_csv(bundle,"tier1_condition_scorecard.csv",condition_rows); _write_csv(bundle,"tier1_condition_pair_scorecard.csv",condition_pair_rows); _write_csv(bundle,"tier1_market_state_labels.csv",state_labels); _write_csv(bundle,"tier1_market_state_episodes.csv",state_episodes); _write_csv(bundle,"tier1_market_state_attribution.csv",state_attribution); _write_csv(bundle,"tier1_market_state_episode_returns.csv",state_episode_returns); _write_csv(bundle,"tier1_market_state_period_scorecard.csv",state_periods); _write_csv(bundle,"tier1_market_state_inference.csv",state_inference); _write_csv(bundle,"tier1_market_state_cost_sensitivity.csv",state_costs); _write_csv(bundle,"tier1_market_state_transition_scorecard.csv",state_transitions); _write_csv(bundle,"tier1_market_state_chronological_folds.csv",state_folds); _write_csv(bundle,"tier1_market_state_fold_recurrence.csv",state_fold_recurrence); _write_csv(bundle,"tier1_market_state_transition_horizons.csv",state_transition_horizons); _write_csv(bundle,"tier1_hypothesis_survival.csv",state_survival); _write_csv(bundle,"tier1_market_state_hierarchy_period_scorecard.csv",hierarchy_periods); _write_csv(bundle,"tier1_market_state_hierarchy_inference.csv",hierarchy_inference); _write_csv(bundle,"tier1_market_state_hierarchy_cost_sensitivity.csv",hierarchy_costs); _write_csv(bundle,"tier1_market_state_hierarchy_chronological_folds.csv",hierarchy_folds); _write_csv(bundle,"tier1_market_state_hierarchy_fold_recurrence.csv",hierarchy_recurrence); _write_csv(bundle,"tier1_market_state_hierarchy_survival.csv",hierarchy_survival); _write_csv(bundle,"tier1_state_actionability_sessions.csv",state_actionability_sessions); _write_csv(bundle,"tier1_state_actionability_summary.csv",state_actionability_summary); _write_csv(bundle,"tier1_state_actionability_episode_segments.csv",state_actionability_segments); _write_csv(bundle,"tier1_downside_event_sessions.csv",downside_event_sessions); _write_csv(bundle,"tier1_downside_event_summary.csv",downside_event_summary); _write_csv(bundle,"tier1_downside_event_overlap.csv",downside_event_overlap); _write_csv(bundle,"tier1_pairwise_summary.csv",pairwise_summary); _write_csv(bundle,"tier1_event_diagnostics.csv",event_rows); _write_csv(bundle,"tier1_event_summary.csv",event_summary); _write_csv(bundle,"tier1_event_horizon_summary.csv",event_horizons); _write_csv(bundle,"tier1_event_condition_summary.csv",event_conditions); _write_csv(bundle,"tier1_breakout_opportunities.csv",breakout_opportunities); _write_csv(bundle,"tier1_breakout_opportunity_summary.csv",breakout_opportunity_summary); _write_csv(bundle,"tier1_role_aware_evidence.csv",evidence_matrix); _write_csv(bundle,"tier1_tactical_baseline_comparisons.csv",tactical_comparisons); _write_csv(bundle,"tier1_tactical_override_summary.csv",tactical_summary); _write_csv(bundle,"tier1_baseline_state_leaderboard.csv",baseline_leaderboard); _write_csv(bundle,"tier1_defensive_baseline_comparisons.csv",defensive_comparisons); _write_csv(bundle,"tier1_tactical_horizon_comparisons.csv",tactical_horizon_comparisons); _write_csv(bundle,"tier1_tactical_horizon_summary.csv",tactical_horizon_summary); _write_csv(bundle,"tier1_locked_tactical_validation.csv",locked_tactical_validation); _write_csv(bundle,"tier1_defensive_distinctness.csv",defensive_distinctness); _write_csv(bundle,"tier1_baseline_era_details.csv",baseline_era_details); _write_csv(bundle,"tier1_baseline_era_recurrence.csv",baseline_era_recurrence); _write_csv(bundle,"tier1_baseline_confirmation_sensitivity.csv",baseline_confirmation_sensitivity); _write_csv(bundle,"tier1_state_transition_timing.csv",transition_timing_rows); _write_csv(bundle,"tier1_generation_candidate_map.csv",generation_candidate_map)
        _write_text_artifact(bundle,"tier1_turning_point_cycle_definition.json",json.dumps(TURNING_POINT_CYCLE_DEFINITION,indent=2))
        _write_text_artifact(bundle,"tier1_market_state_definition.json",json.dumps(STATE_DEFINITION,indent=2))
        _write_text_artifact(bundle,"tier1_manifest.json",json.dumps(manifest,indent=2,default=list)); _write_text_artifact(bundle,"tier1_summary.json",json.dumps({"primary_cost_bps":config.primary_cost_bps,"promotion_period":promotion_period,"scorecards":list(primary.values()),"promotion_gates":promotions},indent=2))
    spool.cleanup()
    return archive_path
