"""
Does a limit on total account loss help the 50-day trend rule (TrendRider)?

Replays the rule on daily candles from 2020 and compares:
- no limit (today's behaviour);
- "pause": stop opening new positions once the account is X% below its peak. Open positions
  stay until their own exit;
- "sell all": the same trigger, but every position is sold at once;
- "half size": the same trigger, but new positions are half as big instead of none;
- simply trading a smaller share of the account all the time (the benchmark to beat).

A paused account that has sold its last coin sits in cash, so it can never climb back to its
peak by itself. Every pause therefore needs a resume rule, and three kinds are tested:
- a fixed number of days;
- BTC closing above its 200-day average;
- a paper copy of the bot, trading without a limit, winning back half of its own drop.
"never" shows what happens without one (a person has to switch the bot back on).
On resuming, the peak is reset to the current balance.

Same rule, stop and costs as trend_history_check.py: decisions at the daily open using only
completed candles, 0.1% fee and 0.05% slippage per side, -15% stop. Exchange minimum order
sizes are ignored. Drops are measured on daily closes. Prices come from Binance, except the
2017-2019 run, which uses Coinbase because Binance has too little history before 2018. That run
is the independent check: neither the rule nor any limit was chosen on it.

Usage:
    .venv\\Scripts\\python.exe research\\drawdown_limit_study.py
"""

import datetime as dt
import json
import time
import urllib.request
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np
import pandas as pd

FEE, SLIP, STOP = 0.001, 0.0005, 0.15
END = pd.Timestamp(dt.datetime.now(dt.timezone.utc).date()) - pd.Timedelta(days=1)  # last full day

# name: (weights, first day, last day, price source)
PORTFOLIOS = {
    "Top 6 (current setup)": (
        {"BTC": 0.30, "ETH": 0.20, "XRP": 0.125, "SOL": 0.125, "DOGE": 0.125, "TRX": 0.125},
        "2021-01-01", END, "binance",
    ),
    "BTC + ETH 50/50": ({"BTC": 0.5, "ETH": 0.5}, "2020-03-01", END, "binance"),
    "BTC + ETH 50/50, unseen 2017-2019": (
        {"BTC": 0.5, "ETH": 0.5}, "2017-01-01", pd.Timestamp("2019-12-31"), "coinbase",
    ),
}


def get(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except OSError:
            if attempt == 4:
                raise
            time.sleep(3)


def binance_candles(coin: str) -> pd.DataFrame:
    rows, start = [], int(dt.datetime(2019, 6, 1, tzinfo=dt.timezone.utc).timestamp() * 1000)
    while True:
        chunk = get(
            "https://api.binance.com/api/v3/klines"
            f"?symbol={coin}USDT&interval=1d&startTime={start}&limit=1000"
        )
        rows += chunk
        if len(chunk) < 1000:
            break
        start = chunk[-1][0] + 1
    df = pd.DataFrame(rows).iloc[:, :5]
    df.columns = ["t", "open", "high", "low", "close"]
    df.index = pd.to_datetime(df.pop("t"), unit="ms")
    return df.astype(float)


def coinbase_candles(coin: str) -> pd.DataFrame:
    rows = []
    for start in pd.date_range("2016-06-01", "2019-12-31", freq="290D"):
        end = min(start + pd.Timedelta(days=289), pd.Timestamp("2019-12-31"))
        rows += get(
            f"https://api.exchange.coinbase.com/products/{coin}-USD/candles"
            f"?granularity=86400&start={start.date()}&end={end.date()}"
        )
    df = pd.DataFrame(rows, columns=["t", "low", "high", "open", "close", "volume"])
    df.index = pd.to_datetime(df.pop("t"), unit="s")
    df = df[["open", "high", "low", "close"]].astype(float).sort_index()
    # Two momentary crashes on Coinbase alone (BTC $0.06 on 2017-04-15, ETH $0.10 on 2017-06-21)
    # would sell at the bottom and drown out everything else, so those two lows are corrected.
    body_low = df[["open", "close"]].min(axis=1)
    return df.assign(low=df["low"].where(df["low"] > body_low * 0.5, body_low))


def daily(coin: str, source: str) -> pd.DataFrame:
    df = binance_candles(coin) if source == "binance" else coinbase_candles(coin)
    # Shifted: today's open may only use yesterday's close.
    df["up"] = (df["close"] > df["close"].rolling(50).mean()).shift(1, fill_value=False)
    df["up200"] = (df["close"] > df["close"].rolling(200).mean()).shift(1, fill_value=False)
    return df


@dataclass(frozen=True)
class Limit:
    action: str = "none"  # none | pause | sell | half
    drop: float = 0.0
    resume: str = "never"  # never | days | btc200 | paper
    days: int = 0


def replay(data, weights, start, end=END, share=1.0, limit=Limit(), paper=None):
    """Returns daily equity (starting at 1.0) and the number of days with the limit active."""
    days = pd.date_range(start, end, freq="D")
    coins = list(weights)
    col = {c: {k: data[c][k].reindex(days).to_numpy() for k in ("open", "low", "close", "up")}
           for c in coins}
    btc200 = data["BTC"]["up200"].reindex(days).to_numpy()
    cash, pos = 1.0, {}
    equity = np.empty(len(days))
    last, peak, active_since, active_days = 1.0, 1.0, None, 0
    paper_low = paper_peak = None

    def sell(coin, price):
        nonlocal cash
        cash += pos.pop(coin)[0] * price * (1 - SLIP) * (1 - FEE)

    for i in range(len(days)):
        if limit.action != "none":
            if active_since is None and last <= peak * (1 - limit.drop):
                active_since = i
                if paper is not None and i:
                    paper_peak = paper[:i].max()
                    paper_low = paper[i - 1]
                if limit.action == "sell":
                    for coin in list(pos):
                        sell(coin, col[coin]["open"][i])
            elif active_since is not None:
                if limit.resume == "days":
                    done = i - active_since >= limit.days
                elif limit.resume == "btc200":
                    done = bool(btc200[i])
                elif limit.resume == "paper":
                    paper_low = min(paper_low, paper[i - 1])
                    done = paper[i - 1] >= (paper_low + paper_peak) / 2
                else:
                    done = False
                if done:
                    active_since, peak = None, last
        active = active_since is not None
        active_days += active
        size = share * (0.0 if active and limit.action in ("pause", "sell")
                        else 0.5 if active else 1.0)

        now = cash + sum(q * col[c]["open"][i] for c, (q, _) in pos.items())
        for coin in coins:
            c = col[coin]
            if coin in pos and not c["up"][i]:
                sell(coin, c["open"][i])
            elif coin not in pos and c["up"][i] and size > 0:
                stake = min(weights[coin] * size * now, cash)
                if stake > 0:
                    price = c["open"][i] * (1 + SLIP)
                    pos[coin] = (stake * (1 - FEE) / price, price)
                    cash -= stake
            if coin in pos:
                stop = pos[coin][1] * (1 - STOP)
                if c["low"][i] <= stop:
                    sell(coin, min(c["open"][i], stop))
        last = cash + sum(q * col[c]["close"][i] for c, (q, _) in pos.items())
        peak = max(peak, last)
        equity[i] = last
    return pd.Series(equity, days), active_days


def worst_drop(eq: pd.Series) -> float:
    return float((eq / np.maximum(eq.cummax(), 1.0) - 1).min())


def yearly(eq: pd.Series) -> float:
    return float(eq.iloc[-1] ** (365.25 / len(eq)) - 1)


def by_year(eq: pd.Series) -> dict[int, float]:
    ends = eq.groupby(eq.index.year).last()
    return (ends / ends.shift(1, fill_value=1.0) - 1).to_dict()


def variants():
    yield "No limit", Limit()
    for drop in (0.15, 0.20, 0.25, 0.30, 0.40):
        yield f"Pause at -{drop:.0%}, 30 days", Limit("pause", drop, "days", 30)
        yield f"Pause at -{drop:.0%}, 90 days", Limit("pause", drop, "days", 90)
        yield f"Pause at -{drop:.0%}, 180 days", Limit("pause", drop, "days", 180)
        yield f"Pause at -{drop:.0%}, BTC>200d", Limit("pause", drop, "btc200")
        yield f"Pause at -{drop:.0%}, paper copy", Limit("pause", drop, "paper")
        yield f"Pause at -{drop:.0%}, never", Limit("pause", drop, "never")
    for resume, n in (("days", 90), ("btc200", 0), ("paper", 0)):
        yield f"Sell all at -25%, {resume} {n or ''}".strip(), Limit("sell", 0.25, resume, n)
        yield f"Half size at -25%, {resume} {n or ''}".strip(), Limit("half", 0.25, resume, n)


# Half the account traded, plus a pause until BTC is back above its 200-day average.
COMBINED = [(f"50% + pause at -{drop:.0%}, BTC>200d", Limit("pause", drop, "btc200"))
            for drop in (0.10, 0.15, 0.20, 0.25)]


def report(name: str) -> str:
    weights, start, end, source = PORTFOLIOS[name]
    with ThreadPoolExecutor(6) as pool:
        data = dict(zip(weights, pool.map(lambda c: daily(c, source), weights)))
    every_day = pd.date_range(start, end)
    missing = {c: int(data[c]["close"].reindex(every_day).isna().sum()) for c in weights}
    if any(missing.values()):
        raise ValueError(f"{name}: missing days {missing}")

    def run(first=start, **kwargs):
        return replay(data, weights, first, end, **kwargs)

    out = []
    base, _ = run()
    paper = base.to_numpy()
    ladder = [(s, run(share=s)[0]) for s in np.round(np.arange(0.05, 1.0001, 0.05), 2)]
    drops = np.array([-worst_drop(eq) for _, eq in ladder])
    rates = np.array([yearly(eq) for _, eq in ladder])

    out.append(f"\n=== {name}, {start} to {end.date()} ===")
    out.append("'same-drop' = yearly return from simply trading a smaller share all the time, "
               "sized to the same worst drop")
    out.append(f"{'':34}{'100 ->':>8}{'yearly':>8}{'worst':>8}{'same-drop':>11}{'active':>8}  "
               + "".join(f"{y:>7}" for y in sorted(by_year(base))))

    def line(label, eq, active, benchmark=True):
        drop = -worst_drop(eq)
        match = f"{np.interp(drop, drops, rates):+.1%}" if benchmark else ""
        out.append(f"{label:34}{eq.iloc[-1] * 100:8.0f}{yearly(eq):+8.1%}{-drop:8.1%}{match:>11}"
                   f"{active / len(eq):8.0%}  "
                   + "".join(f"{r:+7.0%}" for r in by_year(eq).values()))

    for label, limit in variants():
        line(label, *run(limit=limit, paper=paper))
    for share, eq in ladder:
        if share in (0.25, 0.4, 0.5, 0.6, 0.75):
            line(f"Always trade {share:.0%} of account", eq, 0, False)
    for label, limit in COMBINED:
        line(label, *run(share=0.5, limit=limit))

    # The trigger depends on the peak, hence on the day the bot was started. Repeat from the
    # first of every month that leaves at least two years of data.
    starts = pd.date_range(start, end - pd.Timedelta(days=729), freq="MS")
    out.append(f"\n{len(starts)} different start months, each run to {end.date()}:")
    out.append(f"{'':34}{'median yearly':>14}{'median worst':>14}{'worst worst':>13}"
               f"{'beats no limit':>16}{'beats same-drop':>17}")
    chosen = [(label, v) for label, v in variants() if "-25%" in label or label == "No limit"]
    chosen += [(label, v) for label, v in variants() if v.resume == "btc200" and v.drop != 0.25]
    rows = {}
    for s in starts:
        free = run(s)[0]
        lad = [run(s, share=x)[0] for x in (0.1, 0.25, 0.4, 0.55, 0.7, 0.85, 1.0)]
        ld, lr = np.array([-worst_drop(e) for e in lad]), np.array([yearly(e) for e in lad])
        runs = [(label, run(s, limit=v, paper=free.to_numpy())[0]) for label, v in chosen]
        runs.append(("Always trade 50% of account", run(s, share=0.5)[0]))
        runs += [(label, run(s, share=0.5, limit=v)[0]) for label, v in COMBINED]
        for label, eq in runs:
            drop = -worst_drop(eq)
            rows.setdefault(label, []).append(
                (yearly(eq), drop, yearly(eq) > yearly(free) + 1e-9,
                 yearly(eq) > np.interp(drop, ld, lr) + 1e-9))
    for label, r in rows.items():
        a = np.array(r, dtype=float)
        out.append(f"{label:34}{np.median(a[:, 0]):+14.1%}{-np.median(a[:, 1]):14.1%}"
                   f"{-a[:, 1].max():13.1%}{a[:, 2].mean():16.0%}{a[:, 3].mean():17.0%}")
    return "\n".join(out)


def main():
    with ProcessPoolExecutor(len(PORTFOLIOS)) as pool:
        for text in pool.map(report, PORTFOLIOS):
            print(text)


if __name__ == "__main__":
    main()
