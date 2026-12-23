"""Settings. Anything about an instrument (leverage, spread, sizes, hours, fees) is read from the API."""
from datetime import datetime, timedelta, timezone

EPICS = ["GOLD", "SILVER", "US100", "US500", "EURUSD", "GBPUSD"]

# "intraday" is the default. "scalp" is kept as an option; it lost money in its backtest (backtest_results.txt).
MODE = "intraday"
MODES = {
    "intraday": dict(
        START_POT=20.0, START_RESERVE=0.0, BANK_STEP=None, BANK_AMOUNT=0.0,
        STOP=0.10, TARGET=0.20, MAX_HOLD=timedelta(hours=6), MAX_TRADES_PER_DAY=5, NEWS_EXIT=False),
    "scalp": dict(
        START_POT=15.0, START_RESERVE=5.0,
        BANK_STEP=2.0, BANK_AMOUNT=1.0,  # each new pot high this far above the last moves this much to the reserve
        STOP=0.05, TARGET=0.05, MAX_HOLD=timedelta(minutes=60), MAX_TRADES_PER_DAY=20, NEWS_EXIT=True),
}
# STOP and TARGET are net shares of the pot. MAX_TRADES_PER_DAY is per UTC day. NEWS_EXIT closes before major news.


def use(mode):
    globals().update(MODES[mode], MODE=mode)


use(MODE)

GOAL = 40.0             # pot plus reserve
MARGIN_BUFFER = 0.05    # share of the pot never committed as margin, so a widening spread cannot reject the order
MAX_SPREAD = 0.08       # of the target distance
CONVERSION_FEE = 0.007  # Capital's published retail FX fee on P&L; the API does not expose it

LOSS_COOLDOWN = timedelta(minutes=5)  # same instrument only
BAR = timedelta(minutes=1)
CLOSE_BEFORE = timedelta(minutes=15)  # before the overnight fee or the market close
MIN_TIME_LEFT = timedelta(minutes=10)  # do not enter with less than this until the forced exit
NEWS_BEFORE = timedelta(minutes=5)  # no entries from this long before major news
NEWS_AFTER = timedelta(minutes=15)

# Entry rules, tuned by backtest.py on the oldest 70% of two years of 1-minute history. Breakouts tested worse and
# were dropped. This rule did NOT beat random entries on the newest 30%: see backtest_results.txt.
# "reach" is a typical hour's move over the RULE_TARGET distance. That distance is fixed, so both modes get the same signals.
RULE_TARGET = 0.05
RULES = {"momentum": {"bars": 20, "push": 2.0, "reach": 1.5}}

TOP_SETUPS = 3
AI_TIMEOUT = 15

# Demo rounds before this are practice and are excluded from the results.
COUNT_FROM = datetime(2026, 12, 28, tzinfo=timezone.utc)

DB_PATH = "bot_state.db"
NEWS_CACHE = ".news_cache.json"
LOCK_PORT = 47613
