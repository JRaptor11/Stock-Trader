# Guarded historical daily ETF replay v1

Use `tier1_etf_daily_guarded_v1` for new research-only daily ETF jobs whose results may inform strategy selection. It is a different engine identity, not a restatement of a frozen forward run. The legacy `tier1_etf_daily` remains available for immutable replays and the existing forward maintenance jobs; it does not provide the guarantees below.

## Job contract

Alongside the existing strategy and evaluation settings, provide:

| Field | Required value |
|---|---|
| `engine` | `tier1_etf_daily_guarded_v1` |
| `dataset_sha256.bars_csv` | SHA-256 of the exact uploaded CSV bytes |
| `price_basis.kind` | `single_adjusted_source` or `mixed_adjusted_sources` |
| `artifact_profile` | `full` or omitted; forward profiles are rejected |

For a single adjusted source, provide `price_basis.provider` identifying the actual data source and adjustment feed. For mixed inputs, v1 requires named `left_provider` and `right_provider` and a single `handoff` containing `left_session`, `right_session`, and a possibly empty `splits` list. Each reviewed split entry has `symbol`, integer `ratio`, `last_pre_split_session`, `first_split_session`, and public HTTPS `evidence_url`. Scope the split entries to the job's universe. Split evidence must be reviewed by the operator; the worker does not visit the URL, infer a corporate action from prices alone, or accept unverified automatic repair.

For mixed input, the worker requires an adjacent observed handoff with coverage for every configured symbol. For each declared split, the worker checks that the ratio explains all four OHLC ratios at the handoff and that the right source already accounts for the actual split on adjacent sessions. It changes only the historical left segment's OHLC units and rejects remaining material handoff breaks. Both modes reject duplicate daily bars, invalid OHLC and unexplained split-like discontinuities spanning observed open and close. This is a fail-closed sanity check, not proof that every provider adjustment or corporate action is correct. Do not omit a known handoff or relabel a mixed series as single-source.

At the same next open and under the same no-trade band, eligible sells execute first. Eligible buys share the available cash after fees; the difference is recorded in `unfilled_buy_notional`. The worker reconciles opening equity against modeled fees before producing results. Volume is not rescaled; this daily engine does not use it to determine fills. A strategy may still underperform even if all data and execution checks pass.

## Acceptance check

For a bounded canary, keep enough history for the strategy's unchanged warm-up and enough sessions on both sides of the reviewed boundary, with a small roster. Check the result's raw and normalized SHA-256, common calendar, minimum cash and cash scaling at each cost, and compare the daily output with a known corrected reference. The manifest marks the result ineligible for frozen forward ledgers and broker orders disabled. An old-engine result is not eligible for this guarded historical evidence lane simply because it has the same strategy names.

The December 2 local canary used 316 source sessions, SPY and Value/Quality at 10 and 20 bps, and the reviewed October 26 QUAL/MTUM price-basis handoff. All four 63-session scored paths agreed with the earlier independently corrected replay, and no path had negative cash. Input and output were under 1 MiB each. The local check made no uploads; its Windows memory is not a measurement of hosted capacity. Do not treat that inspected sample as fresh strategy validation.
