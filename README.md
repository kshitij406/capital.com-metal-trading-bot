# Capital.com intraday bot (demo only)

Tries to turn a virtual £20 into £40, or loses it. High risk is intended. No edge has been shown yet.

## Start

    python bot.py

One command runs trading and Discord. First time: `pip install -r requirements.txt`, copy `.env.example` to `.env`
and fill it in, and log in to Claude Code (`claude`).

- `python bot.py --dry-run` runs one cycle on real demo data and sends no order.
- `python -m unittest test_bot` runs the tests.
- Stop with `/kill` in Discord. It closes the position first. Ctrl+C stops the bot and leaves the position at
  Capital with its stop and target; the next start picks it up.
- Keep the lid open. The bot prevents idle sleep only.

## What it does

Every 5 minutes it looks for breakouts and momentum on gold, silver, US Tech 100, S&P 500, EUR/USD and GBP/USD,
using closed candles. Up to three setups go to Claude, which picks one or none and can change nothing else.

- Stop: about 20% of the virtual balance. Target: 42% after costs, or just enough to finish the round.
- One position, three trades per UTC day, closed after 6 hours or 15 minutes before the overnight fee or market close.
- A round ends at £40 (WIN) or when no minimum size is affordable (BUST). Rounds before 28 December 2026 are practice.

## Discord

`/status` `/pause` `/resume` `/kill` `/help`, for anyone in the bot's one server. DMs and other servers are ignored.

## Data

`bot_state.db` holds `setups` (every setup, with the AI's answer), `trades` (exit_reason is TARGET, STOP or TIME)
and `rounds`. How often is the time limit hit?

    SELECT exit_reason, COUNT(*), ROUND(SUM(pnl), 2) FROM trades WHERE status = 'CLOSED' GROUP BY exit_reason;

`research/` is the old backtest harness, the retired strategy it needs, and the old `trades.db`, kept for the backtesting stage.
