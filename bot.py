import utils.transport
import utils.session
import argparse
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from uuid import UUID, uuid4

from robinhood import APIError, Robinhood, number, order_number
from strategy import CANDLE_SECONDS, LOOKBACK, features, probability

D = Decimal
PAPER_CASH = D("1000")
ORDER_BUDGET = D("25")
MAX_POSITIONS = 3
MAX_SPREAD = D("0.015")
STOP_LOSS = D("0.03")
TAKE_PROFIT = D("0.05")
PAPER_FEE = D("0.001")
PAPER_SLIP = D("0.0005")
MAX_QUOTE_AGE = 45
POLL_SECONDS = 30
DEFAULT_DB = "cryptobot.sqlite3"
LIVE_CONFIRMATION = "I_ACCEPT_REAL_ORDERS"
LOG = logging.getLogger("cryptobot")

SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
    symbol TEXT, bucket INTEGER, open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL,
    close TEXT NOT NULL, last_tick REAL NOT NULL, samples INTEGER NOT NULL,
    PRIMARY KEY (symbol, bucket)
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY, mode TEXT NOT NULL, symbol TEXT NOT NULL, bucket INTEGER NOT NULL,
    created REAL NOT NULL, bid TEXT NOT NULL, ask TEXT NOT NULL, side TEXT NOT NULL,
    reason TEXT NOT NULL, features TEXT, score REAL, in_position INTEGER NOT NULL,
    UNIQUE (mode, symbol, bucket)
);
CREATE TABLE IF NOT EXISTS orders (
    client_id TEXT PRIMARY KEY, decision_id INTEGER NOT NULL UNIQUE REFERENCES decisions(id),
    broker_id TEXT UNIQUE, mode TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
    quantity TEXT NOT NULL, price TEXT NOT NULL, created REAL NOT NULL, state TEXT NOT NULL,
    filled_qty TEXT, fill_price TEXT, fill_fee TEXT, settled REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS single_live_order ON orders(mode)
    WHERE mode='live' AND settled IS NULL;
CREATE TABLE IF NOT EXISTS positions (
    mode TEXT, symbol TEXT, quantity TEXT NOT NULL, entry_cost TEXT NOT NULL,
    proceeds TEXT NOT NULL, entry_features TEXT NOT NULL, opened REAL NOT NULL,
    PRIMARY KEY (mode, symbol)
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY, mode TEXT NOT NULL, symbol TEXT NOT NULL, opened REAL NOT NULL,
    closed REAL NOT NULL, entry_features TEXT NOT NULL, pnl TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    decision_id INTEGER PRIMARY KEY REFERENCES decisions(id),
    reviewed REAL NOT NULL, model TEXT NOT NULL, recommendation TEXT NOT NULL, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def open_db(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    return db


def add_quote(db, symbol, quote):
    bucket = int(quote.timestamp) // CANDLE_SECONDS * CANDLE_SECONDS
    mid = (quote.ask + quote.bid) / 2
    row = db.execute("SELECT * FROM candles WHERE symbol=? AND bucket=?", (symbol, bucket)).fetchone()
    if row is None:
        db.execute("INSERT INTO candles VALUES (?,?,?,?,?,?,?,1)",
                   (symbol, bucket, str(mid), str(mid), str(mid), str(mid), quote.timestamp))
    elif quote.timestamp > row["last_tick"]:
        db.execute("""UPDATE candles SET high=?, low=?, close=?, last_tick=?, samples=samples+1
                      WHERE symbol=? AND bucket=?""",
                   (str(max(mid, D(row["high"]))), str(min(mid, D(row["low"]))), str(mid),
                    quote.timestamp, symbol, bucket))
    return bucket


def settle(db, order, state, qty, price, fee, now):
    db.execute("""UPDATE orders SET state=?, filled_qty=?, fill_price=?, fill_fee=?, settled=?
                  WHERE client_id=?""", (state, str(qty), str(price), str(fee), now, order["client_id"]))
    if not qty:
        return
    mode, symbol = order["mode"], order["symbol"]
    if order["side"] == "buy":
        signals = db.execute("SELECT features FROM decisions WHERE id=?", (order["decision_id"],)).fetchone()[0]
        db.execute("INSERT INTO positions VALUES (?,?,?,?,?,?,?)",
                   (mode, symbol, str(qty), str(qty * price + fee), "0", signals, now))
    else:
        position = db.execute("SELECT * FROM positions WHERE mode=? AND symbol=?", (mode, symbol)).fetchone()
        remaining = D(position["quantity"]) - qty
        if remaining < 0:
            raise APIError("sell fill exceeds the bot's tracked position")
        proceeds = D(position["proceeds"]) + qty * price - fee
        if remaining:
            db.execute("UPDATE positions SET quantity=?, proceeds=? WHERE mode=? AND symbol=?",
                       (str(remaining), str(proceeds), mode, symbol))
        else:
            db.execute("DELETE FROM positions WHERE mode=? AND symbol=?", (mode, symbol))
            db.execute("INSERT INTO trades VALUES (NULL,?,?,?,?,?,?)",
                       (mode, symbol, position["opened"], now, position["entry_features"],
                        str(proceeds - D(position["entry_cost"]))))


def check_order_identity(order, response):
    if (response["client_order_id"] != order["client_id"] or response["symbol"] != order["symbol"]
            or response["side"] != order["side"] or response["type"] != "limit"):
        raise APIError("Robinhood order does not match the local order intent")


def terminal_fill(order, response):
    check_order_identity(order, response)
    state = response["state"]
    if state in {"open", "partially_filled"}:
        return None
    if state not in {"filled", "canceled", "failed"}:
        raise APIError("unrecognized Robinhood order state")
    executions = [(number(fill["quantity"]), number(fill["effective_price"])) for fill in response["executions"]]
    qty = sum((amount for amount, _ in executions), D(0))
    requested = D(order["quantity"])
    reported_qty = number(response["filled_asset_quantity"], zero=True)
    if qty > requested or (state == "filled" and qty != requested) or float(qty) != float(reported_qty):
        raise APIError("unexpected broker fill quantity")
    limit = D(order["price"])
    if any(price > limit if order["side"] == "buy" else price < limit for _, price in executions):
        raise APIError("broker fill is outside the recorded limit price")
    price = sum(amount * price for amount, price in executions) / qty if qty else D(0)
    return state, qty, price, number(response.get("tax_withheld_amount", "0"), zero=True)


def pending_order(db):
    return db.execute("SELECT * FROM orders WHERE mode='live' AND settled IS NULL").fetchone()


def reconcile(db, api, now, recover_id=None):
    order = pending_order(db)
    if order is None:
        if recover_id:
            raise APIError("no unresolved live order to recover")
        return
    order_id = recover_id or order["broker_id"]
    if not order_id:
        raise APIError(f"unconfirmed submission {order['client_id']}; check Robinhood before resuming")
    response = api.order(order_id)
    if str(UUID(response["id"])) != str(UUID(order_id)):
        raise APIError("broker order ID mismatch")
    fill = terminal_fill(order, response)
    with db:
        db.execute("BEGIN IMMEDIATE")
        current = pending_order(db)
        if current is None or current["client_id"] != order["client_id"]:
            return
        if current["broker_id"] not in (None, str(UUID(order_id))):
            raise APIError("recovery ID conflicts with the stored broker order ID")
        db.execute("UPDATE orders SET broker_id=? WHERE client_id=?",
                   (str(UUID(order_id)), order["client_id"]))
        if fill:
            settle(db, order, *fill, now)
    if not fill:
        LOG.warning("Canceling outstanding live order %s; waiting for terminal confirmation", order_id)
        api.cancel(order_id)


def paper_cash(db):
    pnls = db.execute("SELECT pnl FROM trades WHERE mode='paper'")
    positions = db.execute("SELECT entry_cost, proceeds FROM positions WHERE mode='paper'")
    return PAPER_CASH + sum(D(row[0]) for row in pnls) - sum(D(cost) - D(sold) for cost, sold in positions)


def evaluate(db, mode, symbol, bucket, quote):
    pos = db.execute("SELECT * FROM positions WHERE mode=? AND symbol=?", (mode, symbol)).fetchone()
    candles = db.execute("""SELECT * FROM candles WHERE symbol=? AND bucket<=?
                            ORDER BY bucket DESC LIMIT ?""", (symbol, bucket, LOOKBACK)).fetchall()
    signals = features(candles[::-1]) if candles and candles[0]["bucket"] == bucket else None
    score = None
    spread = (quote.ask - quote.bid) / ((quote.ask + quote.bid) / 2)
    if spread > MAX_SPREAD:
        side, reason = "hold", "spread_too_wide"
    elif pos:
        exit_value = quote.bid * D(pos["quantity"])
        if mode == "paper":
            exit_value *= (1 - PAPER_SLIP) * (1 - PAPER_FEE)
        ret = (exit_value + D(pos["proceeds"])) / D(pos["entry_cost"]) - 1
        if ret <= -STOP_LOSS:
            side, reason = "sell", "stop_loss"
        elif ret >= TAKE_PROFIT:
            side, reason = "sell", "take_profit"
        elif signals and (signals["trend"] < 0 or signals["momentum"] < 0):
            side, reason = "sell", "trend_or_momentum_reversal"
        else:
            side, reason = "hold", "no_exit_signal" if signals else "candle_warmup_or_gap"
    elif not signals:
        side, reason = "hold", "candle_warmup_or_gap"
    elif not (signals["trend"] > 0 and signals["momentum"] > 0 and signals["volatility"] <= 0.02):
        side, reason = "hold", "entry_indicators_not_met"
    else:
        rows = db.execute("""SELECT entry_features, pnl FROM trades WHERE mode=? AND symbol=?
                             ORDER BY closed DESC, id DESC LIMIT 500""", (mode, symbol))
        score = probability([(json.loads(signal), int(D(pnl) > 0)) for signal, pnl in rows], signals)
        positions = db.execute("SELECT count(*) FROM positions WHERE mode=?", (mode,)).fetchone()[0]
        if positions >= MAX_POSITIONS:
            side, reason = "hold", "position_cap"
        elif mode == "paper" and paper_cash(db) < ORDER_BUDGET:
            side, reason = "hold", "paper_cash_limit"
        elif score is not None and score < 0.55:
            side, reason = "hold", "model_below_threshold"
        else:
            side, reason = "buy", "rules_entry_warmup" if score is None else "rules_and_model_entry"
    return side, reason, signals, score, pos


def order_terms(api, mode, symbol, quote, side, pos):
    if mode == "paper":
        if side == "buy":
            price = quote.ask * (1 + PAPER_SLIP)
            return ORDER_BUDGET / (price * (1 + PAPER_FEE)), price
        return D(pos["quantity"]), quote.bid * (1 - PAPER_SLIP)
    pair = api.pair(symbol, side)
    asset_step = number(pair["asset_increment"])
    price_step = number(pair["quote_increment"])
    raw_price = quote.ask if side == "buy" else quote.bid
    limit = (raw_price / price_step).to_integral_value(
        rounding=ROUND_CEILING if side == "buy" else ROUND_FLOOR) * price_step
    if not limit:
        raise APIError("broker price increment is larger than the bid")
    raw_qty = ORDER_BUDGET / limit if side == "buy" else D(pos["quantity"])
    qty = (raw_qty / asset_step).to_integral_value(rounding=ROUND_FLOOR) * asset_step
    if not qty or qty < number(pair["min_order_size"], zero=True) or qty > number(pair["max_order_size"]):
        return None
    order_number(qty)
    order_number(limit)
    return qty, limit


def tick(db, api, mode, symbol, quote, clock=time.time):
    now = clock()
    if not -5 <= now - quote.timestamp <= MAX_QUOTE_AGE:
        raise APIError(f"{symbol} quote is stale or in the future")
    with db:
        db.execute("BEGIN IMMEDIATE")
        add_quote(db, symbol, quote)
        bucket = (int(now) // CANDLE_SECONDS - 1) * CANDLE_SECONDS
        if db.execute("SELECT 1 FROM decisions WHERE mode=? AND symbol=? AND bucket=?",
                      (mode, symbol, bucket)).fetchone():
            return
        side, reason, signals, score, pos = evaluate(db, mode, symbol, bucket, quote)
        terms = None
        if mode == "live" and pending_order(db):
            side, reason = "hold", "unresolved_live_order"
        if side != "hold":
            try:
                terms = order_terms(api, mode, symbol, quote, side, pos)
            except (APIError, ValueError, KeyError, TypeError) as exc:
                LOG.error("%s order validation failed: %s", symbol, exc)
                side, reason = "hold", "order_validation_failed"
            else:
                if terms is None:
                    side, reason = "hold", "outside_pair_order_size_limits"
                elif clock() - quote.timestamp > MAX_QUOTE_AGE:
                    side, reason, terms = "hold", "quote_expired_before_execution", None
        decision = db.execute("""INSERT INTO decisions VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?)""",
                              (mode, symbol, bucket, now, str(quote.bid), str(quote.ask), side,
                               reason, json.dumps(signals) if signals else None, score, int(pos is not None)))
        LOG.info("%s %s %s: %s", mode, symbol, side, reason)
        if terms is None:
            return
        qty, price = terms
        client_id = str(uuid4())
        db.execute("""INSERT INTO orders (client_id,decision_id,mode,symbol,side,quantity,price,created,state)
                      VALUES (?,?,?,?,?,?,?,?,?)""",
                   (client_id, decision.lastrowid, mode, symbol, side, str(qty), str(price), now, "submitting"))
        order = db.execute("SELECT * FROM orders WHERE client_id=?", (client_id,)).fetchone()
        if mode == "paper":
            settle(db, order, "filled", qty, price, qty * price * PAPER_FEE, now)
            return
    response = api.place(client_id, symbol, side, qty, price)
    check_order_identity(order, response)
    with db:
        db.execute("UPDATE orders SET broker_id=?, state='submitted' WHERE client_id=?",
                   (str(UUID(response["id"])), client_id))
    LOG.warning("Live order %s submitted; fills will be confirmed separately", client_id)


def bind_live(db, api):
    fingerprint = hashlib.sha256(api.api_key.encode()).hexdigest()
    with db:
        db.execute("INSERT OR IGNORE INTO settings VALUES ('live_key',?)", (fingerprint,))
        saved = db.execute("SELECT value FROM settings WHERE key='live_key'").fetchone()[0]
        if saved != fingerprint:
            raise ValueError("this database is bound to another live API key")


def main():
    parser = argparse.ArgumentParser(description="Robinhood Crypto trade journal and strategy")
    parser.add_argument("--db", default=DEFAULT_DB)
    cmds = parser.add_subparsers(dest="command", required=True)
    run = cmds.add_parser("run")
    run.add_argument("--live", action="store_true")
    run.add_argument("--once", action="store_true")
    run.add_argument("--symbols", nargs="+", default=["BTC-USD", "ETH-USD", "DOGE-USD"])
    stats = cmds.add_parser("stats")
    stats.add_argument("--live", action="store_true")
    recovery = cmds.add_parser("recover", help="reconcile an unresolved live intent with a verified broker order ID")
    recovery.add_argument("order_id")
    review = cmds.add_parser("review")
    review.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
    mode = "live" if getattr(args, "live", False) else "paper"
    try:
        if (mode == "live" and args.command == "run") or args.command == "recover":
            if os.environ.get("CRYPTOBOT_LIVE") != LIVE_CONFIRMATION:
                raise ValueError(f"live orders require CRYPTOBOT_LIVE={LIVE_CONFIRMATION}")
        with open_db(args.db) as db:
            if args.command == "stats":
                for symbol, pnls in trade_stats(db, mode).items():
                    print(f"{symbol}: {len(pnls)} closed, {sum(x > 0 for x in pnls)} wins, net USD {sum(pnls):.2f}")
                if not db.execute("SELECT 1 FROM trades WHERE mode=? LIMIT 1", (mode,)).fetchone():
                    print(f"No closed {mode} trades")
                return 0
            if args.command == "review":
                from shadow import review_loop
                return review_loop(db, args.once)
            api = Robinhood.from_env()
            if mode == "live" or args.command == "recover":
                bind_live(db, api)
            if args.command == "recover":
                reconcile(db, api, time.time(), str(UUID(args.order_id)))
                return 0
            symbols = list(dict.fromkeys(symbol.upper() for symbol in args.symbols))
            if not 1 <= len(symbols) <= 10 or any(not re.fullmatch(r"[A-Z0-9]{2,12}-USD", s) for s in symbols):
                raise ValueError("provide 1-10 USD symbols such as BTC-USD")
            while True:
                started = time.monotonic()
                failed = run_cycle(db, api, mode, symbols)
                if args.once:
                    return int(failed)
                time.sleep(max(1, POLL_SECONDS - (time.monotonic() - started)))
    except KeyboardInterrupt:
        return 130
    except (APIError, ImportError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        LOG.error("%s", exc)
        return 1


def run_cycle(db, api, mode, symbols):
    failed = False
    if mode == "live":
        try:
            reconcile(db, api, time.time())
        except (APIError, ValueError, KeyError, TypeError) as exc:
            LOG.error("Live reconciliation blocked: %s", exc)
            failed = True
    tracked = db.execute("SELECT symbol FROM positions WHERE mode=? ORDER BY symbol", (mode,)).fetchall()
    symbols = list(dict.fromkeys([*(row[0] for row in tracked), *symbols]))
    for symbol in symbols:
        try:
            tick(db, api, mode, symbol, api.quote(symbol))
        except (APIError, ValueError, KeyError, TypeError) as exc:
            LOG.error("%s: %s", symbol, exc)
            failed = True
    return failed


def trade_stats(db, mode):
    result = {}
    for symbol, pnl in db.execute("SELECT symbol, pnl FROM trades WHERE mode=? ORDER BY symbol", (mode,)):
        result.setdefault(symbol, []).append(D(pnl))
    return result


if __name__ == "__main__":
    raise SystemExit(main())
