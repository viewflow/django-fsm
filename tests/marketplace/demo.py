"""Run with python -m tests.marketplace.demo. No network or Stripe credentials."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from django_fsm import RecoveryConflict, RecoveryRequired


def configure(path: Path) -> None:
    import django
    from django.conf import settings

    settings.configure(
        INSTALLED_APPS=["tests.marketplace"],
        DEFAULT_AUTO_FIELD="django.db.models.AutoField",
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": str(path / "shop.sqlite3"),
            }
        },
    )
    django.setup()


def initialize(path: Path) -> None:
    from django.db import connection
    from .models import Order, Payout

    with connection.schema_editor() as editor:
        for model in (Order, Payout):
            editor.create_model(model)
    Receiver(path).reset()


class Endpoint:
    """An adapter with receiver-side idempotency and an optional verified lookup."""

    def __init__(self, bank: Receiver, kind: str) -> None:
        self.bank, self.kind = bank, kind

    def lookup(self, key: str, params: Mapping[str, object]) -> str:
        with closing(sqlite3.connect(self.bank.path)) as db:
            row = db.execute(
                "SELECT kind,params,reference FROM effects WHERE key=?", (key,)
            ).fetchone()
        if self.bank.unknown or not row:
            raise RecoveryRequired("No verified evidence")
        if row[0] != self.kind or json.loads(row[1]) != params:
            raise RecoveryConflict("Provider request differs")
        return row[2]

    def __call__(self, key: str, **params: object) -> str:
        seller = params.get("seller")
        reference = "tr_" + key if seller else f"ch_{params['intent']}"
        with closing(sqlite3.connect(self.bank.path)) as db, db:
            db.execute("INSERT INTO calls VALUES (?,?)", (key, seller))
            db.execute(
                "INSERT OR IGNORE INTO effects VALUES (?,?,?,?)",
                (key, self.kind, json.dumps(params), reference),
            )
        if seller and self.bank.crash_at == seller:
            os._exit(17)
        if self.bank.lose_response:
            raise TimeoutError
        return self.lookup(key, params)


class Receiver:
    def __init__(self, path: Path, crash_at: str | None = None) -> None:
        self.path = path / "receiver.sqlite3"
        self.crash_at = crash_at
        self.lose_response = self.unknown = False
        self.capture = Endpoint(self, "capture")
        self.transfer = Endpoint(self, "transfer")

    def reset(self) -> None:
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS calls(key,seller);
                CREATE TABLE IF NOT EXISTS effects(key PRIMARY KEY,kind,params,reference);
                DELETE FROM calls;
                DELETE FROM effects;
            """)

    def calls(self, seller: str | None = None) -> int:
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT count(*) FROM calls WHERE ? IS NULL OR seller=?",
                (seller, seller),
            ).fetchone()[0]

    def effects(self) -> int:
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT count(*) FROM effects").fetchone()[0]


def worker(path: Path) -> None:
    from .models import Order, process_order

    process_order(Order.objects.get(), Receiver(path, crash_at="acct_3"))


def demo(path: Path) -> None:
    from .models import Order, process_order

    shares = {f"acct_{i}": i * 100 for i in range(1, 6)}
    order = Order.objects.create(intent="pi_1", shares=shares)
    stripe = Receiver(path)
    child = subprocess.run([sys.executable, "-m", "tests.marketplace.demo", str(path)])
    assert child.returncode == 17
    order.refresh_from_db()
    process_order(order, stripe)
    print(
        "After restart",
        list(order.payouts.order_by("seller").values_list("seller", "state")),
    )
    order.payouts.get(seller="acct_3").verify(stripe)
    process_order(order, stripe)
    assert (
        order.state == Order.Status.SETTLED and stripe.calls() == stripe.effects() == 6
    )
    print("Settled, 1 capture and 5 transfers")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        path = Path(sys.argv[1])
        configure(path)
        worker(path)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            configure(path)
            initialize(path)
            demo(path)
