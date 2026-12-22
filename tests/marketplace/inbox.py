"""Fake notification service. Its SQLite transaction is independent of Django."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from django_fsm import RecoveryConflict


class Rejected(Exception):
    """A permanent decision, including on subsequent attempts."""


class Inbox:
    def __init__(self, path: Path) -> None:
        self.path = path / "inbox.sqlite3"
        self.reject: set[str] = set()

    def reset(self) -> None:
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS attempts(event_id, operation_key, payload);
                CREATE TABLE IF NOT EXISTS processed_event(event_id TEXT PRIMARY KEY, payload, accepted);
                CREATE TABLE IF NOT EXISTS notifications(payload);
                DELETE FROM attempts;
                DELETE FROM processed_event;
                DELETE FROM notifications;
            """)

    def send(self, key: str, message: dict[str, object]) -> None:
        event_id = str(message["event_id"])
        payload = json.dumps(message, sort_keys=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO attempts VALUES (?,?,?)", (event_id, key, payload))
            accepted = event_id not in self.reject
            inserted = db.execute(
                "INSERT INTO processed_event VALUES (?,?,?) ON CONFLICT(event_id) DO NOTHING",
                (event_id, payload, accepted),
            )
            if inserted.rowcount and accepted:
                # Commit the inbox entry and its business effect together.
                db.execute("INSERT INTO notifications VALUES (?)", (payload,))
        decision = self.lookup(message)
        if decision is None:
            raise TimeoutError("No acknowledgement")
        if not decision:
            raise Rejected(event_id)

    def lookup(self, message: dict[str, object]) -> bool | None:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT payload, accepted FROM processed_event WHERE event_id=?",
                (message["event_id"],),
            ).fetchone()
        if row is None:
            return None
        if json.loads(row[0]) != message:
            raise RecoveryConflict("Different payload for the same event")
        return bool(row[1])

    def attempts(self) -> list[tuple[str, str, dict[str, object]]]:
        with closing(sqlite3.connect(self.path)) as db:
            return [
                (event_id, key, json.loads(payload))
                for event_id, key, payload in db.execute(
                    "SELECT event_id, operation_key, payload FROM attempts ORDER BY rowid"
                )
            ]

    def notifications(self) -> list[dict[str, object]]:
        with closing(sqlite3.connect(self.path)) as db:
            return [
                json.loads(row[0])
                for row in db.execute(
                    "SELECT payload FROM notifications ORDER BY rowid"
                )
            ]
