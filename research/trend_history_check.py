"""
Long-history check of the 50-day trend rule (TrendRider) on daily candles from 2020.

TrendRider was designed on 2024-25 data and checked on 2026. This replays the same rule on
2020-2023, which it never saw, including the 2022 bear market: hold a coin while yesterday's
daily close is above its 50-day average, exit at the next open when it closes below, with a
-15% stop. Costs: 0.1% fee and 0.05% slippage per side. Downloads daily candles from
Binance's public API (no key needed).

Usage:
    .venv\\Scripts\\python.exe research\\trend_history_check.py
"""

import json, urllib.request, datetime as dt
import numpy as np, pandas as pd
def get(url):
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)
def daily(sym):
    rows, t = [], int(dt.datetime(2019,9,1,tzinfo=dt.timezone.utc).timestamp()*1000)
    while True:
        d = get(f"https://api.binance.com/api/v3/klines?symbol={sym}&interval=1d&startTime={t}&limit=1000")
        rows += d
        if len(d) < 1000: break
        t = d[-1][0] + 1
    df = pd.DataFrame(rows).iloc[:, :5]
    df.columns = ["t","open","high","low","close"]
    df.index = pd.to_datetime(df.pop("t"), unit="ms", utc=True)
    return df.astype(float)

FEE, SLIP, STOP = 0.001, 0.0005, 0.15
def run(weights, start, end):
    data = {s: daily(s) for s in weights}
    for s, df in data.items():
        df["sma"] = df["close"].rolling(50).mean()
        df["sig"] = (df["close"] > df["sma"]).shift(1)   # yesterday's close decides today's open
    days = pd.date_range(start, end, freq="D", tz="UTC")
    cash, pos = 1.0, {}   # pos[s] = (qty, entry_price)
    eq_curve, trades = [], 0
    for d in days:
        # mark-to-market equity at open
        opens = {s: data[s].loc[d, "open"] for s in weights if d in data[s].index}
        equity = cash + sum(q * opens.get(s, e) for s, (q, e) in pos.items())
        for s, w in weights.items():
            if d not in data[s].index: continue
            row = data[s].loc[d]
            sig = row["sig"]
            if s in pos and sig is False:
                q, e = pos.pop(s); cash += q * row["open"] * (1 - SLIP) * (1 - FEE); trades += 1
            elif s not in pos and sig is True and not np.isnan(row["sma"]):
                stake = min(w * equity, cash)
                if stake > 0:
                    px = row["open"] * (1 + SLIP)
                    pos[s] = (stake * (1 - FEE) / px, px); cash -= stake
            if s in pos:   # intraday disaster stop
                q, e = pos[s]
                if row["low"] <= e * (1 - STOP):
                    px = min(row["open"], e * (1 - STOP)) * (1 - SLIP)
                    cash += q * px * (1 - FEE); pos.pop(s); trades += 1
        closes = {s: data[s].loc[d, "close"] for s in weights if d in data[s].index}
        eq_curve.append((d, cash + sum(q * closes.get(s, e) for s, (q, e) in pos.items())))
    eq = pd.Series(dict(eq_curve))
    bh = sum(w * data[s]["close"].reindex(days).ffill() / data[s]["close"].reindex(days).dropna().iloc[0] for s, w in weights.items())
    return eq, bh, trades

def stats(eq, bh, a, b):
    e, h = eq[a:b], bh[a:b]
    ret = e.iloc[-1] / e.iloc[0] - 1
    dd = (e / e.cummax() - 1).min()
    hret = h.iloc[-1] / h.iloc[0] - 1
    hdd = (h / h.cummax() - 1).min()
    return f"{ret*100:+7.1f}% (worst drop {dd*100:5.1f}%)  | buy&hold {hret*100:+7.1f}% (worst drop {hdd*100:5.1f}%)"

periods = [("2020-03-01","2020-12-31"),("2021-01-01","2021-12-31"),("2022-01-01","2022-12-31"),("2023-01-01","2023-12-31"),
           ("2021-01-01","2023-12-31"),("2024-03-01","2025-12-31"),("2026-01-01","2026-10-31"),("2026-01-01","2026-12-09")]
for name, w, start in [("BTC+ETH 50/50", {"BTCUSDT":.5,"ETHUSDT":.5}, "2020-03-01"),
                       ("Top 6 tiered", {"BTCUSDT":.3,"ETHUSDT":.2,"XRPUSDT":.125,"SOLUSDT":.125,"DOGEUSDT":.125,"TRXUSDT":.125}, "2021-01-01")]:
    eq, bh, n = run(w, start, "2026-12-09")
    print(f"\n{name}  ({n} exits total)")
    for a, b in periods:
        if pd.Timestamp(a, tz="UTC") < eq.index[0]: continue
        print(f"  {a} .. {b}: {stats(eq, bh, a, b)}")
