# Capital.com leveraged bot

Demo only until the owner asks for live mode. Start: `python bot.py`. Tests: `python -m unittest test_bot`.

## Files
- capital_api.py: REST client, fixed demo URL, live URL block
- market.py: instrument data from the API, trading hours, overnight fee time
- strategy.py: entry signals and the exit rule, shared by the bot and the backtest
- risk.py: sizing, pot and reserve rules, GBP P&L. Pure functions, shared too
- news.py: major news filter. ai.py: the `claude -p` call and strict validation
- store.py: SQLite state. bot.py: the engine, reconciliation, main loop
- discord_bot.py: webhook messages and server-locked commands
- history.py: downloads 1-minute candles. backtest.py: the scalp backtest. rounds.py: full rounds of the default mode

Strategy work has stopped. config.RULES is empty, so bot.py refuses to start. Do not add a rule unless the owner asks.
The backtests keep the rule they tested in backtest.TESTED_RULE. README.md has the results.

config.MODE is "intraday" by default. "scalp" is an option and stays off unless the owner asks.
The whole two-year history has now been looked at. Do not tune on it: a new rule needs new data for an honest test.

## Rules
- Never add a live URL or an order retry. An unclear order is resolved from positions and activity.
- Never hardcode leverage, spread, sizes, hours or fees. Read them from the API.
- Every position needs a stop and a target at Capital, or it is closed at once.
- The AI picks from offered setups only. It never sees credentials.
- All secrets stay in .env. Never print them, and never log the webhook URL.
- Never widen or move a stop, average down, or raise size to recover a loss.
- The only Capital key is CAPITAL_API_KEY. Check whether variables are set; never display .env.
- The old EMA/RSI strategy failed backtesting. Do not bring it back.

## Capital.com API facts (checked on demo, 2026-12-23)
- A confirmation's top-level dealId is the order. The position ID is in affectedDeals.
- /positions returns stopLevel and profitLevel when set.
- In /history/activity only the closing record has details.openPrice. The range limit is one day per request.
- /history/transactions `size` is the realised P&L in GBP.
- `updateTime` is local account time. Use the UTC fields.
- The last candle is unfinished.
- Silver's real margin is 10% although account preferences say commodities get 20:1. Use the instrument's marginFactor.
- 1-minute candles go back about two years, at most 16 hours per request.
- Orders accept no client reference.

## Git
Do not add yourself as a collaborator or co-author. Pushes are under the owner's name only.
Do not merge to main until the owner says so.
