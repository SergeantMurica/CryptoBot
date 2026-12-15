import base64
import json
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bot import D, evaluate, main, open_db, paper_cash, pending_order, reconcile, tick
from robinhood import APIError, Quote, Robinhood
from shadow import local_endpoint, review_batch
from strategy import CANDLE_SECONDS, LOOKBACK, probability

SYMBOL = "DOGE-USD"
NOW = (LOOKBACK + 1) * CANDLE_SECONDS


class TradingTest(unittest.TestCase):
    def setUp(self):
        self.db = open_db(":memory:")
        self.addCleanup(self.db.close)
        self.api = Mock()
        self.api.pair.return_value = {
            "asset_increment": "0.001", "quote_increment": "0.01",
            "min_order_size": "0.001", "max_order_size": "1000",
        }
        with self.db:
            for idx in range(1, LOOKBACK + 1):
                bucket = idx * CANDLE_SECONDS
                price = str(100 + idx)
                self.db.execute("INSERT INTO candles VALUES (?,?,?,?,?,?,?,?)",
                                (SYMBOL, bucket, price, price, price, price, bucket + 870, 25))

    def tick(self, mode="paper", price="120", now=NOW):
        tick(self.db, self.api, mode, SYMBOL, Quote(D(price), D(price) + D("0.10"), now), lambda: now)

    def test_paper_round_trip_and_duplicate_poll(self):
        self.tick()
        self.tick()
        self.assertAlmostEqual(paper_cash(self.db), D("975"))
        self.tick(price="110", now=NOW + CANDLE_SECONDS)
        orders = self.db.execute("SELECT side, fill_fee FROM orders ORDER BY created").fetchall()
        self.assertEqual([row["side"] for row in orders], ["buy", "sell"])
        self.assertTrue(all(D(row["fill_fee"]) > 0 for row in orders))
        trade = self.db.execute("SELECT pnl, entry_features FROM trades").fetchone()
        self.assertLess(D(trade["pnl"]), 0)
        self.assertGreater(json.loads(trade["entry_features"])["trend"], 0)
        self.assertAlmostEqual(paper_cash(self.db), D(1000) + D(trade["pnl"]))
        self.api.place.assert_not_called()

    def test_incomplete_candle_and_stale_quote_do_not_trade(self):
        self.db.execute("DELETE FROM candles WHERE bucket=?", (5 * CANDLE_SECONDS,))
        self.db.commit()
        quote = Quote(D("120"), D("120.10"), NOW)
        self.assertEqual(evaluate(self.db, "paper", SYMBOL, NOW - CANDLE_SECONDS, quote)[:2],
                         ("hold", "candle_warmup_or_gap"))
        with self.assertRaisesRegex(APIError, "stale"):
            tick(self.db, self.api, "paper", SYMBOL, quote, lambda: NOW + 46)
        self.assertEqual(self.db.execute("SELECT count(*) FROM orders").fetchone()[0], 0)

    def test_unconfirmed_live_submit_blocks_then_recovers_partial_fill(self):
        self.api.place.side_effect = APIError("network timeout")
        with self.assertRaisesRegex(APIError, "timeout"):
            self.tick("live")
        order = pending_order(self.db)
        self.assertIsNotNone(order)
        self.assertLessEqual(D(order["quantity"]) * D(order["price"]), D("25"))
        self.tick("live", now=NOW + CANDLE_SECONDS)
        self.api.place.assert_called_once()
        with self.assertRaisesRegex(APIError, "unconfirmed"):
            reconcile(self.db, self.api, NOW + 5)
        order_id = str(uuid4())
        response = {
            "id": order_id, "client_order_id": order["client_id"], "symbol": SYMBOL,
            "side": "buy", "type": "limit", "state": "open",
        }
        self.api.order.return_value = response
        reconcile(self.db, self.api, NOW + 10, order_id)
        self.api.cancel.assert_called_once_with(order_id)
        self.assertEqual(pending_order(self.db)["broker_id"], order_id)
        response.update(state="canceled", filled_asset_quantity="0.05",
                        executions=[{"quantity": "0.05", "effective_price": "120.10"}])
        reconcile(self.db, self.api, NOW + 15)
        reconcile(self.db, self.api, NOW + 20)
        self.assertIsNone(pending_order(self.db))
        position = self.db.execute("SELECT quantity, entry_cost FROM positions WHERE mode='live'").fetchone()
        self.assertEqual((D(position[0]), D(position[1])), (D(".05"), D("6.005")))

    def test_shadow_disagreement_cannot_trade(self):
        self.tick(price="120")
        suggest = Mock(return_value={"choices": [{"message": {
            "content": '{"recommendation":"sell","reason":"Momentum may weaken"}'
        }}]})
        review_batch(self.db, local_endpoint("http://127.0.0.1:8080/v1/chat/completions"), "local", suggest)
        decision = self.db.execute("SELECT side FROM decisions").fetchone()
        self.assertEqual(decision["side"], "buy")
        self.assertEqual(self.db.execute("SELECT recommendation FROM reviews").fetchone()[0], "sell")
        self.assertEqual(self.db.execute("SELECT count(*) FROM orders").fetchone()[0], 1)
        self.api.place.assert_not_called()
        with self.assertRaises(ValueError):
            local_endpoint("https://example.com/v1/chat/completions")

    def test_live_requires_explicit_confirmation_before_opening_db(self):
        with patch("sys.argv", ["bot.py", "run", "--live"]), patch.dict("os.environ", {}, clear=True), \
                patch("bot.open_db") as db:
            self.assertEqual(main(), 1)
        db.assert_not_called()


class IntegrationContractTest(unittest.TestCase):
    def test_limit_request_uses_documented_numeric_fields(self):
        key = Ed25519PrivateKey.generate()
        transport = Mock()
        api = Robinhood("test-key", key, transport=transport, clock=lambda: 123)
        client_id = str(uuid4())
        api.place(client_id, SYMBOL, "buy", D("0.001"), D("120.1"))
        url, verb, body, headers = transport.call_args.args
        self.assertEqual((url, verb), (api.BASE_URL + api.ORDERS, "POST"))
        payload = json.loads(body)
        self.assertEqual(payload["client_order_id"], client_id)
        self.assertEqual(payload["limit_order_config"], {"asset_quantity": .001, "limit_price": 120.1})
        key.public_key().verify(base64.b64decode(headers["x-signature"]),
                                f"test-key123{api.ORDERS}POST".encode() + body)

    def test_signed_order_lookup_and_plain_text_cancel(self):
        order_id = str(uuid4())
        key = Ed25519PrivateKey.generate()
        transport = Mock(side_effect=[{"results": [{"id": order_id}]}, "submitted"])
        api = Robinhood("test-key", key, transport=transport, clock=lambda: 123)
        api.order(order_id)
        api.cancel(order_id)
        for call, method, suffix in zip(transport.call_args_list, ("GET", "POST"),
                                        (f"?id={order_id}", f"{order_id}/cancel/")):
            url, verb, _, headers = call.args
            path = api.ORDERS + suffix
            self.assertEqual((url, verb), (api.BASE_URL + path, method))
            key.public_key().verify(base64.b64decode(headers["x-signature"]),
                                    f"test-key123{path}{method}".encode())
        self.assertTrue(transport.call_args.kwargs["text"])

    def test_model_requires_both_outcomes_and_scores_signal_patterns(self):
        winner = {"trend": .03, "momentum": .03, "volatility": .01}
        loser = {"trend": .002, "momentum": .002, "volatility": .02}
        self.assertIsNone(probability([(winner, 1)] * 30, winner))
        history = [(winner, 1), (loser, 0)] * 15
        self.assertGreater(probability(history, winner), .55)
        self.assertLess(probability(history, loser), .55)


if __name__ == "__main__":
    unittest.main()
