import csv
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from research.tier1_etf_replay import Tier1Config, _simulate, load_daily_bars, run_tier1_job
from research.tier1_forward_ledger import _load_archive_rows
from research.tier1_research_integrity import (
    ENGINE, PRICE_FIELDS, audit_price_basis, cash_rebalance, validate_guarded_job,
)
from research.universes import resolve_universe


def mark(value):
    return dict.fromkeys(PRICE_FIELDS, float(value))


def seam_fixture():
    dates = ["2026-10-23", "2026-10-26", "2026-11-04", "2026-11-05"]
    bars = {day: {"SPY": mark(100), "QUAL": mark(price)}
            for day, price in zip(dates, [224, 56.25, 58, 58.25])}
    basis = {"kind": "mixed_adjusted_sources", "left_provider": "A", "right_provider": "B",
             "handoff": {"left_session": dates[0], "right_session": dates[1], "splits": [{
                 "symbol": "QUAL", "ratio": 4, "last_pre_split_session": dates[2],
                 "first_split_session": dates[3], "evidence_url": "https://example.org/split",
             }]}}
    return dates, bars, basis


def job_for(digest):
    return {
        "engine": ENGINE, "dataset_sha256": {"bars_csv": digest},
        "price_basis": {"kind": "single_adjusted_source", "provider": "test fixture"},
        "tier1_config": {
            "strategy_names": ["SPY_BUY_HOLD"], "cost_ladder_bps": [10, 20],
            "momentum_lookbacks_days": [2], "trend_lookback_days": 2,
            "volatility_lookback_days": 2, "diagnostic_profile": "baseline_core",
        },
    }


class GuardedTier1Tests(unittest.TestCase):
    def test_declaration_requires_explicit_engine_digest_basis_and_research_profile(self):
        good = job_for("f" * 64)
        self.assertEqual(good["price_basis"], validate_guarded_job(good))
        with self.assertRaisesRegex(ValueError, "forward ledger"):
            validate_guarded_job({**good, "artifact_profile": "forward_ledger"})
        with self.assertRaisesRegex(ValueError, "requires tier1_etf_daily_guarded"):
            validate_guarded_job({**good, "engine": "tier1_etf_daily"})
        with self.assertRaisesRegex(ValueError, "requires price_basis|requires a price_basis"):
            validate_guarded_job({**good, "price_basis": None})
        with self.assertRaisesRegex(ValueError, "requires dataset_sha256"):
            validate_guarded_job({**good, "dataset_sha256": {}})
        self.assertIsNone(validate_guarded_job({"engine": "tier1_etf_daily", "artifact_profile": "forward_ledger"}))

    def test_normalizes_verified_split_only_on_left_side(self):
        dates, bars, basis = seam_fixture()
        job = {**job_for("f" * 64), "price_basis": basis}
        self.assertEqual(basis, validate_guarded_job(job))
        result = audit_price_basis(dates, bars, ("QUAL", "SPY"), basis)
        self.assertEqual(56, bars[dates[0]]["QUAL"]["open"])
        self.assertEqual(56.25, bars[dates[1]]["QUAL"]["open"])
        self.assertEqual(100, bars[dates[0]]["SPY"]["open"])
        self.assertEqual(64, len(result["normalized_ohlc_sha256"]))

    def test_missing_or_incorrect_split_cannot_be_silently_used(self):
        dates, bars, basis = seam_fixture()
        with self.assertRaisesRegex(ValueError, "split-like discontinuity"):
            audit_price_basis(dates, bars, ("QUAL", "SPY"), {"kind": "single_adjusted_source"})
        basis["handoff"]["splits"][0]["ratio"] = 3
        with self.assertRaisesRegex(ValueError, "does not explain"):
            audit_price_basis(dates, bars, ("QUAL", "SPY"), basis)
        dates, bars, basis = seam_fixture()
        bars[dates[-1]]["QUAL"] = mark(14.5)
        with self.assertRaisesRegex(ValueError, "not consistently adjusted"):
            audit_price_basis(dates, bars, ("QUAL", "SPY"), basis)

    def test_handoff_coverage_gaps_and_invalid_marks_fail(self):
        dates, bars, basis = seam_fixture()
        basis["handoff"]["right_session"] = dates[2]
        with self.assertRaisesRegex(ValueError, "adjacent observed sessions"):
            audit_price_basis(dates, bars, ("QUAL", "SPY"), basis)
        dates, bars, basis = seam_fixture()
        bars[dates[1]].pop("SPY")
        with self.assertRaisesRegex(ValueError, "missing required symbols"):
            audit_price_basis(dates, bars, ("QUAL", "SPY"), basis)
        dates, bars, basis = seam_fixture()
        bars[dates[0]]["SPY"]["open"] = float("nan")
        with self.assertRaisesRegex(ValueError, "nonfinite OHLC"):
            audit_price_basis(dates, bars, ("QUAL", "SPY"), basis)

    def test_duplicate_daily_bar_rejected_only_on_guarded_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bars.csv"
            path.write_text(
                "timestamp,symbol,open,high,low,close\n"
                "2026-01-02T00:00:00Z,SPY,100,101,99,100\n"
                "2026-01-02T01:00:00Z,SPY,100,101,99,100\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "one daily bar"):
                load_daily_bars(path, {"SPY"}, daily_only=True)
            self.assertEqual(["2026-01-02"], load_daily_bars(path, {"SPY"})[0])

    def test_band_skipped_sells_cannot_fund_expensive_buys(self):
        starting = {"A": 501, "B": 501, "C": 499}
        cash, shares, fills, unfilled = cash_rebalance(
            0, starting, {"A": 1, "B": 1, "C": 1, "D": 1},
            {"A": 0.327, "B": 0.327, "C": 0.30, "D": 0.046}, 20, .02,
        )
        self.assertEqual(501, shares["A"])
        self.assertEqual(501, shares["B"])
        self.assertGreater(unfilled, 0)
        self.assertGreaterEqual(cash, 0)
        self.assertAlmostEqual(1501 - sum(t[2] for t in fills), cash + sum(shares.values()))
        self.assertLess(fills[0][1], 0)

    def test_frozen_signal_to_next_open_and_legacy_compatibility(self):
        config = Tier1Config()
        universe = resolve_universe(config.universe_name)
        dates = ["2024-01-30", "2024-01-31", "2024-02-01", "2024-02-02"]
        bars = {day: {s: mark(100 + i * 10) for s in universe} for i, day in enumerate(dates)}
        def target(name, histories, cfg):
            return {"SPY": 1} if histories["SPY"][-1] < 120 else {"SHY": 1}
        guard, trades = _simulate("SPY_BUY_HOLD", dates, bars, config, 10, dates[1], target, cash_only=True)
        original, _ = _simulate("SPY_BUY_HOLD", dates, bars, config, 10, dates[1], target)
        self.assertEqual(dates[1], trades[0]["date"])
        self.assertEqual(dates[-1], next(t["date"] for t in trades if t["symbol"] == "SHY"))
        self.assertEqual(-100, original[0]["cash"])
        self.assertNotIn("unfilled_buy_notional", original[0])
        self.assertTrue(all(row["cash"] >= 0 for row in guard))
        self.assertGreater(guard[0]["unfilled_buy_notional"], 0)

    def test_archive_contract_and_frozen_ledger_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bars, archive = root / "bars.csv", root / "result.zip"
            with bars.open("w", newline="", encoding="utf-8") as data:
                writer = csv.writer(data)
                writer.writerow(["timestamp", "symbol", *PRICE_FIELDS])
                for idx in range(1, 15):
                    for symbol in resolve_universe(Tier1Config().universe_name):
                        writer.writerow([f"2024-01-{idx:02}T00:00:00Z", symbol, *([100 + idx] * 4)])
            digest = hashlib.sha256(bars.read_bytes()).hexdigest()
            job = job_for(digest)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                run_tier1_job(job, bars, archive, "f" * 64)
            self.assertFalse(archive.exists())
            run_tier1_job(job, bars, archive, digest)
            with zipfile.ZipFile(archive) as bundle:
                manifest = json.loads(bundle.read("tier1_manifest.json"))
                rows = list(csv.DictReader(io.StringIO(bundle.read("tier1_daily.csv").decode())))
            self.assertEqual(ENGINE, manifest["engine"])
            self.assertEqual(digest, manifest["source_sha256"])
            self.assertTrue(all(float(row["cash"]) >= 0 for row in rows))
            self.assertEqual(
                [r["date"] for r in rows if float(r["cost_bps"]) == 10],
                [r["date"] for r in rows if float(r["cost_bps"]) == 20],
            )
            with self.assertRaisesRegex(ValueError, "cannot feed a frozen forward ledger"):
                _load_archive_rows(archive, "SPY_BUY_HOLD")
