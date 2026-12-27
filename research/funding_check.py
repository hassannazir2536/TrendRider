"""
Funding-rate check: what would a market-neutral "long spot, short perpetual" position have
earned per year from Binance USD-M futures funding? Before trading costs. Public API, no key.

Usage:
    .venv\\Scripts\\python.exe research\\funding_check.py
"""

import json, urllib.request, datetime as dt
import pandas as pd
def get(url):
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)
start = int(dt.datetime(2024,1,1,tzinfo=dt.timezone.utc).timestamp()*1000)
for sym in ["BTCUSDT","ETHUSDT","SOLUSDT","XRPUSDT"]:
    rows, t = [], start
    while True:
        d = get(f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={sym}&startTime={t}&limit=1000")
        if not d: break
        rows += d
        t = d[-1]["fundingTime"] + 1
        if len(d) < 1000: break
    df = pd.DataFrame(rows)
    df["t"] = pd.to_datetime(df["fundingTime"], unit="ms", utc=True)
    df["r"] = df["fundingRate"].astype(float)
    df["y"] = df["t"].dt.year
    g = df.groupby("y")["r"]
    # Annualized carry for short-perp/long-spot = sum of funding received per year, scaled to 365 days.
    out = []
    for y, s in g:
        days = (df[df.y==y]["t"].max() - df[df.y==y]["t"].min()).days + 1
        out.append(f"{y}: {s.sum()/days*365*100:5.1f}%/yr neg={ (s<0).mean()*100:3.0f}%")
    print(sym, " | ".join(out), "| last:", df["t"].max().date())
