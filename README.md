# CryptoBot

Python starter bot for the [Robinhood Crypto Trading API](https://docs.robinhood.com/crypto/trading/). It defaults to paper trading BTC-USD, ETH-USD, and DOGE-USD. Pass `--symbols BTC-USD ETH-USD DOGE-USD SOL-USD` to try another supported USD pair; symbol availability and order minimums vary. This strategy has not been validated for profitability.

## Set up and paper trade

In PowerShell, from this directory:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe bot.py --help
```

In Robinhood, register an Ed25519 public key following the linked API documentation. Use a market-data-only key for paper mode if available. Set `ROBINHOOD_API_KEY` and `ROBINHOOD_PRIVATE_KEY` in the bot's environment; the private key is the **base64-encoded raw 32-byte Ed25519 seed**, not PEM. Use a secret manager or inject these into the shell without pasting them into command history. Never provide either secret to the model or the MCP client.

```powershell
.\.venv\Scripts\python.exe bot.py run --once
.\.venv\Scripts\python.exe bot.py run
.\.venv\Scripts\python.exe bot.py stats
```

`--once` checks quotes and runs one cycle; omit it to keep collecting data. Press Ctrl+C to stop. Use the same database on restart (`cryptobot.sqlite3` by default, or pass `--db PATH` before the command).

## What it records and learns

- The bot builds 15-minute midpoint candles from Robinhood bid/ask snapshots, not exchange trades or volume. It starts without historical candles. Entries need 20 consecutive closed candles with at least 12 distinct snapshots per candle (roughly five hours of uninterrupted collection). It logs each candle's buy, sell, or hold decision and reason.
- The initial rules look at moving-average trend, momentum, and realized volatility. Paper fills simulate the quoted spread plus 5 bps slippage and a 10 bps fee per side. The default paper balance is $1,000. The bot uses up to $25 notional per entry, at most three positions, and no shorting. The 3% loss and 5% gain triggers are checked at decision time, not continuously; wide or stale quotes can prevent execution. These are not broker stop orders.
- SQLite stores candles, decisions, orders, positions, completed round trips, and optional shadow reviews. The model learns from the market features at entry and the net outcome after exit. It fits separately per symbol and mode after at least 30 closed trades with at least five examples of each outcome; breakeven is classified as a non-win. The score can filter rule-based entries, but cannot create entries or block exits. Until that threshold, entries are rules-only. The score is not a calibrated probability or evidence of an edge. Validate on later, unseen paper results before considering live use.

## Optional Unsloth shadow review and MCP

Serve an Unsloth model locally using an OpenAI-compatible server, such as [llama-server](https://unsloth.ai/docs/basics/inference-and-deployment/llama-server-and-openai-endpoint). Start the reviewer in a separate PowerShell window; it does not need Robinhood credentials:

```powershell
$env:CRYPTOBOT_MODEL_URL = 'http://127.0.0.1:8080/v1/chat/completions'
$env:CRYPTOBOT_MODEL_NAME = 'your-local-model-alias'
.\.venv\Scripts\python.exe bot.py review
```

The reviewer reads decisions that have indicators and may flag missed buys or sells. Its recommendation and reasoning are recorded separately. It cannot approve, veto, or submit orders. A model outage does not stop trading.

MCP is optional and separate from the model's inference endpoint. To let a local MCP-compatible host inspect the journal, install `requirements-mcp.txt` and configure a **stdio** server with command `C:\path\to\CryptoBot\.venv\Scripts\python.exe`, argument `C:\path\to\CryptoBot\mcp_server.py`, and environment variable `CRYPTOBOT_DB` set to the absolute path of an initialized database. Launch it without Robinhood credentials. It exposes only `recent_decisions`, a read-only tool; it cannot change the journal or trade.

## Live mode (experimental and off by default)

Use a trade-enabled key only after testing paper mode. To permit live execution, both the environment flag and the command-line flag are required:

```powershell
$env:CRYPTOBOT_LIVE = 'I_ACCEPT_REAL_ORDERS'
.\.venv\Scripts\python.exe bot.py run --live
```

Live mode uses Robinhood v1 limit orders and tracks only fills made through this database. V1 quotes include the spread; v2 fee-tier orders are not used. Live training starts from its own journal and does not inherit paper results. Start with one bot process and a dedicated journal; don't trade the bot's tracked positions manually. A live journal is bound to the API key used to create it.

Only one live order may be unresolved at a time. The bot records the intent before sending it, reconciles actual fills, and requests cancellation of an order still open at the next poll. Closing the bot **does not** cancel outstanding orders or close holdings; check Robinhood directly. If a submission response is lost, the bot blocks new orders rather than resubmitting. To recover, find the order in Robinhood and verify it matches the logged client order ID, then run `bot.py recover BROKER_ORDER_UUID` with the same live key, database, and environment flag. If there is no matching broker order, keep live disabled pending manual investigation; do not clear the journal to bypass the block.

```powershell
.\.venv\Scripts\python.exe -m unittest -v
```
