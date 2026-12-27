"""
Multi-timeframe scalping study: do short-term entries that follow the higher-timeframe trend
earn more than trading costs?

Every entry rule only fires when the 1-day, 4-hour and 1-hour trends agree. Each signal is
traded as a bracket: enter at the next candle's open, exit at an ATR-based stop or target, or
after a time limit. If stop and target are both touched inside one candle, the stop is assumed
(the pessimistic choice). Trades on one pair never overlap.

Short trades are tested by running the same rules on the price series turned upside down
(1/price), so every long rule has an exact mirror. Shorts are only possible on futures or
margin, so they matter for the spot-vs-futures question.

Results are reported before costs ("gross") and after four all-in cost levels per round trip:
    spot          0.10% + 0.10% fee + 0.02% slippage per side           = 0.24%
    spot+BNB      0.075% + 0.075% fee + slippage                        = 0.19%
    fut-taker     0.05% + 0.05% fee + slippage (USD-M futures, VIP 0)   = 0.14%
    fut-maker     0.02% limit entry + 0.05% exit + exit slippage        = 0.09%
The fut-maker level is optimistic: a limit entry is not always filled, and the trades it
misses tend to be the winners.

Usage:
    .venv\\Scripts\\python.exe research\\mtf_scalp_study.py --timeframe 5m
    .venv\\Scripts\\python.exe research\\mtf_scalp_study.py --timeframe 1m --pairs BTC/USDT ETH/USDT SOL/USDT XRP/USDT
    .venv\\Scripts\\python.exe research\\mtf_scalp_study.py --timeframe 15m --stop 2 --target 4 --max-hold 32
"""

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
import talib

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "user_data" / "data" / "binance"

COSTS = {"spot": 0.0024, "spot+BNB": 0.0019, "fut-taker": 0.0014, "fut-maker": 0.0009}
MINUTES = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "1h": 60}


def default_pairs() -> list[str]:
    config = json.loads((ROOT / "user_data" / "config.json").read_text(encoding="utf-8"))
    return config["exchange"]["pair_whitelist"]


def load(pair: str, timeframe: str) -> pd.DataFrame | None:
    source = "1m" if timeframe == "3m" else timeframe
    path = DATA_DIR / f"{pair.replace('/', '_')}-{source}.feather"
    if not path.exists():
        return None
    df = pd.read_feather(path).sort_values("date").reset_index(drop=True)
    if timeframe == "3m":
        df = (
            df.set_index("date")
            .resample("3min", label="left", closed="left")
            .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
            .dropna()
            .reset_index()
        )
    return df


def invert(df: pd.DataFrame) -> pd.DataFrame:
    """Upside-down prices: a long trade here is a short trade on the original."""
    out = df.copy()
    out["open"], out["close"] = 1 / df["open"], 1 / df["close"]
    out["high"], out["low"] = 1 / df["low"], 1 / df["high"]
    return out


def context(pair: str, invert_prices: bool) -> list[pd.DataFrame]:
    """Higher-timeframe trend flags, using completed candles only (shifted by one)."""
    frames = []
    for tf in ("1d", "4h", "1h"):
        df = load(pair, tf)
        if invert_prices:
            df = invert(df)
        c = df["close"]
        out = pd.DataFrame({"date": df["date"]})
        if tf == "1d":
            out["d_up"] = c > talib.SMA(c, 50)
            out["pdh"] = df["high"]
        elif tf == "4h":
            out["h4_up"] = c > talib.EMA(c, 50)
        else:
            out["h1_up"] = talib.EMA(c, 20) > talib.EMA(c, 50)
        cols = [x for x in out.columns if x != "date"]
        out[cols] = out[cols].shift(1)
        frames.append(out.dropna())
    return frames


def add_indicators(df: pd.DataFrame, ctx: list[pd.DataFrame]) -> pd.DataFrame:
    o, h, l, c, v = df["open"], df["high"], df["low"], df["close"], df["volume"]
    df["ema20"] = talib.EMA(c, 20)
    df["ema50"] = talib.EMA(c, 50)
    df["rsi"] = talib.RSI(c, 14)
    df["macd"], df["macd_sig"], df["macd_hist"] = talib.MACD(c, 12, 26, 9)
    df["atr"] = talib.ATR(h, l, c, 14)
    mid = c.rolling(20).mean()
    std = c.rolling(20).std()
    df["bb_up"] = mid + 2 * std
    bbw = 4 * std / mid
    df["squeeze"] = (bbw < bbw.rolling(100).quantile(0.2)).shift(1, fill_value=False)
    df["high20"] = h.rolling(20).max().shift(1)
    df["vol_mean"] = v.rolling(20).mean()
    typical = (h + l + c) / 3
    day = df["date"].dt.floor("D")
    df["vwap"] = (typical * v).groupby(day).cumsum() / v.groupby(day).cumsum()
    for frame in ctx:
        df = pd.merge_asof(df, frame, on="date", direction="backward")
    df["regime"] = (df["d_up"] == True) & (df["h4_up"] == True) & (df["h1_up"] == True)  # noqa: E712
    return df


def rules(df: pd.DataFrame) -> dict[str, pd.Series]:
    c, o, l, v = df["close"], df["open"], df["low"], df["volume"]
    up = df["regime"]
    ema_pullback = (l <= df["ema20"]) & (c > df["ema20"]) & (df["ema20"] > df["ema50"]) & (c > o)
    vwap_reclaim = (c.shift(1) < df["vwap"].shift(1)) & (c > df["vwap"])
    rsi_pullback = (df["rsi"].shift(1) < 40) & (df["rsi"] >= 40)
    macd_cross = (df["macd"] > df["macd_sig"]) & (df["macd"].shift(1) <= df["macd_sig"].shift(1)) & (df["macd"] < 0)
    breakout_vol = (c > df["high20"]) & (v > 2 * df["vol_mean"])
    squeeze_break = df["squeeze"] & (c > df["bb_up"])
    momentum = ((c / c.shift(3) - 1) > 1.5 * df["atr"] / c) & (v > 1.5 * df["vol_mean"])
    pdh_break = (c > df["pdh"]) & (c.shift(1) <= df["pdh"])
    confluence = (
        ((l <= df["vwap"]) | (l <= df["ema20"]))
        & (c > df["vwap"])
        & (c > df["ema20"])
        & df["rsi"].between(40, 60)
        & (df["macd_hist"] > df["macd_hist"].shift(1))
        & (v > df["vol_mean"])
    )
    return {
        "every candle, no filter": pd.Series(True, index=df.index),
        "every candle, trend only": up,
        "EMA20 pullback": ema_pullback & up,
        "VWAP reclaim": vwap_reclaim & up,
        "RSI pullback (40)": rsi_pullback & up,
        "MACD cross < 0": macd_cross & up,
        "breakout 20 + volume": breakout_vol & up,
        "squeeze breakout": squeeze_break & up,
        "momentum burst": momentum & up,
        "prev-day-high break": pdh_break & up,
        "confluence (5 checks)": confluence & up,
    }


def bracket_trades(df: pd.DataFrame, mask: pd.Series, stop: float, target: float, max_hold: int, short: bool):
    """Returns (entry dates, gross returns, ATR% at entry) for non-overlapping bracket trades."""
    o, h, l, c = (df[x].to_numpy() for x in ("open", "high", "low", "close"))
    atr = df["atr"].to_numpy()
    dates = df["date"].to_numpy()
    idx = np.flatnonzero(mask.fillna(False).to_numpy())
    out_dates, rets, atrs = [], [], []
    next_free = 0
    n = len(o)
    for i in idx:
        e = i + 1
        if i < next_free or e + max_hold >= n or not np.isfinite(atr[i]):
            continue
        entry = o[e]
        sl, tp = entry - stop * atr[i], entry + target * atr[i]
        lo, hi = l[e : e + max_hold], h[e : e + max_hold]
        hit_sl = lo <= sl
        hit_tp = hi >= tp
        j_sl = np.argmax(hit_sl) if hit_sl.any() else max_hold
        j_tp = np.argmax(hit_tp) if hit_tp.any() else max_hold
        if j_sl == max_hold and j_tp == max_hold:
            j, exit_ = max_hold - 1, c[e + max_hold - 1]
        elif j_sl <= j_tp:
            j, exit_ = j_sl, min(sl, o[e + j_sl])
        else:
            j, exit_ = j_tp, max(tp, o[e + j_tp])
        # On inverted prices, a short's profit is 1 - original_exit / original_entry.
        ret = (1 - entry / exit_) if short else (exit_ / entry - 1)
        out_dates.append(dates[e])
        rets.append(ret)
        atrs.append(atr[i] / entry)
        next_free = e + j + 1
    return np.asarray(out_dates), np.asarray(rets), np.asarray(atrs)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--timeframe", default="5m", choices=list(MINUTES))
    p.add_argument("--pairs", nargs="+", default=None, help="Default: pair_whitelist in config.json")
    p.add_argument("--stop", type=float, default=1.5, help="Stop distance in ATRs")
    p.add_argument("--target", type=float, default=2.5, help="Target distance in ATRs")
    p.add_argument("--max-hold", type=int, default=48, help="Time limit in candles")
    p.add_argument("--sides", nargs="+", default=["long", "short"], choices=["long", "short"])
    args = p.parse_args()

    tf = args.timeframe
    results: dict[tuple[str, str], list] = {}
    used = []
    for pair in args.pairs or default_pairs():
        base = load(pair, tf)
        if base is None:
            continue
        used.append(pair.split("/")[0])
        for side in args.sides:
            short = side == "short"
            df = invert(base) if short else base.copy()
            df = add_indicators(df, context(pair, short))
            df = df.iloc[200:].reset_index(drop=True)
            for name, mask in rules(df).items():
                d, r, a = bracket_trades(df, mask, args.stop, args.target, args.max_hold, short)
                results.setdefault((side, name), []).append((d, r, a))

    hold_h = args.max_hold * MINUTES[tf] / 60
    print(f"{tf} candles, {len(used)} pairs: {' '.join(used)}")
    print(f"Exit: stop {args.stop} ATR, target {args.target} ATR, time limit {args.max_hold} candles ({hold_h:g}h)")
    print("Round-trip costs: " + ", ".join(f"{k} {v:.2%}" for k, v in COSTS.items()))
    header = (
        f"{'side':5s} {'rule':26s} {'trades':>6s} {'ATR%':>5s} {'win%':>4s} {'gross':>7s} | "
        + " ".join(f"{k:>9s}" for k in COSTS)
        + " | gross by year"
    )
    print("\nAverage result per trade, % of position:")
    print(header)
    print("-" * len(header))
    for (side, name), parts in results.items():
        d = np.concatenate([x[0] for x in parts])
        r = np.concatenate([x[1] for x in parts])
        a = np.concatenate([x[2] for x in parts])
        if len(r) < 30:
            print(f"{side:5s} {name:26s} {len(r):6d}  (too few trades)")
            continue
        years = pd.DatetimeIndex(d).year
        by_year = " ".join(
            f"{y}:{r[years == y].mean() * 100:+.3f}({(years == y).sum()})" for y in sorted(set(years))
        )
        nets = " ".join(f"{(r - cost).mean() * 100:+9.3f}" for cost in COSTS.values())
        print(
            f"{side:5s} {name:26s} {len(r):6d} {np.median(a) * 100:5.2f} {np.mean(r > 0) * 100:4.0f} "
            f"{r.mean() * 100:+7.3f} | {nets} | {by_year}"
        )


if __name__ == "__main__":
    main()
