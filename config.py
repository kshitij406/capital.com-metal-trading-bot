"""Settings. Anything about an instrument (leverage, spread, sizes, hours, fees) is read from the API."""
from datetime import datetime, timedelta, timezone

EPICS = ["GOLD", "SILVER", "US100", "US500", "EURUSD", "GBPUSD"]

START_BALANCE = 20.0
GOAL_BALANCE = 40.0
RISK = 0.20             # net loss at the stop, as a share of the virtual balance
REWARD = 0.42           # net win at the target; 1.42 * 1.42 > 2, so two full wins finish a round
MARGIN_BUFFER = 0.05    # share of the balance never committed as margin
CONVERSION_FEE = 0.007  # Capital's published retail FX fee on P&L; the API does not expose it
MIN_TARGET_SPREADS = 8

MAX_TRADES_PER_DAY = 3  # per UTC day
MAX_HOLD = timedelta(hours=6)
CLOSE_BEFORE = timedelta(minutes=15)  # before the overnight fee or the market close
BAR = timedelta(minutes=5)

TOP_SETUPS = 3
AI_TIMEOUT = 60

# Demo rounds before this are practice and are excluded from the results.
COUNT_FROM = datetime(2026, 12, 28, tzinfo=timezone.utc)

DB_PATH = "bot_state.db"
LOCK_PORT = 47613
