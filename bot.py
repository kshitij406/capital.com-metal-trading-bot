"""Aggressive intraday CFD bot for a Capital.com DEMO account.

    python bot.py             run
    python bot.py --dry-run   one cycle on real demo data, with the real AI call, without placing an order
"""
import argparse
import json
import logging
import logging.handlers
import os
import platform
import socket
import subprocess
import sys
import threading
import time
from datetime import timedelta

import requests

import ai
import config
import risk
import strategy
from capital_api import CapitalAPI, assert_demo_only, load_env
from market import Instrument
from store import Store, when

log = logging.getLogger("bot")

TO_API = {"LONG": "BUY", "SHORT": "SELL"}
CLOSE_PRICE_MAX_DEVIATION = 0.10
RECONCILIATION_TOLERANCE = 0.05
UNCLEAR_ORDER_WAIT = timedelta(minutes=3)
CLOSE_DETAILS_WAIT = timedelta(minutes=5)


def is_valid_price(candidate, reference):
    return bool(candidate) and candidate > 0 and abs(candidate - reference) / reference <= CLOSE_PRICE_MAX_DEVIATION


def opened_deal_id(confirmation):
    """The position's ID. The confirmation's top-level dealId is the order, not the position."""
    for deal in (confirmation or {}).get("affectedDeals", []):
        if deal.get("status") == "OPENED":
            return deal["dealId"]
    return None


def resolve_opened_position(positions, trade, confirmation):
    """Find our position in /positions, by confirmed ID first, then as the only new match for the order."""
    wanted, known = opened_deal_id(confirmation), set(json.loads(trade["known_ids"]))
    for p in positions:
        if p["position"]["dealId"] == wanted:
            return p["position"]
    for p in positions:
        pos = p["position"]
        if (p["market"]["epic"] == trade["epic"] and pos["direction"] == TO_API[trade["side"]]
                and abs(pos["size"] - trade["size"]) < 1e-9 and pos["dealId"] not in known
                and is_valid_price(pos["level"], trade["entry"])):
            return pos
    return None


def close_reason(source, exit_price, trade):
    """TARGET, STOP, TIME, or what else closed it. Capital's own source wins; price is the fallback."""
    if source in ("TP", "SL"):
        return {"TP": "TARGET", "SL": "STOP"}[source]
    if trade["close_intent"]:
        return trade["close_intent"]
    if source:
        return {"USER": "MANUAL", "CLOSE_OUT": "MARGIN"}.get(source, source)
    near = abs(trade["target"] - trade["stop"]) * 0.02
    if abs(exit_price - trade["target"]) <= near:
        return "TARGET"
    return "STOP" if abs(exit_price - trade["stop"]) <= near else "MANUAL"


class Bot:
    def __init__(self, api, store, decide=ai.decide, notify=print, dry_run=False, sleep=time.sleep):
        self.api, self.store, self.decide, self.notify = api, store, decide, notify
        self.dry_run, self.sleep = dry_run, sleep
        self.instruments, self.hourly, self.last_bar = {}, {}, None

    # ---- market data

    def refresh(self, epic):
        self.instruments[epic] = Instrument.from_api(self.api.get_market(epic))
        return self.instruments[epic]

    def gbpusd(self):
        return (self.instruments.get("GBPUSD") or self.refresh("GBPUSD")).mid

    def hourly_candles(self, epic, now):
        hour = now.replace(minute=0, second=0, microsecond=0)
        if self.hourly.get(epic, (None,))[0] != hour:
            prices = self.api.get_candles(epic, "HOUR", 500)["prices"]
            self.hourly[epic] = (hour, strategy.closed_candles(prices, now, timedelta(hours=1)))
        return self.hourly[epic][1]

    # ---- one pass of the loop

    def tick(self):
        """Returns False when the bot must stop."""
        now = self.api.now()
        trade = self.store.active_trade()
        if trade and trade["status"] == "PENDING":
            self.resolve_pending(trade)
            trade = self.store.active_trade()
        if self.store.flag("kill"):
            return self.kill(trade)
        if trade and trade["status"] == "OPEN":
            self.manage(trade, now)
            trade = self.store.active_trade()
        if not trade:
            self.check_round(now)
        bar = int(now.timestamp() // config.BAR.total_seconds())
        if bar != self.last_bar and now.timestamp() % config.BAR.total_seconds() >= 5:
            self.last_bar = bar  # set first, so a failing cycle is not repeated on the same candle
            self.cycle(now)
        return True

    def kill(self, trade):
        if trade and trade["status"] == "PENDING":
            log.warning("kill: waiting to learn whether the last order was placed")
            return True
        if trade and not self.close(trade, "KILL"):
            return True  # not closed yet, try again on the next tick
        self.notify("🛑 Bot stopped by /kill. No position is open.")
        return False

    # ---- rounds

    def check_round(self, now):
        rnd = self.store.current_round(now)
        if not rnd["counted"] and now >= config.COUNT_FROM:
            result = "PRACTICE"
        elif rnd["balance"] >= config.GOAL_BALANCE:
            result = "WIN"
        elif self.is_bust(rnd["balance"]):
            result = "BUST"
        else:
            return
        self.store.end_round(rnd["id"], result, now)
        label = "" if rnd["counted"] else " (practice, not counted)"
        self.notify(f"🏁 Round {rnd['id']} ended: **{result}** at £{rnd['balance']:.2f}{label}\n"
                    f"Counted so far: {self.store.results() or 'none'} | Exits: {self.store.exits() or 'none'}\n"
                    f"New round starts at £{config.START_BALANCE:.2f}")
        self.store.current_round(now)

    def is_bust(self, balance):
        if balance >= config.START_BALANCE:
            return False
        for epic in config.EPICS:
            if epic not in self.instruments:
                self.refresh(epic)
        return not any(risk.can_trade(i, balance, self.gbpusd()) for i in self.instruments.values())

    # ---- finding a trade

    def scan(self, now, rnd):
        """Log every setup and return the tradable ones, best first."""
        found = []
        for epic in config.EPICS:
            self.refresh(epic)
        for epic in config.EPICS:
            inst = self.instruments[epic]
            deadline = inst.deadline(now)
            if inst.status != "TRADEABLE" or deadline is None or deadline <= now + config.BAR:
                log.info("%s: closed or too near the close", epic)
                continue
            candles = strategy.closed_candles(self.api.get_candles(epic)["prices"], now)
            if not candles or now - candles[-1]["t"] > 2 * config.BAR:
                log.info("%s: no fresh closed candle", epic)
                continue
            setups = strategy.detect(candles)
            log.info("%s: %d setup(s), spread %.6g", epic, len(setups), inst.spread)
            for s in setups:
                row = {"ts": now.isoformat(), "round_id": rnd["id"], "epic": epic, "kind": s["kind"],
                       "side": s["side"], "strength": s["strength"], "spread": inst.spread}
                try:
                    plan = risk.plan(inst, s["side"], s["chart_stop"], rnd["balance"], self.gbpusd())
                except risk.Skip as e:
                    self.store.add_setup(**row, status=f"skipped: {e}")
                    continue
                variance = strategy.expected_variance(self.hourly_candles(epic, now), candles, now, deadline)
                target, stop = plan["target_distance"] / inst.mid, plan["stop_distance"] / inst.mid
                points, reach = strategy.score(s["strength"], target, variance)
                odds = strategy.exit_odds(target, stop, variance)
                row.update(score=points, reach=reach, p_target=odds[0], p_stop=odds[1], p_time=odds[2],
                           entry=plan["entry"], stop=plan["stop"], target=plan["target"], size=plan["size"])
                found.append({**s, "epic": epic, "score": points, "odds": odds, "plan": plan, "ref": inst.mid,
                              "candles": candles, "deadline": deadline, "row": self.store.add_setup(**row, status="found"),
                              "expires": candles[-1]["t"] + 2 * config.BAR})
        return sorted(found, key=lambda s: -s["score"])

    def cycle(self, now):
        rnd = self.store.current_round(now)
        found = self.scan(now, rnd)

        blocked = ("position open" if self.store.active_trade() else
                   "paused" if self.store.flag("paused") else
                   "daily limit" if self.store.trades_today(now) >= config.MAX_TRADES_PER_DAY else None)
        top, seen = [], set()
        for s in found:
            duplicate = (s["epic"], s["side"]) in seen
            seen.add((s["epic"], s["side"]))
            reason = blocked or ("same trade as a better setup" if duplicate else
                                 "not in the top 3" if len(top) == config.TOP_SETUPS else None)
            if reason:
                self.store.update_setup(s["row"], status=f"not sent: {reason}")
            else:
                top.append(s)
        if not top:
            log.info("cycle: %d setup(s), none sent to the AI%s", len(found), f" ({blocked})" if blocked else "")
            return

        answer = self.decide(self.payload(now, top))
        log.info("AI: %s", answer)
        chosen = None
        for n, s in enumerate(top, 1):
            picked = answer["action"] == "TRADE" and answer["setup_id"] == f"S{n}"
            chosen = s if picked else chosen
            self.store.update_setup(
                s["row"], status="AI chose it" if picked else "AI rejected" if answer["valid"] else "AI failed",
                ai_action=answer["action"], ai_confidence=answer["confidence"], ai_reason=answer["reason"])
        if chosen:
            self.enter(chosen, rnd, answer)

    def payload(self, now, top):
        def tidy(x):
            return float(f"{x:.7g}")
        candles = {s["epic"]: [[f"{c['t']:%H:%M}", *(tidy(c[k]) for k in "ohlc")] for c in s["candles"][-36:]] for s in top}
        return {
            "time_utc": f"{now:%A %Y-%m-%d %H:%M}",
            "setups": [{
                "id": f"S{n}", "instrument": s["epic"], "type": s["kind"], "side": s["side"], "score": s["score"],
                "entry": s["plan"]["entry"], "stop": s["plan"]["stop"], "target": s["plan"]["target"],
                "spread": tidy(self.instruments[s["epic"]].spread), "average_5min_range": tidy(s["atr"]),
                "minutes_until_forced_exit": int((s["deadline"] - now).total_seconds() // 60),
                "random_walk_odds": dict(zip(("target", "stop", "time_limit"), (round(p, 3) for p in s["odds"]))),
            } for n, s in enumerate(top, 1)],
            "candles_5min_open_high_low_close": candles}

    # ---- entering

    def recheck(self, s, balance):
        """Fresh plan at the current price, or Skip when the setup no longer stands."""
        inst, now = self.refresh(s["epic"]), self.api.now()
        sign = strategy.SIGN[s["side"]]
        if now >= s["expires"]:
            raise risk.Skip("expired: a newer candle has closed")
        if inst.status != "TRADEABLE" or not inst.deadline(now):
            raise risk.Skip("expired: market closed")
        if abs(inst.mid - s["ref"]) > 0.5 * s["atr"]:
            raise risk.Skip("expired: price moved away")
        if s["level"] is not None and (inst.mid - s["level"]) * sign <= 0:
            raise risk.Skip("expired: price fell back through the breakout level")
        return risk.plan(inst, s["side"], s["chart_stop"], balance, self.gbpusd()), inst.deadline(now)

    def enter(self, s, rnd, answer):
        try:
            plan, deadline = self.recheck(s, rnd["balance"])
        except risk.Skip as e:
            log.info("not entered: %s", e)
            self.store.update_setup(s["row"], status=str(e))
            return
        self.store.update_setup(s["row"], entry=plan["entry"], stop=plan["stop"], target=plan["target"], size=plan["size"])
        order = (f"{s['side']} {s['epic']} size {plan['size']:g} at {plan['entry']:g}, stop {plan['stop']:g} "
                 f"(-£{plan['loss']:.2f}), target {plan['target']:g} (+£{plan['win']:.2f}), margin £{plan['margin']:.2f}")
        if self.dry_run:
            self.store.update_setup(s["row"], status="dry run: would order")
            self.notify(f"DRY RUN, no order sent. Would open {order}, close by {deadline:%H:%M} UTC")
            return
        if self.store.flag("kill") or self.store.flag("paused"):
            self.store.update_setup(s["row"], status="stopped by command before ordering")
            return
        known = [p["position"]["dealId"] for p in self.api.get_open_positions()]
        if known:
            self.store.update_setup(s["row"], status="not ordered: the account already holds a position")
            self.notify("⚠️ Setup skipped: the demo account holds a position this bot did not open.")
            return

        # The intent is saved before the order goes out, so a crash at any point can be reconciled.
        trade_id = self.store.add_trade(
            round_id=rnd["id"], setup_id=s["row"], epic=s["epic"], side=s["side"], size=plan["size"],
            entry=plan["entry"], stop=plan["stop"], target=plan["target"], sent_at=self.api.now().isoformat(),
            deadline=deadline.isoformat(), known_ids=known, note=answer["reason"])
        self.store.update_setup(s["row"], status="ordered")
        try:
            ref = self.api.place_order(s["epic"], TO_API[s["side"]], plan["size"], plan["stop"], plan["target"])
            self.store.update_trade(trade_id, deal_ref=ref["dealReference"])
        except requests.HTTPError as e:
            if e.response.status_code < 500:
                self.store.update_trade(trade_id, status="REJECTED", note=e.response.text[:200])
                self.notify(f"⚠️ Capital refused the order: {order}\n{e.response.text[:200]}")
                return
            log.warning("order response unclear: HTTP %s", e.response.status_code)
        except (requests.RequestException, KeyError, ValueError) as e:
            log.warning("order response unclear: %s", type(e).__name__)
        self.resolve_pending(self.store.active_trade())

    def resolve_pending(self, trade):
        """Learn what became of an order. Never sends another one."""
        confirmation = None
        for attempt in range(5):
            if attempt:
                self.sleep(1)
            if trade["deal_ref"]:
                confirmation = self.api.get_confirmation(trade["deal_ref"]) or confirmation
                if confirmation and confirmation.get("dealStatus") == "REJECTED":
                    why = confirmation.get("rejectReason") or confirmation.get("reason") or "no reason given"
                    self.store.update_trade(trade["id"], status="REJECTED", note=str(why))
                    self.notify(f"⚠️ Order rejected by Capital: {trade['side']} {trade['epic']}: {why}")
                    return
            position = resolve_opened_position(self.api.get_open_positions(), trade, confirmation)
            if position:
                return self.opened(trade, position)

        deal_id, level = opened_deal_id(confirmation), (confirmation or {}).get("level")
        if not deal_id and self.api.now() - when(trade["sent_at"]) >= UNCLEAR_ORDER_WAIT:
            for a in self.api.get_activity(when(trade["sent_at"]) - timedelta(seconds=5)):
                d = a.get("details") or {}
                if (a.get("type") == "POSITION" and a["epic"] == trade["epic"] and "openPrice" not in d
                        and d.get("direction") == TO_API[trade["side"]] and d.get("size") == trade["size"]):
                    deal_id, level = a["dealId"], d.get("level")
            if not deal_id:
                self.store.update_trade(trade["id"], status="NOT_PLACED")
                self.notify(f"ℹ️ Checked: the unclear {trade['epic']} order was never placed.")
                return
        if deal_id:  # opened, and already closed again
            self.store.update_trade(trade["id"], status="OPEN", deal_id=deal_id, entry=level or trade["entry"])
            return
        log.warning("order still unclear, no new orders until it is resolved")

    def opened(self, trade, position):
        self.store.update_trade(trade["id"], status="OPEN", deal_id=position["dealId"], entry=position["level"])
        trade = self.store.active_trade()
        if not self.protected(trade, position):
            return
        self.store.update_trade(trade["id"], stop=position["stopLevel"], target=position["profitLevel"])
        self.notify(f"🟢 **OPENED {trade['side']} {trade['epic']}**\nSize {trade['size']:g} at {position['level']:g}\n"
                    f"Stop {position['stopLevel']:g} | Target {position['profitLevel']:g}\n"
                    f"Closes by {when(trade['deadline']):%H:%M} UTC\nAI: {trade['note']}")

    def protected(self, trade, position):
        """Close at once if Capital does not show both a stop and a target."""
        missing = [n for n, k in (("stop", "stopLevel"), ("target", "profitLevel")) if not position.get(k)]
        if missing:
            self.notify(f"🚨 {trade['epic']} has no {' or '.join(missing)} at Capital. Closing it now.")
            self.close(trade, "UNPROTECTED")
        return not missing

    # ---- managing and leaving

    def find(self, trade):
        return next((p["position"] for p in self.api.get_open_positions()
                     if p["position"]["dealId"] == trade["deal_id"]), None)

    def manage(self, trade, now):
        position = self.find(trade)
        if position is None:
            self.settle(trade)
        elif self.protected(trade, position):
            if trade["close_intent"] or now >= when(trade["deadline"]):
                self.close(trade, trade["close_intent"] or "TIME")

    def close(self, trade, intent):
        """True once the position is gone. Safe to repeat: it always names one position."""
        trade["close_intent"] = trade["close_intent"] or intent
        self.store.update_trade(trade["id"], close_intent=trade["close_intent"])
        self.api.close_position(trade["deal_id"])
        for _ in range(5):
            if self.find(trade) is None:
                self.settle(trade)
                return True
            self.sleep(1)
        log.error("close not confirmed for %s, trying again", trade["deal_id"])
        return False

    def closing_details(self, trade):
        """(price, source, time) from Capital. Only a closing record has openPrice."""
        for a in self.api.get_activity(when(trade["sent_at"]) - timedelta(seconds=5), trade["deal_id"]):
            d = a.get("details") or {}
            if "openPrice" in d and is_valid_price(d.get("level"), trade["entry"]):
                return d["level"], a.get("source"), a["dateUTC"]
        c = self.api.get_confirmation(f"p_{trade['deal_id']}")
        if c and c.get("status") == "CLOSED" and is_valid_price(c.get("level"), trade["entry"]):
            return c["level"], None, c["date"]
        return None

    def reported_pnl(self, trade):
        """Capital's own realised P&L in the account currency."""
        for attempt in range(4):  # it appears a second or two after the close
            if attempt:
                self.sleep(1)
            for t in self.api.get_transactions(when(trade["sent_at"]) - timedelta(seconds=5)):
                if t.get("dealId") == trade["deal_id"] and t.get("note") == "Trade closed":
                    return float(t["size"])
        log.warning("Capital has not reported a P&L for %s", trade["deal_id"])
        return None

    def settle(self, trade):
        """Book a closed position into the virtual balance."""
        now, details = self.api.now(), None
        for attempt in range(3):
            if attempt:
                self.sleep(1)
            details = self.closing_details(trade)
            if details:
                break
        inst = self.refresh(trade["epic"])
        if not details:
            if not trade["gone_at"]:
                self.store.update_trade(trade["id"], gone_at=now.isoformat())
            if now - when(trade["gone_at"] or now.isoformat()) < CLOSE_DETAILS_WAIT:
                log.warning("position is gone, waiting for its closing price")
                return
            details = (inst.bid if trade["side"] == "LONG" else inst.offer), None, now.isoformat()
            self.notify(f"⚠️ Capital gave no closing price for {trade['epic']}. Using the current price instead.")

        self.refresh("GBPUSD")
        price, source, at = details
        rate = risk.quote_per_gbp(inst.currency, self.gbpusd())
        pnl = round(risk.net_gbp((price - trade["entry"]) * strategy.SIGN[trade["side"]] * trade["size"], rate), 4)
        reason = close_reason(source, price, trade)
        try:
            broker = self.reported_pnl(trade)
        except (requests.RequestException, ValueError) as e:
            log.warning("no P&L from Capital to compare: %s", type(e).__name__)
            broker = None
        self.store.close_trade(trade, exit=price, exit_at=at, exit_reason=reason, pnl=pnl, broker_pnl=broker)
        rnd = self.store.current_round(now)
        if broker is not None and abs(pnl - broker) > max(RECONCILIATION_TOLERANCE, abs(pnl) * 0.03):
            self.notify(f"⚠️ P&L mismatch on {trade['epic']}: bot £{pnl:.2f}, Capital £{broker:.2f}")
        self.notify(f"{'🟢' if pnl >= 0 else '🔴'} **CLOSED {trade['side']} {trade['epic']} [{reason}]** at {price:g}\n"
                    f"P&L £{pnl:+.2f} after costs | Round {rnd['id']} balance £{rnd['balance']:.2f}\n"
                    f"All exits: {self.store.exits()}")

    # ---- start-up

    def reconcile(self):
        """Settle the saved state against Capital before anything else happens."""
        trade = self.store.active_trade()
        if trade and trade["status"] == "PENDING":
            self.resolve_pending(trade)
        elif trade:
            self.manage(trade, self.api.now())
        trade = self.store.active_trade()
        ours = trade["deal_id"] if trade else None
        strangers = [p for p in self.api.get_open_positions() if p["position"]["dealId"] != ours]
        if strangers and not (trade and trade["status"] == "PENDING"):
            self.notify(f"⚠️ The demo account holds {len(strangers)} position(s) this bot did not open. "
                        "It will not touch them, and will not trade until they are closed.")
        log.info("reconciled: %s", f"managing {trade['epic']} {trade['status']}" if trade else "flat")

    def instrument_report(self):
        lines = []
        for epic in config.EPICS:
            i = self.refresh(epic)
            rate = risk.quote_per_gbp(i.currency, self.gbpusd())
            ok = risk.can_trade(i, config.START_BALANCE, self.gbpusd())
            end = i.session_end(self.api.now())
            lines.append(f"{epic:7} {'OK ' if ok else 'NOT TRADABLE WITH £20'} leverage {i.leverage:.0f}:1, "
                         f"spread {i.spread:.6g}, min size {i.min_size:g} (margin £{risk.margin_gbp(i, i.min_size, rate):.2f}), "
                         f"{f'open until {end:%a %H:%M}' if end else 'closed'}, fee {i.next_fee(self.api.now()):%a %H:%M} UTC")
        return "\n".join(lines)


def status_text(store):
    rnd = store._row("SELECT * FROM rounds WHERE ended IS NULL ORDER BY id DESC LIMIT 1")
    trade = store.active_trade()
    lines = ["⏸️ Paused" if store.flag("paused") else "▶️ Running (demo)"]
    if rnd:
        lines.append(f"Round {rnd['id']}: £{rnd['balance']:.2f} of £{config.GOAL_BALANCE:.0f}"
                     f"{'' if rnd['counted'] else ' (practice, not counted)'}")
    lines.append(f"{trade['status']}: {trade['side']} {trade['epic']} size {trade['size']:g} at {trade['entry']:g}, "
                 f"stop {trade['stop']:g}, target {trade['target']:g}, closes by {when(trade['deadline']):%H:%M} UTC"
                 if trade else "No open trade")
    lines.append(f"Counted rounds: {store.results() or 'none yet'} | Exits: {store.exits() or 'none yet'}")
    return "\n".join(lines)


def single_instance():
    """Hold a local port for the life of the process. The OS frees it even after a crash."""
    s = socket.socket()
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        s.bind(("127.0.0.1", config.LOCK_PORT))
    except OSError:
        s.close()
        raise SystemExit("Another copy of the bot is already running.")
    return s


def keep_awake():
    """Stops idle sleep. Closing the lid can still suspend the laptop."""
    system = platform.system()
    if system == "Windows":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
    elif system == "Darwin":
        subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    log.info("running on %s %s", system, platform.release())


def main():
    parser = argparse.ArgumentParser(description="Capital.com demo intraday bot")
    parser.add_argument("--dry-run", action="store_true", help="one cycle, no order")
    args = parser.parse_args()
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    sys.stdout.reconfigure(encoding="utf-8")
    handlers = [logging.StreamHandler(sys.stdout)]
    if not args.dry_run:
        handlers.append(logging.handlers.RotatingFileHandler("bot.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=handlers)
    logging.getLogger("discord").setLevel(logging.WARNING)

    env = load_env()
    assert_demo_only(env)
    api = CapitalAPI(env)

    if args.dry_run:
        bot = Bot(api, Store(":memory:"), notify=lambda t: log.info("%s", t), dry_run=True)
        log.info("instruments:\n%s", bot.instrument_report())
        bot.cycle(api.now())
        for r in bot.store.db.execute("SELECT * FROM setups ORDER BY score DESC"):
            log.info("setup: %s", {k: round(r[k], 5) if isinstance(r[k], float) else r[k] for k in r.keys() if r[k] is not None})
        return

    lock = single_instance()  # noqa: F841 - held until exit
    from discord_bot import Commands, webhook_notifier
    store, wake = Store(), threading.Event()
    store.set_flag("kill", "")
    commands = Commands(env["DISCORD_BOT_TOKEN"], env.get("DISCORD_GUILD_ID"), status_text, wake, config.DB_PATH)
    commands.start()
    commands.ready.wait(30)
    if commands.error:
        raise SystemExit(commands.error)
    keep_awake()

    bot = Bot(api, store, notify=webhook_notifier(env["DISCORD_WEBHOOK_URL"]))
    ready, failures = False, 0
    while True:
        try:
            if not ready:
                bot.reconcile()
                bot.notify(f"🤖 Bot started (demo)\n{status_text(store)}\n```{bot.instrument_report()}```")
                ready = True
            if not bot.tick():
                return
            if failures >= 3:
                bot.notify("✅ Connection is back.")
            failures = 0
        except Exception as e:
            failures += 1
            log.exception("tick failed")
            if failures == 3:
                bot.notify(f"⚠️ Repeated errors ({type(e).__name__}). Still trying; stop and target remain at Capital.")
        wake.wait(min(60, 10 * max(1, failures)))
        wake.clear()


if __name__ == "__main__":
    main()
