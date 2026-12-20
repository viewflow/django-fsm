"""Exercise competing payout claims at PostgreSQL READ COMMITTED."""

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import skipUnless

from django import conf
from django.db import connection, transaction
from django.test import TransactionTestCase

from django_fsm import ConcurrentTransition


@skipUnless(
    conf.settings.configured and connection.vendor == "postgresql",
    "Run with the Django test runner and tests.marketplace.postgres_settings",
)
class ConcurrentPayoutTests(TransactionTestCase):
    def test_one_transfer_when_both_claims_wait_for_the_same_row(self):
        from tests.marketplace.models import Order, Payout

        sent = Queue()
        sessions = Queue()

        def transfer(key, **params):
            sent.put((key, params["charge_id"]))
            return "tr_" + key

        stripe = SimpleNamespace(capture=lambda *a, **kw: "ch_1", transfer=transfer)
        order = Order.objects.create(intent="pi_1", shares={"seller": 100})
        order.capture(stripe)
        order.prepare_payouts()
        pk = order.payouts.get().pk

        def worker():
            try:
                payout = Payout.objects.get(pk=pk)
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    sessions.put(cursor.fetchone()[0])
                payout.transfer(stripe)
                return "sent"
            except ConcurrentTransition:
                return "conflict"
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                Payout.objects.select_for_update().get(pk=pk)
                jobs = [pool.submit(worker) for _ in range(2)]
                pids = [sessions.get(timeout=10) for _ in jobs]
                # Both UPDATE statements must have taken their snapshots
                # before we release the row. Do not rely on thread timing.
                deadline = monotonic() + 10
                while True:
                    cursor.execute(
                        "SELECT cardinality(pg_blocking_pids(%s)), "
                        "cardinality(pg_blocking_pids(%s))",
                        pids,
                    )
                    if all(cursor.fetchone()):
                        break
                    if monotonic() > deadline:
                        self.fail("Both payout updates did not reach the row lock")
                    sleep(0.01)
            results = [job.result() for job in jobs]

        self.assertEqual(sent.qsize(), 1, results)
        self.assertCountEqual(results, ["sent", "conflict"])
        payout = Payout.objects.get(pk=pk)
        self.assertEqual(payout.state, "transferred")
        key, charge_id = sent.get_nowait()
        self.assertEqual(charge_id, "ch_1")
        self.assertEqual(payout.transfer_id, "tr_" + key)
        self.assertIsNone(payout.state_key)
        self.assertIsNone(payout.state_transition)
