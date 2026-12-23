"""Breakout and momentum setups on closed 5-minute candles, scored on strength and on reaching the target in time."""
import math
from datetime import datetime, timedelta, timezone

import config

BREAKOUT_BARS = 36   # 3 hours
MOMENTUM_BARS = 12   # 1 hour
ATR_BARS = 14
MIN_CANDLES = BREAKOUT_BARS + 1
SIGN = {"LONG": 1, "SHORT": -1}


def closed_candles(prices, now, length=config.BAR):
    """Mid-price candles, oldest first, without the one still forming."""
    out = []
    for p in prices:
        start = datetime.fromisoformat(p["snapshotTimeUTC"]).replace(tzinfo=timezone.utc)
        if start + length <= now:
            o, h, l, c = ((p[k]["bid"] + p[k]["ask"]) / 2 for k in ("openPrice", "highPrice", "lowPrice", "closePrice"))
            out.append({"t": start, "o": o, "h": h, "l": l, "c": c})
    return sorted(out, key=lambda c: c["t"])


def atr(candles):
    ranges = [max(b["h"], a["c"]) - min(b["l"], a["c"]) for a, b in zip(candles[-ATR_BARS - 1:], candles[-ATR_BARS:])]
    return sum(ranges) / len(ranges)


def detect(candles):
    """Every setup on the last closed candle. chart_stop is a distance from the close."""
    if len(candles) < MIN_CANDLES:
        return []
    last, unit, found = candles[-1], atr(candles), []
    if unit <= 0:
        return []

    before = candles[-BREAKOUT_BARS - 1:-1]
    for side, level in (("LONG", max(c["h"] for c in before)), ("SHORT", min(c["l"] for c in before))):
        beyond = (last["c"] - level) * SIGN[side]
        if beyond > 0:
            found.append({
                "kind": "breakout", "side": side, "level": level, "atr": unit,
                "strength": 0.5 * min(1, beyond / unit) + 0.5 * min(1, (last["h"] - last["l"]) / (2 * unit)),
                "chart_stop": max(1.5 * unit, beyond + 0.5 * unit)})

    window = candles[-MOMENTUM_BARS - 1:]
    net = window[-1]["c"] - window[0]["c"]
    path = sum(abs(b["c"] - a["c"]) for a, b in zip(window, window[1:]))
    efficiency = abs(net) / path if path else 0
    push = abs(net) / (unit * math.sqrt(MOMENTUM_BARS))
    if efficiency >= 0.4 and push >= 0.6:  # a push of 0.6 is about one standard deviation
        side = "LONG" if net > 0 else "SHORT"
        swing = last["c"] - min(c["l"] for c in window) if net > 0 else max(c["h"] for c in window) - last["c"]
        found.append({
            "kind": "momentum", "side": side, "level": None, "atr": unit,
            "strength": 0.5 * min(1, push / 1.5) + 0.5 * efficiency,
            "chart_stop": max(1.5 * unit, swing)})
    return found


def expected_variance(hourly, recent, now, deadline):
    """Variance of the log return from now to deadline: the usual level for those hours of the day,
    scaled by how lively the last hours have been against their own usual level."""
    by_hour = {}
    for c in hourly:
        by_hour.setdefault(c["t"].hour, []).append(math.log(c["c"] / c["o"]) ** 2)
    if not by_hour:
        return 0.0
    usual = {h: sum(v) / len(v) for h, v in by_hour.items()}

    def usual_between(start, end):
        total, t = 0.0, start
        while t < end:
            step = min(end, t.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
            total += usual.get(t.hour, 0.0) * (step - t).total_seconds() / 3600
            t = step
        return total

    bars = recent[-BREAKOUT_BARS:]
    actual = sum(math.log(c["c"] / c["o"]) ** 2 for c in bars)
    normal = sum(usual.get(c["t"].hour, 0.0) for c in bars) * config.BAR.total_seconds() / 3600
    lively = min(2.0, max(0.5, actual / normal)) if normal else 1.0
    return lively * usual_between(now, deadline)


def exit_odds(target, stop, variance):
    """(target, stop, time limit) probabilities for a driftless random walk between two barriers.
    target and stop are fractions of price. No edge is assumed, so this compares setups; it does not forecast."""
    if variance <= 0:
        return 0.0, 0.0, 1.0
    width = target + stop

    def hits(start):
        x = start / width
        tail = sum(2 / (n * math.pi) * (-1) ** n * math.sin(n * math.pi * x)
                   * math.exp(-(n * math.pi) ** 2 * variance / (2 * width ** 2)) for n in range(1, 400))
        return min(1.0, max(0.0, x + tail))

    p_target, p_stop = hits(stop), hits(target)
    return p_target, p_stop, max(0.0, 1 - p_target - p_stop)


def score(strength, target, variance):
    """0-100: half setup strength, half how much of the target distance a typical move covers in the time left."""
    reach = min(1.0, math.sqrt(variance) / target)
    return round(50 * strength + 50 * reach, 1), reach
