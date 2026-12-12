# Scanner 5 — clean basket-to-signal engine

## Scope and preserved infrastructure
- Kraken Futures only. No spot market, no order execution, and no imports from Scanner 7.97 or other scanner signal engines.
- The signal engine is rebuilt in `scanner5_engine.py`. Legacy signal-analysis code is not called or retained in `scanner.py`.
- Preserve the Telegram control panel, START/STOP, manual report, clear-today-signals control, state persistence, report archives, chart delivery, daily package, and 23:50 Tehran aggregate report.
- Keep BTC (`PF_XBTUSD`) and XAUT (`PF_XAUTUSD`) as permanent report-context symbols.
- A dedicated Telegram control-panel button displays the two separately ranked lists: six-hour movers (10 highest gains for BUY or 10 deepest declines for SELL) and six-hour ADX+ER (10 highest directional scores). Each displayed symbol has its own persistent remove button; automatic reports do not include basket lists or remove buttons.
- The manual report refreshes the display-only basket snapshot from the latest completed six-hour metrics using the latest BTC Impulse cross direction. If those metrics are incomplete, the previous complete list is preserved and clearly identified as stale rather than showing a partial ranking.
- Only one GitHub Actions workflow exists for Scanner 5. The workflow uses a shared concurrency group with `cancel-in-progress: true`, so a newly activated run cancels the previous active run rather than running a duplicate in parallel.

## Engine activation gate — BTC only
Both conditions must be true simultaneously:
1. BTC 1h LazyBear Impulse MACD MD crosses its SMA(9) signal line, and the cross confirmation is strictly less than five hours old. Only fully closed candles are used.
2. The latest confirmed/closed BTC 15m SMC order block (Internal or Swing, newest surviving block) has the same direction as the BTC cross.

If either condition fails, no altcoin basket scan or signal filter is run. The gate is not an asset-level filter.

## Two directional six-hour allowed Futures baskets
- The BTC 1h Impulse cross direction controls both candidate lists: BUY scans only upward six-hour movers and bullish ADX/ER contracts; SELL scans only downward six-hour movers and bearish ADX/ER contracts.
- Exclude BTC, XAUT, and symbols explicitly removed with a Telegram remove button from both lists.
- **Basket A — six-hour movers:** rank the ten largest positive six-hour returns for BUY, or the ten largest negative six-hour returns (largest absolute decline) for SELL.
- **Basket B — six-hour ADX+ER:** calculate Wilder ADX(14), +DI/-DI and signed Kaufman ER(14) from fully closed six-hour candles. BUY eligibility requires +DI > -DI and ER > 0. SELL eligibility requires -DI > +DI and ER < 0. Rank eligible contracts by \`ADX(14) × abs(ER(14))\), descending, and select up to ten. ADX alone is nondirectional; both DI dominance and ER sign are required to establish direction. No unrequested ADX/ER threshold is added.
- The six-hour bars are built from six consecutive, fully closed UTC 1h candles aligned to UTC 00:00/06:00/12:00/18:00. Six-hour return is the latest completed 6h close versus the preceding completed 6h close.
- **Allowed scan universe = union of Basket A and Basket B.** Deduplicate symbols appearing in both; retain both source labels. The union can contain up to twenty unique contracts. Every member enters the same four-filter sequential funnel; neither basket is a separate signal engine or an extra filter.
- Six-hour candle history is refreshed incrementally in batches of six contracts per 15-second scan cycle and cached for the current completed UTC six-hour window. A fresh window is not used for scanning until the universe refresh finishes; failed symbols are retried up to three times and then excluded from that window's ranking with a data-error record. Existing basket-entry clocks are preserved while a refresh is in progress.
- Preserve each contract's original entry timestamp while it remains continuously in the union; if it leaves and later re-enters, start a new timer. The 30-minute final-filter clock starts at the instant that individual symbol first enters the current allowed union.

## Four strictly sequential asset filters
Every stage receives only the previous stage's passed symbols. For each stage, report:
- input = previous stage output;
- rejected = input minus output;
- output = passed;
- input = rejected + output.
No rejected symbol is sent to a later stage.

1. **1h regular MACD direction:** the symbol's own 1h MACD line must be above its signal line for BUY or below it for SELL.
2. **15m SQZMOM shape:** calculate the LazyBear-style SQZMOM histogram using closed 15m candles. Connect the tips of the last four histogram bars. BUY requires a trough followed by two rising segments (the Persian “۷” shape); SELL requires a peak followed by two falling segments (the Persian “۸” shape). A monotonic line or an incomplete pivot is rejected.
3. **5m Impulse MACD Signal slope:** the latest closed Impulse MACD Signal-line segment must slope in the BTC direction.
4. **1m Impulse MACD Signal pivot:** inspect the last four closed 1m Signal-line values. BUY requires a trough and then two rising segments; SELL requires a peak and then two falling segments. The symbol has until 30 minutes after its own basket-entry timestamp to confirm this pivot. If it confirms, emit and persist the signal immediately. If the 30-minute window expires first, reject it.

No RSI slope, SMC filter on individual altcoins, anti-contact filter, ADX/ER, Technical Rating, or legacy signal condition is an entry gate.

## Signal history and delivery
- Persist exact signal time, signal price, symbol, direction, BTC cross time, basket-entry time, and filter evidence.
- Dedupe a signal to one emission per symbol, direction, basket entry, BTC cross, and engine version.
- Automatic reports show BTC/XAUT context and confirmed signals; they no longer print the basket lists or attach per-symbol removal buttons. The dedicated “SHOW BASKETS” control sends each ranked list with its metrics and an individual removal button.
- Automatic signal reports remain separate from manual reports.
- Manual report shows today's Tehran-time signal history, original entry price/time, current price, movement in signal direction, and the real last-completed-cycle four-stage funnel table.
- The dedicated basket view's per-symbol Telegram remove buttons persistently exclude a selected symbol.
- The daily aggregate report runs at 23:50 Asia/Tehran and is marked delivered only after successful Telegram delivery.
- The CLEAR TODAY control removes only signals from the current Tehran calendar day and today's pending alert payload; older days, permanent symbol exclusions, emitted-signal dedupe keys, engine state and archived daily packages remain intact.

## Charts
Five panels:
1. 1h price with 15m SMC order-block context.
2. 1h Impulse MACD.
3. 15m SQZMOM histogram, including the last-four-bar pivot shape.
4. 5m Impulse MACD Signal line.
5. 1m Impulse MACD Signal line, including the final pivot shape.

## Data, state and execution safety
- Only fully closed candles are used for all signal calculations.
- BTC Impulse MACD must use LazyBear ZLEMA (EMA of the half-period lag-adjusted source), SMMA(34) high/low bands, and SMA(9) signal; it must not substitute DEMA for ZLEMA.
- Six-hour ranking uses completed 1h candle history aggregated into complete UTC-aligned 6h bars; it does not depend on the 24h ticker percentage. ADX+ER direction is explicitly separated using DI dominance and signed ER, with a transparent composite score of ADX×abs(ER).
- Insufficient or unavailable data fails closed for the affected gate/filter and is included in the cycle's data-error count.
- A symbol that has already emitted a signal for the same direction, basket-entry timestamp and BTC cross is not re-run through the confirmation funnel or emitted again.
- State writes are atomic and protected by a shared process lock. Telegram removal and clear-history actions are merged into an in-flight scan rather than overwritten by stale state.
- Daily packages are valid JSON, merged under the same lock, retain existing signals/reports, and include links to chart files under each report's `charts/` folder.
- A single workflow concurrency group with `cancel-in-progress: true` keeps only one live Scanner 5 workflow active. Shutdown attempts to persist pending state before the session exits.
- Regression tests cover six-hour bar aggregation, directional ADX/ER calculation, both basket rankings and their deduplicated union, the four-stage signal path, 30-minute expiry, duplicate prevention, LazyBear ZLEMA, state merges and daily-package merging.
- The scanner never places orders.
