"""Run with python -m unittest tests.test_marketplace in a Django environment."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from examples.marketplace.demo import configure, Receiver


class Marketplace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.path = Path(cls.tmp.name)
        configure(cls.path)
        from examples.marketplace.demo import initialize

        initialize(cls.path)

    def setUp(self):
        from examples.marketplace.models import Order, Payout, Batch

        self.Order, self.Payout, self.Batch = Order, Payout, Batch
        Payout.objects.all().delete()
        Order.objects.all().delete()
        Batch.objects.all().delete()
        self.bank = Receiver(self.path)
        self.bank.reset()
        self.shares = {f"acct_{i}": 100 * i for i in range(1, 6)}
        self.order = Order.objects.create(intent="pi_1", shares=self.shares)

    def crash(self, mode):
        result = subprocess.run(
            [sys.executable, "-m", "examples.marketplace.demo", str(self.path), mode],
            cwd=Path(__file__).resolve().parents[1],
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
            timeout=20,
        )
        self.assertEqual(result.returncode, 17)

    def test_reconcile_after_crash(self):
        from examples.marketplace.models import process_order

        self.crash("rows")
        p = self.order.payouts.get(seller="acct_3")
        self.assertTrue(p.started_at)
        self.assertEqual(self.order.payouts.filter(state="transferred").count(), 2)
        self.order.refresh_from_db()
        self.assertEqual(self.order.state, "settling")
        self.assertFalse(self.order.complete.can_proceed())
        process_order(self.order, self.bank)
        self.assertEqual(self.bank.calls("acct_3"), 1)
        self.assertEqual(self.order.state, "settling")
        self.assertEqual(self.order.payouts.filter(state="transferred").count(), 4)
        p.transfer(self.bank, recover=True)
        process_order(self.order, self.bank)
        self.order.refresh_from_db()
        self.assertEqual(self.order.state, "settled")
        self.assertEqual(self.bank.calls(), 6)
        self.assertEqual(self.bank.effects(), 6)
        self.assertEqual(self.order.payouts.count(), 5)

    def test_retry_both(self):
        from examples.marketplace.models import process_order

        for mode in ("rows", "batch"):
            with self.subTest(mode=mode):
                self.bank.reset()
                if mode == "batch":
                    batch = self.Batch.objects.create(
                        shares=self.shares, charge_id="ch_pi_1"
                    )
                self.crash(mode)
                if mode == "rows":
                    self.order.refresh_from_db()
                    p = self.order.payouts.get(seller="acct_3")
                    p.transfer(self.bank, retry=True)
                    process_order(self.order, self.bank)
                    self.assertEqual(self.order.state, "settled")
                else:
                    batch.refresh_from_db()
                    batch.settle.retry(batch.read().key, self.bank)
                    self.assertEqual(batch.state, "settled")
                self.assertEqual(self.bank.calls("acct_3"), 2)
                self.assertEqual(self.bank.calls("acct_1"), 1)
                self.assertEqual(self.bank.effects(), 6 if mode == "rows" else 5)
                self.assertEqual(self.bank.calls(), self.bank.effects() + 1)

    def test_stale_and_drift(self):
        from django_fsm import ConcurrentTransition, RecoveryConflict, RecoveryRequired

        stale = self.Order.objects.get(pk=self.order.pk)
        self.order.capture(self.bank)
        with self.assertRaises(ConcurrentTransition):
            stale.capture(self.bank)
        self.assertEqual(self.bank.calls(), 1)
        self.order.prepare_payouts()
        p = self.order.payouts.first()
        self.bank.lose_response = True
        with self.assertRaises(TimeoutError):
            p.transfer(self.bank)
        p.refresh_from_db()
        with self.assertRaises(RecoveryRequired):
            p.transfer(self.bank)
        self.bank.unknown = True
        with self.assertRaises(RecoveryRequired):
            p.transfer(self.bank, recover=True)
        self.Payout.objects.filter(pk=p.pk).update(amount=99)
        p.refresh_from_db()
        with self.assertRaises(RecoveryConflict):
            p.transfer(self.bank, retry=True)
        self.assertEqual(self.bank.calls(), 2)

    def test_atomic_prepare(self):
        from django.db import connection, IntegrityError

        self.order.capture(self.bank)
        with connection.cursor() as cursor:
            cursor.execute(
                """CREATE TRIGGER reject_rows BEFORE INSERT ON marketplace_payout
            WHEN NEW.seller='acct_3' BEGIN SELECT RAISE(ABORT,'test'); END"""
            )
            try:
                with self.assertRaises(IntegrityError):
                    self.order.prepare_payouts()
            finally:
                cursor.execute("DROP TRIGGER reject_rows")
        self.order.refresh_from_db()
        self.assertEqual(self.order.state, "paid")
        self.assertFalse(self.order.payouts.exists())
        self.order.prepare_payouts()
        self.assertEqual(self.order.payouts.count(), 5)

    def test_seller_amount_frozen_before_first_transfer(self):
        from django_fsm import RecoveryConflict

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        p = self.order.payouts.get(seller="acct_1")
        self.Payout.objects.filter(pk=p.pk).update(amount=999)
        p.refresh_from_db()
        with self.assertRaises(RecoveryConflict):
            p.transfer(self.bank)
        self.assertEqual(self.bank.calls(), 1)

    def test_stale_response_cannot_overwrite_verified_transfer(self):
        from django_fsm import ConcurrentTransition

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        p = self.order.payouts.first()
        bank = self.bank

        class Competing:
            def transfer(inner, key, **params):
                bank.transfer(key, **params)
                fresh = self.Payout.objects.get(pk=p.pk)
                fresh.transfer(bank, recover=True)
                return "stale"

        with self.assertRaises(ConcurrentTransition):
            p.transfer(Competing())
        p.refresh_from_db()
        self.assertEqual(p.transfer_id, "tr_" + str(p.key))
        self.assertEqual(self.bank.calls(p.seller), 1)
