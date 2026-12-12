# Scanner 5

Independent Kraken Futures scanner. The signal engine is rebuilt from zero around a BTC activation gate, a dynamic top-10 daily-mover basket, and four strictly sequential confirmation filters.

- BTC gate: 1h LazyBear Impulse MACD cross younger than five hours AND latest closed BTC 15m SMC box aligned.
- Basket: up to ten Futures contracts ranked by positive daily movers for BUY or negative daily movers for SELL.
- Filters: asset 1h MACD direction → 15m SQZMOM four-bar pivot → 5m Impulse MACD Signal slope → 1m Impulse MACD Signal pivot.
- The 1m pivot must confirm within 30 minutes from that symbol's own basket-entry time; a confirmed signal is emitted immediately.
- Automatic reports show the basket and six-timeframe Technical Rating / Impulse status. Manual reports show daily signal history and the actual last-cycle filter funnel.
- Telegram per-symbol remove buttons persistently exclude removed contracts.
- BTC and XAUT remain report-context symbols. No spot scanning and no order execution.
- One active GitHub Actions run is enforced by concurrency cancellation; state and archive writes are atomic and merged safely.
- LazyBear Impulse MACD uses the correct ZLEMA calculation. Regression tests cover the signal funnel, basket rules, expiry, duplicate prevention, state and archive handling.

See [SCANNER5_SPEC.md](SCANNER5_SPEC.md) for the full production contract.
