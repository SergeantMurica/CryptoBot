import os
import sqlite3
from contextlib import closing
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from bot import DEFAULT_DB
from shadow import review_context

server = FastMCP("CryptoBot decisions")


@server.tool()
def recent_decisions(limit: int = 10) -> list[dict]:
    """Read recent CryptoBot decisions and any logged shadow recommendation. Cannot trade."""
    if not 1 <= limit <= 50:
        raise ValueError("limit must be between 1 and 50")
    db_uri = Path(os.environ.get("CRYPTOBOT_DB", DEFAULT_DB)).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(db_uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""SELECT d.*, r.model, r.recommendation, r.reason AS review_reason
                             FROM decisions d LEFT JOIN reviews r ON r.decision_id=d.id
                             WHERE d.features IS NOT NULL ORDER BY d.id DESC LIMIT ?""", (limit,))
        return [review_context(row) | {
            "shadow_model": row["model"], "shadow_recommendation": row["recommendation"],
            "shadow_reason": row["review_reason"],
        } for row in rows]


if __name__ == "__main__":
    server.run(transport="stdio")
