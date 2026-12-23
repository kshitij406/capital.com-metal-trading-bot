"""Play full rounds of the default mode through two years of real 1-minute prices: python rounds.py

Every round starts on a different weekday and trades forward under the live rules, with real bid and ask, the pot's own
size rounding, and the exchange rate of the day. A round that reaches the end of the history continues from its beginning.
Nothing is tuned. Not modelled: the AI, the news filter, and slippage other than price jumps.
"""
import sys
from bisect import bisect_left
from concurrent.futures import ProcessPoolExecutor

import numpy as np

import config
import history
import risk
import strategy
from backtest import cutoffs
from strategy import AC, AH, AL, AO, BC, BH, BL, BO, T

RANDOM_RUNS = 60
WORKERS = 6
MAX_YEARS = 12


def exit_from(c, i, side, stop, target, deadline):
    """(result, price, time) for a position entered at candle i's open. Same rule as strategy.replay_exit, but fast."""
    j = i + int(np.searchsorted(c[i:i + 400, T], deadline))
    o, h, l, close = (BO, BH, BL, BC) if side > 0 else (AO, AH, AL, AC)
    if side > 0:
        stops, targets = c[i:j, l] <= stop, c[i:j, h] >= target
    else:
        stops, targets = c[i:j, h] >= stop, c[i:j, l] <= target
    s = int(stops.argmax()) if stops.any() else j
    t = int(targets.argmax()) if targets.any() else j
    if s == t == j:
        return "TIME", c[j - 1, close], c[j - 1, T] + 60
    if s <= t:
        at = c[i + s]
        return "STOP", (min if side > 0 else max)(stop, at[o]), at[T] + 60
    return "TARGET", target, c[i + t, T] + 60


class Prices:
    """One instrument's history, its signals, and what sizing needs."""

    def __init__(self, inst, fx_time, fx_rate, costs=True):
        c = history.load(inst.epic)
        signal = strategy.signals(strategy.features(c), "momentum", config.RULES["momentum"], risk.rule_target(inst.margin_pct))
        self.inst, self.cutoff = inst, cutoffs(c[:, T])
        self.rate = fx_rate[np.clip(np.searchsorted(fx_time, c[:, T], "right") - 1, 0, None)]
        self.real_spread = c[:, AO] - c[:, BO]
        ok = np.zeros(len(c), bool)
        ok[1:] = ((np.diff(c[:, T]) <= 120) & (self.cutoff[1:] - c[1:, T] >= config.MIN_TIME_LEFT.total_seconds()))
        # the spread rule at the starting pot, so that random entries come from the same minutes; checked again per trade
        size = self.size(config.START_POT, c[:, AO], self.rate)
        width = config.TARGET * config.START_POT * self.rate / (1 - config.CONVERSION_FEE) / size
        ok &= self.real_spread <= config.MAX_SPREAD * width
        self.pool = np.flatnonzero(ok)  # candles whose open can be an entry
        self.hour = (c[:, T] // 3600 % 24).astype(int)
        side, score = signal
        entries = self.pool[side[self.pool - 1] != 0]
        self.entries = np.column_stack([c[entries, T], side[entries - 1], score[entries - 1], entries])
        if not costs:
            for b, a in ((BO, AO), (BH, AH), (BL, AL), (BC, AC)):
                c[:, b] = c[:, a] = (c[:, a] + c[:, b]) / 2
        self.c = c

    def size(self, pot, price, rate):
        most = pot * (1 - config.MARGIN_BUFFER) / (price * self.inst.margin_pct / 100 / rate)
        return np.maximum(self.inst.min_size, np.floor(most / self.inst.step + 1e-9) * self.inst.step)

    def random_entries(self, rng):
        """As many entries as the rule makes, at the same hours, at random minutes and in random directions."""
        hours, wanted, picks = self.hour[self.pool], self.hour[self.entries[:, 3].astype(int)], []
        for h, n in zip(*np.unique(wanted, return_counts=True)):
            picks.append(rng.choice(self.pool[hours == h], n, replace=False))
        i = np.concatenate(picks)
        return np.column_stack([self.c[i, T], rng.choice((-1, 1), len(i)), rng.random(len(i)), i])


def merge(entries):
    """All instruments' entries in time order, best score first within a minute: (time, side, candle, instrument)."""
    rows = np.concatenate([np.column_stack([e, np.full(len(e), k)]) for k, e in enumerate(entries)])
    rows = rows[np.lexsort((-rows[:, 2], rows[:, 0]))]
    return [(t, int(side), int(i), int(k)) for t, side, _, i, k in rows.tolist()]


def one_trade(p, side, i, pot, fee):
    """(P&L in GBP, exit time, result), or None when the live rules would skip it."""
    c, inst, rate = p.c, p.inst, float(p.rate[i])
    offer = c[i, AO]
    if inst.min_size * offer * inst.margin_pct / 100 / rate > pot * (1 - config.MARGIN_BUFFER):
        return None
    size = float(p.size(pot, offer, rate))
    stop_distance = config.STOP * pot * rate / (1 + fee) / size
    target_distance = config.TARGET * pot * rate / (1 - fee) / size
    if p.real_spread[i] > config.MAX_SPREAD * target_distance:
        return None
    entry = offer if side > 0 else c[i, BO]
    deadline = min(c[i, T] + config.MAX_HOLD.total_seconds(), p.cutoff[i])
    result, price, end = exit_from(c, i, side, entry - side * stop_distance, entry + side * target_distance, deadline)
    gross = (price - entry) * side * size / rate
    return gross - abs(gross) * fee, end, result


def broke(prices, pot, now):
    """No instrument's minimum size is affordable at this moment's prices."""
    for p in prices:
        i = min(int(np.searchsorted(p.c[:, T], now)), len(p.c) - 1)
        if p.inst.min_size * p.c[i, AO] * p.inst.margin_pct / 100 / p.rate[i] <= pot * (1 - config.MARGIN_BUFFER):
            return False
    return True


def walk(prices, rows, times, start, fee, fixed=False):
    """Trade from `start`. A round stops at WIN or BUST; fixed keeps a constant pot for one pass over the history.
    Returns (result, seconds elapsed, wrapped, trades) with trades as (instrument, P&L share, result, minutes, time)."""
    first, span = times[0], times[-1] - times[0] + 86400
    pot, n, laps = config.START_POT, bisect_left(times, start), 0
    free, day, count, waiting, trades = start, None, 0, {}, []
    cooldown = config.LOSS_COOLDOWN.total_seconds()
    while True:
        if n >= len(rows):
            if fixed or laps * span > MAX_YEARS * 365 * 86400:
                return "OPEN", 0, laps, trades
            n, laps, free, day, waiting = 0, laps + 1, first, None, {}
        t, side, i, k = rows[n]
        n += 1
        if t < free or t < waiting.get(k, 0):
            continue
        if t // 86400 != day:
            day, count = t // 86400, 0
        if count >= config.MAX_TRADES_PER_DAY:
            continue
        done = one_trade(prices[k], side, i, pot, fee)
        if done is None:
            continue
        pnl, free, result = done
        count += 1
        trades.append((k, pnl / pot, result, (free - t) / 60, t))
        if pnl < 0:
            waiting[k] = free + cooldown
        if fixed:
            continue
        pot = max(0.0, pot + pnl)
        if pot >= config.GOAL or (pot < 5 and broke(prices, pot, free)):
            return "WIN" if pot >= config.GOAL else "BUST", free - start + laps * span, laps, trades


def play(prices, entries, starts, fee):
    """One round per start date."""
    rows = merge(entries)
    times = [r[0] for r in rows]
    out = [walk(prices, rows, times, s, fee) for s in starts]
    one_pass = walk(prices, rows, times, times[0], fee, fixed=True)[3]
    return [(r, seconds / 86400, laps, len(tr)) for r, seconds, laps, tr in out], one_pass


# ---- workers

def _load(instruments, costs):
    fx = history.load("GBPUSD")
    return [Prices(i, fx[:, T] + 60, (fx[:, BC] + fx[:, AC]) / 2, costs) for i in instruments]


def _start(instruments, starts):
    global SETS, STARTS
    SETS, STARTS = {True: _load(instruments, True), False: _load(instruments, False)}, starts


def _job(job):
    kind, seed, costs = job
    prices, fee = SETS[costs], config.CONVERSION_FEE if costs else 0.0
    rng = np.random.default_rng(seed)
    entries = [p.entries if kind == "rule" else p.random_entries(rng) for p in prices]
    return play(prices, entries, STARTS, fee)


def main():
    from capital_api import CapitalAPI
    from market import Instrument
    config.use("intraday")
    api = CapitalAPI()
    instruments = [Instrument.from_api(api.get_market(e)) for e in config.EPICS]
    c = history.load("EURUSD")[:, T]
    days = np.unique(c // 86400)
    starts = [float(d * 86400) for d in days if (d + 3) % 7 < 5]
    jobs = [("rule", 0, True)] + [("random", s, True) for s in range(RANDOM_RUNS)] + [("random", s, False) for s in range(RANDOM_RUNS)]
    with ProcessPoolExecutor(WORKERS, initializer=_start, initargs=(instruments, starts)) as pool:
        results = list(pool.map(_job, jobs))
    groups = {"momentum rule": results[:1], "random entries": results[1:1 + RANDOM_RUNS],
              "random, no costs": results[1 + RANDOM_RUNS:]}

    from datetime import datetime, timezone
    date = lambda x: f"{datetime.fromtimestamp(x, timezone.utc):%d %b %Y}"
    print(f"{date(c[0])} to {date(c[-1])}: {len(starts)} start dates per run, {RANDOM_RUNS} random runs, "
          f"stop {config.STOP:.0%}, target {config.TARGET:.0%}, {config.MAX_HOLD.total_seconds() / 3600:.0f} hours, "
          f"{config.MAX_TRADES_PER_DAY} trades a day\n")
    print(f"{'ROUNDS':17} {'doubled':>8} {'bust':>6} {'open':>5} | {'days: median':>12} {'win':>5} {'bust':>5} | "
          f"{'trades: median':>14} | {'finished without reusing history':>32}")
    rates = {}
    for name, runs in groups.items():
        rounds = [r for run in runs for r in run[0]]
        share = lambda what, rs: np.mean([r[0] == what for r in rs])
        ended = [r for r in rounds if r[0] != "OPEN"]
        med = lambda what: np.median([r[1] for r in ended if what in (None, r[0])] or [np.nan])
        straight = [r for r in ended if r[2] == 0]
        rates[name] = np.array([share("WIN", run[0]) for run in runs])
        print(f"{name:17} {share('WIN', rounds):8.1%} {share('BUST', rounds):6.1%} {share('OPEN', rounds):5.1%} | "
              f"{med(None):12.0f} {med('WIN'):5.0f} {med('BUST'):5.0f} | {np.median([r[3] for r in ended]):14.0f} | "
              f"{len(straight) / len(rounds):15.0%}, {share('WIN', straight):.0%} doubled")
    r = rates["random entries"]
    print(f"\nDoubling rate per random run: middle 90% from {np.percentile(r, 5):.0%} to {np.percentile(r, 95):.0%}; "
          f"the rule beats {np.mean(rates['momentum rule'][0] > r):.0%} of them")

    print(f"\nONE PASS over the full history with a constant £{config.START_POT:.0f} pot")
    print(f"{'':17} {'trades':>6} {'/weekday':>8} {'win rate':>8} {'a trade':>8} {'std err':>8} {'hold':>5}   target / stop / time")
    def line(name, trades, runs=1):
        if not trades:
            print(f"{name:17}      0")
            return
        x = np.array([t[1] for t in trades])
        exits = " / ".join(f"{np.mean([t[2] == k for t in trades]):4.0%}" for k in ("TARGET", "STOP", "TIME"))
        print(f"{name:17} {len(trades) / runs:6.0f} {len(trades) / runs / len(starts):8.2f} {np.mean(x > 0):8.1%} {x.mean():+8.3%} "
              f"{x.std() / np.sqrt(len(x) / runs):8.3%} {np.mean([t[3] for t in trades]):4.0f}m   {exits}")
    for name, runs in groups.items():
        line(name, [t for run in runs for t in run[1]], len(runs))
    print("\nThe momentum rule by instrument, in the same pass")
    for k, e in enumerate(config.EPICS):
        line(e, [t for t in groups["momentum rule"][0][1] if t[0] == k])
    print("\nThe momentum rule by half")
    middle = (starts[0] + starts[-1]) / 2
    for name, test in (("first year", lambda t: t < middle), ("second year", lambda t: t >= middle)):
        line(name, [t for t in groups["momentum rule"][0][1] if test(t[4])])


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
