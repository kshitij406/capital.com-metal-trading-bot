"""Backtest of the scalp mode on Capital's own 1-minute bid and ask candles: python backtest.py

Rules are tuned on the oldest 70% and tested once on the newest 30%. Entries fill at the next candle's open, on the
real bid or offer. Sizes are rounded to Capital's steps for the
starting pot. Not modelled: the AI, the news filter, and slippage other than price jumps.
"""
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, time, timedelta, timezone
from itertools import product
from zoneinfo import ZoneInfo

import numpy as np

import config
import history
import risk
import strategy
from strategy import AC, AH, AL, AO, BC, BH, BL, BO, T

GRID = [(kind, dict(bars=n, push=p, reach=r)) for kind, bars, pushes in
        (("breakout", (15, 30, 60), (0.0, 0.5, 1.5)), ("momentum", (5, 10, 20), (1.5, 2.0, 2.5)))
        for n, p, r in product(bars, pushes, (0.5, 1.0, 1.5))]
TESTED_RULE = {"bars": 20, "push": 2.0, "reach": 1.5}  # the momentum rule this chose; dropped from the bot since
RANDOM_RUNS = 200
ROUNDS = 4000


def cutoffs(t):
    """Latest exit per candle: 15 minutes before the 17:00 New York fee or before the market closes."""
    zone, before = ZoneInfo("America/New_York"), config.CLOSE_BEFORE.total_seconds()
    first = datetime.fromtimestamp(t[0], timezone.utc).date() - timedelta(days=1)
    days = int((t[-1] - t[0]) // 86400) + 4
    fees = np.array([datetime.combine(first + timedelta(days=d), time(17), zone).timestamp() for d in range(days)])
    closes = np.append(t[:-1][np.diff(t) >= 1800], t[-1]) + 60
    return np.minimum(fees[np.searchsorted(fees, t, "right")], closes[np.searchsorted(closes, t, "right")]) - before


def rounded_exposure(price, inst, gbpusd):
    """Position value over the starting pot at each price, with the size rounded down to Capital's step."""
    value = price / gbpusd
    most = config.START_POT * (1 - config.MARGIN_BUFFER) / (value * inst.margin_pct / 100)
    size = np.maximum(inst.min_size, np.floor(most / inst.step + 1e-9) * inst.step)
    return size * value / config.START_POT


def outcomes(c, exposure):
    """P&L (share of the pot), exit time and result for entering at every candle's open, long and short."""
    t, hold = c[:, T], int(config.MAX_HOLD.total_seconds())
    stop_f, target_f = risk.distances(exposure)
    deadline = np.minimum(t + hold, cutoffs(t))
    out = {}
    for sign, (eo, o, h, l, cl) in ((1, (AO, BO, BH, BL, BC)), (-1, (BO, AO, AH, AL, AC))):
        entry = c[:, eo]
        stop, target = entry * (1 - sign * stop_f), entry * (1 + sign * target_f)
        price, when, result = entry.copy(), t.copy(), np.zeros(len(c), int)  # result: 0 time, 1 target, 2 stop
        live = deadline > t
        for step in range(hold // 60):
            i = np.flatnonzero(live[:len(c) - step]) if step else np.flatnonzero(live)
            j = i + step
            inside = t[j] < deadline[i]
            live[i[~inside]] = False
            i, j = i[inside], j[inside]
            worst, best = (c[j, l], c[j, h]) if sign > 0 else (c[j, h], c[j, l])
            hit_stop = (worst - stop[i]) * sign <= 0
            hit_target = ~hit_stop & ((best - target[i]) * sign >= 0)
            price[i], when[i] = c[j, cl], t[j] + 60
            jumped = np.minimum(stop[i], c[j, o]) if sign > 0 else np.maximum(stop[i], c[j, o])
            price[i[hit_stop]], result[i[hit_stop]] = jumped[hit_stop], 2
            price[i[hit_target]], result[i[hit_target]] = target[i][hit_target], 1
            live[i[hit_stop | hit_target]] = False
        gross = (price / entry - 1) * sign * exposure
        out[sign] = (gross - np.abs(gross) * config.CONVERSION_FEE, when, result)
    return out


class Market:
    """One instrument's candles with everything precomputed."""

    def __init__(self, inst, gbpusd):
        c = self.c = history.load(inst.epic)
        self.epic, self.target = inst.epic, risk.rule_target(inst.margin_pct)
        exposure = rounded_exposure(c[:, AO], inst, gbpusd)
        self.f, self.out, self.width = strategy.features(c), outcomes(c, exposure), risk.distances(exposure)[1] * c[:, AO]
        t = c[:, T]
        # signal on candle i, entry at the open of candle i+1
        self.ok = np.zeros(len(c), bool)
        nxt = c[1:]
        self.ok[:-1] = ((np.diff(t) <= 120) & (nxt[:, AO] - nxt[:, BO] <= config.MAX_SPREAD * self.width[1:])
                        & (cutoffs(t)[1:] - t[1:] >= config.MIN_TIME_LEFT.total_seconds()))
        self.hour = (t // 3600 % 24).astype(int)

    def entries(self, kind, rule, lo, hi):
        """Rows of [entry time, side, score, candle index]."""
        side, score = strategy.signals(self.f, kind, rule, self.target)
        i = np.flatnonzero((side != 0) & self.ok & (self.c[:, T] >= lo) & (self.c[:, T] < hi))
        return np.column_stack([self.c[i + 1, T], side[i], score[i], i + 1])

    def shuffled(self, e, lo, hi, rng):
        """The same number of entries at the same hours of the day, at random minutes and in random directions."""
        t = self.c[:, T]
        pool = np.flatnonzero(self.ok & (t >= lo) & (t < hi))
        hours, wanted, picks = self.hour[pool], self.hour[e[:, 3].astype(int) - 1], []
        for h in np.unique(wanted):
            choices = pool[hours == h]
            n = (wanted == h).sum()
            picks.append(rng.choice(choices, n, replace=n > len(choices)))
        i = np.concatenate(picks) if picks else np.empty(0, int)
        return np.column_stack([t[i + 1], rng.choice((-1, 1), len(i)), rng.random(len(i)), i + 1])


def trade(markets, entries):
    """Walk through the entries under the live rules: one position, daily limit, cooldown after a loss.
    Returns rows of [entry time, market number, P&L share, exit time, result]."""
    rows = [np.column_stack([e[:, :3], np.full(len(e), k), *(np.where(e[:, 1] > 0, m.out[1][x][e[:, 3].astype(int)],
            m.out[-1][x][e[:, 3].astype(int)]) for x in range(3))]) for k, (m, e) in enumerate(zip(markets, entries)) if len(e)]
    if not rows:
        return np.empty((0, 5))
    rows = np.concatenate(rows)
    rows = rows[np.lexsort((-rows[:, 2], rows[:, 0]))]
    free, day, count, blocked, taken = 0.0, None, 0, {}, []
    cooldown = config.LOSS_COOLDOWN.total_seconds()
    for t, _, _, k, pnl, end, result in rows.tolist():
        if t < free or t < blocked.get(k, 0):
            continue
        if t // 86400 != day:
            day, count = t // 86400, 0
        if count >= config.MAX_TRADES_PER_DAY:
            continue
        count += 1
        free = end
        if pnl < 0:
            blocked[k] = end + cooldown
        taken.append((t, k, pnl, end, result))
    return np.array(taken) if taken else np.empty((0, 5))


def summary(r, days):
    pnl = r[:, 2]
    wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
    return {"trades": len(r), "per_day": len(r) / days, "win_rate": len(wins) / max(1, len(r)),
            "breakeven": -losses.mean() / (wins.mean() - losses.mean()) if len(wins) and len(losses) else float("nan"),
            "mean": pnl.mean() if len(r) else 0.0, "t": pnl.mean() / pnl.std() * np.sqrt(len(r)) if len(r) > 2 else 0.0,
            "hold": (r[:, 3] - r[:, 0]).mean() / 60 if len(r) else 0.0,
            "exits": [float((r[:, 4] == x).mean()) if len(r) else 0.0 for x in (1, 2, 0)]}


def play_rounds(r, smallest_pot, seed=0):
    """Full rounds with pot, reserve and refill, drawing whole trading days at random from the results."""
    rng = np.random.default_rng(seed)
    days = [d[:, 2].tolist() for d in np.split(r, np.flatnonzero(np.diff(r[:, 0] // 86400)) + 1)]
    ends = {"WIN": [], "BUST": []}
    for _ in range(ROUNDS):
        m, result, n = risk.new_money(), None, 0
        while result is None and n < 20000:
            for share in days[rng.integers(len(days))]:
                n += 1
                m = risk.book(m, share * m["pot"])
                result, m = risk.verdict(m, lambda pot: pot >= smallest_pot)
                if result:
                    break
        if result:
            ends[result].append(n)
    everything = ends["WIN"] + ends["BUST"]
    return {"win": len(ends["WIN"]) / ROUNDS, "bust": len(ends["BUST"]) / ROUNDS,
            "median": float(np.median(everything)) if everything else float("nan"),
            "median_win": float(np.median(ends["WIN"])) if ends["WIN"] else float("nan"), "days": len(days)}


# ---- worker processes: each loads the markets once

CACHE = {}  # the test entries, computed once per worker


def _start(instruments, gbpusd):
    global MARKETS
    config.use("scalp")
    MARKETS = [Market(i, gbpusd) for i in instruments]


def _score(job):
    rules, lo, hi, days = job
    entries = [np.concatenate([m.entries(k, r, lo, hi) for k, r in rules]) for m in MARKETS]
    return summary(trade(MARKETS, entries), days)


def _random(job):
    """Mean P&L of random entries: all instruments together, then each alone. Keeps the trades of the first run."""
    rules, lo, hi, seed = job
    rng = np.random.default_rng(seed)
    if "real" not in CACHE:
        CACHE["real"] = [np.concatenate([m.entries(k, r, lo, hi) for k, r in rules]) for m in MARKETS]
    mixed = [m.shuffled(e, lo, hi, rng) for m, e in zip(MARKETS, CACHE["real"])]
    together = trade(MARKETS, mixed)
    alone = [trade([m], [e]) for m, e in zip(MARKETS, mixed)]
    mean = lambda r: float(r[:, 2].mean()) if len(r) else float("nan")
    return mean(together), [mean(r) for r in alone], [float((r[:, 2] > 0).mean()) if len(r) else float("nan") for r in alone], \
        together if seed < 20 else None


def main():
    from capital_api import CapitalAPI
    from market import Instrument
    config.use("scalp")
    api = CapitalAPI()
    instruments = {e: Instrument.from_api(api.get_market(e)) for e in config.EPICS}
    gbpusd = instruments["GBPUSD"].mid
    smallest_pot = min(risk.margin_gbp(i, i.min_size, gbpusd) for i in instruments.values()) / (1 - config.MARGIN_BUFFER)

    markets = [Market(i, gbpusd) for i in instruments.values()]
    start, end = max(m.c[0, T] for m in markets), min(m.c[-1, T] for m in markets)
    split = (start + 0.7 * (end - start)) // 86400 * 86400
    day = lambda x: f"{datetime.fromtimestamp(x, timezone.utc):%d %b %Y}"
    weekdays = lambda lo, hi: np.unique(markets[0].c[(markets[0].c[:, T] >= lo) & (markets[0].c[:, T] < hi), T] // 86400).size
    train_days, test_days = weekdays(start, split), weekdays(split, end)
    print(f"Tune {day(start)} to {day(split)} ({train_days} days), test {day(split)} to {day(end)} ({test_days} days)")
    print("\nShare of minutes where the spread rule allows a trade, and entry-spread median as share of the target:")
    for m in markets:
        s = (m.c[:, AO] - m.c[:, BO]) / m.width
        print(f"  {m.epic:7} {np.mean(s <= config.MAX_SPREAD):5.0%}  median {np.median(s):.1%}")

    with ProcessPoolExecutor(4, initializer=_start, initargs=(list(instruments.values()), gbpusd)) as pool:
        jobs = [([g], start, split, train_days) for g in GRID]
        results = list(pool.map(_score, jobs, chunksize=2))
        best = {}
        for (kind, rule), s in zip(GRID, results):
            if s["trades"] >= 300 and (kind not in best or s["t"] > best[kind][1]["t"]):
                best[kind] = (rule, s)
        print(f"\nTuning: {len(GRID)} rule settings, {sum(s['mean'] > 0 for s in results)} of them profitable after costs")
        for kind, (rule, s) in best.items():
            print(f"  best {kind}: {rule}  {s['trades']} trades, {s['mean']:+.3%} of the pot a trade, t {s['t']:+.1f}")
        options = [[(k, best[k][0])] for k in best] + [[(k, best[k][0]) for k in best]]
        scores = list(pool.map(_score, [(o, start, split, train_days) for o in options]))
        rules = options[int(np.argmax([s["t"] for s in scores]))]
        print("  chosen:", json.dumps(dict(rules)))

        # the only look at the newest 30%
        entries = [np.concatenate([m.entries(k, r, split, end) for k, r in rules]) for m in markets]
        together, alone = trade(markets, entries), [trade([m], [e]) for m, e in zip(markets, entries)]
        rand = list(pool.map(_random, [(rules, split, end, s) for s in range(RANDOM_RUNS)], chunksize=5))

    def line(name, r, random_means, random_wins=None):
        if len(r) < 3:
            print(f"{name:8} {len(r):6}  no trades to judge")
            return
        s, means = summary(r, test_days), np.array(random_means)
        beats = np.nanmean(s["mean"] > means)
        wins = f"{np.nanmean(random_wins):6.1%}" if random_wins is not None else "      "
        print(f"{name:8} {s['trades']:6} {s['per_day']:5.1f} {s['win_rate']:6.1%} {s['breakeven']:7.1%} {s['mean']:+8.3%} "
              f"{s['mean'] * config.START_POT * s['trades']:+9.2f} {s['hold']:5.0f}m  {' / '.join(f'{x:3.0%}' for x in s['exits']):>17}  "
              f"{np.nanmean(means):+8.3%} {wins} {beats:7.0%}")

    print(f"\nTEST, newest 30%, once. P&L is after spread and conversion; GBP assumes a constant £{config.START_POT:.0f} pot")
    print(f"{'':8} {'trades':>6} {'/day':>5} {'win':>6} {'needed':>7} {'a trade':>8} {'total GBP':>9} {'hold':>6}  "
          f"{'target/stop/time':>17}  {'random':>8} {'win':>6} {'beats':>7}")
    for k, m in enumerate(markets):
        line(m.epic, alone[k], [r[1][k] for r in rand], [r[2][k] for r in rand])
    line("TOGETHER", together, [r[0] for r in rand])
    print("'beats' is the share of random runs with a worse result. Around 50% means no skill; 95% or more would be evidence.")

    print(f"\nRounds simulated from the test days ({ROUNDS} each)")
    pool_random = np.concatenate([r[3] + [[i * 8.64e9, 0, 0, i * 8.64e9, 0]] for i, r in enumerate(rand) if r[3] is not None])
    for name, r in (("strategy", together), ("random", pool_random)):
        if len(r) < 3:
            continue
        p = play_rounds(r, smallest_pot)
        print(f"  {name:9} reaches £40: {p['win']:6.1%}   bust: {p['bust']:6.1%}   median trades {p['median']:.0f}"
              f"   median trades when it wins {p['median_win']:.0f}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
