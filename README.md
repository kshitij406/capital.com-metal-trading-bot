# Capital.com leveraged bot (demo only)

Trades a virtual £20 pot at maximum leverage and tries to reach £40, or loses it. High risk is intended.

**The entry rule does worse than random entries on two years of real prices** (`rounds_results.txt`): 10.5% of rounds
doubled, against 24% for random entries.

## Start

    python bot.py

One command runs trading and Discord. First time: `pip install -r requirements.txt`, copy `.env.example` to `.env`
and fill it in, and log in to Claude Code (`claude`).

- `python bot.py --dry-run` runs one cycle on real demo data and sends no order.
- `python -m unittest test_bot` runs the tests.
- `python history.py` downloads two years of 1-minute candles (about 12 minutes). Then `python rounds.py`
  plays full rounds of the default mode, and `python backtest.py` tests the scalp mode.
- Stop with `/kill` in Discord. It closes the position first. Ctrl+C stops the bot and leaves the position at
  Capital with its stop and target; the next start picks it up.
- Keep the lid open. The bot prevents idle sleep only.

## Rules

- Every minute: momentum on closed 1-minute candles, in the direction of the closed 5-minute candles.
- Up to three setups go to Claude, which approves one or rejects all within 15 seconds and can change nothing else.
- Maximum leverage, near-full pot, one position. Stop 10% and target 20% of the pot after costs. They are never moved.
- 6 hours at most, flat 15 minutes before the overnight fee or market close, 5 trades per UTC day.
- 5 minutes' wait on an instrument after a loss on it.
- No trade when the spread is over 8% of the target distance, or from 5 minutes before to 15 minutes after major news.
- The pot at £40 is a WIN. A pot too small to open any trade is a BUST. Rounds before 28 December 2026 are practice.

### Scalp mode

Off by default. Set `MODE = "scalp"` in `config.py`: £15 pot and £5 reserve with banking and one refill, 5% stop and target,
60 minutes, 20 trades a day, and positions closed before major news. It lost money in its backtest (`backtest_results.txt`).
Changing the mode ends the current round.

News times come from the unofficial ForexFactory weekly feed. If it cannot be read, the bot says so in Discord and trades on.

## Discord

`/status` `/pause` `/resume` `/kill` `/help`, for anyone in the bot's one server. DMs and other servers are ignored.

## Data

`bot_state.db` holds `rounds`, `trades` (exit_reason is TARGET, STOP or TIME) and `setups`: every setup with the AI's answer,
and in would_exit and would_pnl what the ones it turned down would have done.
`old_trades.db` is the archive of the retired bot.
