"""Q204 live-only paper list (no trial, no N change): the Q200 cheap-crash event at a recent month-end, top 5 by FCF/EV.
Same event rule as prereg Q200 (1m return <= -20%, TTM FCF > 0, TTM operating income > 0, FCF/EV top 30% of the
universe mcap(t-1) >= $2bn, price >= $5, ex financials/utilities). Scored later vs the EW universe at hold_to.
Usage: python research/always_on/q204_paper.py YYYY-MM (decision month)"""
import sys
from pathlib import Path
import pandas as pd
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "stock_screener"))
import pick1
ym = sys.argv[1]
df = pick1.load()
g = df.groupby("cik")
df["mi"] = df["month"].dt.year * 12 + df["month"].dt.month
df["r1"] = df["px"] / g["px"].shift(1) - 1
df["mcap_l1"] = g["mcap"].shift(1)
df["ok_l1"] = (df["mi"] - g["mi"].shift(1)) == 1
t = df[df["month"].dt.strftime("%Y-%m") == ym]["month"].max()
m = df[(df["month"] == t) & df["ok_l1"]]
sic = m["sic"].fillna(0)
u = m[(m["mcap_l1"] >= 2e9) & (m["close_raw"] >= 5) & ~sic.between(6000, 6799) & ~sic.between(4900, 4999)]
thr = u["fcf_ev"].quantile(0.7)
ev = u[(u["r1"] <= -0.20) & (u["fcf"] > 0) & (u["ttm_operating_income"] > 0) & (u["fcf_ev"] >= thr)]
top = ev.sort_values("fcf_ev", ascending=False).head(5)[["ticker", "r1", "fcf_ev", "mcap", "close_raw"]].copy()
top["formed"] = t.strftime("%Y-%m-%d"); top["hold_to"] = (t + pd.offsets.MonthEnd(3)).strftime("%Y-%m-%d")
out = f"/mnt/project-files/research/always-on/forward/Q204_paper_{ym}.csv"
top.to_csv(out, index=False)
print(f"{t.date()}: universe {len(u)}, events {len(ev)} -> {out}\n{top.to_string(index=False)}")
