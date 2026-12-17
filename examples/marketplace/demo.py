"""Run with python -m examples.marketplace.demo. No network or Stripe credentials."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from django_fsm import RecoveryConflict, RecoveryRequired


def configure(path):
    import django
    from django.conf import settings

    settings.configure(
        INSTALLED_APPS=["examples.marketplace"],
        DEFAULT_AUTO_FIELD="django.db.models.AutoField",
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": str(path / "shop.sqlite3"),
            }
        },
    )
    django.setup()


def initialize(path):
    from django.db import connection
    from .models import Order, Payout, Batch

    with connection.schema_editor() as editor:
        for model in (Order, Payout, Batch):
            editor.create_model(model)
    Receiver(path).reset()


class Endpoint:
    """An adapter with receiver-side idempotency and an optional verified lookup."""

    def __init__(self, bank, kind):
        self.bank, self.kind = bank, kind

    def lookup(self, key, params):
        with closing(sqlite3.connect(self.bank.path)) as db:
            row = db.execute(
                "SELECT kind,params,reference FROM effects WHERE key=?", (key,)
            ).fetchone()
        if self.bank.unknown or not row:
            raise RecoveryRequired("No verified evidence")
        if row[0] != self.kind or json.loads(row[1]) != params:
            raise RecoveryConflict("Provider request differs")
        return row[2]

    def __call__(self, key, **params):
        seller = params.get("seller")
        reference = "tr_" + key if seller else "ch_" + params["intent"]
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
    def __init__(self, path, crash_at=None):
        self.path = path / "receiver.sqlite3"
        self.crash_at = crash_at
        self.lose_response = self.unknown = False
        self.capture = Endpoint(self, "capture")
        self.transfer = Endpoint(self, "transfer")

    def reset(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS calls(key,seller);
                CREATE TABLE IF NOT EXISTS effects(key PRIMARY KEY,kind,params,reference);
                DELETE FROM calls;
                DELETE FROM effects;
            """)

    def calls(self, seller=None):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT count(*) FROM calls WHERE ? IS NULL OR seller=?",
                (seller, seller),
            ).fetchone()[0]

    def effects(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT count(*) FROM effects").fetchone()[0]


def worker(path, mode):
    from .models import Order, Batch, process_order

    stripe = Receiver(path, crash_at="acct_3")
    if mode == "rows":
        process_order(Order.objects.get(), stripe)
    else:
        Batch.objects.get().settle(stripe)


def demo(path):
    from .models import Order, Batch, process_order

    shares = {f"acct_{i}": i * 100 for i in range(1, 6)}
    order = Order.objects.create(intent="pi_1", shares=shares)
    batch = Batch.objects.create(shares=shares, charge_id="ch_pi_1")
    stripe = Receiver(path)
    for mode in ("rows", "batch"):
        stripe.reset()
        child = subprocess.run(
            [sys.executable, "-m", "examples.marketplace.demo", str(path), mode]
        )
        assert child.returncode == 17
        if mode == "rows":
            order.refresh_from_db()
            process_order(order, stripe)
            print(
                "After restart",
                list(order.payouts.order_by("seller").values_list("seller", "state")),
            )
            order.payouts.get(seller="acct_3").transfer(stripe, recover=True)
            process_order(order, stripe)
            assert order.state == "settled" and stripe.effects() == 6
        else:
            batch.refresh_from_db()
            record = batch.read()
            pending = record.journal["steps"][-1]
            seller = pending["name"]
            print(
                "Batch waiting for",
                seller,
                "after",
                len(record.journal["steps"]) - 1,
                "confirmed transfers",
            )
            evidence = stripe.transfer.lookup(
                pending["key"],
                dict(
                    seller=seller,
                    amount=batch.shares[seller],
                    charge_id=batch.charge_id,
                ),
            )
            batch.settle.reconcile(record.key, seller, evidence)
            batch.settle.retry(record.key, stripe)
            assert batch.state == "settled" and stripe.effects() == 5
        print(mode, "settled, third seller calls", stripe.calls("acct_3"))


if __name__ == "__main__":
    if len(sys.argv) > 1:
        path = Path(sys.argv[1])
        configure(path)
        worker(path, sys.argv[2])
    else:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            configure(path)
            initialize(path)
            demo(path)
