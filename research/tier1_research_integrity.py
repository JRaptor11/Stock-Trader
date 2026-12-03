"""Price-basis and cash invariants for the versioned historical ETF engine."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date
from urllib.parse import urlsplit


ENGINE = "tier1_etf_daily_guarded_v1"
LEGACY_ENGINE = "tier1_etf_daily"
PRICE_FIELDS = ("open", "high", "low", "close")
SEAM_TOLERANCE = 0.15
SPLIT_TOLERANCE = 0.08
SPLIT_FACTORS = (2, 3, 4, 5, 8, 10, 20)


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def engine_name(job: dict) -> str:
    return str(job.get("engine") or "intraday_replay").strip().lower()


def _day(value: object) -> str:
    _require(isinstance(value, str), "price basis dates must be YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("price basis dates must be YYYY-MM-DD") from exc
    _require(parsed.isoformat() == value, "price basis dates must be YYYY-MM-DD")
    return value


def validate_guarded_job(job: dict) -> dict | None:
    """Validate metadata before admission; a legacy engine cannot claim the guard."""
    mode = engine_name(job)
    if mode != ENGINE:
        _require("price_basis" not in job, f"price_basis requires {ENGINE}")
        return None

    _require(str(job.get("artifact_profile") or "full") == "full",
             "guarded research results cannot use a forward ledger artifact profile")
    hashes = job.get("dataset_sha256")
    _require(isinstance(hashes, dict) and isinstance(hashes.get("bars_csv"), str)
             and re.fullmatch("[a-fA-F0-9]{64}", hashes["bars_csv"]) is not None,
             "guarded research requires dataset_sha256.bars_csv")
    basis = job.get("price_basis")
    _require(isinstance(basis, dict), "guarded research requires a price_basis declaration")
    kind = basis.get("kind")
    _require(kind in ("single_adjusted_source", "mixed_adjusted_sources"),
             "unsupported adjusted price basis")
    if kind == "single_adjusted_source":
        provider = basis.get("provider")
        _require(set(basis) == {"kind", "provider"} and isinstance(provider, str)
                 and 0 < len(provider.strip()) <= 160, "a single adjusted source requires one provider")
        return basis

    _require(set(basis) == {"kind", "left_provider", "right_provider", "handoff"},
             "mixed adjusted sources require one declared handoff in guarded v1")
    for key in ("left_provider", "right_provider"):
        provider = basis[key]
        _require(isinstance(provider, str) and 0 < len(provider.strip()) <= 160,
                 "mixed adjusted sources require named providers")
    seam = basis["handoff"]
    _require(isinstance(seam, dict) and set(seam) == {"left_session", "right_session", "splits"},
             "handoff requires two dates and explicit split records")
    left, right = _day(seam["left_session"]), _day(seam["right_session"])
    splits = seam["splits"]
    _require(left < right and isinstance(splits, list) and len(splits) <= 32,
             "invalid price-basis handoff dates or split count")
    seen = set()
    for split in splits:
        _require(isinstance(split, dict) and set(split) == {
            "symbol", "ratio", "last_pre_split_session", "first_split_session", "evidence_url",
        }, "invalid split record")
        symbol = split["symbol"]
        _require(isinstance(symbol, str) and re.fullmatch("[A-Z][A-Z0-9.-]{0,15}", symbol)
                 and symbol not in seen, "invalid or duplicate split symbol")
        seen.add(symbol)
        ratio = split["ratio"]
        _require(type(ratio) is int and ratio in SPLIT_FACTORS, "unsupported split ratio")
        pre, ex = _day(split["last_pre_split_session"]), _day(split["first_split_session"])
        _require(right <= pre < ex, "split dates must be after the source handoff")
        url = split["evidence_url"]
        _require(isinstance(url, str) and len(url) <= 512, "split requires reviewed evidence URL")
        parsed = urlsplit(url)
        _require(parsed.scheme == "https" and bool(parsed.hostname) and not parsed.username
                 and not parsed.password and not parsed.query and not parsed.fragment,
                 "split requires a public HTTPS evidence reference")
    return basis


def _ratios(before: dict, after: dict) -> tuple[float, ...]:
    return tuple(after[key] / before[key] for key in PRICE_FIELDS)


def _suspicious_split(ratio: float) -> bool:
    return any(abs(ratio * factor - 1) <= SPLIT_TOLERANCE
               or abs(ratio / factor - 1) <= SPLIT_TOLERANCE for factor in SPLIT_FACTORS)


def audit_price_basis(dates: list[str], bars: dict, symbols: tuple[str, ...], basis: dict) -> dict:
    """Validate private in-memory bars, reconcile a reviewed seam, and hash the result."""
    seam = basis.get("handoff")
    adjusted = {}
    ratios = {}
    calendar = {day: index for index, day in enumerate(dates)}
    if seam is not None:
        left, right = seam["left_session"], seam["right_session"]
        _require(left in calendar and right in calendar and calendar[right] == calendar[left] + 1,
                 "declared price handoff must join adjacent observed sessions")
        _require(set(symbols) <= bars[left].keys() & bars[right].keys(),
                 "price handoff missing required symbols")
        adjusted = {split["symbol"]: split for split in seam["splits"]}
        _require(adjusted.keys() <= bars[left].keys(),
                 "split declaration contains a symbol outside the scored universe")

    for day in dates:
        for symbol, mark in bars[day].items():
            _require(all(math.isfinite(mark[key]) and mark[key] > 0 for key in PRICE_FIELDS),
                     f"nonpositive or nonfinite OHLC: {symbol} {day}")
            _require(mark["low"] <= min(mark["open"], mark["close"])
                     <= max(mark["open"], mark["close"]) <= mark["high"],
                     f"inconsistent OHLC: {symbol} {day}")

    if seam is not None:
        for symbol, split in adjusted.items():
            pre, ex = split["last_pre_split_session"], split["first_split_session"]
            ratio = split["ratio"]
            _require(pre in calendar and ex in calendar and calendar[ex] == calendar[pre] + 1
                     and symbol in bars[pre] and symbol in bars[ex],
                     f"missing adjacent split verification bars: {symbol}")
            _require(all(abs(value - 1) <= SEAM_TOLERANCE
                         for value in _ratios(bars[pre][symbol], bars[ex][symbol])),
                     f"right segment is not consistently adjusted across the split: {symbol}")
            original = _ratios(bars[left][symbol], bars[right][symbol])
            _require(all(abs(value * ratio - 1) <= SPLIT_TOLERANCE for value in original),
                     f"reviewed split ratio does not explain the source handoff: {symbol}")
            ratios[symbol] = {"original": dict(zip(PRICE_FIELDS, original))}
        for day in dates[:calendar[left] + 1]:
            for symbol, split in adjusted.items():
                if symbol in bars[day]:
                    mark = bars[day][symbol]
                    for key in PRICE_FIELDS:
                        mark[key] /= split["ratio"]
        for symbol in symbols:
            current = _ratios(bars[left][symbol], bars[right][symbol])
            _require(all(abs(value - 1) <= SEAM_TOLERANCE for value in current),
                     f"unreconciled source handoff: {symbol} {left} to {right}")
            ratios.setdefault(symbol, {})["normalized"] = dict(zip(PRICE_FIELDS, current))

    digest = hashlib.sha256()
    previous = {}
    for day in dates:
        for symbol, mark in bars[day].items():
            if symbol in previous:
                prior_day, old_mark = previous[symbol]
                # Both open and close must support the anomaly, avoiding an
                # isolated intraday extreme as the reason for rejection.
                if (_suspicious_split(mark["open"] / old_mark["open"])
                        and _suspicious_split(mark["close"] / old_mark["close"])):
                    raise ValueError(f"unreconciled split-like discontinuity: {symbol} {prior_day} to {day}")
            previous[symbol] = (day, mark)
        digest.update(json.dumps([day, bars[day]], sort_keys=True, separators=(",", ":"),
                                 allow_nan=False).encode("utf-8"))
        digest.update(b"\n")
    return {"declaration": basis, "normalized_ohlc_sha256": digest.hexdigest(),
            "handoff_ratios": ratios, "audited_symbols": len(symbols), "audited_sessions": len(dates)}


def cash_rebalance(cash: float, shares: dict, marks: dict, weights: dict,
                   cost_bps: float, band: float) -> tuple[float, dict, list, float]:
    """Apply the unchanged band; sell first, then prorate eligible buys net of fees."""
    _require(math.isfinite(cash) and cash >= 0 and 0 <= cost_bps < 10000 and 0 <= band < 1,
             "invalid cash, fee, or band")
    _require(all(math.isfinite(x) and x >= 0 for x in shares.values())
             and all(math.isfinite(x) and x >= 0 for x in weights.values())
             and sum(weights.values()) <= 1 + 1e-9, "long-only non-leveraged targets required")
    symbols = sorted(shares.keys() | weights.keys())
    _require(all(s in marks and math.isfinite(marks[s]) and marks[s] > 0 for s in symbols),
             "invalid or missing opening mark")
    positions = dict(shares)
    opening = cash + sum(shares[s] * marks[s] for s in sorted(shares))
    _require(opening > 0 and math.isfinite(opening), "invalid opening equity")
    deltas = {s: opening * weights.get(s, 0) - positions.get(s, 0) * marks[s] for s in symbols}
    active = {s: delta for s, delta in deltas.items() if delta and abs(delta) / max(opening, 1) >= band}
    fee = cost_bps / 10000
    fills = []
    for s, delta in active.items():
        if delta < 0:
            cost = abs(delta) * fee
            cash -= delta + cost
            positions[s] += delta / marks[s]
            fills.append((s, delta, cost))
    requested = sum(delta for delta in active.values() if delta > 0)
    scale = min(1, cash / (requested * (1 + fee))) if requested else 1
    for s, delta in active.items():
        if delta > 0 and scale > 0:
            notional = delta * scale
            cost = notional * fee
            cash -= notional + cost
            positions[s] = positions.get(s, 0) + notional / marks[s]
            fills.append((s, notional, cost))
    epsilon = max(1e-8, 1e-12 * opening)
    _require(cash >= -epsilon and all(q >= -1e-9 for q in positions.values()),
             "cash or position invariant failed")
    cash = max(0.0, cash)
    positions = {s: q for s, q in positions.items() if q > 1e-10}
    residual = cash + sum(q * marks[s] for s, q in positions.items()) - (opening - sum(c for _, _, c in fills))
    _require(abs(residual) <= epsilon, "opening equity/fee reconciliation failed")
    return cash, positions, fills, requested * (1 - scale)
