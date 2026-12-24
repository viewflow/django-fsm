"""An independent, persistent refund ledger with the same HTTP payload shapes."""

from contextlib import closing
import json
import sqlite3
from uuid import uuid4

from django.conf import settings


def request(path: str, body: dict | None) -> dict:
    with closing(sqlite3.connect(settings.DATA / "provider.sqlite3")) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS refunds (key TEXT PRIMARY KEY, id TEXT UNIQUE, payload TEXT)"
        )
        if path == "payments" and body:
            return {
                "payment": {
                    "id": "pay_demo",
                    "status": "COMPLETED",
                    "amount_money": body["amount_money"],
                }
            }
        if path == "payments/pay_demo":
            ids = [row[0] for row in db.execute("SELECT id FROM refunds")]
            return {"payment": {"id": "pay_demo", "refund_ids": ids}}
        if path == "refunds" and body:
            key = body["idempotency_key"]
            payload = json.dumps(
                {k: v for k, v in body.items() if k != "idempotency_key"},
                sort_keys=True,
            )
            db.execute(
                "INSERT OR IGNORE INTO refunds VALUES (?, ?, ?)",
                (key, "rf_" + uuid4().hex, payload),
            )
            row = db.execute(
                "SELECT id, payload FROM refunds WHERE key=?", (key,)
            ).fetchone()
            if row[1] != payload:
                raise ValueError("Changed request")
        else:
            row = db.execute(
                "SELECT id, payload FROM refunds WHERE id=?",
                (path.removeprefix("refunds/"),),
            ).fetchone()
        if not row:
            raise ValueError("Unknown refund")
        return {"refund": {"id": row[0], "status": "COMPLETED", **json.loads(row[1])}}
