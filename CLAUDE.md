# Capital.com intraday bot

Demo only until the owner asks for live mode. Start: `python bot.py`. Tests: `python -m unittest test_bot`.

## Files
- capital_api.py: REST client, fixed demo URL, live URL block
- market.py: instrument data from the API, trading hours, overnight fee time
- strategy.py: setups, scoring, exit odds. risk.py: sizing and GBP P&L. Both pure functions
- ai.py: the `claude -p` call and strict validation
- store.py: SQLite state. bot.py: the engine, reconciliation, main loop
- discord_bot.py: webhook messages and server-locked commands
- research/: old backtest harness and retired EMA/RSI strategy, not used by the bot

## Rules
- Never add a live URL or an order retry. An unclear order is resolved from positions and activity.
- Never hardcode leverage, spread, sizes, hours or fees. Read them from the API.
- Every position needs a stop and a target at Capital, or it is closed at once.
- The AI picks from offered setups only. It never sees credentials.
- All secrets stay in .env. Never print them, and never log the webhook URL.
- The old EMA/RSI strategy failed backtesting. Do not bring it back.

## Capital.com API facts (checked on demo, 2026-12-23)
- A confirmation's top-level dealId is the order. The position ID is in affectedDeals.
- /positions returns stopLevel and profitLevel when set.
- In /history/activity only the closing record has details.openPrice. The range limit is one day per request.
- /history/transactions `size` is the realised P&L in GBP.
- `updateTime` is local account time. Use the UTC fields.
- The last candle is unfinished.
- Silver's real margin is 10% although account preferences say commodities get 20:1. Use the instrument's marginFactor.
- Orders accept no client reference.

## Git
Do not add yourself as a collaborator or co-author. Pushes are under the owner's name only.
Do not merge to main until the owner says so.
