"""Integration tests for the example's conditional SQLite writes."""

from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from django_fsm import StateData
from tests.durable.durable_payment import Payment


class PaymentDatabase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "app.db"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute(
            "CREATE TABLE payments(id PRIMARY KEY, record, version, state, active_key, amount, receipt)"
        )
        self.insert_payment(1)

    def insert_payment(self, pk):
        with self.db:
            self.db.execute(
                "INSERT INTO payments VALUES (?,?,0,'new',NULL,NULL,NULL)",
                (
                    pk,
                    json.dumps(asdict(StateData("new"))),
                ),
            )

    def load(self, pk=1):
        return Payment(
            self.db,
            *self.db.execute(
                "SELECT id, record, amount, receipt FROM payments WHERE id=?", (pk,)
            ).fetchone(),
        )
