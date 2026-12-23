# Capital.com leveraged demo bot

An experiment: can a bot turn a virtual £20 into £40 with short-term trades at maximum leverage on a Capital.com demo account?

**No. The entry rules had no edge, and costs did the rest.** With the final rules, 10.5% of simulated rounds doubled the
pot, against 24.3% for random entries. The rule has been removed and `python bot.py` refuses to start without one.
Nothing here has traded real money, there is no live mode, and none of this is financial advice.

## What it does

With an entry rule configured, once a minute the bot:

1. loads closed 1-minute candles for gold, silver, US Tech 100, S&P 500, EUR/USD and GBP/USD
2. looks for setups and drops those with a wide spread, major news nearby, or too little time before the market closes
3. sends up to three to Claude, which approves one or rejects all within 15 seconds and can change nothing else
4. checks the price again, then places one order with its stop and target stored at Capital
5. closes the position at the stop, the target or the time limit, and before the overnight fee

A round starts with a virtual pot, wins at £40, and is bust when the pot is too small to open any trade.

| | Default (`intraday`) | Option (`scalp`) |
|---|---|---|
| Money | £20 pot | £15 pot, £5 reserve, with banking and one refill |
| Stop / target, share of the pot after costs | 10% / 20% | 5% / 5% |
| Longest hold | 6 hours | 60 minutes |
| Trades a day, at most | 5 | 20 |

Both use maximum leverage, a near-full pot and one position at a time. Stops are never moved.

## How it is built

Python, with SQLite for state. Leverage, spreads, sizes and trading hours come from Capital's API.

| File | Job |
|---|---|
| `bot.py` | main loop, orders, and matching its records with Capital after a restart |
| `strategy.py`, `risk.py` | signals, exits, sizing and round rules, shared with the backtests |
| `capital_api.py`, `market.py` | REST client with a fixed demo URL; instrument data and hours |
| `ai.py`, `news.py` | the Claude call with strict checks on its answer; the major-news filter |
| `store.py`, `discord_bot.py` | rounds, trades and setups; notifications and commands locked to one server |
| `history.py`, `backtest.py`, `rounds.py` | price download, scalp backtest, full-round simulation |

- An unclear order is never sent again. The bot looks at open positions and account activity to see what happened.
- A position without both a stop and a target is closed at once.
- An invalid, late or failed AI answer means no trade. The AI never sees credentials.

## How it was tested

The data is Capital's own 1-minute bid and ask candles, about 720,000 per instrument, from 18 December 2024 to
22 December 2026.

### Avoiding lookahead

- A signal uses only its own candle and earlier ones, and 5-minute candles only once they have closed.
- Entry is at the *next* candle's open, on the real offer for longs and the real bid for shorts.
- If one candle touches both the stop and the target, it counts as a stop. A price jump past the stop fills at the worse price.
- The live bot drops the candle still forming, so it sees what the backtest saw.
- Tests check that later candles cannot change a signal, that live and backtest signals match, and that the simulators' exits
  match the shared exit rule.

Two things do use later knowledge. Today's margins, minimum sizes and size steps are applied to the whole history, and market
closing times are read from gaps in the data, where the live bot reads them from the API.

### How the data was split

- **Scalping:** 54 rule settings were compared on the oldest 70% (to 16 May 2026). The best one was tested once on the newest 30%.
- **10%/20% rules:** nothing was tuned. The rule chosen above was run once over the full two years. That period includes the data
  the rule was chosen on, so this is not an independent test. If anything, that should have flattered it.

The whole history has now been used. Any new rule needs new data for a fair test.

### Random entries

The comparison makes as many entries as the rule offered, on the same instruments and at the same hours of the day, but at random
minutes and in random directions. Costs, sizing and exits are the same.

## Results

### Scalping, newest 30%

None of the 54 settings made money after costs, even on the data used to choose between them. The least bad was 20-minute momentum.

| | Trades | Win rate | Break-even win rate | Average trade, share of pot | Random entries | Random runs it beat |
|---|---|---|---|---|---|---|
| Gold | 259 | 45.9% | 49.6% | -0.34% | -0.23% | 30% |
| US Tech 100 | 273 | 47.6% | 49.7% | -0.20% | -0.13% | 42% |
| S&P 500 | 71 | 53.5% | 49.4% | +0.36% | -0.09% | 92% |
| **All** | **504** | **47.4%** | **49.8%** | **-0.23%** | **-0.18%** | **37%** |

"All" includes silver, EUR/USD and GBP/USD, which had 13 trades between them, too few to judge. The S&P 500 result rests on
71 trades and is the best of several instruments, so it is not evidence of an edge.

Simulated rounds reached £40 7.0% of the time, against 5.0% for random entries. That gap is too small to mean anything.

### 10%/20% rules, full two years

One round from each of 525 weekdays. Random entries were repeated 60 times.

| | Momentum rule | Random entries | Random entries, no costs |
|---|---|---|---|
| **Doubled the pot** | **10.5%** | **24.3%** | **49.3%** |
| Bust | 89.5% | 75.7% | 50.5% |
| Median days per round | 434 | 177 | 148 |
| Trades per weekday | 2.0 | 3.0 | 2.9 |
| Target / stop / time exits | 17% / 53% / 30% | 8% / 31% / 60% | 9% / 30% / 61% |
| Average trade, share of pot | -0.97% | -0.36% | +0.05% |

The rule beat 1 of the 60 random runs. Full output: `backtest_results.txt` and `rounds_results.txt`.

## Why it failed

**Costs.** Without costs, random entries double about half the time, as a fair game should. The spread and the 0.7% currency
conversion fee take about 0.4% of the pot per trade. A typical random-entry round lasts about 300 trades, so that adds up and
cuts the chance to 24%. High leverage makes it worse, because the spread is paid on a position 10 to 30 times the margin.
Silver was the worst: its spread alone cost about 0.84% of the pot per trade, against 0.13% to 0.29% for the others.

**No predictive edge.** A useful rule has to beat random entries by more than its costs. This one did not beat them at all.
It lost more per trade than random entries in both tests. The data does not prove that it is truly worse than random, but it gives
no reason to think it is better.

## Limitations

- **The AI's choices were never properly tested.** The backtests leave the AI out. It answered only a handful of times, in dry runs
  with loosened triggers. The bot can record what rejected setups would have done, but it was never run to collect that.
- The news filter was not backtested. Its free ForexFactory feed is unofficial, covers only the current week and sometimes refuses requests.
- Slippage is modelled only as price jumps between candles. Real fills could be worse.
- It is one two-year period. The 525 rounds overlap, so 10.5% is a rough figure. 35% of the momentum rounds reached the end of the
  data and carried on from its start.
- The conversion fee is Capital's published rate, not something the API reports.
- Only simple breakout and momentum rules on six instruments were tried. This does not show that no rule could work.
- The order path was checked with one minimum-size demo trade and simulated tests, not with a long run.

## Running it

    pip install -r requirements.txt
    python -m unittest test_bot     # needs no account
    python history.py               # about 12 minutes, needs a demo account
    python backtest.py              # scalping
    python rounds.py                # 10%/20% rules
    python bot.py --dry-run         # one cycle on demo prices, sends no order

Copy `.env.example` to `.env` for the settings. `.env` is ignored by git and must stay that way.

The two backtests read today's margins and sizes from the API, so a rerun can differ slightly from the saved results.
`old_trades.db` is the archive of an earlier bot and is not used.
