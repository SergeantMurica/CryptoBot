import json
import logging
import os
import time
from urllib.parse import urlsplit

from robinhood import APIError, request_json

LOG = logging.getLogger("cryptobot.shadow")


def review_context(row):
    return {
        "decision_id": row["id"], "mode": row["mode"], "symbol": row["symbol"],
        "candle_start_utc": row["bucket"], "primary_side": row["side"],
        "primary_reason": row["reason"], "indicators": json.loads(row["features"]),
        "win_score": row["score"], "in_position": bool(row["in_position"]),
        "bid": row["bid"], "ask": row["ask"],
    }


def local_endpoint(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
            or not parsed.path.endswith("/v1/chat/completions")):
        raise ValueError("CRYPTOBOT_MODEL_URL must be a loopback /v1/chat/completions URL")
    return url


def review_batch(db, url, model, transport=request_json):
    rows = db.execute("""SELECT d.* FROM decisions d LEFT JOIN reviews r ON r.decision_id=d.id
                         WHERE r.decision_id IS NULL AND d.features IS NOT NULL
                         ORDER BY d.id LIMIT 20""").fetchall()
    for row in rows:
        context = review_context(row)
        payload = {
            "model": model, "max_tokens": 256, "temperature": 0,
            "messages": [
                {"role": "system", "content": (
                    "Independently review the trend, momentum and volatility in the decision. "
                    "Flag potential missed buy or sell signals, even if the primary held, but note "
                    "any recorded blocker. No trading authority or tools. Return only JSON with keys "
                    'recommendation ("buy", "sell", or "hold") and reason (a short string).')},
                {"role": "user", "content": json.dumps(context)},
            ],
        }
        response = transport(url, "POST", json.dumps(payload).encode(), {"Content-Type": "application/json"})
        try:
            result = json.loads(response["choices"][0]["message"]["content"])
            recommendation, reason = result["recommendation"], result["reason"]
        except (IndexError, KeyError, TypeError, ValueError):
            raise APIError(f"invalid model response for decision {row['id']}") from None
        if recommendation not in ("buy", "sell", "hold") or not isinstance(reason, str) or not reason.strip():
            raise APIError(f"invalid model recommendation for decision {row['id']}")
        with db:
            db.execute("INSERT OR IGNORE INTO reviews VALUES (?,?,?,?,?)",
                       (row["id"], time.time(), model, recommendation, reason.strip()[:500]))
        LOG.info("Shadow decision %s: primary=%s model=%s", row["id"], row["side"], recommendation)


def review_loop(db, once):
    url = local_endpoint(os.environ.get("CRYPTOBOT_MODEL_URL", ""))
    model = os.environ.get("CRYPTOBOT_MODEL_NAME", "").strip()
    if not model:
        raise ValueError("set CRYPTOBOT_MODEL_NAME to the model server alias")
    while True:
        try:
            review_batch(db, url, model)
            if once:
                return 0
        except APIError as exc:
            LOG.error("Shadow review failed: %s", exc)
            if once:
                return 1
        time.sleep(30)
