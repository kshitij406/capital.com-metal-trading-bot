"""Entry rules on closed 1-minute and 5-minute candles, and the exit rule. The bot and the backtest share this file."""
from datetime import datetime, timezone

import numpy as np

import config

T, BO, BH, BL, BC, AO, AH, AL, AC = range(9)  # columns: time, bid open high low close, ask open high low close
VOL_BARS = 60
TREND_BARS = 6      # 5-minute candles
NEEDED = 200        # 1-minute candles the live bot loads
SIGN = {"LONG": 1, "SHORT": -1}


def candle_rows(prices):
    """API candles as rows in the column order above."""
    return [[datetime.fromisoformat(p["snapshotTimeUTC"]).replace(tzinfo=timezone.utc).timestamp(),
             *(p[k][s] for s in ("bid", "ask") for k in ("openPrice", "highPrice", "lowPrice", "closePrice"))]
            for p in prices]


def closed(prices, now):
    """Candle array, oldest first, without the one still forming."""
    rows = sorted(r for r in candle_rows(prices) if r[T] + 60 <= now.timestamp())
    return np.array(rows) if rows else np.empty((0, 9))


def five_minute(c):
    """Closed 5-minute candles built from 1-minute candles, same columns. The first may be partial and is dropped."""
    five = c[:, T] // 300
    starts = np.flatnonzero(np.append(True, np.diff(five) != 0))
    ends = np.append(starts[1:], len(c)) - 1
    out = np.column_stack([five[starts] * 300, *(col for o, h, l, k in ((BO, BH, BL, BC), (AO, AH, AL, AC)) for col in (
        c[starts, o], np.maximum.reduceat(c[:, h], starts), np.minimum.reduceat(c[:, l], starts), c[ends, k]))])
    return out[1:][out[1:, T] + 300 <= c[-1, T] + 60]


def features(c):
    """Per candle, from that candle and earlier ones only."""
    t, close = c[:, T], (c[:, BC] + c[:, AC]) / 2
    change = np.diff(np.log(close), prepend=np.log(close[0]))
    total = np.cumsum(change ** 2)
    vol = np.full(len(c), np.nan)
    vol[VOL_BARS:] = np.sqrt((total[VOL_BARS:] - total[:-VOL_BARS]) / VOL_BARS)  # typical 1-minute move
    fresh = np.zeros(len(c), bool)
    fresh[VOL_BARS:] = t[VOL_BARS:] - t[:-VOL_BARS] <= 90 * 60  # not across a market close

    # direction of the last half hour on closed 5-minute candles
    five = t // 300
    last = np.flatnonzero(np.append(np.diff(five) != 0, True))
    done = np.searchsorted(five[last], (t + 60) // 300) - 1
    trend = np.where(done >= TREND_BARS, np.sign(close[last][done] - close[last][done - TREND_BARS]), 0)
    return {"close": close, "high": (c[:, BH] + c[:, AH]) / 2, "low": (c[:, BL] + c[:, AL]) / 2,
            "vol": vol, "fresh": fresh, "trend": trend}


def rolling_before(x, n, best):
    """Highest or lowest of the n values before each one."""
    out = np.full(len(x), np.nan)
    if len(x) > n:
        out[n:] = best(np.lib.stride_tricks.sliding_window_view(x[:-1], n), axis=1)
    return out


def signals(f, kind, rule, target_fraction):
    """(side, score) per candle: side is 1, -1 or 0. A signal fires on the candle where the condition turns true."""
    close, unit, n = f["close"], f["close"] * f["vol"], rule["bars"]
    reach = f["vol"] * np.sqrt(60) / target_fraction  # a typical hour's move against the target distance
    with np.errstate(invalid="ignore", divide="ignore"):
        if kind == "breakout":
            up = (close - rolling_before(f["high"], n, np.max)) / unit
            down = (rolling_before(f["low"], n, np.min) - close) / unit
        else:
            up = np.full(len(close), np.nan)
            up[n:] = (close[n:] - close[:-n]) / (unit[n:] * np.sqrt(n))
            down = -up
        good = f["fresh"] & (reach >= rule["reach"])
        long, short = (good & (x > rule["push"]) & (f["trend"] == s) for x, s in ((up, 1), (down, -1)))
        strength = np.where(long, up, np.where(short, down, 0)) / (rule["push"] + 2)
    side = long.astype(int) - short.astype(int)
    turned = side != np.concatenate(([0], side[:-1]))
    score = 50 * np.minimum(1, strength) + 50 * np.minimum(1, np.nan_to_num(reach) / 3)
    return np.where(turned, side, 0), score


def detect(c, target_fraction):
    """Setups on the newest closed candle."""
    if len(c) <= VOL_BARS + 1:
        return []
    f, out = features(c), []
    for kind, rule in config.RULES.items():
        side, score = signals(f, kind, rule, target_fraction)
        if side[-1]:
            out.append({"kind": kind, "side": "LONG" if side[-1] > 0 else "SHORT", "score": round(float(score[-1]), 1),
                        "typical_hour_move": float(f["vol"][-1] * np.sqrt(60) * f["close"][-1])})
    return out


def replay_exit(c, side, entry, stop, target, start, deadline):
    """(result, price, time) of a position on 1-minute candles, or None without data.
    The stop wins when one candle touches both, and fills at the open when the price jumps past it."""
    sign = SIGN[side]
    o, h, l, close = (BO, BH, BL, BC) if sign > 0 else (AO, AH, AL, AC)
    last = None
    for r in c:
        if r[T] < start or r[T] >= deadline:
            continue
        worst, best = (r[l], r[h]) if sign > 0 else (r[h], r[l])
        if (worst - stop) * sign <= 0:
            return "STOP", (min if sign > 0 else max)(stop, r[o]), r[T] + 60
        if (best - target) * sign >= 0:
            return "TARGET", target, r[T] + 60
        last = "TIME", r[close], r[T] + 60
    return last
