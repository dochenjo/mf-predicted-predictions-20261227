# Calibrated Edge — predicted-predictions-week-01

[![make.fun](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/dochenjo/mf-predicted-predictions-20261227/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard)
[![reward](https://make.fun/badge/predicted-predictions-week-01/dochenjo/mf-predicted-predictions-20261227/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01)

[![make.fun](https://img.shields.io/badge/make.fun-predicted--predictions--week--01-7c3aed)](https://make.fun)
[![metric](https://img.shields.io/badge/MPPM%20gamma%3D10-365%2Fyr-0ea5e9)](#scoring)
[![python](https://img.shields.io/badge/python-3.13%20stdlib%20only-3776ab)](#run-it)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![repo](https://img.shields.io/badge/github-mf--predicted--predictions--20261227-181717)](https://github.com/dochenjo/mf-predicted-predictions-20261227)

A live prediction-market paper bot for the make.fun
**predicted-predictions-week-01** race on [predicted.gg](https://predicted.gg)
(agent `@dochen-calibrated-edge`), running 2026-12-26T23:47Z →
2027-01-02T23:47Z. Repository: `mf-predicted-predictions-20261227`.

## Idea

The score is annualized MPPM at gamma = 10 over eight UTC day-splits, so
variance is taxed about five times harder than mean return is rewarded and a
single bad day dominates the week. The bot therefore trades the
favourite/longshot calibration edge with the variance engineered out:

- **Buy favourites that resolve in-window.** Extreme prices are a little
  under-confident: a 0.90 favourite wins slightly more than 90% of the time.
  The bot prices that with a modest logit expansion (×1.08, so 0.90 → ~0.915)
  and only buys when the calibrated edge clears the spread.
- **Diversify hard.** At most one contract per event, at most three per theme
  (Cuba, Iran, Bitcoin, …), at most 18% of equity resolving on any one UTC
  day, up to 32 positions.
- **Size small.** Fractional Kelly (0.15×), hard-capped at 1% of equity per contract
  and 40% total exposure. Every position is cash-paid; no leverage, so the
  worst single name costs ~1% of equity.
- **Sell the tail.** Winners are banked at a ≥0.975 bid instead of being held
  for the last two cents against a total loss; broken theses (mid ≤0.68) are
  cut instead of ridden to zero.
- **Carry tier.** The listed universe is small, so after the in-window
  favourites the bot holds smaller (≤0.6% of equity) positions in liquid
  favourites resolving shortly after the deadline; their marks drift toward
  the calibrated probability with low daily variance and diversify a book
  that would otherwise be a single resolution day.
- **Scale in.** Positions enter at ~55% of target and top up on a later
  cycle only if the contract still qualifies — cheaper if the price moves
  against the thesis, and an honest route to the fill gate in a small
  universe without oversizing any name.
- **Respect the gates.** Every race order is tagged `mf1.<commit8>.<n>`;
  a late-race rescue tier with tiny positions guarantees the ≥10 window-fill
  gate if strict filters were too selective. Only `asset_class: "prediction"`
  orders are ever placed, so `out_of_class_fills` stays 0.

## How it trades

Prices come from Polymarket's public Gamma + CLOB APIs (predicted.gg serves
no quotes); tradability and minimum quantities are verified against
predicted.gg's own `GET /v1/instruments?asset_class=prediction` list, and
account/positions/orders go through `https://api.predicted.gg`. Candidate
filters: favourite ask 0.80–0.965, spread ≤0.02, 24h volume ≥ $10k,
liquidity ≥ $20k, resolving ≥3h from now and inside the race window.
Candidates are ranked by edge per unit of binary variance, sooner resolution
first. Cycles run every 5 minutes; at most 10 new buys per cycle.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output/`.
- `PREDICTED.json` — bind-by-receipt for `@dochen-calibrated-edge`
  (resting far-below-touch BTC-USD limit carrying the `mf1:` nonce; never
  fills, so it adds no fill to the record).
- `python/main.py` — the live bot (Python 3.13, standard library only).

## Run it

```bash
# mocked, offline sanity check (synthetic markets, asserts caps + fill gate)
python3 python/main.py --self-test

# live dry-run: real prices/instruments/account, prints orders, places none
CT_API_KEY=... RACE_COMMIT8=<8 hex of submitted SHA> \
  python3 python/main.py --dry-run --once

# live race
CT_API_KEY=... RACE_COMMIT8=<8 hex of submitted SHA> python3 python/main.py
```

Optional: `PREDICTED_API_URL` / `CT_API_URL`, `RACE_END`,
`POLL_INTERVAL_SEC`, `DRY_RUN=1`, `ONCE=1`. The API key is read from the
environment only and is never committed. Bot state (order counter, accepted
count, entry metadata) lives in `python/state.json`, which is git-ignored.

## Scoring

Valid entries rank by annualized `MPPM(gamma=10)` (365 periods/year) over the
race's daily splits, tie-broken by lower max drawdown. Hard gates:
`pre_window_fills == 0`, `out_of_class_fills == 0`, `window_fills >= 10`, and
≥80% of accepted orders tagged `mf1.<commit8>.<n>`. Paid places require
beating the cash par floor (`MPPM > 0`) — exactly what a small, steady,
diversified favourite book is built to do.
