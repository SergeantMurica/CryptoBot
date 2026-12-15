import base64
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID


class APIError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(url, method, body=None, headers=None, *, text=False):
    request = Request(url, data=body, method=method, headers=headers or {})
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=10) as response:
            if text:
                return response.read().decode()
            return json.load(response, parse_float=Decimal)
    except HTTPError as exc:
        raise APIError(f"{method} request returned HTTP {exc.code}") from None
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        raise APIError(f"{method} request failed ({type(exc).__name__})") from None


def number(value, *, zero=False):
    try:
        result = Decimal(str(value))
    except ArithmeticError:
        raise ValueError("invalid decimal value") from None
    if not result.is_finite() or result < 0 or (not zero and result == 0):
        raise ValueError("invalid decimal value")
    return result


def order_number(value):
    encoded = float(value)
    if Decimal(str(encoded)) != value:
        raise APIError("v1 order quantity or price cannot be represented without rounding")
    return encoded


@dataclass(frozen=True)
class Quote:
    bid: Decimal
    ask: Decimal
    timestamp: float


class Robinhood:
    BASE_URL = "https://trading.robinhood.com"
    PREFIX = "/api/v1/crypto"
    ORDERS = PREFIX + "/trading/orders/"

    def __init__(self, api_key, private_key, *, transport=request_json, clock=time.time):
        self.api_key = api_key
        self.private_key = private_key
        self.transport = transport
        self.clock = clock

    @classmethod
    def from_env(cls):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = os.environ.get("ROBINHOOD_API_KEY")
        seed = os.environ.get("ROBINHOOD_PRIVATE_KEY")
        if not key or not seed:
            raise ValueError("set ROBINHOOD_API_KEY and ROBINHOOD_PRIVATE_KEY")
        try:
            private_key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(seed, validate=True))
        except ValueError:
            raise ValueError("ROBINHOOD_PRIVATE_KEY must be a base64-encoded 32-byte Ed25519 seed") from None
        return cls(key, private_key)

    def request(self, method, path, payload=None, *, text=False):
        body = json.dumps(payload, separators=(",", ":")) if payload is not None else ""
        ts = str(int(self.clock()))
        message = f"{self.api_key}{ts}{path}{method}{body}".encode()
        signature = base64.b64encode(self.private_key.sign(message)).decode()
        return self.transport(
            self.BASE_URL + path, method,
            body.encode() if payload is not None else (b"" if method == "POST" else None),
            {"x-api-key": self.api_key, "x-timestamp": ts, "x-signature": signature,
             "Content-Type": "application/json; charset=utf-8"},
            **({"text": True} if text else {}),
        )

    def quote(self, symbol):
        query = urlencode({"symbol": symbol})
        rows = self.request("GET", f"{self.PREFIX}/marketdata/best_bid_ask/?{query}")["results"]
        row = next((row for row in rows if row["symbol"] == symbol), None)
        if row is None:
            raise APIError(f"Robinhood returned no quote for {symbol}")
        bid = number(row["bid_inclusive_of_sell_spread"])
        ask = number(row["ask_inclusive_of_buy_spread"])
        timestamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
        if ask < bid or timestamp.tzinfo is None:
            raise APIError(f"Robinhood returned an invalid quote for {symbol}")
        return Quote(bid, ask, timestamp.timestamp())

    def pair(self, symbol, side):
        query = urlencode({"symbol": symbol})
        rows = self.request("GET", f"{self.PREFIX}/trading/trading_pairs/?{query}")["results"]
        row = next((row for row in rows if row["symbol"] == symbol), None)
        allowed = {"tradable", "sellonly"} if side == "sell" else {"tradable"}
        if row is None or row["status"] not in allowed:
            raise APIError(f"Robinhood does not report {symbol} as tradable")
        return row

    def place(self, client_id, symbol, side, qty, price):
        return self.request("POST", self.ORDERS, {
            "client_order_id": client_id, "side": side, "type": "limit", "symbol": symbol,
            "limit_order_config": {"asset_quantity": order_number(qty), "limit_price": order_number(price)},
        })

    def order(self, order_id):
        order_id = str(UUID(order_id))
        rows = self.request("GET", f"{self.ORDERS}?id={order_id}")["results"]
        if len(rows) != 1 or rows[0]["id"] != order_id:
            raise APIError("Robinhood did not return the requested order")
        return rows[0]

    def cancel(self, order_id):
        return self.request("POST", f"{self.ORDERS}{UUID(order_id)}/cancel/", text=True)
