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
        from examples.marketplace.models import Order, Payout

        self.Order, self.Payout = Order, Payout
        Payout.objects.all().delete()
        Order.objects.all().delete()
        self.bank = Receiver(self.path)
        self.bank.reset()
        self.shares = {f"acct_{i}": 100 * i for i in range(1, 6)}
        self.order = Order.objects.create(intent="pi_1", shares=self.shares)

    def crash(self):
        result = subprocess.run(
            [sys.executable, "-m", "examples.marketplace.demo", str(self.path)],
            cwd=Path(__file__).resolve().parents[1],
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
            timeout=20,
        )
        self.assertEqual(result.returncode, 17)

    def test_reconcile_after_crash(self):
        from examples.marketplace.models import process_order

        self.crash()
        p = self.order.payouts.get(seller="acct_3")
        self.assertTrue(p.read().key)
        self.assertEqual(self.order.payouts.filter(state="transferred").count(), 2)
        self.order.refresh_from_db()
        self.assertEqual(self.order.state, "settling")
        self.assertFalse(self.order.complete.can_proceed())
        process_order(self.order, self.bank)
        self.assertEqual(self.bank.calls("acct_3"), 1)
        self.assertEqual(self.order.state, "settling")
        self.assertEqual(self.order.payouts.filter(state="transferred").count(), 4)
        p.verify(self.bank)
        process_order(self.order, self.bank)
        self.order.refresh_from_db()
        self.assertEqual(self.order.state, "settled")
        self.assertEqual(self.bank.calls(), 6)
        self.assertEqual(self.bank.effects(), 6)
        self.assertEqual(self.order.payouts.count(), 5)

    def test_authorized_retry(self):
        from examples.marketplace.models import process_order

        self.crash()
        self.order.refresh_from_db()
        p = self.order.payouts.get(seller="acct_3")
        p.transfer.retry(p.read().key, self.bank)
        process_order(self.order, self.bank)
        self.assertEqual(self.order.state, "settled")
        self.assertEqual(self.bank.calls("acct_3"), 2)
        self.assertEqual(self.bank.calls("acct_1"), 1)
        self.assertEqual(self.bank.effects(), 6)
        self.assertEqual(self.bank.calls(), 7)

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
            p.verify(self.bank)
        self.Payout.objects.filter(pk=p.pk).update(amount=99)
        p.refresh_from_db()
        with self.assertRaises(RecoveryConflict):
            p.transfer.retry(p.read().key, self.bank)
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
                fresh.verify(bank)
                return "stale"

        with self.assertRaises(ConcurrentTransition):
            p.transfer(Competing())
        p.refresh_from_db()
        self.assertEqual(p.transfer_id, "tr_" + p.read().completed_key)
        self.assertEqual(self.bank.calls(p.seller), 1)
