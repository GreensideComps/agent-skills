"""The active satellite sleeve (decision C6): short-term trades on a watchlist, each tagged with a named strategy
and the rule that fired, decided before entry.

Every entry carries its own hard stop, take-profit and time stop. Strategies are judged only on forward trades:
after `kill_after_trades` closed trades, a strategy whose average net return is at or below VWRP's over the same
holding periods is switched off automatically and the reason recorded. Nothing here sends an order; it returns
candidate orders for the agent, which puts each one through the risk gate.
"""
from __future__ import annotations

import math

from . import execution


def trades(records: list[dict]) -> list[dict]:
    """Pair filled entries with filled exits from the intent journal: [{entry, exit|None}] oldest first."""
    li = execution.latest_intents(records)
    entries = [r for r in li.values() if (r.get("signal") or {}).get("type") == "active_entry" and r["status"] == "filled"]
    exits = {(r.get("signal") or {}).get("entry_id"): r for r in li.values()
             if (r.get("signal") or {}).get("type") == "active_exit" and r["status"] == "filled"}
    adj: dict = {}
    for r in li.values():  # stock_screen equal-weight trims and top-ups (Q237b bench) of an open trade
        sig = r.get("signal") or {}
        if sig.get("type") in ("active_trim", "active_topup") and r["status"] == "filled":
            adj.setdefault(sig.get("entry_id"), []).append(r)
    return [{"entry": e, "exit": exits.get(e["id"]), "adj": adj.get(e["id"], [])}
            for e in sorted(entries, key=lambda r: r.get("t", 0))]


# ------------------------------------------------------------ stock splits (agent-1.27.1)
# Sandisk split 8-for-1 on 20 Nov 2026: the broker cancelled its stop and the position went from 0.037 to 0.296
# shares, but the trade's entry price stayed at the pre-split 804.96, so the agent read -88.8% and sold it as a
# disaster stop (true loss about -11%). Entry prices are now scaled by the split the broker's share count shows.
SPLIT_TOL = 0.02


def split_factor(entry: dict, records: list[dict], positions: dict) -> float:
    """Shares held now / shares this trade bought, when it looks like a stock split (a whole ratio 2..50 or its
    inverse, within 2%) and the trade is the only open one in that ticker; else 1.0."""
    tk = entry["ticker"]
    p = positions.get(tk)
    if not p:
        return 1.0
    held = float(p.get("quantity") or 0)
    mine = [t for t in trades(records) if not t["exit"] and t["entry"]["ticker"] == tk]
    if len(mine) != 1 or mine[0]["entry"].get("id") != entry.get("id") or held <= 0:
        return 1.0
    bought = abs(float(entry.get("quantity") or 0)) + sum(float(a.get("quantity") or 0) for a in mine[0]["adj"])
    if bought <= 0:
        return 1.0
    r = held / bought
    for n in range(2, 51):
        if abs(r - n) <= SPLIT_TOL * n:
            return float(n)
        if abs(r * n - 1) <= SPLIT_TOL:
            return 1.0 / n
    return 1.0


def entry_px(entry: dict, records: list[dict], positions: dict) -> float | None:
    """The trade's entry price in today's share terms (split-adjusted)."""
    px = (entry.get("signal") or {}).get("entry_px")
    return px / split_factor(entry, records, positions) if px else px


def _fill(rec: dict) -> tuple[float, float]:
    """(net GBP, fees GBP) of a filled intent, from the broker's own fill record."""
    w = ((rec.get("broker") or {}).get("fill") or {}).get("walletImpact") or {}
    fees = -sum(float(t.get("quantity") or 0) for t in w.get("taxes") or [])
    return abs(float(w.get("netValue") or rec.get("value_gbp") or 0)), fees


def closed_result(t: dict) -> dict:
    """Net P&L after fees, and VWRP's return over the same holding period, for a closed trade."""
    e_net, e_fee = _fill(t["entry"])
    x_net, x_fee = _fill(t["exit"])
    pnl = x_net - e_net - e_fee - x_fee
    for r in t.get("adj") or []:  # trims add cash back, top-ups add cost
        a_net, a_fee = _fill(r)
        pnl += (a_net if r["signal"]["type"] == "active_trim" else -a_net) - a_fee
        if r["signal"]["type"] == "active_topup":
            e_net += a_net
    v0 = (t["entry"].get("signal") or {}).get("vwrp_px")
    v1 = (t["exit"].get("signal") or {}).get("vwrp_px")
    # agent-1.23: `bench` says whether VWRP's price was recorded at both ends. Without it the old code scored VWRP
    # as 0% for the trade, which flattered every strategy whenever VWRP had risen.
    return {"pnl_gbp": pnl, "ret": pnl / e_net if e_net else 0.0,
            "vwrp_ret": (v1 / v0 - 1) if v0 and v1 else 0.0, "bench": bool(v0 and v1)}


def strategy_scores(records: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for t in trades(records):
        if not t["exit"]:
            continue
        s = t["entry"]["signal"]["strategy"]
        r = closed_result(t)
        d = out.setdefault(s, {"n": 0, "ret": 0.0, "vwrp_ret": 0.0, "pnl_gbp": 0.0, "n_bench": 0, "ret_bench": 0.0})
        d["n"] += 1
        d["ret"] += r["ret"]
        d["vwrp_ret"] += r["vwrp_ret"]
        d["pnl_gbp"] += r["pnl_gbp"]
        if r["bench"]:
            d["n_bench"] += 1
            d["ret_bench"] += r["ret"]
        v = t["entry"]["signal"].get("variant")
        if v:  # reported apart (e.g. gap_rebound vix_hi/vix_lo, Q218b); the kill rule still uses the whole strategy
            w = d.setdefault("variants", {}).setdefault(v, {"n": 0, "ret": 0.0, "vwrp_ret": 0.0, "pnl_gbp": 0.0})
            w["n"] += 1
            w["ret"] += r["ret"]
            w["vwrp_ret"] += r["vwrp_ret"]
            w["pnl_gbp"] += r["pnl_gbp"]
    for d in out.values():
        for x in [d, *(d.get("variants") or {}).values()]:
            x["avg_ret"], x["avg_vwrp_ret"] = x["ret"] / x["n"], x["vwrp_ret"] / x["n"]
        # like with like: VWRP's average, and the strategy's average over the same trades, use only the trades
        # that have a VWRP price at both ends; with none, the comparison falls back to beating zero
        nb = d["n_bench"]
        d["avg_vwrp_ret"] = d["vwrp_ret"] / nb if nb else 0.0
        d["avg_ret_bench"] = d["ret_bench"] / nb if nb else d["avg_ret"]
    return out


def exit_orders(records, positions, quote_of, now, vwrp_px, review_why=None, disaster=None,
                live_stops=None) -> list[tuple]:
    """Stop-loss, take-profit and time-stop exits for open trades whose price is validated, plus an early exit when
    `review_why(ticker, strategy)` names one (agent-1.5: the multi-horizon review turned against the trade; agent-1.6:
    a social_trend brand's attention faded).

    agent-1.23: a trade protected only by the broker-held disaster stop (`disaster`, see `stop_level`) is sold here
    with reason `disaster_stop` once it is that far below entry and its entry id is not in `live_stops` (the entry ids
    with a stop resting at the broker). So the safety net holds even when the broker refuses or loses the stop."""
    live_stops = live_stops or set()
    out = []
    for t in trades(records):
        if t["exit"]:
            continue
        e = t["entry"]
        sig, tk = e["signal"], e["ticker"]
        p = positions.get(tk)
        if not p:
            continue
        avail = float(p.get("quantityAvailableForTrading") or 0)
        q = quote_of(tk)
        if avail <= 0 or not q:
            continue
        ret = q["price"] / entry_px(e, records, positions) - 1
        level, is_disaster = stop_level(sig, disaster)
        why = ("stop" if sig["stop"] is not None and ret <= -sig["stop"]
               else "disaster_stop" if is_disaster and ret <= -level and e["id"] not in live_stops
               else "take_profit" if sig["take_profit"] is not None and ret >= sig["take_profit"]
               else "time" if sig["time_stop_s"] is not None and now - e.get("t", now) >= sig["time_stop_s"]
               else (review_why(tk, sig["strategy"]) if review_why else None))
        if why:
            v = float((p.get("walletImpact") or {}).get("currentValue") or 0)
            out.append((tk, -avail, v, float(p.get("currentPrice") or 0), True,
                        f"active exit ({why}): {sig['strategy']} {ret:+.1%} since entry",
                        {"type": "active_exit", "entry_id": e["id"], "strategy": sig["strategy"], "why": why,
                         "exit_reason": why,
                         "ret": round(ret, 4), "quote": q, "vwrp_px": vwrp_px}))
    return out


def sleeve_pnl(records, positions, day: str) -> tuple[float, float]:
    """(today's active P&L, cumulative active P&L) in GBP: closed trades net of fees plus open trades marked to the
    broker's current value."""
    today = total = 0.0
    for t in trades(records):
        if t["entry"]["signal"].get("strategy") in ("stock_screen", "buyback_value"):
            continue  # a separate forward test funded from the core, judged only by its own kill rule
        if t["exit"]:
            r = closed_result(t)["pnl_gbp"]
            total += r
            if t["exit"].get("ts", "").startswith(day):
                today += r
        else:
            p = positions.get(t["entry"]["ticker"]) or {}
            e_net, e_fee = _fill(t["entry"])
            u = float((p.get("walletImpact") or {}).get("currentValue") or e_net) - e_net - e_fee
            total += u
            today += u
    return today, total


def sleeve_block(cfg, records, positions, day: str, total: float) -> str | None:
    """Why the whole sleeve takes no new entries (the daily loss stop or the freeze), or None."""
    a = cfg["active"]
    today_pnl, cum_pnl = sleeve_pnl(records, positions, day)
    if today_pnl <= -a["daily_loss_stop"] * total:
        return f"active: no entries today, sleeve P&L £{today_pnl:.2f} hit the daily stop"
    if cum_pnl <= -a["freeze_loss"] * a["sleeve_start_gbp"]:
        return f"active: FROZEN, cumulative P&L £{cum_pnl:.2f} is {a['freeze_loss']:.0%} of the sleeve start"
    return None


def entry_orders(cfg, records, positions, quote_of, fx, total, cash, day, now, vwrp_px, disabled,
                 gate=None) -> tuple[list, list]:
    """Candidate entries, at most one per ticker per day, sized at `entry_weight` of the book. `gate(strategy,
    ticker)` -> (ok, why, review) is the multi-horizon review (agent-1.5); a trigger it rejects is noted, not
    traded. Returns (orders, notes)."""
    a = cfg["active"]
    notes: list[str] = []
    block = sleeve_block(cfg, records, positions, day, total)
    if block:
        return [], [block]
    open_tk = {t["entry"]["ticker"] for t in trades(records) if not t["exit"]}
    tried = {r["ticker"] for r in execution.latest_intents(records).values()
             if (r.get("signal") or {}).get("type") == "active_entry" and r.get("ts", "").startswith(day)
             and not execution.precision_reject(r)}
    size = a["entry_weight"] * total
    reserve = 1 + cfg["core"].get("buy_reserve", 0)
    out = []
    for tk in a["watchlist"]:
        if tk in open_tk or tk in tried or tk in positions:
            continue
        q = quote_of(tk)
        if not q or not q.get("prev_close") or not fx:
            continue
        move = q["price"] / q["prev_close"] - 1
        for name, s in a["strategies"].items():
            if name in disabled:
                continue
            hit = move <= s["trigger_move"] if s["trigger_move"] < 0 else move >= s["trigger_move"]
            if not hit:
                continue
            rev = None
            if gate:
                ok, why, rev = gate(name, tk)
                if not ok:
                    notes.append(f"active: {name} fired on {tk} ({move:+.1%}) but the review blocks it: {why}")
                    continue
            if cash < size * reserve:
                notes.append(f"active: {name} fired on {tk} ({move:+.1%}) but cash £{cash:.2f} < £{size * reserve:.2f}")
                break
            px_gbp = q["price"] / fx
            qty = math.floor(size / px_gbp * 10 ** a["qty_decimals"]) / 10 ** a["qty_decimals"]
            if qty <= 0:
                break
            out.append((tk, qty, qty * px_gbp, q["price"], True,
                        f"active entry: {name} ({s['rule']}); day move {move:+.1%}",
                        {"type": "active_entry", "strategy": name, "rule": s["rule"], "move": round(move, 4),
                         "entry_px": q["price"], "stop": s["stop_loss"], "take_profit": s["take_profit"],
                         "time_stop_s": s["time_stop_days"] * 86400, "quote": q, "vwrp_px": vwrp_px,
                         "review": rev and {"scores": rev["scores"], "factors": rev["factors"]}}))
            break
    return out, notes


def kill_check(scores: dict, cfg: dict, disabled: dict, ts: str) -> dict:
    """Disable every strategy whose forward record, after enough trades, does not beat VWRP. Returns new entries."""
    new = {}
    n = cfg["active"]["kill_after_trades"]
    for name, d in scores.items():
        mine = d.get("avg_ret_bench", d["avg_ret"])
        if name not in disabled and d["n"] >= n and mine <= d["avg_vwrp_ret"]:
            new[name] = {"ts": ts, "why": f"{d['n']} trades: average {mine:+.2%} vs VWRP "
                                           f"{d['avg_vwrp_ret']:+.2%} over the same holding periods", "score": d}
    return new


# ------------------------------------------------------------ broker-side stops (agent-1.4)
# The agent runs only while its host is awake, so every open trade also carries a resting stop order at the broker at
# its own stop-loss level. stops.json maps entry id -> {order_id, ticker, qty, stop_px, ts} (or {failed: why}).

def open_trades(records: list[dict]) -> list[dict]:
    return [t["entry"] for t in trades(records) if not t["exit"]]


STOP_RETRY_S = 1800        # first wait after a broker refusal, cancellation or loss; doubles per attempt
STOP_RETRY_MAX_S = 6 * 3600
EXIT_GRACE_S = 1800        # a stop the agent cancelled for an exit or trim is put back if that never happened
TRIM_GRACE_S = 120         # agent-1.27.4: a part-sale goes out on the next pass, so a trim that did not is put back fast
QTY_TOL = 1e-6


def stop_level(sig: dict, disaster: dict | None) -> tuple[float | None, bool]:
    """(stop distance below entry as a fraction, is it the disaster stop). The trade's own stop wins; a strategy with
    none gets the disaster stop when it is listed in `disaster` ({enabled, pct, strategies}); else (None, False)."""
    if sig.get("stop") is not None:
        return sig["stop"], False
    if disaster and disaster.get("enabled") and any(
            str(sig.get("strategy") or "").startswith(x) for x in disaster.get("strategies", [])):
        return disaster["pct"], True
    return None, False


def _ts(v) -> float:
    """Epoch seconds from a number or an ISO 'YYYY-MM-DDTHH:MM:SSZ' string; 0 when unreadable (treated as long ago)."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    try:
        import calendar  # noqa: PLC0415
        import time  # noqa: PLC0415
        return float(calendar.timegm(time.strptime(str(v), "%Y-%m-%dT%H:%M:%SZ")))
    except (ValueError, TypeError):
        return 0.0


def _backoff(attempts: int) -> float:
    return 0.0 if attempts <= 0 else min(STOP_RETRY_S * 2 ** (attempts - 1), STOP_RETRY_MAX_S)


def stop_action(prev: dict | None, qty: float, now: float) -> str:
    """What to do about one open trade's broker stop, from its stops.json record `prev` and the position's quantity:

    place    no record, or an earlier failure whose retry is due
    live     a stop rests at the broker for the whole position
    resize   a stop rests but for a different quantity (a top-up or partial sale): cancel it, then place again
    replace  the stop is gone while the trade is still held: the broker cancelled, rejected or lost it, it was
             cancelled for a resize, or the agent cancelled it for an exit or trim that has not closed the trade
    wait     a retry or the exit grace period is still running
    done     the stop filled (the trade is being closed from the broker's record)

    Every state other than `live` and `done` leaves the holding without a broker stop; `wait` is the only one that
    does nothing about it this pass, and it always ends."""
    if not prev:
        return "place"
    if prev.get("filled"):
        return "done"
    if prev.get("order_id"):
        if prev.get("qty") is None:
            return "live"  # a record from before quantities were kept: taken as covering the position
        return "live" if abs(float(prev["qty"]) - qty) <= QTY_TOL + 1e-4 * abs(qty) else "resize"
    attempts = int(prev.get("attempts") or 0)
    if prev.get("why"):  # the agent's own cancel ahead of an exit or trim
        since = _ts(prev.get("cancelled"))
        changed = abs(float(prev.get("qty") or 0) - qty) > QTY_TOL + 1e-4 * abs(qty)
        grace = TRIM_GRACE_S if prev.get("why") == "active_trim" else EXIT_GRACE_S
        return "replace" if changed or now - since >= grace else "wait"
    if prev.get("resized"):
        return "replace"
    for k in ("cancelled", "rejected", "lost"):
        if prev.get(k):
            lost_t = _ts(prev[k])
            if lost_t - _ts(prev.get("t") or prev.get("ts")) >= 86400:
                attempts = 0  # it had rested for a day or more: a first loss, replaced at once
            return "replace" if now - lost_t >= _backoff(attempts) else "wait"
    if prev.get("failed"):
        if too_far(prev["failed"]) and not prev.get("clamp_tried"):
            return "place"  # the clamp ladder has not been tried yet
        return "place" if now - _ts(prev.get("t") or prev.get("ts")) >= _backoff(max(attempts, 1)) else "wait"
    return "place"


def stops_needed(records: list[dict], positions: dict, stops: dict, disaster: dict | None = None,
                 now: float | None = None) -> list[dict]:
    """Open trades still held whose broker stop needs action this pass:
    [{entry_id, ticker, qty, stop_px, strategy, px, disaster, replace, resize, cancel, attempts, ladder_only}].

    agent-1.22.3: a trade whose strategy has no stop of its own gets the disaster stop (`disaster`: {enabled, pct,
    strategies}) below its entry price, a broker-held safety net for crashes and agent outages (unproven, under test).
    agent-1.23: the stop never lapses silently. A stop the broker cancelled, rejected or lost, a placement that
    failed for any reason, and a stop the agent cancelled for an exit that did not happen are all placed again (with
    a doubling wait between attempts, see `stop_action`); a stop for the wrong quantity is resized."""
    import time as _time  # noqa: PLC0415
    now = _time.time() if now is None else now
    out = []
    for e in open_trades(records):
        p = positions.get(e["ticker"])
        sig = e["signal"]
        stop, is_disaster = stop_level(sig, disaster)
        qty = float((p or {}).get("quantity") or 0)
        if not p or qty <= 0 or stop is None:
            continue
        prev = stops.get(e["id"])
        act = stop_action(prev, qty, now)
        if act in ("live", "wait", "done"):
            continue
        fresh = prev and now - _ts(prev.get("t") or prev.get("ts")) < 86400
        out.append({"entry_id": e["id"], "ticker": e["ticker"], "qty": qty,
                    "stop_px": round(entry_px(e, records, positions) * (1 - stop), 2), "strategy": sig["strategy"],
                    "px": float(p.get("currentPrice") or 0), "disaster": is_disaster,
                    "replace": act == "replace", "resize": act == "resize",
                    "cancel": prev.get("order_id") if act == "resize" else None,
                    "attempts": int((prev or {}).get("attempts") or 0) + 1 if fresh else 0,
                    "ladder_only": bool(prev) and too_far(prev.get("failed")) and not prev.get("clamp_tried")})
    return out


def unprotected(records: list[dict], positions: dict, stops: dict, live_ids: set, disaster: dict | None = None
                ) -> list[dict]:
    """Open trades held with a stop rule but no stop actually resting at the broker for the whole position:
    [{entry_id, ticker, strategy, qty, covered, why}]. `live_ids` are the broker's pending order ids. This is the
    ground truth the invariants check uses: it trusts the broker's order book, not stops.json."""
    out = []
    for e in open_trades(records):
        p = positions.get(e["ticker"])
        qty = float((p or {}).get("quantity") or 0)
        level, _ = stop_level(e["signal"], disaster)
        if not p or qty <= 0 or level is None:
            continue
        prev = stops.get(e["id"]) or {}
        oid = prev.get("order_id")
        covered = float(prev["qty"] if prev.get("qty") is not None else qty) if oid and oid in live_ids else 0.0
        if covered + QTY_TOL + 1e-4 * qty >= qty:
            continue
        why = ("no stop was ever placed" if not prev else
               f"stop covers {covered:g} of {qty:g}" if covered else
               "stops.json names an order the broker does not show" if oid else
               f"placement failed: {str(prev['failed'])[:80]}" if prev.get("failed") else
               f"cancelled by the agent for: {prev['why']}" if prev.get("why") else
               next((f"{k} by the broker" for k in ("cancelled", "rejected", "lost") if prev.get(k)), "no live stop"))
        out.append({"entry_id": e["id"], "ticker": e["ticker"], "strategy": e["signal"].get("strategy"), "qty": qty,
                    "covered": covered, "why": why})
    return out


def too_far(err) -> bool:
    """True when the broker refused a stop because its price sits outside the band it accepts."""
    return bool(err) and "price-too-far" in str(err)


def clamp_ladder(stop_px: float, px: float, depths=(0.3, 0.2, 0.15, 0.1)) -> list[float]:
    """Stop prices to retry, widest first, after a "price too far" refusal: each `depth` below the current price,
    never below the trade's own rule stop (a clamped stop only ever sits closer to the price, so it can exit early
    in a fall the rule would ride out, but never later)."""
    if not px or px <= 0:
        return []
    out = []
    for d in depths:
        c = round(px * (1 - d), 2)
        if c > stop_px and c not in out:
            out.append(c)
    return out


def stop_exit_record(entry: dict, stop: dict, hist: dict, vwrp_px) -> dict:
    """The intent record for a broker stop that filled, so the trade closes like an agent exit."""
    w = (hist.get("fill") or {}).get("walletImpact") or {}
    return {"ticker": entry["ticker"], "quantity": -stop["qty"], "value_gbp": abs(float(w.get("netValue") or 0)),
            "price": (hist.get("fill") or {}).get("price"), "status": "filled", "order_id": stop["order_id"],
            "broker": hist, "reason": f"active exit (broker stop at {stop['stop_px']}): {entry['signal']['strategy']}",
            "signal": {"type": "active_exit", "entry_id": entry["id"], "strategy": entry["signal"]["strategy"],
                       "why": "broker_stop", "exit_reason": "broker_stop", "vwrp_px": vwrp_px}}


# ------------------------------------------------------------ momentum off-switch (agent-1.18, research Q219)
MOMENTUM_OFF_WHY = "momentum off-switch: SPY<10m MA or VIX>=25 (Q219, unproven)"


def momentum_off(spy_bars: list[tuple], vix_bars: list[tuple], today: str, vix_hi: float = 25.0,
                 months: int = 10) -> tuple[bool | None, dict]:
    """(off, detail) from daily (date, close, ...) bars, using closes before `today` only. Off when the last SPY close is
    below the average of its last `months` month-end closes, or the last VIX close is `vix_hi` or more. None when
    either series is missing or short (UNVERIFIED: the switch then blocks, as missing data trades nothing)."""
    spy = [b for b in spy_bars or [] if b[0] < today]
    vix = [b for b in vix_bars or [] if b[0] < today]
    ends: dict[str, float] = {}
    for d, c, *_ in spy:
        ends[d[:7]] = c  # the last close of each month
    done = [c for m, c in sorted(ends.items()) if m < today[:7]][-months:]
    if not spy or not vix or len(done) < months:
        return None, {"why": "UNVERIFIED: SPY or VIX history missing"}
    ma = sum(done) / months
    det = {"spy": round(spy[-1][1], 2), "spy_ma10m": round(ma, 2), "vix": round(vix[-1][1], 2), "day": spy[-1][0]}
    return (spy[-1][1] < ma or vix[-1][1] >= vix_hi), det
