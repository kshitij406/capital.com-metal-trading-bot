"""python -m unittest test_bot"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import numpy as np
import requests

import ai
import backtest
import bot as bot_module
import capital_api
import config
import discord_bot
import news
import risk
import rounds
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
# fixed here so that retuning config.RULES does not change what the tests exercise
RULES = {"breakout": {"bars": 30, "push": 0.5, "reach": 0.5}, "momentum": {"bars": 10, "push": 9.0, "reach": 0.5}}
QUIET = {"events": [], "check": lambda epic, now: (None, None), "refresh": lambda now: None, "available": lambda now: True}


def setUpModule():
    config.use("scalp")  # the classes up to IntradayMode cover the optional mode and everything both modes share


def tearDownModule():
    config.use("intraday")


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


def candle(start, o, h, l, c, half=0.0):
    return {"snapshotTimeUTC": f"{start:%Y-%m-%dT%H:%M:%S}",
            **{k: {"bid": v - half, "ask": v + half} for k, v in
               (("openPrice", o), ("highPrice", h), ("lowPrice", l), ("closePrice", c))}}


class FakeAPI:
    """Capital.com in memory. Response shapes copied from the real demo test trade."""

    def __init__(self, now=T0):
        self.clock, self.positions, self.activity, self.transactions = now, [], [], []
        self.orders, self.closed, self.confirms, self.prices = [], [], {}, {}
        self.order_mode, self.drop = "ok", ()
        self.breakout, self.later = (), {}

    def now(self):
        return self.clock

    def sleep(self, seconds):
        self.clock += timedelta(seconds=seconds)

    def get_market(self, epic):
        return market(epic, **self.prices.get(epic, {}))

    def get_candles(self, epic, resolution="MINUTE", max_candles=200, from_date=None, to_date=None):
        if from_date:
            return {"prices": self.later.get(epic, [])}
        newest = self.clock.replace(second=0, microsecond=0)
        live = sum(SPECS[epic][:2]) / 2
        half = (SPECS[epic][1] - SPECS[epic][0]) / 2
        rises = epic in self.breakout
        out, previous = [], None
        for n in range(max_candles):
            left = max_candles - 2 - n  # the last closed candle is 0, the one still forming is -1
            c = live * (1 + (0.0002 if n % 2 else -0.0002) - (0.001 + 0.00003 * left if rises else 0))
            if left <= 0:
                c = live
            o = previous or c
            out.append(candle(newest - config.BAR * (left + 1), o, max(o, c), min(o, c), c, half))
            previous = c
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
        rules = mock.patch.object(config, "RULES", RULES)
        rules.start()
        self.addCleanup(rules.stop)
        self.bot = self.start()

    def start(self, decide=pick_first, **kw):
        """A fresh process on the same database file."""
        store = Store(os.path.join(self.dir.name, "t.db"))
        self.addCleanup(store.db.close)
        return Bot(self.api, store, decide=decide, notify=self.messages.append, sleep=self.api.sleep,
                   news=kw.pop("news", mock.Mock(**QUIET)), **kw)

    def open_trade(self):
        self.api.breakout = ("GOLD",)
        self.bot.tick()
        self.api.breakout = ()
        trade = self.bot.store.active_trade()
        self.assertEqual(trade["status"], "OPEN")
        return trade

    def row(self, table):
        return dict(self.bot.store.db.execute(f"SELECT * FROM {table} ORDER BY id DESC LIMIT 1").fetchone())

    def set_money(self, **values):
        rnd = self.bot.store.current_round(self.api.now())
        self.bot.store.set_money(rnd["id"], {**rnd, **values})

    def money(self):
        rnd = self.bot.store.current_round(self.api.now())
        return round(rnd["pot"], 2), round(rnd["reserve"], 2)


TRADABLE = [e for e in SPECS if e != "SILVER"]


class Sizing(unittest.TestCase):
    def outcome(self, side, p):
        return [risk.net_gbp((p[k] - p["entry"]) * strategy.SIGN[side] * p["size"], RATE) for k in ("stop", "target")]

    def test_stop_and_target_are_5_percent_after_costs(self):
        for epic in TRADABLE:
            for side in strategy.SIGN:
                for pot in (10.0, 15.0, 22.0):
                    i = inst(epic)
                    p = risk.plan(i, side, pot, RATE)
                    loss, win = self.outcome(side, p)
                    self.assertAlmostEqual(loss / pot, -0.05, delta=0.001, msg=(epic, side, pot))
                    self.assertAlmostEqual(win / pot, 0.05, delta=0.001, msg=(epic, side, pot))
                    self.assertLessEqual(p["margin"], pot * 0.95 + 1e-9)
                    self.assertAlmostEqual(p["size"] / i.step, round(p["size"] / i.step), places=6)

    def test_near_full_pot(self):
        for epic in TRADABLE:
            i = inst(epic)
            p = risk.plan(i, "LONG", 15, RATE)
            self.assertGreater(p["margin"] + risk.margin_gbp(i, i.step, RATE), 15 * 0.95, epic)  # one more step is too much

    def test_a_smaller_pot_never_gets_a_bigger_size(self):
        for epic in TRADABLE:
            sizes = [risk.plan(inst(epic), "LONG", pot, RATE)["size"] for pot in (20, 15, 14.25, 10, 5)]
            self.assertEqual(sizes, sorted(sizes, reverse=True), epic)

    def test_spread_over_8_percent_of_target_is_skipped(self):
        with self.assertRaisesRegex(risk.Skip, "spread"):
            risk.plan(inst("SILVER"), "LONG", 15, RATE)
        with self.assertRaisesRegex(risk.Skip, "spread"):
            risk.plan(inst("GOLD", bid=3583.0, offer=3583.98), "LONG", 15, RATE)

    def test_pot_too_small(self):
        with self.assertRaises(risk.Skip):
            risk.plan(inst("GBPUSD"), "LONG", 3.4, RATE)


class Money(unittest.TestCase):
    def fields(self, m):
        return tuple(round(m[k], 2) for k in ("pot", "reserve", "mark", "refilled"))

    def test_banks_1_at_each_new_high_2_above_the_last(self):
        m = risk.book(risk.new_money(), 1.99)
        self.assertEqual(self.fields(m), (16.99, 5, 15, 0))
        m = risk.book(m, 0.01)
        self.assertEqual(self.fields(m), (16, 6, 17, 0))
        m = risk.book(m, 1.5)  # 17.50 is not 2 above 17
        self.assertEqual(self.fields(m), (17.5, 6, 17, 0))
        m = risk.book(risk.book(m, -3), 4.5)
        self.assertEqual(self.fields(m), (18, 7, 19, 0))

    def test_banking_never_changes_the_total(self):
        m = risk.new_money()
        for pnl in (3, -1, 4.5, -2, 6):
            before = m["pot"] + m["reserve"]
            m = risk.book(m, pnl)
            self.assertAlmostEqual(m["pot"] + m["reserve"], before + pnl)

    def test_one_refill_then_bust(self):
        tradable = lambda pot: pot >= 2
        result, m = risk.verdict({"pot": 1.5, "reserve": 5, "mark": 15, "refilled": 0}, tradable)
        self.assertEqual((result, self.fields(m)), (None, (6.5, 0, 15, 1)))
        self.assertEqual(risk.verdict({**m, "pot": 1.5, "reserve": 3}, tradable)[0], "BUST")

    def test_refill_stops_at_the_starting_pot(self):
        _, m = risk.verdict({"pot": 1.0, "reserve": 20, "mark": 15, "refilled": 0}, lambda pot: pot >= 2)
        self.assertEqual(self.fields(m), (15, 6, 15, 1))

    def test_win_counts_pot_and_reserve(self):
        self.assertEqual(risk.verdict({"pot": 25, "reserve": 15, "mark": 0, "refilled": 0}, lambda _: True)[0], "WIN")
        self.assertIsNone(risk.verdict({"pot": 25, "reserve": 14.9, "mark": 0, "refilled": 0}, lambda _: True)[0])


class Hours(unittest.TestCase):
    def deadline(self, epic_hours, now):
        return inst("GOLD", hours=epic_hours).deadline(now)

    def test_one_hour_when_nothing_else_is_near(self):
        self.assertEqual(self.deadline(FX_HOURS, T0), T0 + timedelta(hours=1))

    def test_15_minutes_before_the_overnight_fee(self):
        always = {**{d: ["00:00 - 00:00"] for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}, "zone": "UTC"}
        self.assertEqual(self.deadline(always, T0.replace(hour=21)), datetime(2026, 12, 29, 21, 45, tzinfo=UTC))

    def test_early_close_and_holiday_from_the_api(self):
        xmas = {**FX_HOURS, "thu": ["00:00 - 18:45"], "fri": []}
        eve = datetime(2026, 12, 24, 18, 0, tzinfo=UTC)
        self.assertEqual(self.deadline(xmas, eve), datetime(2026, 12, 24, 18, 30, tzinfo=UTC))
        self.assertIsNone(self.deadline(xmas, eve + timedelta(days=1)))

    def test_session_runs_through_midnight(self):
        late = datetime(2026, 12, 28, 23, 0, tzinfo=UTC)
        self.assertEqual(inst("GOLD").session_end(late), datetime(2026, 12, 29, 21, 59, 50, tzinfo=UTC))


def walk(n=600, seed=1):
    """Random 1-minute candles in the array layout."""
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.0005, n)))
    o = np.append(100, close[:-1])
    h, l = np.maximum(o, close) + 0.02, np.minimum(o, close) - 0.02
    t = T0.replace(second=0).timestamp() + 60 * np.arange(n)
    return np.column_stack([t, o - .005, h - .005, l - .005, close - .005, o + .005, h + .005, l + .005, close + .005])


class Strategy(unittest.TestCase):
    def test_unfinished_candle_is_dropped(self):
        prices = FakeAPI().get_candles("GOLD")["prices"]
        c = strategy.closed(prices, T0)
        self.assertEqual(len(c), len(prices) - 1)
        self.assertLessEqual(c[-1][0] + 60, T0.timestamp())

    def test_signals_never_look_ahead_and_live_matches_backtest(self):
        c, target = walk(), 0.0027
        whole = strategy.features(c)
        fired = 0
        for kind, rule in (("breakout", dict(bars=30, push=0.0, reach=0.5)), ("momentum", dict(bars=10, push=1.0, reach=0.5))):
            side, score = strategy.signals(whole, kind, rule, target)
            fired += np.count_nonzero(side)
            for i in range(250, 600, 7):
                live_side, live_score = strategy.signals(strategy.features(c[i - 198:i + 1]), kind, rule, target)
                self.assertEqual(live_side[-1], side[i], (kind, i))
                if side[i]:
                    self.assertAlmostEqual(live_score[-1], score[i], places=6)
        self.assertGreater(fired, 20)

    def test_five_minute_candles_are_closed_ones(self):
        c = walk(23)
        five = strategy.five_minute(c)
        self.assertTrue((five[:, 0] % 300 == 0).all())
        self.assertLessEqual(five[-1, 0] + 300, c[-1, 0] + 60)
        first = c[(c[:, 0] >= five[0, 0]) & (c[:, 0] < five[0, 0] + 300)]
        self.assertEqual((five[0, 2], five[0, 3], five[0, 4]), (first[:, 2].max(), first[:, 3].min(), first[-1, 4]))

    def replay(self, side, *candles):
        rows = strategy.closed([candle(T0.replace(second=0) + config.BAR * n, *x) for n, x in enumerate(candles)], T0 + timedelta(hours=3))
        stop, target = (99, 101) if side == "LONG" else (101, 99)
        return strategy.replay_exit(rows, side, 100, stop, target, 0, T0.timestamp() + 3600)

    def test_replay_exit(self):
        self.assertEqual(self.replay("LONG", (100, 100.5, 99.5, 100), (100, 101.2, 99.8, 101))[:2], ("TARGET", 101))
        self.assertEqual(self.replay("SHORT", (100, 100.5, 99.5, 100), (100, 100.2, 98.8, 99))[:2], ("TARGET", 99))
        self.assertEqual(self.replay("LONG", (100, 101.5, 98.5, 100))[:2], ("STOP", 99))     # both touched: the stop
        self.assertEqual(self.replay("LONG", (100, 100, 100, 100), (98, 98.5, 97, 98))[:2], ("STOP", 98))  # jumped past it
        self.assertEqual(self.replay("LONG", (100, 100.5, 99.5, 100.3))[:2], ("TIME", 100.3))
        self.assertIsNone(self.replay("LONG"))

    def test_backtest_exits_match_the_shared_exit_rule(self):
        c = walk(900, seed=4)
        names, exposure, checked = {1: "TARGET", 2: "STOP", 0: "TIME"}, 19.0, set()
        stop_f, target_f = risk.distances(exposure)
        cut = backtest.cutoffs(c[:, 0])
        for sign, side, column in ((1, "LONG", strategy.AO), (-1, "SHORT", strategy.BO)):
            pnl, when_, result = backtest.outcomes(c, exposure)[sign]
            for i in range(0, 700, 9):
                entry, start = c[i, column], c[i, 0]
                want = strategy.replay_exit(c, side, entry, entry * (1 - sign * stop_f), entry * (1 + sign * target_f),
                                            start, min(start + 3600, cut[i]))
                gross = (want[1] / entry - 1) * sign * exposure
                self.assertEqual((names[result[i]], when_[i]), (want[0], want[2]))
                self.assertAlmostEqual(pnl[i], gross - abs(gross) * config.CONVERSION_FEE, places=9)
                checked.add(want[0])
        self.assertEqual(checked, {"TARGET", "STOP", "TIME"})


class NewsFilter(BotCase):
    FEED = [{"title": "CPI", "country": "USD", "date": "2026-12-29T05:30:00-05:00", "impact": "High"},
            {"title": "Rate", "country": "GBP", "date": "2026-12-29T10:02:00+00:00", "impact": "High"},
            {"title": "Minor", "country": "USD", "date": "2026-12-29T10:01:00+00:00", "impact": "Low"}]

    def calendar(self):
        n = news.News(self.messages.append)
        n.events, n.read_at, n.tried_at = news.parse(self.FEED), T0, T0
        return n

    def test_blocks_around_news_and_exits_before_it(self):
        n = self.calendar()
        self.assertEqual(n.check("GBPUSD", T0)[0], "GBP Rate")
        self.assertEqual(n.check("GOLD", T0), (None, datetime(2026, 12, 29, 10, 25, tzinfo=UTC)))
        self.assertEqual(n.check("GOLD", datetime(2026, 12, 29, 10, 44, tzinfo=UTC))[0], "USD CPI")
        self.assertEqual(n.check("GOLD", datetime(2026, 12, 29, 10, 45, tzinfo=UTC)), (None, None))
        self.bot = self.start(news=n)
        trade = self.open_trade()
        self.assertEqual(trade["deadline"], "2026-12-29T10:25:00+00:00")

    def test_no_entry_during_news(self):
        self.bot, self.api.breakout = self.start(news=self.calendar()), ("GBPUSD",)
        self.bot.tick()
        self.assertEqual(self.api.orders, [])
        self.assertEqual(self.row("setups")["status"], "skipped: news: GBP Rate")

    def test_restart_reuses_the_saved_calendar(self):
        path = os.path.join(self.dir.name, "news.json")
        with mock.patch.object(news.requests, "get") as get:
            get.return_value.json.return_value = self.FEED
            news.News(self.messages.append, path).refresh(T0)
            again = news.News(self.messages.append, path)
            again.refresh(T0 + timedelta(minutes=10))
            self.assertEqual(get.call_count, 1)
        self.assertEqual(again.check("GBPUSD", T0)[0], "GBP Rate")
        self.assertTrue(again.available(T0 + timedelta(hours=23)))
        self.assertFalse(again.available(T0 + timedelta(hours=25)))

    def test_unavailable_calendar_is_reported_once(self):
        n = news.News(self.messages.append)
        with mock.patch.object(news.requests, "get", side_effect=requests.ConnectionError):
            for minutes in (0, 6, 12):
                n.refresh(T0 + timedelta(minutes=minutes))
        self.assertEqual(len(self.messages), 1)
        self.assertIn("unavailable", self.messages[0])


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
            self.api.clock += timedelta(minutes=1)
            return pick_first(payload)
        self.bot, self.api.breakout = self.start(slow), ("GOLD",)
        self.bot.tick()
        self.assertEqual(self.api.orders, [])
        self.assertIn("expired", self.row("setups")["status"])

    def test_wider_spread_after_the_ai_stops_the_order(self):
        def widen(payload):
            self.api.prices["GOLD"] = {"bid": 3583.0, "offer": 3584.46}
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

    def test_twenty_trades_a_day_and_setups_still_logged(self):
        for _ in range(20):
            self.open_trade()
            self.api.broker_close(3586.0)
            self.api.clock += config.BAR
            self.bot.tick()
            self.api.clock += config.BAR
        self.api.breakout = ("GOLD",)
        self.bot.tick()
        self.assertEqual(len(self.api.orders), 20)
        self.assertEqual(self.row("setups")["status"], "not sent: daily limit")

    def test_five_minute_wait_after_a_loss_on_the_same_instrument(self):
        trade = self.open_trade()
        self.api.broker_close(trade["stop"], "SL")
        self.api.clock += config.BAR
        self.api.breakout = ("GOLD",)
        self.bot.tick()
        self.assertEqual(self.row("setups")["status"], "skipped: cooldown after a loss")
        self.api.breakout = ("US100",)
        self.api.clock += config.BAR
        self.bot.tick()
        self.assertEqual([o[0] for o in self.api.orders], ["GOLD", "US100"])
        self.api.broker_close(27750.0)
        self.api.breakout = ()
        self.api.clock += timedelta(minutes=4)
        self.bot.tick()
        self.api.clock += config.BAR
        self.open_trade()
        self.assertEqual(len(self.api.orders), 3)

    def test_one_position_at_a_time(self):
        self.open_trade()
        self.api.breakout = ("US100",)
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
        self.assertIn("not sent: not in the top 3", rows)
        self.assertTrue(any("spread" in r for r in rows))  # silver


class Exits(BotCase):
    def test_target_stop_and_time_are_labelled_and_booked(self):
        for source, want in (("TP", "TARGET"), ("SL", "STOP"), (None, "TIME")):
            with self.subTest(want):
                self.setUp()
                trade = self.open_trade()
                if source:
                    self.api.broker_close(trade["target"] if source == "TP" else trade["stop"], source)
                else:
                    self.api.clock += timedelta(hours=1)
                self.bot.tick()
                done = self.row("trades")
                self.assertEqual(done["exit_reason"], want)
                self.assertIsNotNone(done["broker_pnl"])
                pot, reserve = self.money()
                self.assertAlmostEqual(pot, 15 + done["pnl"], delta=0.006)
                self.assertEqual(reserve, 5)
                if source:
                    self.assertAlmostEqual(pot, 15.75 if source == "TP" else 14.25, delta=0.03)

    def test_pnl_is_booked_once(self):
        trade = self.open_trade()
        for _ in range(2):
            self.bot.store.close_trade(trade, pnl=-4.0, exit_reason="STOP")
        self.assertEqual(self.money(), (11.0, 5.0))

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


class Rejected(BotCase):
    def test_outcome_of_rejected_setups_is_recorded(self):
        no = {"action": "NO_TRADE", "setup_id": None, "confidence": 0.5, "reason": "no", "valid": True}
        self.bot, self.api.breakout = self.start(lambda p: no), ("GOLD",)
        self.bot.tick()
        self.assertEqual(self.row("setups")["status"], "AI rejected")
        s = self.row("setups")
        self.api.breakout = ()
        self.api.clock += timedelta(minutes=30)
        self.bot.tick()
        self.assertIsNone(self.row("setups")["would_exit"])
        first = T0.replace(second=0) + config.BAR
        self.api.later["GOLD"] = [candle(first, 3584, 3585, 3583, 3584), candle(first + config.BAR, 3584, 3600, 3583, 3599)]
        self.api.clock += timedelta(minutes=31)
        self.bot.tick()
        s = self.row("setups")
        self.assertEqual(s["would_exit"], "TARGET")
        self.assertAlmostEqual(s["would_pnl"], 0.75, delta=0.03)
        self.assertEqual(self.bot.store.rejected_results()["wins"], 1)
        self.assertEqual(self.money(), (15.0, 5.0))


class Rounds(BotCase):
    def check(self):
        self.bot.check_round(self.api.now())

    def test_win_starts_a_new_round(self):
        self.set_money(pot=26.0, reserve=14.0)
        self.check()
        self.assertEqual(self.bot.store.results(), {"WIN": 1})
        self.assertEqual(self.money(), (15.0, 5.0))

    def test_wins_bank_into_the_reserve(self):
        for _ in range(3):
            trade = self.open_trade()
            self.api.broker_close(trade["target"], "TP")
            self.api.clock += config.BAR
            self.bot.tick()
            self.api.clock += config.BAR
        pot, reserve = self.money()  # 15.75, 16.54, 17.36 and then 1 is banked
        self.assertEqual(reserve, 6.0)
        self.assertAlmostEqual(pot, 16.36, delta=0.1)

    def test_refill_once_then_bust(self):
        self.set_money(pot=1.10)
        self.check()
        self.assertEqual(self.bot.store.results(), {})
        self.assertEqual(self.money(), (6.1, 0.0))
        self.set_money(pot=1.30)  # US Tech 100 still fits
        self.check()
        self.assertEqual(self.bot.store.results(), {})
        self.set_money(pot=1.10, reserve=2.0)
        self.check()
        self.assertEqual(self.bot.store.results(), {"BUST": 1})

    def test_rounds_before_28_december_are_practice(self):
        self.api.clock = datetime(2026, 12, 24, 10, tzinfo=UTC)
        self.set_money(pot=41)
        self.check()
        self.assertEqual(self.bot.store.results(), {})
        self.assertEqual(self.bot.store.current_round(self.api.now())["counted"], 0)
        self.api.clock = datetime(2026, 12, 28, 0, 1, tzinfo=UTC)
        self.check()
        fresh = self.bot.store.current_round(self.api.now())
        self.assertEqual((fresh["counted"], fresh["pot"], fresh["reserve"]), (1, 15.0, 5.0))
        self.assertEqual(self.bot.store.results(), {})

    def test_simulated_rounds_follow_the_same_rules(self):
        winner = np.array([[86400.0 * d, 0, 0.05, 86400.0 * d + 60, 1] for d in range(5)])
        loser = winner * [1, 1, -1, 1, 1]
        with mock.patch.object(backtest, "ROUNDS", 5):
            self.assertEqual(backtest.play_rounds(winner, 1.2)["win"], 1)
            self.assertEqual(backtest.play_rounds(loser, 1.2)["bust"], 1)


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
        self.assertAlmostEqual(self.money()[0], 14.25, delta=0.03)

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


class IntradayMode(BotCase):
    """The default mode."""

    def setUp(self):
        config.use("intraday")
        self.addCleanup(config.use, "scalp")
        super().setUp()

    def test_it_is_the_default(self):
        code = "import config; print(config.MODE, config.START_POT, config.START_RESERVE, config.MAX_TRADES_PER_DAY)"
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=os.path.dirname(os.path.abspath(__file__)))
        self.assertEqual(out.stdout.split(), ["intraday", "20.0", "0.0", "5"])

    def test_stop_10_and_target_20_percent_after_costs(self):
        for epic in SPECS:  # silver too: its spread is small against this wider target
            for side, sign in strategy.SIGN.items():
                for pot in (12.0, 20.0, 34.0):
                    p = risk.plan(inst(epic), side, pot, RATE)
                    loss, win = (risk.net_gbp((p[k] - p["entry"]) * sign * p["size"], RATE) / pot for k in ("stop", "target"))
                    self.assertAlmostEqual(loss, -0.10, delta=0.002, msg=(epic, side, pot))
                    self.assertAlmostEqual(win, 0.20, delta=0.002, msg=(epic, side, pot))

    def test_entry_signals_are_the_same_in_both_modes(self):
        c, seen = walk(), []
        for mode in ("scalp", "intraday"):
            config.use(mode)
            seen.append(strategy.signals(strategy.features(c), "momentum", {"bars": 20, "push": 1.0, "reach": 1.0}, risk.rule_target(5))[0])
        config.use("intraday")
        self.assertTrue(np.count_nonzero(seen[0]))
        np.testing.assert_array_equal(*seen)

    def test_four_targets_win_with_no_banking(self):
        for n in range(4):
            self.assertEqual(self.bot.store.results(), {})
            trade = self.open_trade()
            self.api.broker_close(trade["target"], "TP")
            self.api.clock += config.BAR
            self.bot.tick()
            if n == 0:
                self.assertAlmostEqual(self.money()[0], 24, delta=0.05)
                self.assertEqual(self.money()[1], 0)
            self.api.clock += config.BAR
        self.assertEqual(self.bot.store.results(), {"WIN": 1})
        self.assertEqual(self.money(), (20.0, 0.0))

    def test_bust_without_a_refill(self):
        self.set_money(pot=1.30)
        self.bot.check_round(self.api.now())
        self.assertEqual(self.bot.store.results(), {})
        self.set_money(pot=1.10)
        self.bot.check_round(self.api.now())
        self.assertEqual(self.bot.store.results(), {"BUST": 1})

    def test_six_hours_five_a_day_and_news(self):
        self.assertEqual(self.open_trade()["deadline"], (T0 + timedelta(hours=6)).isoformat())
        calendar = news.News(self.messages.append)
        calendar.events = [(T0 + timedelta(minutes=30), "USD", "CPI")]
        calendar.read_at = calendar.tried_at = T0
        self.api.broker_close(3586.0)
        self.api.clock += config.BAR
        self.bot = self.start(news=calendar)
        self.bot.tick()
        self.api.clock += config.BAR
        for n in range(4):
            deadline = self.open_trade()["deadline"]
            self.assertGreater(deadline, (T0 + timedelta(hours=6)).isoformat())  # news ahead does not cut the trade short
            self.api.broker_close(3586.0)
            self.api.clock += config.BAR
            self.bot.tick()
            self.api.clock += config.BAR
        self.api.breakout = ("GOLD",)
        self.bot.tick()
        self.assertEqual(self.row("setups")["status"], "not sent: daily limit")
        self.api.clock = T0 + timedelta(minutes=26)
        self.bot.tick()
        self.assertEqual(self.row("setups")["status"], "skipped: news: USD CPI")

    def test_position_is_closed_before_the_overnight_fee(self):
        self.api.clock = datetime(2026, 12, 29, 20, 0, 10, tzinfo=UTC)
        self.open_trade()
        self.api.clock = datetime(2026, 12, 29, 21, 44, 30, tzinfo=UTC)
        self.bot.tick()
        self.assertEqual(self.api.positions[0]["position"]["dealId"], "pos-1")
        self.api.clock = datetime(2026, 12, 29, 21, 44, 50, tzinfo=UTC)  # 15 minutes before the 21:59:50 close
        self.bot.tick()
        self.assertEqual((self.api.positions, self.row("trades")["exit_reason"]), ([], "TIME"))

    def test_changing_the_mode_starts_a_new_round(self):
        config.use("scalp")
        self.assertEqual(self.bot.store.current_round(T0)["mode"], "scalp")
        config.use("intraday")
        self.bot.check_round(T0)
        self.assertEqual(self.money(), (20.0, 0.0))
        self.assertEqual(self.bot.store.current_round(T0)["mode"], "intraday")

    def test_ai_is_told_the_mode(self):
        text = ai.system_prompt()
        for part in ("about 10% of the pot", "about 20%", "360 minutes"):
            self.assertIn(part, text)


class RoundSimulator(unittest.TestCase):
    """rounds.py against the bot's own sizing and exit code."""

    def setUp(self):
        config.use("intraday")
        self.addCleanup(config.use, "scalp")

    def prices(self, c, i):
        p = rounds.Prices.__new__(rounds.Prices)
        p.c, p.inst, p.rate, p.real_spread = c, i, np.full(len(c), RATE), c[:, strategy.AO] - c[:, strategy.BO]
        p.cutoff = backtest.cutoffs(c[:, 0])
        return p

    def test_one_trade_matches_the_live_plan_and_exit(self):
        c = walk(1500, seed=7)
        c[:, 1:] *= 35.83
        seen = set()
        p = self.prices(c, inst("GOLD"))
        for i in range(0, 1100, 13):
            if p.cutoff[i] - c[i, 0] < 600:
                continue
            for side, name in ((1, "LONG"), (-1, "SHORT")):
                for pot in (4.0, 20.0, 33.0):
                    live = inst("GOLD", bid=c[i, strategy.BO], offer=c[i, strategy.AO])
                    live.decimals = 12  # the simulator does not round prices to the tick
                    plan = risk.plan(live, name, pot, RATE)
                    end = strategy.replay_exit(c, name, plan["entry"], plan["stop"], plan["target"], c[i, 0],
                                               min(c[i, 0] + 6 * 3600, p.cutoff[i]))
                    pnl, when_, result = rounds.one_trade(p, side, i, pot, config.CONVERSION_FEE)
                    self.assertEqual((result, when_), (end[0], end[2]))
                    self.assertAlmostEqual(pnl, risk.net_gbp((end[1] - plan["entry"]) * side * plan["size"], RATE), places=6)
                    seen.add(result)
        self.assertEqual(seen, {"TARGET", "STOP", "TIME"})

    def test_too_small_pot_and_wide_spread_are_skipped(self):
        c = walk(400)
        c[:, 1:] *= 35.83
        p = self.prices(c, inst("GOLD"))
        self.assertIsNone(rounds.one_trade(p, 1, 5, 1.0, 0.007))
        p.real_spread = np.full(len(c), 50.0)
        self.assertIsNone(rounds.one_trade(p, 1, 5, 20.0, 0.007))

    def run_rounds(self, result):
        """A made-up market where every trade ends the same way."""
        c = walk(400)
        c[:, 1:] *= 35.83
        p = self.prices(c, inst("GOLD"))
        rows = [(c[0, 0] + 60 * n, 1, 0, 0) for n in range(300)]
        fake = lambda _, side, i, pot, fee: (pot * result, 0.0, "TARGET" if result > 0 else "STOP") if pot > 1.2 else None
        with mock.patch.object(rounds, "one_trade", fake), mock.patch.object(rounds, "broke", lambda _, pot, now: pot < 1.2), \
                mock.patch.object(config, "MAX_TRADES_PER_DAY", 1000):
            return rounds.walk([p], rows, [r[0] for r in rows], rows[0][0], 0.007)

    def test_rounds_end_at_double_or_bust(self):
        won, lost = self.run_rounds(0.20), self.run_rounds(-0.10)
        self.assertEqual((won[0], len(won[3])), ("WIN", 4))       # 20, 24, 28.8, 34.56, 41.47
        self.assertEqual((lost[0], len(lost[3])), ("BUST", 27))   # 20 * 0.9^27 = 1.16

    def test_daily_limit(self):
        c = walk(400)
        c[:, 1:] *= 35.83
        p = self.prices(c, inst("GOLD"))
        rows = [(c[0, 0] + 60 * n, 1, 0, 0) for n in range(300)]
        with mock.patch.object(rounds, "one_trade", lambda *a: (0.0, 0.0, "TIME")):
            self.assertEqual(len(rounds.walk([p], rows, [r[0] for r in rows], rows[0][0], 0.007, fixed=True)[3]), 5)


class NoRule(unittest.TestCase):
    def test_bot_refuses_to_start_without_an_entry_rule(self):
        self.assertEqual(config.RULES, {})
        self.assertEqual(strategy.detect(walk(200), 0.0027), [])
        with mock.patch.object(sys, "argv", ["bot.py"]), mock.patch.object(bot_module, "CapitalAPI"), \
                mock.patch.object(bot_module, "load_env", return_value={}), mock.patch.object(bot_module.logging, "basicConfig"), \
                mock.patch.object(bot_module.logging.handlers, "RotatingFileHandler"), \
                mock.patch.object(bot_module, "single_instance") as lock:
            with self.assertRaisesRegex(SystemExit, "no entry rule"):
                bot_module.main()
        lock.assert_not_called()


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
