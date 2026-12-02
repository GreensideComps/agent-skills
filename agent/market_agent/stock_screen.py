"""stock_screen (research loop Q199, results/Q199.md): a yearly basket of individual US stocks picked by the
system-designed screener (research/stock_screener/pick1.py). LOW CONFIDENCE: the pre-registered backtest failed
(+3.4%/yr vs its universe, t 0.85); the pre-registration said before the result that it runs as a demo forward test
either way.

Rules: hold each name in `picks` at `entry_weight` of the book; no stop, take-profit or time stop. Monthly 1/12 refresh
(research Q214, from 30 Nov 2026; replaces the yearly January rebalance): at each US month-end close the month's scoring
(pick1.py live) goes through `monthly_refresh`, and the picks list in config.json is edited to match: one held name
leaves and exits with reason "rebalance", and the best-scored name not held is bought. A name sold on a hard SEC event
is replaced at the next refresh. Each sale is one closed trade, scored against VWRP over
the same days. Kill after `kill_after_trades` closed trades or `kill_after_days` from the first entry if it has not
beaten VWRP (value_timing.kill). When cash is short, the basket is funded by selling VWRP (demo only).

The basket is a separate forward test funded from the core, not the C6 sleeve: its P&L is left out of the sleeve's
daily loss stop and freeze (active.sleeve_pnl), so one bad day across 12 stocks cannot switch the sleeve off.
"""
from __future__ import annotations

import math
import time

from . import active, execution

NAME = "stock_screen"
BROKER_MIN_GBP = 1.0  # T212 refuses an order worth under GBP 1 ("min-value-exceeded")
MIN_MARGIN = 1.1      # quote and FX can differ from the broker's own valuation; keep 10% headroom


def watch(sc: dict | None) -> list[str]:
    """The tickers the basket needs prices for: the current picks and the names dropped at the last rebalance."""
    if not sc:
        return []
    return list(dict.fromkeys([*sc.get("picks", []), *sc.get("previous_picks", [])]))


def exit_why(sc: dict | None, ticker: str, state: dict | None = None) -> str | None:
    """A hard SEC event found by `watch_filings` (state["exit"]), else 'rebalance' once a held name has left the
    picks list; otherwise held."""
    if not sc:
        return None
    hard = ((state or {}).get("exit") or {}).get(ticker)
    if hard:
        return hard["why"]
    return None if ticker in sc.get("picks", []) else "rebalance"


def _exit_month(rec: dict) -> str:
    ts = rec.get("ts") or ((rec.get("broker") or {}).get("fill") or {}).get("filledAt") or ""
    if not ts and rec.get("t"):
        ts = time.strftime("%Y-%m-%d", time.gmtime(float(rec["t"])))
    return str(ts)[:7]


def stopped(sc: dict, records) -> set[str]:
    """agent-1.27 (20 Nov 2026): picks whose latest stock_screen trade was closed by its broker (safety) stop in or
    after the month the current picks were set (`picks_month`), with no open trade now. Owner asked why Sandisk was
    bought back the day after its -30% stop (17-18 Nov): the basket refilled the empty slot from the same stale score,
    undoing the stop. Like a hard SEC exit, the slot now waits for the next monthly refresh, whose fresh scores include
    the fall; if the name still ranks there it may come back (the refresh bumps picks_month)."""
    pm = str(sc.get("picks_month") or "")
    last: dict[str, dict] = {}
    for t in active.trades(records):
        if t["entry"]["signal"].get("strategy") == NAME:
            last[t["entry"]["ticker"]] = t
    out = set()
    for tk in sc.get("picks", []):
        t = last.get(tk)
        if t and t["exit"] and (t["exit"].get("signal") or {}).get("exit_reason") in ("broker_stop", "disaster_stop") \
                and _exit_month(t["exit"]) >= pm:
            out.add(tk)
    return out


def missing(sc: dict, records, positions, disabled) -> list[str]:
    """Picks with no open stock_screen trade and no position held by anything else, in score order."""
    if NAME in disabled:
        return []
    held = {e["ticker"] for e in active.open_trades(records) if e["signal"].get("strategy") == NAME}
    sold = set((sc.get("_state") or {}).get("exit") or {})  # a hard-event exit holds the cash until the next monthly refresh
    sold |= stopped(sc, records)  # so does a safety-stop exit (agent-1.27)
    return [t for t in sc.get("picks", []) if t not in held and t not in positions and t not in sold]


def need_gbp(sc: dict | None, cfg, records, positions, total: float, disabled) -> float:
    """The cash the basket still has to spend, with the broker's buy reserve; the core buy leaves this alone."""
    if not sc:
        return 0.0
    n = len(missing(sc, records, positions, disabled))
    return n * sc["entry_weight"] * total * (1 + cfg["core"].get("buy_reserve", 0))


def entry_orders(sc, cfg, records, positions, quote_of, fx, total, cash, now, vwrp_px, disabled,
                 market_open, precision=None) -> tuple[list, list]:
    """One buy per missing pick whose market is open and price validated; at most one try per name per day. `cash`
    is the cash above the sleeve's reserve, so the basket never spends the other strategies' money."""
    notes: list[str] = []
    if not sc or NAME in disabled:
        return [], notes
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    tried = {r["ticker"] for r in execution.latest_intents(records).values()
             if (r.get("signal") or {}).get("strategy") == NAME and r.get("ts", "").startswith(day)
             and r.get("status") != "not_sent"  # never reached the broker (lost in a restart): retry now
             and "quantity-precision-mismatch" not in (r.get("error") or "")}  # retried at fewer decimals
    size = sc["entry_weight"] * total
    reserve = 1 + cfg["core"].get("buy_reserve", 0)
    out = []
    for tk in missing(sc, records, positions, disabled):
        if tk in tried or not market_open(tk):
            continue
        q = quote_of(tk)
        if not q or not fx:
            notes.append(f"{NAME}: {tk} has no validated quote")
            continue
        if cash < size * reserve:
            notes.append(f"{NAME}: {tk} waits for cash (£{cash:.2f} < £{size * reserve:.2f})")
            break
        d = 10 ** min(sc.get("qty_decimals", cfg["active"]["qty_decimals"]), (precision or {}).get(tk, 8))
        qty = math.floor(size / (q["price"] / fx) * d) / d
        if qty <= 0:
            continue
        out.append((tk, qty, qty * q["price"] / fx, q["price"], True,
                    f"active entry: {NAME} ({sc['rule']}); picks {sc['picks_month']}",
                    {"type": "active_entry", "strategy": NAME, "rule": sc["rule"], "picks_month": sc["picks_month"],
                     "entry_px": q["price"], "stop": None, "take_profit": None, "time_stop_s": None,
                     "quote": q, "vwrp_px": vwrp_px}))
        cash -= size * reserve
    return out, notes


def fund_order(sc, cfg, positions, quote_of, total: float, cash: float, keep: float, need: float, day: str,
               records) -> tuple | None:
    """A VWRP sale that frees the basket's remaining spend when cash above the sleeve's reserve cannot cover the next
    buy. At most one a day; sized to the whole remaining need so the basket fills in one funding step."""
    if not sc or not sc.get("fund_from_vwrp") or need <= 0:
        return None
    reserve = 1 + cfg["core"].get("buy_reserve", 0)
    free = cash - keep
    if free >= min(need, sc["entry_weight"] * total * reserve):
        return None
    ftype = sc.get("fund_type", "screen_fund")  # buyback_value reuses this with its own type and name
    if any((r.get("signal") or {}).get("type") == ftype and r.get("ts", "").startswith(day)
           for r in execution.latest_intents(records).values()):
        return None
    bt = cfg["benchmark"]["t212"]
    p = positions.get(bt) or {}
    q = quote_of(bt)
    if not q or not p:
        return None
    gbp = min(need - free, cfg["limits"]["max_order_gbp"])  # also refills the sleeve reserve the basket must not use
    qty = min(math.ceil(gbp / q["price"] * 100) / 100, float(p.get("quantityAvailableForTrading") or 0))
    if qty <= 0:
        return None
    return (bt, -qty, qty * q["price"], q["price"], True,
            f"{sc.get('name', NAME)} funding: sell VWRP to buy its basket (needs £{need:.2f}, free cash £{free:.2f})",
            {"type": ftype, "strategy": sc.get("name", NAME), "need_gbp": round(need, 2), "quote": q})


# ------------------------------------------------------------ continuous watch (owner 3 Nov: "on all of the time")
# Rules from the research thread (Q200/Q201: interim selling on ranks, gate breaks or a 25% crash guard all did worse
# than holding to January). Only hard SEC events sell; everything else is an alert for the daily brief.
SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
HARD_ITEMS = {"1.03": "bankruptcy", "3.01": "delisting notice", "4.01": "auditor change",
              "4.02": "non-reliance on past financials"}
HARD_FORMS = {"25-NSE": "delisting", "25": "delisting", "15-12B": "deregistration", "15-12G": "deregistration",
              "DEFM14A": "merger vote", "PREM14A": "merger proxy", "SC TO-T": "tender offer", "SC 14D9": "tender offer"}
PERIODIC = {"10-Q", "10-K", "10-Q/A", "10-K/A"}


def recent_filings(sub: dict) -> list[dict]:
    """[{form, date, adsh, items}] from an EDGAR submissions reply, newest first."""
    r = (sub.get("filings") or {}).get("recent") or {}
    forms = r.get("form") or []
    return [{"form": f, "date": (r.get("filingDate") or [""] * len(forms))[i],
             "adsh": (r.get("accessionNumber") or [""] * len(forms))[i],
             "items": (r.get("items") or [""] * len(forms))[i] or ""} for i, f in enumerate(forms)]


def classify(f: dict) -> tuple[str, str] | None:
    """('exit', why) for a hard event, ('alert', why) for a filing to look at, or None."""
    if f["form"] in HARD_FORMS:
        return "exit", f"sec_{HARD_FORMS[f['form']].replace(' ', '_')}"
    if f["form"].startswith("8-K"):
        items = {i.strip() for i in f["items"].split(",") if i.strip()}
        hard = sorted(items & set(HARD_ITEMS))
        if hard:
            return "exit", "sec_8k_" + "_".join(HARD_ITEMS[i].replace(" ", "_") for i in hard)
        return "alert", f"8-K items {f['items'] or 'none listed'}"
    if f["form"] in PERIODIC:
        return "alert", f"new {f['form']}: re-check the screen gates (gross profitability, FCF yield, leverage, buybacks)"
    return None


def watch_filings(held: dict[str, dict], subs: dict[str, dict], state: dict) -> tuple[dict, list[dict]]:
    """Scan each held name's filings since its entry day. `held` = {ticker: {cik, since}}; `subs` = {ticker:
    submissions JSON}. Returns (new state, new findings [{ticker, kind, why, form, date, adsh}]); each filing is
    reported once (state["seen"])."""
    seen = dict(state.get("seen") or {})
    exits = dict(state.get("exit") or {})
    out = []
    for tk, h in held.items():
        for f in recent_filings(subs.get(tk) or {}):
            if f["date"] < h["since"] or f["adsh"] in seen:
                continue
            seen[f["adsh"]] = tk
            c = classify(f)
            if not c:
                continue
            row = {"ticker": tk, "kind": c[0], "why": c[1], "form": f["form"], "date": f["date"], "adsh": f["adsh"],
                   "items": f["items"]}
            out.append(row)
            if c[0] == "exit" and tk not in exits:
                exits[tk] = {"why": c[1], "form": f["form"], "date": f["date"], "adsh": f["adsh"]}
    return {**state, "seen": seen, "exit": exits}, out


def price_alerts(held: dict[str, dict], quote_of, state: dict, drop: float) -> tuple[dict, list[dict]]:
    """An alert (once per name) when a held name is `drop` or more below its entry price; no trade."""
    done = dict(state.get("drop_alerted") or {})
    out = []
    for tk, h in held.items():
        q = quote_of(tk)
        if not q or tk in done or not h.get("entry_px"):
            continue
        r = q["price"] / h["entry_px"] - 1
        if r <= -drop:
            done[tk] = round(r, 4)
            out.append({"ticker": tk, "kind": "alert", "why": f"{r:+.1%} below entry ({h['entry_px']} -> {q['price']})"})
    return {**state, "drop_alerted": done}, out


def hold_since(sc: dict | None, entry: dict) -> str:
    """The day a held name's 12-month clock runs from: its entry day, or the day its hold was last renewed
    (`renewed` in config: {ticker: YYYY-MM-DD}, written when a refresh finds it still in the top list)."""
    return max((entry.get("ts") or "")[:10], str(((sc or {}).get("renewed") or {}).get(entry["ticker"], "")))


def capped_top(rows: list[dict], top_n: int, max_per_sic2: int) -> set[int]:
    """agent-1.26.2: the top list the way pick1 (and Q199/Q214) builds it: walk by score, skip a name whose SIC
    two-digit group already has `max_per_sic2` names, stop at `top_n`. A raw top-N would let names that cannot be bought
    (group full) push a held name out, so it would fail renewal and be rebought: a pointless round trip."""
    top: set[int] = set()
    groups: dict[str, int] = {}
    for r in rows:
        if len(top) >= top_n:
            break
        g = str(r.get("sic") or "")[:2]
        if groups.get(g, 0) >= max_per_sic2:
            continue
        groups[g] = groups.get(g, 0) + 1
        top.add(int(float(r["cik"])))
    return top


def monthly_refresh(sc: dict, scored: list[dict], records, top_n: int = 15, max_per_sic2: int = 3,
                    swapped_this_month: bool = False) -> dict:
    """Q214's monthly 1/12 refresh. `scored` is that month's pick1.py live output (ticker, cik, sic, score).
    Skip when every held name is still in the top `top_n` and no slot is empty. Otherwise sell one held name, the oldest
    by entry day (ties: lowest score this month, a name gone from the gated list first), and buy the best-scored name not
    held, at most `max_per_sic2` per SIC two-digit group. Empty slots (picks sold on a hard SEC event) are refilled the same
    way, best score first, with no sale. Returns {action, sell, buy: [rows], notes}; the ±10pt sector look-through check
    and the T212 ticker of each buy are done when the config is edited."""
    rows = sorted((r for r in scored if str(r.get("cik") or "").strip()), key=lambda r: -float(r["score"]))
    score = {int(float(r["cik"])): float(r["score"]) for r in rows}
    top = capped_top(rows, top_n, max_per_sic2)
    ciks = sc.get("ciks") or {}
    held = {e["ticker"]: e for e in active.open_trades(records) if e["signal"].get("strategy") == NAME}
    hard = set((sc.get("_state") or {}).get("exit") or {})
    stop_out = stopped(sc, records) - set(held)
    vacant = [t for t in sc.get("picks", []) if t not in held and (t in hard or t in stop_out)]
    notes = []
    sell = None
    def key(t):
        return (hold_since(sc, held[t]), score.get(int(ciks.get(t, 0)), float("-inf")))
    renew: list[str] = []
    if sc.get("swap_on_dropout", True) is False:
        # Q233b/Q237a (9 Nov 2026): swapping a name out on rank lost to holding, so a name leaves only after the
        # tested 12-month hold (oldest first, one a month) or on a hard SEC event; empty slots are still refilled
        cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 365 * 86400))
        aged = [t for t in held if hold_since(sc, held[t]) <= cutoff]
        # agent-1.25 (13 Nov 2026): a name that is still in the top list when its 12 months are up is not sold. The
        # tested rule (Q199, Q214) re-picks the top list at each anniversary, so a name that still qualifies simply
        # stays; selling it to buy a lower-ranked one was a drift from that rule and a pointless round trip. Its hold
        # is renewed for another 12 months (recorded under `renewed` in config when the refresh is applied).
        renew = sorted(t for t in aged if int(ciks.get(t, 0)) in top)
        aged = [t for t in aged if t not in renew]
        if renew:
            notes.append("renew " + ", ".join(renew) + ": 12 months held and still in the top %d, hold renewed" % top_n)
        sell = min(aged, key=key) if aged and not swapped_this_month else None
        if sell is None and not vacant:
            return {"action": "renew" if renew else "skip", "sell": None, "buy": [], "renew": renew,
                    "notes": notes or ["no name has reached its 12-month hold (drop-out swaps off since 9 Nov 2026)"]}
    elif any(int(ciks[t]) not in top for t in held if t in ciks) or not held:
        sell = min(held, key=key) if held else None
    if swapped_this_month and sell:
        # weekly runs keep the tested 1/12 turnover: one scheduled swap a month; after it, only a held name that has
        # dropped out of the gated list altogether may be swapped (an extra swap), else the run just logs
        dropped = [t for t in held if t in ciks and int(ciks[t]) not in score]
        if dropped:
            sell = min(dropped, key=key)
            notes.append(f"extra swap: {sell} dropped out of the gated list")
        else:
            would = sell
            sell = None
            if not vacant:
                return {"action": "log_only", "sell": None, "would_sell": would, "buy": [],
                        "notes": [f"this month's swap is used; would have sold {would} (oldest entry "
                                  f"{held[would]['ts'][:10]})"]}
    if sell is None and not vacant:
        return {"action": "skip", "sell": None, "buy": [], "notes": ["every held name is in the top %d" % top_n]}
    keep = [t for t in held if t != sell]
    keep_ciks = {int(ciks[t]) for t in keep if t in ciks}
    groups: dict[str, int] = {}
    for r in rows:
        if int(float(r["cik"])) in keep_ciks:
            g = str(r.get("sic") or "")[:2]
            groups[g] = groups.get(g, 0) + 1
    # a safety-stopped name may be bought again only if the fresh scores still rank it (agent-1.27); a hard-event
    # exit or the sold name never comes straight back
    gone = {int(ciks[t]) for t in [*vacant, *([sell] if sell else [])] if t in ciks and t not in stop_out}
    want = len(vacant) + (1 if sell else 0)
    buy = []
    for r in rows:
        if len(buy) >= want:
            break
        c = int(float(r["cik"]))
        g = str(r.get("sic") or "")[:2]
        if c in keep_ciks or c in gone or groups.get(g, 0) >= max_per_sic2:
            continue
        groups[g] = groups.get(g, 0) + 1
        buy.append(r)
    if sell:
        notes.append(f"sell {sell}: oldest entry {held[sell]['ts'][:10]}, score "
                     f"{score.get(int(ciks.get(sell, 0)), 'not in gated list')}")
    if vacant:
        notes.append("refill " + ", ".join(vacant))
    if stop_out & set(vacant):
        notes.append("safety-stopped " + ", ".join(sorted(stop_out & set(vacant)))
                     + ": may come back only if this month's scores still rank it")
    return {"action": "swap", "sell": sell, "vacant": vacant, "buy": buy, "renew": renew, "notes": notes}


def ew_orders(sc, records, positions, quote_of, fx, now, vwrp_px, state, market_open, precision=None,
              qty_decimals: int = 3) -> tuple[list, list, list[str]]:
    """Q237b bench (unproven): once a calendar month, from `ew_rebalance.from`, reset each held basket name to the
    basket's equal weight. Returns (trims, top-ups, notes), one order per name not yet done this month; trades under
    `min_trade_gbp` are skipped. Every held name needs a validated quote, else nothing is sent this pass."""
    ew = (sc or {}).get("ew_rebalance") or {}
    month = time.strftime("%Y-%m", time.gmtime(now))
    if not ew.get("enabled") or month < ew.get("from", "9999") or state.get("ew_month") == month:
        return [], [], []
    held = {e["ticker"]: e for e in active.open_trades(records) if e["signal"].get("strategy") == NAME}
    held = {t: e for t, e in held.items() if float((positions.get(t) or {}).get("quantity") or 0) > 0}
    if len(held) < 2 or not fx:
        return [], [], []
    quotes = {t: quote_of(t) for t in held}
    if not all(quotes.values()):
        return [], [], [f"{NAME}: equal-weight trim waits for quotes on " +
                        ", ".join(t for t, q in quotes.items() if not q)]
    val = {t: float((positions[t].get("walletImpact") or {}).get("currentValue") or 0) for t in held}
    target = sum(val.values()) / len(val)
    done = set((state.get("ew_done") or {}).get(month) or [])
    trims, tops, shut = [], [], False
    for t, e in held.items():
        diff = target - val[t]
        if t in done or abs(diff) < ew.get("min_trade_gbp", 1.0):
            continue
        if not market_open(t):
            shut = True
            continue
        q = quotes[t]
        d = 10 ** min(qty_decimals, (precision or {}).get(t, 8))
        qty = math.floor(abs(diff) / (q["price"] / fx) * d) / d
        if diff < 0:
            qty = min(qty, float(positions[t].get("quantityAvailableForTrading") or 0))
        if qty <= 0 or qty * q["price"] / fx < max(ew.get("min_trade_gbp", 1.0), BROKER_MIN_GBP) * MIN_MARGIN:
            continue  # agent-1.27.4: after rounding the order itself must clear T212's GBP 1 minimum, with room to spare
        kind = "active_topup" if diff > 0 else "active_trim"
        o = (t, qty if diff > 0 else -qty, qty * q["price"] / fx, q["price"], True,
             f"{NAME} equal-weight {'top-up' if diff > 0 else 'trim'} (Q237b bench, unproven): "
             f"£{val[t]:.2f} -> target £{target:.2f}",
             {"type": kind, "strategy": NAME, "entry_id": e["id"], "month": month, "target_gbp": round(target, 2),
              "quote": q, "vwrp_px": vwrp_px})
        (tops if diff > 0 else trims).append(o)
    return trims, tops, ([f"{NAME}: equal-weight trims wait for the US open"] if shut and not (trims or tops) else [])
