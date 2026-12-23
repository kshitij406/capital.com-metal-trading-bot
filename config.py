"""Settings. Anything about an instrument (leverage, spread, sizes, hours, fees) is read from the API."""
from datetime import datetime, timedelta, timezone

EPICS = ["GOLD", "SILVER", "US100", "US500", "EURUSD", "GBPUSD"]

# Money
START_POT = 15.0
START_RESERVE = 5.0
GOAL = 40.0             # pot plus reserve
BANK_STEP = 2.0         # each new high this far above the last banking point...
BANK_AMOUNT = 1.0       # ...moves this much from the pot to the reserve

# One trade
STOP = 0.05             # net loss at the stop, as a share of the pot
TARGET = 0.05           # net win at the target
MARGIN_BUFFER = 0.05    # share of the pot never committed as margin, so a widening spread cannot reject the order
MAX_SPREAD = 0.08       # of the target distance
CONVERSION_FEE = 0.007  # Capital's published retail FX fee on P&L; the API does not expose it

MAX_TRADES_PER_DAY = 20  # per UTC day
LOSS_COOLDOWN = timedelta(minutes=5)  # same instrument only
BAR = timedelta(minutes=1)
MAX_HOLD = timedelta(minutes=60)
CLOSE_BEFORE = timedelta(minutes=15)  # before the overnight fee or the market close
MIN_TIME_LEFT = timedelta(minutes=10)  # do not enter with less than this until the forced exit
NEWS_BEFORE = timedelta(minutes=5)  # be flat this long before major news
NEWS_AFTER = timedelta(minutes=15)

# Entry rules, tuned by backtest.py on the oldest 70% of two years of 1-minute history. Breakouts tested worse and
# were dropped. This rule did NOT beat random entries on the newest 30%: see backtest_results.txt.
RULES = {"momentum": {"bars": 20, "push": 2.0, "reach": 1.5}}

TOP_SETUPS = 3
AI_TIMEOUT = 15

# Demo rounds before this are practice and are excluded from the results.
COUNT_FROM = datetime(2026, 12, 28, tzinfo=timezone.utc)

DB_PATH = "bot_state.db"
NEWS_CACHE = ".news_cache.json"
LOCK_PORT = 47613
