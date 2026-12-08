# Always-on demo market agent (agent-1.24)

**What it buys and sells, in plain English:** [RULES.md](RULES.md), generated from the live config and checked by the tests. Read that page for strategy rules; this page covers how the agent runs.

**Mandate:** the owner's 26 Oct 2026 handoff (`cmsg_01U4KMvkBYNknqm4HRVie8uvK9gRYqGXBK4bQP49dBz49i`), covering
the demo account only. The Trading 212 client refuses any host but `demo.trading212.com`, and `load_credentials`
refuses anything but `T212_ENV=demo`.

## What runs

`agent/run.sh` is the supervisor. It starts `python3 -m market_agent run` and restarts it after any exit, with a
backoff from 10 s to 5 min.

| Duty | Interval | Source |
|---|---|---|
| Prices: holdings, VWRP.L, GBPUSD=X, SPY | 60 s | Yahoo spark, polled (no free streaming feed) |
| Account, positions, pending orders, order reconciliation, snapshot, decision | 5 min | Trading 212 demo API |
| Market calendar | 6 h | the broker's own working schedules, holidays included |
| News headlines for holdings | 30 min | Yahoo search |
| Heartbeat | 60 s | `heartbeat.json` plus a `heartbeat` event |

Each duty fails on its own:
- The failure is recorded as `duty_failed` and retried with a backoff (up to 30 min).
- Three failures in a row raise an alert.

## Validation before any use of a price

A price is used only if all of these hold:
- It is a positive, finite number.
- Its timestamp is not in the future.
- It is fresh enough for the market's state, using the broker calendar:
  - 10 min while the market is open;
  - 25 min for London lines, whose Yahoo quotes arrive about 15 min late;
  - 4 days while the market is closed.
- A move of more than 25% from the previous close is held back until a second, later reading confirms it.

A market whose calendar is unknown is treated as closed.

## Decisions (the only actions)

The agent places at most one order per pass, and sends nothing while an earlier order is unresolved. Sells come
before buys.

1. **Full exits:** INTC, BE and TEM (authorised by the owner), and IBTA (decision C2). The agent sells the quantity
   available to trade.
   - Shares inside a pie show 0 available, and the API cannot sell them. The agent records a blocked exit and
     raises an alert.
2. **Active exits** (agent-1.2): each open active trade has its own hard stop, take-profit and time stop.
   - These are checked against validated prices at every decision, which is about every 5 minutes.
3. **Passive rebalance** (agent-1.1/1.2):
   - Trigger: the passive picks exceed 17% of the book, or a name exceeds the 5% cap.
   - Plan: the agent fixes a plan (`state/rebalance_plan.json`) that trims the picks pro rata to 15%. A pick worth
     under £2 after the trim is sold in full.
4. **Core:** cash above the active sleeve's reserve (5% of the book) plus £20 is invested in VWRP.
   - The agent leaves an 8% margin for the broker's hold on buys.
   - Each buy is capped at £600, with 10 minutes between buys.
5. **Active entries** (agent-1.2, decision C6): watchlist names only. No leverage, CFDs or shorting.
   - Each entry is 2% of the book and is tagged with its strategy and rule.
   - `drop_rebound`: a name down 5% or more on the day. Stop −8%, take-profit +6%, time stop 10 days.
   - `breakout_momentum`: a name up 5% or more on the day. Stop −5%, take-profit +10%, time stop 5 days.
   - Sleeve limits:
     - The sleeve's P&L for the day reaching −3% of the book stops entries until the next day.
     - A cumulative active loss of 25% of the £239 sleeve freezes entries and raises a critical alert.
   - Kill rule: after 30 closed trades, a strategy whose average net return (after FX fees) is at or below
     VWRP's over the same holding periods is switched off automatically (`state/strategies.json`).
   - Neither strategy is a proven edge. They exist to learn on forward data only.

6. **Broker-side stops** (agent-1.4): the agent runs only while its host is awake, so each open active trade also
   gets a resting stop sell at the broker, at the trade's own stop-loss price (`state/stops.json`).
   - It is placed during the market's own hours, once per trade, and respects the kill switch. A refusal is
     recorded once and alerted; the agent's own stop still applies while it runs.
   - A "price too far" refusal (agent-1.16; T212 only accepts stops within a band around the price, which a wide
     rule stop such as value_timing's -50% falls outside) is retried at 30%, 20%, 15%, then 10% below the current
     price, never below the rule stop, and the first accepted price is kept (`clamped_from` in `stops.json`).
     The clamped stop can exit earlier in a fall than the rule would; it never exits later. One ladder per trade.
   - A broker stop that fills is recorded from the broker's history as the trade's exit (`why: broker_stop`),
     so P&L and the kill rule count it like any other exit.
   - Before the agent's own take-profit, time or stop exit, it cancels the broker stop, then sells on a later pass
     once the broker no longer shows it pending.
7. **Attention spike** (agent-1.4, logged forward only, owner 26 Oct 15:13Z): every 6 hours, each watchlist
   name's English Wikipedia views for the last full day are compared with its own 28-day norm (z-score on log
   views). A z of 3 or more is logged as an `attention_signal` with that day's price move; nothing trades on it
   until it has a forward record. Requests are paced, and a rate-limited name is logged as an error (UNVERIFIED).

8. **Multi-horizon review** (agent-1.5, owner 30 Oct 08:05Z, `review.py`): every 2 hours, each watchlist name
   and open trade is scored from a year of free daily data (Yahoo), the attention z, and Nasdaq's earnings
   calendar.
   - Short: trend vs the 20-day average, RSI(14), volume surge with the day's direction, attention z.
   - Medium: 3- and 6-month momentum, distance from the 52-week high, 20-day volatility.
   - Long: trend vs the 200-day average, 12-1 month momentum, 50-day vs 200-day average.
   - Composite = 0.4 short + 0.35 medium + 0.25 long; components are clipped to [-1, 1]. The weights are a stated
     prior, not fitted.
   - Entries: a 5% move only nominates a name. `breakout_momentum` needs a composite of 0.25 or more;
     `drop_rebound` needs long ≥ 0 and medium ≥ -0.3. No entry within 3 days of earnings, and none without a
     review under 6 hours old (missing data is UNVERIFIED).
   - Exits: an open trade whose composite falls to -0.35 or below exits early (`why: review`), on top of its stops.
9. **social_trend** (agent-1.6, decision C8, owner 30 Oct 08:15Z, `social.py`, spec
   `research/strategies/C8_SOCIAL_AND_MERGER_ARB.md`): a fixed universe of 32 US consumer brands
   (`active.social.universe`, written 30 Oct before any signal), each mapped to its English Wikipedia article.
   - After each Friday US close: the brand's 28-day mean of views vs the 28-day means ending each of the 52 weeks
     before; a candidate needs z ≥ 3, the last 7 days above the 7 before, and the stock not up more than 15% over
     20 trading days. Results go to `state/social.json` and `social_scan` / `social_signal` events.
   - Google Trends (429) and Reddit (403) refuse this host, so candidates count as confirmed without them, as the
     spec allows; every scan records that.
   - Entry: 2% of the book at the next US session (until the Friday + 4 days), once per brand per week.
   - Exits: -12% (also as a broker stop), +25%, 84 calendar days (60 trading days), or attention back below
     baseline + 1 SD at the next weekly scan (`why: attention`). The price review neither gates nor exits these
     trades, but its scores are logged on the entry.
   - Wikimedia rate-limits this host's shared IP, so the scan goes 12 brands a run at 7 s pacing, honours
     Retry-After, and resumes until done. A brand with no data gets no signal.
10. **merger_arb** (agent-1.7, decision C8, `merger.py`): agreed all-cash takeovers found in SEC EDGAR full-text
   search. The SEC requires a contact User-Agent; the owner supplied it (30 Oct 09:47Z). It is read at run time from
   `state/sec_user_agent.txt` or `SEC_USER_AGENT`, is never committed, and is sent only to sec.gov.
   - Every 6 hours: search 180 days of DEFM14A, PREM14A, SC TO-T, SC 14D9 and 8-K filings for "per share in cash";
     read up to 40 filings a run (cached); one record per target in `state/merger.json`.
   - A target is named only by filings about it (proxy, 14D9, tender offer), never by an 8-K alone, since acquirers
     file 8-Ks too. The price must agree in two filings. Skipped: stock or election consideration in the
     consideration clause, a 14D9 whose board recommends rejecting, no merger agreement, no stated close date (a
     tender offer's expiry + 30 days counts), not on T212.
   - Entry: live spread 2–15%, close within 12 months, annualised ≥ 8%; 2% of the book; at most 3 open deals.
   - Exits: a target 8-K with item 1.02 and no 2.01 (`why: deal_terminated`), -10% (broker stop), or the cash-out:
     shares gone from the account for a day are recorded as sold at the offer, marked `estimated`.
   - Interim review at 10 deals is information only; the kill rule after 30 trades still applies.
11. **vol_squeeze** (agent-1.8, decision C9, owner 30 Oct 11:35Z, `swing.py`, spec
   `research/strategies/C9_SQUEEZE_AND_GAP.md`): on the watchlist, from two years of Yahoo daily bars read in the
   review pass. Signal on the last finished session: 20-day Bollinger bandwidth (4 SD / mean) on the previous close in
   the lowest 10% of 250 days, a close above the prior 20-day high on ≥ 1.5x 20-day volume, above the 200-day average,
   price > $10 and 20-day dollar volume > $50m. Bought in the next session unless already > 3% above the trigger
   close; tightest squeeze first. Stop at the 20-day low or -8% (the tighter; held at the broker, so it acts
   intraday rather than on the close), trailing exit at the 10-day low once the trade has been up 10%
   (`why: trailing`), 28 calendar days (20 trading days).
12. **gap_go** (agent-1.8, C9): once per name per day, 30–60 minutes after its US open, a name up at least 0.6% has
   its 1-minute bars read. It qualifies with a 3–12% opening gap, ≥ 20% of the gap still held, and a price above the
   open and the first-30-minute VWAP. Buy at market; stop at the first-30-minute low (broker stop), +6% target, sold
   15 minutes before the close or at the first run of a later day (`why: flat_by_close`); at most 2 a day. A window
   the agent slept through is logged as `gap_go_missed` and never traded late. Catalysts are not checked.
13. **value_timing** (agent-1.9, research loop Q48a, passed its pre-registered test 30 Oct 2026,
   `research/always-on/results/Q44_Q48.md`, `value_timing.py`): after each US month end (the month's last weekday,
   read after 21:00 UTC), the 12-month total return of Russell 1000 Value (IWD) is compared with Russell 1000 Growth
   (IWF) from Yahoo adjusted closes. Value ahead: hold Vanguard Russell 1000 US Value (`VRVAl_EQ`, USD); otherwise the
   S&P 500 (`VUSAl_EQ`, GBP). One 2% position; a new month-end target exits the held ETF (`why: switch`) and buys the
   other. Only a -50% disaster stop at the broker (the tested rule has none). Switched off after 30 closed trades or
   730 days from its first entry, whichever comes first, if its compounded return has not beaten VWRP's
   (`why: killed`). The edge has been much smaller since 2007 (+1.3%/yr).
   Low confidence: the same rule outside the US is weak (Q49-Q52: t 1.74 developed ex-US, t 1.56 EM).
14. **momentum_timing** (agent-1.10, research loop Q50a, `results/Q49_Q52.md`; same code as value_timing, config
   `active.timing`): month-end MTUM (MSCI USA Momentum) vs IWB (Russell 1000) 12-month total return; momentum ahead:
   hold iShares Edge MSCI USA Momentum Factor (`IUMOl_EQ`, USD), else Vanguard S&P 500 Acc (`VUAGl_EQ`, GBP, a
   different line from value_timing's VUSA so the two never share a position). Same 2% size, -50% disaster stop and
   kill rule. Deliberate approximation: the test compared the winners decile with the losers decile, which has no
   ETF. Low confidence: the exact traded signal (Q55a) has earned +0.2%/yr since 2007 and fails outside the US
   (t 0.64); it runs as a cheap forward test.
15. **january_small** (agent-1.11, research loop Q65a, `results/Q61_Q65.md`; a calendar entry in `active.timing`):
   holds Vanguard Russell 2000 US Small-Cap (`VRSGl_EQ`, GBP) from the first LSE open of January to the first open of
   February (`why: switch`), nothing otherwise. Same 2% size, -50% disaster stop and kill rule (the 730 days binds
   first). Low confidence: the classic January effect, +3.0%/yr 1926-2022 (t 5.07) but -0.8%/yr since 2007.
16. **stock_screen** (agent-1.12, research loop Q199, `results/Q199.md`, `stock_screen.py`, `active.stock_screen`):
   a basket of individual US stocks from the system-designed screener, 2% of the book each, held with no stop,
   take-profit or time stop. Monthly 1/12 refresh (agent-1.15, research Q214, from the 30 Nov 2026 US close; the
   yearly January rebalance is retired, since Q214 found its result partly luck in the rebalance month). Run weekly
   since agent-1.16.2 (6 Nov, results season): as soon as each research data rebuild finishes (weekly, Mondays 05:41Z; owner 6 Nov:
   do it now, never wait for a set time; skipped if prices_monthly was not modified that day or the month has
   no monthly_metrics rows), the current month's `pick1.py live` scoring goes through
   `python3 -m market_agent screen-refresh out.csv --month YYYY-MM`. At most ONE scheduled swap per calendar month
   (recorded with `--record` in `state/screen_refresh.json`), so turnover stays at the tested 1/12: later Mondays
   that month return `log_only`, except an extra swap for a held name gone from the gated list. The refresh skips when every held
   name is in the top 15, else names one sale (oldest entry; ties: lowest score, or a name gone from the gated list)
   and the best-scored name not held (max 3 per SIC2), plus a refill for any hard-event sale. After the ±10pt sector
   check, `picks` is edited to match; the sold name exits with `why: rebalance`, and each sale is one closed trade
   scored against VWRP. About 12 swaps a year, the same turnover as the yearly rebalance. Kill after 30 closed
   trades or 730 days if it has not beaten VWRP. When cash above the sleeve's 10% reserve cannot cover the next buy,
   one VWRP sale a day frees the remaining spend (`screen_fund`), and the core buy leaves that cash alone. Its P&L is
   kept out of the sleeve's daily loss stop and freeze. Low confidence: the pre-registered backtest failed (+3.4%/yr
   vs its universe, t 0.85). First picks (October 2026 data): 15 names, all on T212; 9 are consumer discretionary,
   which at 2% each is about +13pt active vs VWRP look-through (UNVERIFIED: FTSE All-World discretionary taken as
   about 10-13%), over the +-10pt sector limit, so the three lowest-scored (CROX, COLM, CALY) are left out: 12
   names, about +8pt.
   Continuous watch (agent-1.12.3, owner 3 Nov "on all of the time"; rules from research Q200/Q201, where interim
   selling on ranks, gate breaks or a 25% crash guard all did worse than holding): every 15 minutes the agent reads
   each held name's SEC submissions. It SELLS on an 8-K with item 1.03 (bankruptcy), 3.01 (delisting notice), 4.01
   (auditor change) or 4.02 (non-reliance), or a delisting (25, 25-NSE, 15-12B/G), merger (DEFM14A, PREM14A) or
   tender (SC TO-T, SC 14D9) filing, and holds the cash until the next refresh. It only LOGS, with no alert or brief line (`stock_screen_alert` events, event log only)
   on any other 8-K, a new 10-Q or 10-K (the gates still need re-checking by hand), a 25% fall from entry, or no
   quote while the market is open (a possible halt). Orders use 3 decimals (T212 refused 4 on CARG and HRMY); any
   other precision refusal is learned per line in `state/precision.json`.

Every other pass is recorded as a `decision` with `no_trade: true` and its reasons.

17. **gap_rebound** (agent-1.13, research loop Q205 from the Q203 control group, `gap_rebound.py`,
    `active.gap_rebound`): a live-only forward test of single-stock mispricing; edge "unproven, forward test only".
    Every 30 minutes on weekdays, for each recent earnings day (Nasdaq calendar) whose day +1 close is in, it measures
    each Trading 212-listed US stock (market cap >= $300m) over days -1..+1 against SPY. A liquid (20-day median
    dollar volume >= $10m) fall of 10% or more is checked against SEC companyfacts filed before day 0: weak = TTM
    free cash flow <= 0 or TTM revenue down y/y (missing data is UNVERIFIED, no trade). A weak name is bought at 2%
    in the last 90 minutes of New York trading on day +2 and sold by its time stop 60 trading days later; no stop or
    take-profit; at most 8 open; kill after 30 closed trades or 730 days if it has not beaten VWRP. Every liquid
    drop (bought or not) is appended to `research/always-on/forward/Q205.csv`; state in `state/gap_rebound.json`.

18. **buyback_value** (agent-1.14, research loop Q206, `buyback_value.py`, `active.buyback_value`): edge "unproven"
    (+3.0%/yr vs universe 2015-22, DSR 0.02 after Q207 rebuilt it from real monthly holdings). The research loop writes each month-end's point-in-time picks to
    `research/always-on/forward/Q206_picks_YYYY-MM.csv` (columns symbol, sic, rank, fcf_ev, ...; best FCF/EV first).
    The agent buys the newest list (ignored once 45 days past its month-end) at 2% each, at most 10 open and 2 per SIC
    two-digit group, funded by selling VWRP like stock_screen, and sells each by its 182-day time stop; no stop-loss;
    P&L kept out of the sleeve's loss stop; kill after 30 closed trades or 730 days if it has not beaten VWRP.

## Risk gate (`execution.risk_check`)

The gate is independent of the decision logic. It refuses an order when any of these is true:
- The kill switch is off.
- Any earlier order intent is unresolved.
- The broker shows a pending order for the ticker.
- There is no validated price.
- The market is closed.
- There have been 2 or more consecutive order errors.
- It is a buy of a ticker outside the whitelist (VWRP only).
- It sells more than is available.
- The order is over £600.
- It would be more than 8 orders in a day.
- It would take the day's turnover over £1,300.

## Duplicate prevention and recovery

**Intent journal:** every order first writes an `intended` record, then its acknowledgement or error, then its outcome
(filled, cancelled or rejected), taken from the broker's order history.

**Ambiguous outcomes:** a timeout or 5xx makes an order `ambiguous`.
- It is never re-sent.
- It blocks all trading until the broker's records explain it.

**Crashes:** an intent left `intended` by a crash is matched against the broker's history after a restart. It is
closed as `not_sent` only when no matching broker order exists.

**One agent at a time:** a lease (`lease.json`, 180 s TTL, renewed every pass) allows only one agent per state
directory.

## State (survives container restarts)

Everything is kept under `/mnt/project-files/market-agent/state/`:

| Path | Contents |
|---|---|
| `events/YYYY-MM-DD.jsonl` | append-only log of every snapshot, decision, alert, quote-state change, failure and start or stop |
| `intents/intents.jsonl` | append-only order journal |
| `baseline.json` | portfolio value and VWRP price at the first priced snapshot, written once |
| `control.json` | the kill switch. If it is missing or unreadable, trading is OFF |

Kill switch commands:
- `python3 -m market_agent halt "reason"` stops all order sending at once.
- `python3 -m market_agent resume "reason"` allows it again.

## Health and uptime

- `python3 -m market_agent status` exits:
  - 0 when healthy;
  - 1 when degraded (stale prices or broker data, failures);
  - 2 when down (no heartbeat for more than 5 min).
- `python3 -m market_agent uptime --hours 24` measures uptime from the heartbeat events and lists every gap over
  3 min.

## Hosting, and its limits

- **Where it runs:** in the Claude Code cloud container of the "Always-on research office plan" thread. A watcher
  process there keeps the session active.
- **Restarts:** an hourly scheduled wake of that session checks `status` and restarts the supervisor if the agent is
  down.
- **Limit:** the platform may reclaim that container, for example on a usage-limit hold. If it does, the agent stays
  down until the next hourly wake. The gap is then visible in `uptime`.
- **No free persistent server exists in this project:**
  - the repository is private, so GitHub Actions has about 2,000 free minutes a month;
  - no device serves Remote Control;
  - paid hosting is excluded.

  This setup is the strongest permitted alternative, and its measured uptime is reported as it is.

## agent-1.17: gap_rebound VIX tag (research Q218b, 6 Nov 2026)

Every gap_rebound signal records the VIX close on its day 0 (Yahoo ^VIX, the same quote source; the last close before
it if that day has none) and a tag: `vix_hi` at 25 or above, `vix_lo` below, `vix_unknown` with no VIX. A vix_hi trade
carries the edge line "gap-down rebound in high fear (VIX>=25): unproven, Q218b +4.5%/trade 2010-22, DSR 0.02"
(`edge_vix_hi`). Rules, 2% sizing, the go-live rule and the 30-trade kill test are unchanged: the tag only labels
trades. `strategy_scores` reports each tag's trades apart under `variants`, and the kill rule still counts the whole
strategy. Signals recorded before 1.17 are tagged on the next scan.

## agent-1.18: momentum OFF-switch (research Q219, 6 Nov 2026, unproven)

No new breakout_momentum, momentum_timing or vol_squeeze entries while SPY's last close is below the average of its
last 10 month-end closes, or VIX last closed at 25 or more (`active.momentum_off`). In 2011-22 momentum lost about
0.8% a month in those conditions (the Daniel-Moskowitz crash pattern); the overall Q219 test failed, so this is an
unproven demo switch. Open trades keep their normal exits. Each blocked entry is logged once a day per name as a
`momentum_blocked` event with the reason "momentum off-switch: SPY<10m MA or VIX>=25 (Q219, unproven)" and the SPY,
MA and VIX readings, so the scoreboard can show what the switch avoided. Missing SPY or VIX history blocks the
entry (UNVERIFIED). Readings refresh hourly.

## agent-1.19 / 1.19.1: exit review (6 Nov 2026)

Owner, 14:39Z: "at what point would this system sell a stock? ... there should be a conscious thing for this".
Every open trade now gets a recorded hold-or-sell decision. An `exit_review` event fires once a day per trade and again
whenever its verdict changes. It carries the verdict, `held_because` (the strategy's tested hold rule) and `sells_if`
(stop, broker stop, time exit date, and any other rule that is live). The current table is in
`state/exit_review.json` under `plans`. Every sale already logs its reason in the order intent.

Three extra sell rules were built and tested the same day:
- **Buyback thesis check:** sell when the SEC share count rises year on year.
- **Profit lock:** after a gain of 25% or more, sell once half of the best gain is given back.
- **SEC hard events for buyback and gap names.**

Research Q221 (N=436-439) failed both the thesis check and the profit lock. Each did worse than the plain tested hold:
- thesis check on buyback: -0.54%/trade, t -4.45;
- profit lock on buyback: -0.12%, t -2.20;
- profit lock on gap_rebound: -0.08%;
- profit lock on pick-1: -1.25%.

The hard-event extension has no supporting test, and the closest one (Q201) was negative. agent-1.19.1 therefore
switches all three off in config, with the code kept so each can be switched back on. The decision for each position
is its tested hold, plus the broker-held stop and the strategy's kill rule.

## agent-1.21: honest data sources (7 Nov 2026)

Until agent-1.20.1 the agent read Yahoo and Nasdaq with a browser-like User-Agent. Both refuse an honest client, so that
was a workaround of their access controls. agent-1.20.2 dropped the disguise and agent-1.21 (`datasrc.py`) answers the
same calls from sources that accept an honest client:

| Need | Source |
|---|---|
| US live prices | Tiingo IEX snapshot of every US ticker in one call (cached 4 min in US hours, 30 min otherwise) |
| London prices | the broker's own position price; a London line the fund does not hold has no price (UNVERIFIED) |
| GBP/USD | Tiingo FX, cached 15 minutes |
| US daily bars | Tiingo daily, split-adjusted like Yahoo, with dividend-adjusted closes; cached until 18:00 New York |
| VIX | CBOE's public delayed quote and history (the finished session comes from the quote) |
| Results dates (review gate) | SEC filings: last results 8-K (item 2.02) plus 91 days; blocked from 17 days before; no results 8-K in 120 days is UNVERIFIED |
| gap_rebound event list | SEC full-text search for results 8-Ks (replaces Nasdaq's calendar) |
| Market cap | SEC cover-page shares (dei frames, last four quarters) x latest Tiingo price |
| News headlines | none (Yahoo search had no honest replacement; headlines were alert-only) |

Tiingo's free plan allows 50 requests an hour and 1,000 a day. The agent counts its calls in `state/tiingo_usage.json`
and stops at 45 and 900, with 20 calls an hour kept for prices; a scan that hits the cap keeps its place and continues next run. Before per-name bars are
fetched, gap_rebound and news_shock drop names whose latest session traded under a third of the liquidity floor (one
snapshot call). Both scans now also run at weekends.

agent-1.21.2 (research, 7 Nov): Q203/Q218b and Q222 were backtested only on about 450 large US names ($2bn and up), so
gap_rebound and news_shock now skip any name below a $2bn market cap, and any name whose cap cannot be measured
(UNVERIFIED), before its bars are fetched. Signals logged before this are checked once and made ineligible if they
fail. Each drop is logged as a `cap_filter` event.

agent-1.21.4 (7 Nov): Tiingo's free plan allows daily history for 500 distinct symbols a month, and that cap was used up
on 7 Nov. Each finished session from the all-ticker snapshot (which the agent fetches for prices anyway) is now kept in
`state/bars_store/DATE.json`. When Tiingo refuses a symbol, its bars come from the cache plus that store. A name with
too few sessions is UNVERIFIED and skipped. The scans need about 23 sessions, so new names come back as the store fills
or when the cap resets. The token lives in `state/tiingo_token.txt` and is never committed.

agent-1.21.6 (9 Nov): the month-end timing duty re-read two years of daily bars for its ETFs on every loop, even after
the month's signal was recorded, and failed 9 times on 9 Nov on the hourly Tiingo budget. It now skips the price calls
when the state already holds the latest finished month (`value_timing.last_done_month`), so it only fetches bars in the
first loops after a month end.

agent-1.22 (9 Nov): stock_screen selling changes from research's sell-rule track (Q231-Q237, 0 of 19 rules beat the
hold). Drop-out swaps are off (`swap_on_dropout: false`): Q233b (swap when a name leaves the top band) cost 2.5% per
name-year and Q237a (swap into a better-ranked name) cost 0.36% a month (t -1.96, all thirds negative). A name now
leaves after its 12-month hold (oldest first, one a month) or on a hard SEC event. New bench rule `ew_rebalance` (Q237b,
unproven, DSR 0.03, +0.06%/month): from December, once a month each held name is reset to the basket's equal weight,
trims first and top-ups paid from them, trades under GBP 1 skipped. Trims and top-ups carry the trade's `entry_id` and
count in its closed P&L.

## agent-1.20: news_shock_vix_hi (research Q222, 6 Nov 2026, benched unproven)

This entry rule applies when a US company files a non-earnings 8-K (any 8-K without item 2.02) on a session d0 whose VIX close was 25 or higher. All of the following must also hold:
- The stock's move over d0 and d0+1, net of SPY's move, is -8% or worse. This is measured as close(d0+1) / close(d0-1).
- The stock's median daily dollar volume over the 20 sessions before d0 is at least $10m.
- No earlier signal for the same name in the previous 10 sessions.

The trade:
- Buy 2% of the book near the close of d0+2 (last 90 minutes).
- Hold for 5 trading days.
- At most 10 trades are open at once, a 20% cap.
- The usual 30-trade kill rule applies.

Data sources:
- 8-K list: SEC full-text search (efts) for the filing dates that map to d0.
- Prices: Yahoo daily bars.
- State: state/news_shock.json. Events: news_shock_signal and news_shock_skip.

The live entry is Q222's one-day-lag variant, because the scan needs the d0+1 close:
- Backtest return with that lag: +5.75% per trade.
- Return at the d0+1 close: +3.05% per trade.

Q222 failed the go-live rule (DSR 0.000). 142 of its 197 trades fell in 2020.

## agent-1.22.2 (11 Nov 2026): prices survive a Tiingo outage
- The all-tickers IEX snapshot (every US ticker, up to 15 times an hour) used up Tiingo's free monthly bandwidth on
  10 Nov 19:14Z, so every US quote, FX and bar call got HTTP 429 and the agent had no US prices.
- Pricing now asks IEX for just the requested tickers (a few KB). The full snapshot is kept only for the liquidity
  pre-filter and bars store, at most every 30 min. A failed call backs off (15 min per-ticker, 30 min snapshot).
- When Tiingo fails, a held line is priced from the broker's own position price and GBPUSD from the rate implied by
  the broker's USD positions. Names not held stay UNVERIFIED, so new US entries wait until Tiingo is back.

## agent-1.22.3 (11 Nov 2026): safety-net stop and stop self-check

- **Disaster stop (unproven).** stock_screen, buyback_value, gap_rebound and news_shock have no stop of their own
  (research Q200/Q201/Q221/Q242: stops cost money on these). From 1.22.3 each such line also gets a resting broker
  STOP 30% below its entry price (`active.disaster_stop`), placed while its market is open, with the usual
  30/20/15/10% clamp ladder if T212 refuses the level. It is a tail guard, not an edge; research tests it.
- **Lapsed-stop self-check.** Every pass, a broker stop the broker cancelled while the position is still held is
  placed again and raises a `stop_lapsed:{ticker}` warning. A stop the agent itself cancelled ahead of an exit
  (marked with `why`) is never re-placed.
- Strategies with their own stop (e.g. momentum_timing 50%) keep it unchanged.
- **1.22.4:** the score review now fetches held lines before watchlist names, so the free Tiingo hourly cap
  (45 calls/h) can starve the watchlist but never the review of what we own (11 Nov: 6 held names had no review).
- **1.22.5:** social_trend benched per research Q226 (FAIL overall, t 0.15): it buys only when the signal Friday's VIX
  close is >= 25 (`active.social.vix_min`), labelled unproven; an unread VIX counts as UNVERIFIED and blocks entries.
- **1.22.6:** Tiingo circuit breaker. A 429 writes `tiingo_down.json` and no Tiingo call is sent until the next
  probe (3 h for monthly bandwidth, 1 h otherwise); duties that need Tiingo log one `duty_skipped` per probe window
  instead of failing every retry. Held lines keep their broker prices meanwhile.

## agent-1.23 (11 Nov 2026): stops that always converge, and a self-check of the whole book

Why: on 11 Nov the owner, not the system, noticed holdings with no stop. 1.22.3 added the safety-net stop; an audit
then found five ways a holding could still end up unprotected or a rule could silently not run. All five are fixed
and tested (`agent/tests/test_stop_lifecycle.py`, `agent/tests/test_invariants.py`).

| Before | Now |
|---|---|
| A stop the broker rejected, or that failed for any reason but "too far", was never tried again. | Every stop follows one state machine (`active.stop_action`): place, live, resize, replace, wait, done. Failures retry with a backoff from 30 min to 6 h, and the count resets once a stop has rested a day. |
| If the broker lost a stop, stops.json still said it was live. | A stop missing from the broker's order book for three passes is looked up; if gone it is marked lost and placed again. |
| The stop quantity never followed the position (a top-up left shares uncovered, a trim left a stop the broker would reject). | A stop whose quantity differs from the position is cancelled and re-placed at the new quantity. |
| A resting stop locks the shares, so December's equal-weight trims would have silently done nothing, and a refused top-up was still marked done. | Trims and exits free the shares first, but only after a dry run of the risk gate says the sell will go out. The month is marked done only when the order was placed. |
| A stop cancelled for an exit that never went out was never restored. | It is put back after 30 minutes (`EXIT_GRACE_S`). |
| No stop resting (refused, lost, market shut) meant no protection at all for the four strategies without their own stop. | The agent sells at the same 30% level itself (`disaster_stop` exit) whenever no broker stop is resting. |
| Nothing checked the book as a whole. | `invariants.py` tests nine promises on every broker pass (and records one note) and writes `state/invariants.json`; see below. |

### The self-check

`python3 -m market_agent audit` prints the last report and exits 0 (every promise holds), 1 (warnings) or 2
(critical, missing or stale). The heartbeat carries the counts, and `status` reports degraded on any critical breach.

| Code | Promise | Grace before it alerts |
|---|---|---|
| unprotected | every trade with a stop rule has a stop resting at the broker for its whole position (the broker's order book is the evidence) | 30 min of market time, then critical |
| orphan_position | every holding is the core, a listed exit or part of an open trade | 1 h of market time |
| ghost_trade | every open trade has a position at the broker | 30 min (2 days for a merger cash-out) |
| stray_order | every resting order is one the agent knows | 15 min |
| overdue_exit | no trade is still held an hour of market time past its time limit | 1 h of market time |
| no_exit_rule | every open trade has a stop, a time limit or a named strategy exit | none |
| overdue_refresh | no stock_screen name is held past 12 months plus a month | none |
| weight_cap | no name is over 1.25x the single-name cap | 1 h |
| unpriced | every holding has a validated price while its market is open | 30 min of market time |
| limit_bypassed | a strategy holds a name the screener left out for its sector limit | recorded only, never an alert: the owner's limit is on the whole book, and the agent cannot yet measure sector weights |

A breach inside its grace period is recorded as `info` and raises nothing, so the minutes between a fill and its stop
are quiet. Past the grace it is `warn` (an `invariant:<code>:<ticker>` alert); an unprotected holding past its grace,
or any breach that lasts a further day, is `critical`. Agent downtime does not count as breach time.

## agent-1.24 (11 Nov 2026): Yahoo first again, and tickers mapped by the broker's current symbol

Found in the 11 Nov second-pass audit, from the agent's own event log (26 Oct to 11 Nov):

- **Prices.** 174 `prices` failures (Tiingo HTTP 429), 76 more duties failing on the Tiingo budget, merger_arb holding
  ten eligible deals but never buying ("no validated quote"), gap_go never able to check a name ("no validated quote"),
  and the core VWRP buy waiting for a VWRP.L price. The 7 Nov finding that Yahoo refuses an honest client was wrong:
  Yahoo answers 429 to any User-Agent containing the `python-requests` token and 200 to the same honest name without
  it. `datasrc.Honest` now asks Yahoo first (`YAHOO_UA`: the agent's name and this repository) for quotes (spark) and
  bars (chart: US, London, FX, VIX, any name, no symbol cap), and fills anything Yahoo missed from the old sources
  (Tiingo, CBOE, the broker's own position prices). A Yahoo refusal or failure is written to `state/yahoo_down.json`
  (15 min after a 429, 5 min after anything else), so every duty and the next process use the fallback meanwhile.
  The owner approved Yahoo with an honest User-Agent on 11 Nov.
- **Ticker mapping.** 1,472 of T212's 6,907 US instruments have a ticker that is not the stock's current exchange
  symbol (GPS_US_EQ is Gap, now GAP; FB_US_EQ is Meta; VSCO_US_EQ trades as VSXY; RTP_US_EQ is Joby; SNDK1_US_EQ is
  Sandisk). The agent made tickers by appending `_US_EQ` and priced them by stripping it, so held names such as
  GPS and VSCO had no market price, and an old symbol reused by another company could be priced or bought as the
  wrong stock (Yahoo's FB is a different security at about $44). The broker's `shortName` is now the symbol used for
  prices (`_ov`), and SEC or screen symbols become tickers only through it (`_us`); a symbol two instruments share is
  left out. `config.json` `yahoo_overrides` still win.
- **gap_go "missed".** 285 `gap_go_missed` events were false: the list of names checked today lived in memory, so
  every restart after the check window logged them all as missed, and a restart inside it checked them twice. It is
  now kept in `state/gap_done.json`.
- **review.** An empty daily history raised IndexError in `review.factors`; it is now missing data (FeedError).

## agent-1.24.1 (11 Nov 2026): quality_tilt, the first gate-v3 forward test

Research Q246 (`research/always_on/results/Q246.md`) is the first strategy to pass gate v3: US firms in the top 30%
by operating profitability (Ken French, value-weighted, June rebalance) beat the US market by +1.16%/yr over
1963-2022 (tracking error 3.4%), and the 2000-22 confirmation gave +1.52%/yr (p 0.033), positive with costs x2 and a
one-month lag. The prereg's caveat stands: the idea is published and earlier trials saw related series. GATE_V3 step
5 calls for a labelled forward test, so:

- **quality_tilt** is a calendar entry in `active.timing` that lists every month, so `calendar_signal` always names
  iShares Edge MSCI USA Quality Factor (Acc, `IUQAl_EQ`, USD; Yahoo `IUQA.L`). One fixed 2% line, bought once, never
  switched; each month end only re-records the target. Label "gate-v3 pass, forward test", carried in the buy reason
  and the rules page.
- Approximation: the ETF tracks MSCI USA Sector Neutral Quality (ROE, earnings stability, low leverage), not the KF
  operating-profitability sort; it is the nearest UCITS line T212 offers.
- Scoring: the usual timing kill rule, with the line marked at its current value against VWRP: after 730 days
  (the 24-month review the research thread asked for; 30 closed trades will never come first) it is switched off and
  sold if it has not beaten VWRP. -50% disaster stop only. Registered in `research/always_on/scoreboard.py`.
- Sector check: 2% of a US quality fund adds well under 1 point to any sector versus VWRP's look-through, inside the
  +-10pt limit.

## agent-1.24.2 (12 Nov 2026): thin London lines keep a price

The first IUQA buy (08:19Z) raised the self-check's `unpriced` warning from 09:45Z: Yahoo's last trade for the thin
USD line on the LSE was 25-60 minutes old, past the 1,500 s limit, so its stops and exits had no validated price.
`Honest.spark` now uses the broker's own position price for a held London line whenever it is newer than Yahoo's
row (Yahoo's previous close is kept for the move check). Lines nobody holds are unchanged.

## agent-1.24.3 (12 Nov 2026): Tiingo bandwidth meter

The 10 Nov Tiingo outage was the free plan's monthly bandwidth cap, while the agent only counted request times over
24 hours. `Honest.tiingo` now adds every response to this month's totals in `state/tiingo_usage.json`:
`"calls": {"YYYY-MM": n}` and `"bytes": {"YYYY-MM": n}` (the response body size). The 24-hour `"t"` list and the
request budget are unchanged, and the budget now keeps the meters when it rewrites the file.
`research/improve/tiingo_meter.py` reads them through the mirror; a bandwidth cap waits for a December baseline.

## agent-1.24.4 (13 Nov 2026): US tickers with the odd suffix

A few T212 US listings end `_EQ_US` instead of `_US_EQ` (Tapestry is `TPR_EQ_US`, a held stock_screen name). The
shortName symbol map, the results-date check and the review's earnings field only accepted `_US_EQ`, so TPR was
missing from the map (it priced only through a config override) and was never checked for results days.
`feeds.is_us` accepts both suffixes and is used in all three places. The improvement track's
`research/stock-screener/t212_map_2026-11.csv` (from `research/improve/t212_map.py`) is the checked symbol map
for screen refreshes: a new pick's T212 ticker comes from its `t212_ticker` column.

## agent-1.26.2 (14 Nov 2026): renewal and drop-out use the SIC2-capped top list

`monthly_refresh` built its top list as the raw top N, while the buy side and pick1 (the rule Q199/Q214 tested) cap
each SIC two-digit group at `max_per_sic2`. Names that cannot be bought (a full group, e.g. SIC 73) took raw slots,
so a held name inside the capped top 15 (LULU, raw rank 18 on 14 Nov) would fail its 12-month renewal and be sold,
then rebought. `capped_top()` now builds the list the same way as the buy side. No trade was affected (first renewal
about Nov 2027). Test: `test_renewal_uses_the_sic2_capped_top_list`.

## agent-1.26.1 (14 Nov 2026): research pauses reach the hosted state with the deploy

The hosted state (state/strategies.json on the encrypted branch) cannot be edited by hand. `office_pauses` in
config.json lists strategies the office has paused on research evidence; at each start-up the agent copies any entry
whose strategy is not already in strategies.json, with a `strategy_disabled` event. Existing entries are never
overwritten, and removing a config entry does not resume a strategy. First use: vol_squeeze (Q253a) and
breakout_momentum (Q253b), new entries off, open trades keep their exits. Test:
`test_office_pauses_reach_the_state_once_and_never_overwrite`.

## agent-1.25.1 (14 Nov 2026): thin held names keep a price between trades

Yahoo's quote time is the last trade. A thinly traded holding (OPY) can go a few seconds to a minute past
`freshness_s.market_open` (600 s) between trades, so its quote flapped stale 100-157 times a day and the
`invariant:unpriced` alert fired although the price was fine. Now, when a held line's Yahoo quote is stale only by
age during market hours, the agent uses the broker's own position price instead, if that read is fresher than the
same limit and within `quote_fallback.max_gap` (3%) of the last Yahoo trade. The quote is marked `src: broker` and
the `quote_state` event carries `broker_fallback`. Names that are not held have no broker price and stay invalid, and
a broker price that disagrees with the last trade is not used. Test:
`test_thin_held_name_with_stale_last_trade_uses_a_fresh_agreeing_broker_price`.

## agent-1.25 (13 Nov 2026): a screener name that still qualifies after 12 months is kept

Found in the sell-rule review (docs/agent/SELL_RULES.md). With drop-out swaps off (9 Nov), `monthly_refresh` sold the
longest-held name once it reached 12 months and bought the best name not held, even when the sold name was still in
the top 15. The tested rule (Q199 yearly, Q214 monthly sleeves) re-picks the top list at each anniversary, so a name
that still qualifies stays. The live code would have sold a name the screen still ranks, to buy one it ranks lower,
and paid a round trip for it. No trade was affected: the oldest entry is 3 Nov 2026.

Now `monthly_refresh` returns `renew: [tickers]` for names that are 12 months old and still in the top list (action
`renew` when nothing else trades). Whoever applies the refresh adds each to `active.stock_screen.renewed` in
config.json as `{ticker: YYYY-MM-DD}`; `stock_screen.hold_since` and the `overdue_refresh` self-check then count the
12 months from that day. A renewal is not a trade and does not use the month's one scheduled swap. A 12-month-old name
outside the top list is sold as before. Tests: `test_stock_screen_refresh.py`, `test_invariants.py`.

## agent-1.26 (14 Nov 2026): vol_squeeze and breakout_momentum paused after their first backtest

Research Q251 to Q253 (pre-registered 13 Nov, gate v3, 1996 to 2022 daily prices) tested the two trend strategies for
the first time. Both live rules lost money against the same stocks held equally (vol_squeeze -2.0% a year,
breakout_momentum -9.0% a year), so the pre-registered outcome applies: new buys are paused, open trades keep their
exits. The pause is held in `state/strategies.json` (set by the office thread), as for drop_rebound; the config
carries the `paused_note` and `evidence` text the rules page prints. If breakout_momentum is ever switched back on,
the bench rule from Q251b applies (5% stop, no target, no 5-day limit, sell below the 10-day low), labelled unproven.
See [SELL_RULES.md](SELL_RULES.md).

## agent-1.27 (20 Nov 2026): no re-buy straight after a safety stop

Sandisk's -30% broker stop sold it on 17 Nov and the screener bought it back on 18 Nov, because the basket refills any empty slot from the month's (now stale) scores. That undid the safety stop. A stock_screen pick whose latest trade was closed by its broker stop in or after the current `picks_month` now leaves its slot empty, like a hard SEC exit (`stock_screen.stopped`). The next monthly refresh lists it as a vacancy: if its fresh score, which includes the fall, still ranks it in the capped top list it may come back, otherwise the best-scored name not held fills the slot. Tests: `test_a_safety_stopped_pick_*`.

## agent-1.27.1 (20 Nov 2026): stock splits no longer read as a crash

Sandisk split 8-for-1 on 20 Nov. The broker cancelled its stop and the holding went from 0.037 to 0.296 shares, but the trade kept its pre-split entry price (804.96). At the US open the agent read -88.8% and sold it as a disaster stop; the true move since entry was about -11%. `active.split_factor` now compares the broker's share count with the shares the trade bought: a whole ratio of 2 to 50, or its inverse, within 2% is a split, and the entry price is divided by it for exits, broker stop levels and the exit review (`active.entry_px`). It applies only when the trade is the sole open one in that ticker. A pick sold by the agent-side disaster stop is also kept out until the next monthly refresh, like a broker stop (agent-1.27). Test: `test_a_stock_split_scales_the_entry_price_and_does_not_trip_the_disaster_stop`.

## agent-1.27.6 (8 Dec 2026): Tiingo quotes cached per symbol; calls metered by type

The agent was spending its whole 45-an-hour Tiingo budget most hours, markets open or shut (579 calls on 8 Dec; improvement backlog E39). Cause: Tiingo prices only the US names Yahoo leaves unpriced, and that set changes from minute to minute as thin names drop in and out. The quote cache was kept for the whole set, so any change refetched it, about once a minute. The cache is now per symbol: only names not asked for within the ttl (4 min in US hours, 30 min otherwise) are fetched, and a name IEX does not return is not asked for again until then. This leaves the budget free for the gap and bar duties at the US open. tiingo_usage.json also counts calls per type each month (`by_type`: iex_tickers, iex_snapshot, daily_bars, intraday_bars, fx).

## agent-1.27.5 (5 Dec 2026): the first merger scan of a run waits 8 minutes

All 11 SEC HTTP 500s from 4 Nov to 4 Dec (11 of 198 hosted runs) hit the first merger scan, 1.8 to 3.8 minutes after a fresh run started, while the start-up burst of SEC requests was still going; each recovered on the 60 s retry. The first merger scan now runs 8 minutes after start (`MERGER_START_DELAY_S`); later scans keep their interval. Takeover deals change over days, so the wait costs nothing. Improvement backlog R35.

## agent-1.27.4 (2 Dec 2026): no trim under the broker's GBP 1 minimum; a trim that did not go out gets its stop back in 2 minutes

Found in the 2 Dec LULU trim: the equal-weight gap was just over GBP 1, but 3-decimal rounding made the order itself
worth GBP 0.96 at the broker. T212 refused it twice ("must trade at least 1.00", two critical alerts), and the agent
had cancelled LULU's broker stop each time, leaving it unprotected for about 61 minutes in total (each wait was the
30-minute exit grace). The trim filled at 19:12Z once the price let 0.013 shares clear GBP 1.

- `stock_screen.ew_orders` now checks the order's own value after rounding: it must be at least
  max(`min_trade_gbp`, GBP 1) x 1.1, or the name is skipped for this pass (and its stop is never touched).
- `active.stop_action`: a stop cancelled for an `active_trim` is put back after 120 s (`TRIM_GRACE_S`) if the sale
  has not changed the position; full exits keep the 30-minute grace.
- Tests: `test_a_trim_that_rounds_under_the_broker_minimum_is_not_sent` and new `test_stop_action_states` cases.

## agent-1.27.3 (1 Dec 2026): a trimmed holding gets its smaller stop back within seconds

Found in the 1 Dec equal-weight trims (TDC, GPS, VSCO, TPR): each sell filled within 3 seconds, but the reduced
broker stop went back 5.8 to 7.4 minutes later, and each re-place raised a warn `stop_lapsed` alert.

- Cause 1: after a sell, the broker's order history sometimes does not list the fill yet. The fill check then
  waited a full broker interval (300 s). Now `refresh_broker` asks to run again in 20 s while any order intent is
  unresolved, so every fill (buy or sell) is confirmed within about 20 to 40 s.
- Cause 2: a stop cancelled for a planned part-sale (`for_exit=active_trim`) was re-placed through the lapsed-stop
  path. It now logs an info `stop_resized` event with `after: "active_trim"`; `stop_lapsed` stays for stops that
  really went missing.
- Tests: `test_an_unresolved_order_is_checked_again_within_seconds` and new checks in
  `test_equal_weight_trims_and_top_ups_work_with_stops_resting` (both fail on agent-1.27.2).

## agent-1.27.2 (27 Nov 2026): a decimals refusal no longer blocks a buy for good

On 27 Nov merger_arb bought Personalis (PSNL, offer $16.25 against $14.75, closing by 31 Dec) for 2.0514 shares and T212 refused it: that line takes at most 3 decimals. The agent already learned the limit into `precision.json`, but only the stock_screen, buyback_value, gap_rebound and news_shock paths read it. The active (drop_rebound), merger_arb, social_trend, vol_squeeze/gap_go and value-timing entries still sized at their configured decimals and counted the refusal as the day's try, so the same order would have been refused again each day. Now every buy is floored to the learned precision in `Agent._order`, and a refusal for too many decimals (`execution.precision_reject`) no longer counts as a try, so the entry is re-sent at the right decimals on the next step. Test: `test_a_precision_refusal_is_learned_and_the_buy_retried_at_fewer_decimals`.
