"""python -m unittest test_bot"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import requests

import ai
import bot as bot_module
import capital_api
import config
import discord_bot
import risk
import strategy
from bot import Bot
from market import Instrument
from store import Store

UTC = timezone.utc
T0 = datetime(2026, 12, 29, 10, 0, 10, tzinfo=UTC)  # a counted Tuesday
FX_HOURS = {**{d: ["00:00 - 21:59:50", "22:05 - 00:00"] for d in ("mon", "tue", "wed", "thu")},
            "fri": ["00:00 - 21:59:50"], "sat": [], "sun": ["22:00 - 00:00"], "zone": "UTC"}
# epic: bid, offer, margin %, min size, step, decimals (demo API, 2026-12-23)
SPECS = {"GOLD": (3583.48, 3583.98, 5, 0.01, 0.01, 2), "SILVER": (41.017, 41.067, 10, 1, 0.1, 3),
         "US100": (27667.6, 27669.4, 5, 0.001, 0.001, 1), "US500": (7342.9, 7343.3, 5, 0.01, 0.01, 1),
         "EURUSD": (1.06662, 1.06669, 3.333333, 100, 100, 5), "GBPUSD": (1.27354, 1.27367, 3.333333, 100, 100, 5)}
RATE = (1.27354 + 1.27367) / 2


def market(epic, hours=FX_HOURS, bid=None, offer=None):
    b, o, margin, smallest, step, decimals = SPECS[epic]
    return {"instrument": {"epic": epic, "currency": "USD", "marginFactor": margin, "marginFactorUnit": "PERCENTAGE",
                           "openingHours": hours,
                           "overnightFee": {"swapChargeTimestamp": 1798063200000, "swapChargeInterval": 1440}},
            "dealingRules": {"minDealSize": {"value": smallest}, "minSizeIncrement": {"value": step},
                             "minStopOrProfitDistance": {"unit": "PERCENTAGE", "value": 0.01}},
            "snapshot": {"bid": bid or b, "offer": offer or o, "marketStatus": "TRADEABLE", "decimalPlacesFactor": decimals}}


def inst(epic, **kw):
    return Instrument.from_api(market(epic, **kw))


class FakeAPI:
    """Capital.com in memory. Response shapes copied from the real demo test trade."""

    def __init__(self, now=T0):
        self.clock, self.positions, self.activity, self.transactions = now, [], [], []
        self.orders, self.closed, self.confirms, self.prices = [], [], {}, {}
        self.order_mode, self.drop = "ok", ()
        self.breakout = ()

    def now(self):
        return self.clock

    def sleep(self, seconds):
        self.clock += timedelta(seconds=seconds)

    def get_market(self, epic):
        return market(epic, **self.prices.get(epic, {}))

    def get_candles(self, epic, resolution="MINUTE_5", max_candles=60, **_):
        length = timedelta(hours=1) if resolution == "HOUR" else config.BAR
        seconds = length.total_seconds()
        newest = datetime.fromtimestamp(self.clock.timestamp() // seconds * seconds, UTC)
        live = sum(SPECS[epic][:2]) / 2  # history sits below the live price; a breakout candle closes on it
        wiggle = live * (0.003 if resolution == "HOUR" else 0.0005)
        mid = live - 2 * wiggle
        out = []
        for n in range(max_candles):
            start = newest - length * (max_candles - 1 - n)
            o, c = mid - wiggle / 2, mid + wiggle / 2
            if n % 2:
                o, c = c, o
            h, l = mid + wiggle, mid - wiggle
            if epic in self.breakout and resolution != "HOUR" and n >= max_candles - 2:
                c = h = live
            out.append({"snapshotTimeUTC": f"{start:%Y-%m-%dT%H:%M:%S}",
                        **{k: {"bid": v, "ask": v} for k, v in
                           (("openPrice", o), ("highPrice", h), ("lowPrice", l), ("closePrice", c))}})
        return {"prices": out}

    def get_open_positions(self):
        return [json.loads(json.dumps(p)) for p in self.positions]

    def fill(self, epic, direction, size, stop, target, deal_id="pos-1"):
        level = SPECS[epic][1 if direction == "BUY" else 0]
        pos = {"dealId": deal_id, "size": size, "direction": direction, "level": level,
               "stopLevel": stop, "profitLevel": target}
        for key in self.drop:
            pos.pop(key)
        self.positions.append({"position": pos, "market": {"epic": epic}})
        self.log(epic, deal_id, direction, size, level)

    def log(self, epic, deal_id, direction, size, level, **extra):
        source = extra.pop("source", "USER")
        self.activity.append({"dateUTC": f"{self.clock:%Y-%m-%dT%H:%M:%S.000}", "epic": epic, "dealId": deal_id,
                              "source": source, "type": "POSITION", "status": "ACCEPTED",
                              "details": {"direction": direction, "size": size, "level": level, **extra}})

    def place_order(self, epic, direction, size, stop_level, profit_level):
        self.orders.append((epic, direction, size, stop_level, profit_level))
        if self.order_mode == "timeout-lost":
            raise requests.Timeout()
        if self.order_mode == "rejected":
            self.confirms["o_1"] = {"dealStatus": "REJECTED", "affectedDeals": []}
            return {"dealReference": "o_1"}
        self.fill(epic, direction, size, stop_level, profit_level)
        if self.order_mode == "timeout-filled":
            raise requests.Timeout()
        self.confirms["o_1"] = {"dealStatus": "ACCEPTED", "dealId": "order-1", "level": self.positions[-1]["position"]["level"],
                                "affectedDeals": [{"dealId": "pos-1", "status": "OPENED"}]}
        return {"dealReference": "o_1"}

    def broker_close(self, price, source="USER"):
        p = self.positions.pop()
        pos = p["position"]
        sign = 1 if pos["direction"] == "BUY" else -1
        self.log(p["market"]["epic"], pos["dealId"], "SELL" if sign > 0 else "BUY", pos["size"], price,
                 openPrice=pos["level"], source=source)
        pnl = (price - pos["level"]) * sign * pos["size"] / RATE
        self.transactions.append({"dealId": pos["dealId"], "note": "Trade closed", "size": f"{pnl:.2f}"})

    def close_position(self, deal_id):
        self.closed.append(deal_id)
        if self.positions:
            self.broker_close(SPECS[self.positions[0]["market"]["epic"]][0])

    def get_confirmation(self, ref):
        return self.confirms.get(ref)

    def get_activity(self, since, deal_id=None):
        return [a for a in reversed(self.activity) if deal_id in (None, a["dealId"])]

    def get_transactions(self, since):
        return self.transactions


def pick_first(payload):
    return {"action": "TRADE", "setup_id": "S1", "confidence": 0.8, "reason": "test", "valid": True}


class BotCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.dir.cleanup)
        self.api, self.messages = FakeAPI(), []
        self.bot = self.start()

    def start(self, decide=pick_first, **kw):
        """A fresh process on the same database file."""
        store = Store(os.path.join(self.dir.name, "t.db"))
        self.addCleanup(store.db.close)
        return Bot(self.api, store, decide=decide, notify=self.messages.append, sleep=self.api.sleep, **kw)

    def open_trade(self):
        self.api.breakout = ("GOLD",)
        self.bot.tick()
        self.api.breakout = ()
        trade = self.bot.store.active_trade()
        self.assertEqual(trade["status"], "OPEN")
        return trade

    def row(self, table):
        return dict(self.bot.store.db.execute(f"SELECT * FROM {table} ORDER BY id DESC LIMIT 1").fetchone())

    def set_balance(self, value):
        self.bot.store.current_round(self.api.now())
        self.bot.store.db.execute("UPDATE rounds SET balance = ? WHERE ended IS NULL", (value,))


class Sizing(unittest.TestCase):
    def outcome(self, i, side, p):
        sign = strategy.SIGN[side]
        return [risk.net_gbp((p[k] - p["entry"]) * sign * p["size"], RATE) for k in ("stop", "target")]

    def test_every_instrument_nets_20_and_42_percent(self):
        for epic in SPECS:
            for side in strategy.SIGN:
                for balance in (12.0, 20.0, 28.0):
                    i = inst(epic)
                    p = risk.plan(i, side, i.mid * 0.001, balance, RATE)
                    loss, win = self.outcome(i, side, p)
                    self.assertAlmostEqual(loss / balance, -0.20, delta=0.003, msg=(epic, side, balance))
                    self.assertAlmostEqual(win / balance, 0.42, delta=0.003, msg=(epic, side, balance))
                    self.assertLessEqual(p["margin"], balance * 0.95 + 1e-9)
                    self.assertAlmostEqual(p["size"] / i.step, round(p["size"] / i.step), places=6)

    def test_two_full_wins_finish_a_round(self):
        for epic in SPECS:
            balance = 20.0
            for _ in range(2):
                p = risk.plan(inst(epic), "LONG", 1e-9 + inst(epic).mid * 0.001, balance, RATE)
                balance += self.outcome(inst(epic), "LONG", p)[1]
            self.assertGreaterEqual(balance, 40.0, epic)

    def test_last_win_is_smaller_and_stop_stays_20_percent(self):
        i = inst("GOLD")
        p, full = (risk.plan(i, "LONG", 5, b, RATE) for b in (35.0, 28.0))
        loss, win = self.outcome(i, "LONG", p)
        self.assertLess(p["size"], full["size"])
        self.assertAlmostEqual(35 + win, 40.02, delta=0.05)
        self.assertGreaterEqual(35 + win, 40)
        self.assertAlmostEqual(loss, -7.0, delta=0.05)

    def test_wide_chart_stop_reduces_size_and_keeps_the_risk(self):
        i = inst("GOLD")
        p = risk.plan(i, "LONG", 80, 20, RATE)
        self.assertLess(p["size"], risk.plan(i, "LONG", 5, 20, RATE)["size"])
        self.assertAlmostEqual(self.outcome(i, "LONG", p)[0], -4, delta=0.05)

    def test_target_under_8_spreads_is_skipped(self):
        with self.assertRaisesRegex(risk.Skip, "8x the spread"):
            risk.plan(inst("GOLD", bid=3570.0, offer=3583.98), "LONG", 5, 20, RATE)

    def test_too_poor_for_minimum_size(self):
        with self.assertRaises(risk.Skip):
            risk.plan(inst("GBPUSD"), "LONG", 0.001, 3.4, RATE)


class Hours(unittest.TestCase):
    def deadline(self, epic_hours, now):
        return inst("GOLD", hours=epic_hours).deadline(now)

    def test_six_hours_when_nothing_else_is_near(self):
        self.assertEqual(self.deadline(FX_HOURS, T0), T0 + timedelta(hours=6))

    def test_15_minutes_before_the_overnight_fee(self):
        always = {**{d: ["00:00 - 00:00"] for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}, "zone": "UTC"}
        self.assertEqual(self.deadline(always, T0.replace(hour=20)), datetime(2026, 12, 29, 21, 45, tzinfo=UTC))

    def test_early_close_and_holiday_from_the_api(self):
        xmas = {**FX_HOURS, "thu": ["00:00 - 18:45"], "fri": []}
        eve = datetime(2026, 12, 24, 15, 0, tzinfo=UTC)
        self.assertEqual(self.deadline(xmas, eve), datetime(2026, 12, 24, 18, 30, tzinfo=UTC))
        self.assertIsNone(self.deadline(xmas, eve + timedelta(days=1)))

    def test_session_runs_through_midnight(self):
        late = datetime(2026, 12, 28, 23, 0, tzinfo=UTC)
        self.assertEqual(inst("GOLD").session_end(late), datetime(2026, 12, 29, 21, 59, 50, tzinfo=UTC))


class Strategy(unittest.TestCase):
    def test_unfinished_candle_is_dropped(self):
        prices = FakeAPI().get_candles("GOLD")["prices"]
        candles = strategy.closed_candles(prices, T0)
        self.assertEqual(len(candles), len(prices) - 1)
        self.assertLessEqual(candles[-1]["t"] + config.BAR, T0)

    def test_breakouts_and_momentum_both_ways(self):
        def series(closes):
            return [{"t": T0 + config.BAR * n, "o": c, "h": c + 1, "l": c - 1, "c": c} for n, c in enumerate(closes)]
        flat = [100 + (n % 2) * 0.5 for n in range(40)]
        found = {(s["kind"], s["side"]) for closes in (flat + [104], flat + [96], [100 + 1.5 * n for n in range(41)],
                                                       [200 - 1.5 * n for n in range(41)]) for s in strategy.detect(series(closes))}
        self.assertEqual(found, {(k, s) for k in ("breakout", "momentum") for s in ("LONG", "SHORT")})
        self.assertEqual(strategy.detect(series(flat)), [])

    def test_exit_odds(self):
        t, s, time_limit = strategy.exit_odds(0.02, 0.01, 1.0)  # ample time: the classic 1/3 against 2/3
        self.assertAlmostEqual(t, 1 / 3, places=3)
        self.assertAlmostEqual(s, 2 / 3, places=3)
        self.assertGreater(strategy.exit_odds(0.02, 0.01, 1e-6)[2], 0.99)
        near = strategy.exit_odds(0.02, 0.01, 1e-4)
        self.assertAlmostEqual(sum(near), 1, places=6)

    def test_busier_hours_score_higher(self):
        hourly = [{"t": T0.replace(hour=h, minute=0, second=0), "o": 100, "c": 101 if h >= 13 else 100.1} for h in range(24)]
        quiet, busy = (strategy.expected_variance(hourly, [], T0.replace(hour=h), T0.replace(hour=h + 6)) for h in (2, 14))
        self.assertGreater(busy, quiet)
        self.assertGreater(strategy.score(0.5, 0.02, busy)[0], strategy.score(0.5, 0.02, quiet)[0])


class Orders(BotCase):
    def test_opens_with_stop_and_target(self):
        trade = self.open_trade()
        self.assertEqual(trade["deal_id"], "pos-1")  # not the order's ID
        self.assertLess(trade["stop"], trade["entry"])
        self.assertGreater(trade["target"], trade["entry"])
        self.assertEqual(self.row("setups")["status"], "ordered")

    def test_missing_stop_or_target_closes_at_once(self):
        for key in ("stopLevel", "profitLevel"):
            with self.subTest(key):
                self.setUp()
                self.api.drop, self.api.breakout = (key,), ("GOLD",)
                self.bot.tick()
                self.assertEqual(self.api.closed, ["pos-1"])
                self.assertEqual(self.api.positions, [])
                self.assertEqual(self.row("trades")["exit_reason"], "UNPROTECTED")

    def test_unclear_order_that_was_filled_is_found_and_not_repeated(self):
        self.api.order_mode = "timeout-filled"
        self.open_trade()
        self.assertEqual(len(self.api.orders), 1)

    def test_unclear_order_that_was_lost_is_not_repeated(self):
        self.api.order_mode, self.api.breakout = "timeout-lost", ("GOLD",)
        self.bot.tick()
        self.assertEqual(self.bot.store.active_trade()["status"], "PENDING")
        self.api.clock += timedelta(minutes=1)
        self.bot.tick()
        self.assertEqual(len(self.api.orders), 1)
        self.api.breakout = ()
        self.api.clock += timedelta(minutes=3)
        self.bot.tick()
        self.assertEqual(self.row("trades")["status"], "NOT_PLACED")
        self.assertEqual(self.bot.store.trades_today(self.api.now()), 0)

    def test_rejected_order(self):
        self.api.order_mode, self.api.breakout = "rejected", ("GOLD",)
        self.bot.tick()
        self.assertEqual(self.row("trades")["status"], "REJECTED")
        self.assertIsNone(self.bot.store.active_trade())

    def test_expired_setup_is_not_ordered(self):
        def slow(payload):
            self.api.clock += timedelta(minutes=5)
            return pick_first(payload)
        self.bot, self.api.breakout = self.start(slow), ("GOLD",)
        self.bot.tick()
        self.assertEqual(self.api.orders, [])
        self.assertIn("expired", self.row("setups")["status"])

    def test_wider_spread_after_the_ai_stops_the_order(self):
        def widen(payload):
            self.api.prices["GOLD"] = {"bid": 3576.73, "offer": 3590.73}
            return pick_first(payload)
        self.bot, self.api.breakout = self.start(widen), ("GOLD",)
        self.bot.tick()
        self.assertEqual(self.api.orders, [])
        self.assertIn("spread", self.row("setups")["status"])

    def test_dry_run_sends_nothing(self):
        self.bot, self.api.breakout = self.start(dry_run=True), ("GOLD",)
        self.bot.tick()
        self.assertEqual(self.api.orders, [])
        self.assertEqual(self.row("setups")["status"], "dry run: would order")

    def test_three_trades_a_day_and_setups_still_logged(self):
        for _ in range(3):
            self.open_trade()
            self.api.broker_close(3583.0)
            self.api.clock += config.BAR
            self.bot.tick()
            self.api.clock += config.BAR
        self.api.breakout = ("GOLD",)
        self.bot.tick()
        self.assertEqual(len(self.api.orders), 3)
        self.assertEqual(self.row("setups")["status"], "not sent: daily limit")

    def test_one_position_at_a_time(self):
        self.open_trade()
        self.api.breakout = ("SILVER",)
        self.api.clock += config.BAR
        self.bot.tick()
        self.assertEqual(len(self.api.orders), 1)
        self.assertEqual(self.row("setups")["status"], "not sent: position open")

    def test_top_three_only_and_no_ai_without_setups(self):
        calls = []

        def record(payload):
            calls.append(payload)
            return ai.no_trade("x") | {"valid": True}
        self.bot = self.start(record)
        self.bot.tick()
        self.assertEqual(calls, [])
        self.api.breakout = tuple(SPECS)
        self.api.clock += config.BAR
        self.bot.tick()
        self.assertEqual(len(calls[0]["setups"]), 3)
        rows = [r["status"] for r in self.bot.store.db.execute("SELECT status FROM setups")]
        self.assertEqual(rows.count("AI rejected"), 3)
        self.assertGreaterEqual(len(rows), 6)


class Exits(BotCase):
    def test_target_stop_and_time_are_labelled_and_booked(self):
        for source, want in (("TP", "TARGET"), ("SL", "STOP"), (None, "TIME")):
            with self.subTest(want):
                self.setUp()
                trade = self.open_trade()
                if source:
                    self.api.broker_close(trade["target"] if source == "TP" else trade["stop"], source)
                else:
                    self.api.clock += timedelta(hours=6)
                self.bot.tick()
                done = self.row("trades")
                self.assertEqual(done["exit_reason"], want)
                self.assertIsNotNone(done["broker_pnl"])
                balance = self.row("rounds")["balance"]
                self.assertAlmostEqual(balance, 20 + done["pnl"], places=6)
                if source:
                    self.assertAlmostEqual(balance, 28.4 if source == "TP" else 16, delta=0.05)

    def test_pnl_is_booked_once(self):
        trade = self.open_trade()
        for _ in range(2):
            self.bot.store.close_trade(trade, pnl=-4.0, exit_reason="STOP")
        self.assertEqual(self.row("rounds")["balance"], 16.0)

    def test_kill_closes_and_stops(self):
        self.open_trade()
        self.bot.store.set_flag("kill", "1")
        self.assertFalse(self.bot.tick())
        self.assertEqual(self.api.positions, [])
        self.assertEqual(self.row("trades")["exit_reason"], "KILL")

    def test_pause_blocks_new_trades_only(self):
        self.bot.store.set_flag("paused", "1")
        self.api.breakout = ("GOLD",)
        self.assertTrue(self.bot.tick())
        self.assertEqual(self.api.orders, [])
        self.assertEqual(self.row("setups")["status"], "not sent: paused")


class Rounds(BotCase):
    def test_win_starts_a_new_round(self):
        self.set_balance(40.01)
        self.bot.check_round(self.api.now())
        self.assertEqual(self.bot.store.results(), {"WIN": 1})
        self.assertEqual(self.bot.store.current_round(self.api.now())["balance"], 20.0)

    def test_two_target_hits_win_the_round(self):
        for _ in range(2):
            trade = self.open_trade()
            self.api.broker_close(trade["target"], "TP")
            self.api.clock += config.BAR
            self.bot.tick()
            self.api.clock += config.BAR
        self.assertEqual(self.bot.store.results(), {"WIN": 1})

    def test_bust_only_when_nothing_is_affordable(self):
        self.set_balance(1.30)  # US Tech 100 still fits
        self.bot.check_round(self.api.now())
        self.assertEqual(self.bot.store.results(), {})
        self.set_balance(1.00)
        self.bot.check_round(self.api.now())
        self.assertEqual(self.bot.store.results(), {"BUST": 1})

    def test_rounds_before_28_december_are_practice(self):
        self.api.clock = datetime(2026, 12, 24, 10, tzinfo=UTC)
        self.set_balance(41)
        self.bot.check_round(self.api.now())
        self.assertEqual(self.bot.store.results(), {})
        self.assertEqual(self.bot.store.current_round(self.api.now())["counted"], 0)
        self.api.clock = datetime(2026, 12, 28, 0, 1, tzinfo=UTC)
        self.bot.check_round(self.api.now())
        fresh = self.bot.store.current_round(self.api.now())
        self.assertEqual((fresh["counted"], fresh["balance"]), (1, 20.0))
        self.assertEqual(self.bot.store.results(), {})


class Restart(BotCase):
    def test_open_position_is_picked_up(self):
        self.open_trade()
        self.bot = self.start()
        self.bot.reconcile()
        self.assertEqual(self.bot.store.active_trade()["status"], "OPEN")
        self.assertEqual(len(self.api.orders), 1)

    def test_position_closed_while_the_bot_was_off(self):
        trade = self.open_trade()
        self.api.broker_close(trade["stop"], "SL")
        self.api.clock += timedelta(hours=9)
        self.bot = self.start()
        self.bot.reconcile()
        self.assertEqual(self.row("trades")["exit_reason"], "STOP")
        self.assertAlmostEqual(self.row("rounds")["balance"], 16, delta=0.05)

    def test_overdue_position_is_closed(self):
        self.open_trade()
        self.api.clock += timedelta(hours=7)
        self.bot = self.start()
        self.bot.reconcile()
        self.assertEqual(self.row("trades")["exit_reason"], "TIME")

    def crash_during_order(self, filled):
        def crash(*args):
            if filled:
                self.api.fill(*args)
            raise KeyboardInterrupt
        self.api.breakout = ("GOLD",)
        with mock.patch.object(self.api, "place_order", crash), self.assertRaises(KeyboardInterrupt):
            self.bot.tick()
        self.bot = self.start()

    def test_crash_after_the_order_was_filled(self):
        self.crash_during_order(filled=True)
        self.bot.reconcile()
        self.assertEqual(self.bot.store.active_trade()["deal_id"], "pos-1")
        self.assertEqual(self.api.orders, [])

    def test_crash_before_the_order_arrived(self):
        self.crash_during_order(filled=False)
        self.api.clock += timedelta(minutes=5)
        self.bot.reconcile()
        self.assertEqual(self.row("trades")["status"], "NOT_PLACED")
        self.assertEqual(self.api.orders, [])

    def test_unknown_position_is_left_alone_and_blocks_trading(self):
        self.api.fill("EURUSD", "BUY", 100, 1.0, 1.2, deal_id="stranger")
        self.bot.reconcile()
        self.api.breakout = ("GOLD",)
        self.bot.tick()
        self.assertEqual((self.api.orders, self.api.closed), ([], []))

    def test_second_copy_is_refused(self):
        with mock.patch.object(config, "LOCK_PORT", 47614):
            lock = bot_module.single_instance()
            try:
                with self.assertRaises(SystemExit):
                    bot_module.single_instance()
            finally:
                lock.close()


class AI(BotCase):
    GOOD = {"action": "TRADE", "setup_id": "S1", "confidence": 0.7, "reason": "Strong break."}

    def test_valid(self):
        self.assertTrue(ai.parse(json.dumps(self.GOOD), {"S1"})["valid"])
        no = {"action": "NO_TRADE", "setup_id": None, "confidence": 0.5, "reason": "Nothing."}
        self.assertTrue(ai.parse(json.dumps(no), {"S1"})["valid"])

    def test_invalid_output_is_no_trade(self):
        bad = ["", None, "TRADE S1", "[]", "```json\n" + json.dumps(self.GOOD) + "\n```", json.dumps(self.GOOD) + " ok"]
        bad += [json.dumps({**self.GOOD, **change}) for change in (
            {"setup_id": "S9"}, {"setup_id": None}, {"action": "BUY"}, {"confidence": 2}, {"confidence": "high"},
            {"confidence": True}, {"reason": ""}, {"size": 5}, {"stop": 1})]
        bad.append(json.dumps({k: v for k, v in self.GOOD.items() if k != "reason"}))
        for text in bad:
            with self.subTest(text):
                d = ai.parse(text, {"S1"})
                self.assertEqual((d["action"], d["valid"]), ("NO_TRADE", False))

    def test_unhashable_setup_id(self):
        self.assertEqual(ai.parse(json.dumps({**self.GOOD, "setup_id": ["S1"]}), {"S1"})["action"], "NO_TRADE")

    def run_cli(self, code, timeout=20):
        """Swap the claude command for a small Python program."""
        real, seen = subprocess.Popen, {}

        def fake(cmd, **kw):
            if cmd[0] != "claude":  # taskkill
                return real(cmd, **kw)
            seen.update(cmd=cmd, env=kw["env"])
            return real([sys.executable, "-c", code], **kw)
        with mock.patch.object(ai.subprocess, "Popen", fake), mock.patch.object(ai.shutil, "which", lambda _: "claude"), \
                mock.patch.dict(os.environ, {"CAPITAL_API_KEY": "secret", "DISCORD_BOT_TOKEN": "secret"}):
            return ai.decide({"setups": [{"id": "S1"}]}, timeout), seen

    def test_timeout_error_and_crash_are_no_trade(self):
        for code, timeout in (("import time; time.sleep(30)", 1), ("raise SystemExit(1)", 20), ("print('not json')", 20),
                              ("print('{\"is_error\": true}')", 20), ("print('[]')", 20)):
            with self.subTest(code):
                self.assertEqual(self.run_cli(code, timeout)[0]["action"], "NO_TRADE")

    def test_tools_are_off_and_secrets_stay_out(self):
        reply = json.dumps({"is_error": False, "result": json.dumps(self.GOOD)})
        answer, seen = self.run_cli(f"print({reply!r})")
        self.assertEqual(answer["action"], "TRADE")
        self.assertEqual(seen["cmd"][seen["cmd"].index("--tools") + 1], "")
        self.assertNotIn("secret", seen["env"].values())

    def test_failed_ai_places_nothing(self):
        self.bot, self.api.breakout = self.start(lambda p: ai.no_trade("AI error: x")), ("GOLD",)
        self.bot.tick()
        self.assertEqual(self.api.orders, [])
        self.assertEqual(self.row("setups")["status"], "AI failed")


class LiveBlock(unittest.TestCase):
    CREDS = {"CAPITAL_API_KEY": "k", "CAPITAL_EMAIL": "e", "CAPITAL_PASSWORD": "p"}

    def test_live_url_or_live_mode_refuses_to_start(self):
        for extra in ({"CAPITAL_BASE_URL": "https://api-capital.backend-capital.com/"},
                      {"ANY_NAME": "HTTPS://API-CAPITAL.BACKEND-CAPITAL.COM"}, {"IS_DEMO": "false"}):
            with self.subTest(extra), self.assertRaises(SystemExit):
                capital_api.CapitalAPI({**self.CREDS, **extra})

    def test_demo_is_fine_and_every_request_goes_there(self):
        api = capital_api.CapitalAPI({**self.CREDS, "X": "https://demo-api-capital.backend-capital.com"})
        with mock.patch.object(capital_api.requests, "request") as send:
            send.return_value.status_code, send.return_value.headers = 200, {"CST": "a", "X-SECURITY-TOKEN": "b"}
            api.get_market("GOLD")
        for call in send.call_args_list:
            self.assertTrue(call.args[1].startswith("https://demo-api-capital.backend-capital.com/"))

    def test_order_is_not_resent_after_401(self):
        api = capital_api.CapitalAPI(self.CREDS)
        api._tokens = {"CST": "a", "X-SECURITY-TOKEN": "b"}
        denied = requests.Response()
        denied.status_code = 401
        with mock.patch.object(capital_api.requests, "request", return_value=denied) as send:
            with self.assertRaises(requests.HTTPError):
                api.place_order("GOLD", "BUY", 1, 1, 2)
        self.assertEqual(send.call_count, 1)


class DiscordLock(unittest.TestCase):
    def test_only_the_locked_server(self):
        self.assertTrue(discord_bot.allowed(1, 1))
        for guild_id, locked in ((None, 1), (2, 1), (None, None), (1, None)):
            self.assertFalse(discord_bot.allowed(guild_id, locked))

    def test_several_servers_stop_and_ask(self):
        self.assertEqual(discord_bot.pick_guild([(1, "A")]), 1)
        with self.assertRaisesRegex(RuntimeError, "Which one"):
            discord_bot.pick_guild([(1, "A"), (2, "B")])
        self.assertEqual(discord_bot.pick_guild([(1, "A"), (2, "B")], "2"), 2)
        with self.assertRaises(RuntimeError):
            discord_bot.pick_guild([])


if __name__ == "__main__":
    unittest.main()
