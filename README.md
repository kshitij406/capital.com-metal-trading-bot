# Capital.com scalping bot (demo only)

Plays rounds with a virtual £20 (£15 trading pot, £5 reserve) and tries to reach £40, or loses it. High risk is intended.
**The entry rules did not beat random entries in the backtest** (`backtest_results.txt`): a round reached £40 about 7% of the time.

## Start

    python bot.py

One command runs trading and Discord. First time: `pip install -r requirements.txt`, copy `.env.example` to `.env`
and fill it in, and log in to Claude Code (`claude`).

- `python bot.py --dry-run` runs one cycle on real demo data and sends no order.
- `python -m unittest test_bot` runs the tests.
- `python history.py` downloads two years of 1-minute candles (about 12 minutes), then `python backtest.py` tests the rules.
- Stop with `/kill` in Discord. It closes the position first. Ctrl+C stops the bot and leaves the position at
  Capital with its stop and target; the next start picks it up.
- Keep the lid open. The bot prevents idle sleep only.

## Rules

- Every minute: momentum on closed 1-minute candles, in the direction of the closed 5-minute candles.
- Up to three setups go to Claude, which approves one or rejects all within 15 seconds and can change nothing else.
- Maximum leverage and near-full pot. Stop 5% and target 5% of the pot after costs. They are never moved.
- One position, 60 minutes at most, 20 trades per UTC day, 5 minutes' wait on an instrument after a loss on it.
- No trade when the spread is over 8% of the target distance, or from 5 minutes before to 15 minutes after major news.
- Flat 15 minutes before the overnight fee or market close.
- Each new pot high £2 above the last banking point moves £1 to the reserve. A pot too small to trade is refilled from
  the reserve once, up to £15. After that the round is a BUST. Pot plus reserve at £40 is a WIN.
- Rounds before 28 December 2026 are practice.

News times come from the unofficial ForexFactory weekly feed. If it cannot be read, the bot says so in Discord and trades on.

## Discord

`/status` `/pause` `/resume` `/kill` `/help`, for anyone in the bot's one server. DMs and other servers are ignored.

## Data

`bot_state.db` holds `rounds`, `trades` (exit_reason is TARGET, STOP or TIME) and `setups`: every setup with the AI's answer,
and in would_exit and would_pnl what the ones it turned down would have done.
`old_trades.db` is the archive of the retired bot.
