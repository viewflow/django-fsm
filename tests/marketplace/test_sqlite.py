"""Run with python -m unittest tests.marketplace.test_sqlite in a Django environment."""

from contextlib import closing
import sqlite3
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.marketplace.demo import configure, Receiver
from tests.marketplace.inbox import Inbox


class Marketplace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from django.conf import settings

        if settings.configured:
            raise unittest.SkipTest("Run the SQLite demo in a fresh Python process")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.path = Path(cls.tmp.name)
        configure(cls.path, aliases=("default", "secondary"))
        from tests.marketplace.demo import initialize

        initialize(cls.path)

    def setUp(self):
        from tests.marketplace.models import Order, OutboxEvent, Payout

        self.Order, self.Payout = Order, Payout
        self.Event = OutboxEvent
        OutboxEvent.objects.all().delete()
        Payout.objects.all().delete()
        Order.objects.all().delete()
        self.bank = Receiver(self.path)
        self.bank.reset()
        self.inbox = Inbox(self.path)
        self.inbox.reset()
        self.shares = {f"acct_{i}": 100 * i for i in range(1, 6)}
        self.order = Order.objects.create(intent="pi_1", shares=self.shares)

    def transfer_key(self, payout):
        with closing(sqlite3.connect(self.bank.path)) as db:
            rows = db.execute(
                "SELECT key FROM calls WHERE seller=?", (payout.seller,)
            ).fetchall()
        self.assertEqual(len(rows), 1)
        return rows[0][0]

    def crash(self, *args):
        result = subprocess.run(
            [sys.executable, "-m", "tests.marketplace.demo", str(self.path), *args],
            cwd=Path(__file__).resolve().parents[2],
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
            timeout=20,
        )
        self.assertEqual(result.returncode, 18 if args else 17)

    def empty_reference(self, endpoint):
        """An adapter bug: the effect happens, the reference is empty."""
        from types import SimpleNamespace

        def call(key, **params):
            endpoint(key, **params)
            return ""

        call.lookup = lambda key, params: ""
        return SimpleNamespace(capture=call, transfer=call)

    def test_empty_charge_reference_keeps_the_capture_open(self):
        broken = self.empty_reference(self.bank.capture)
        with self.assertRaises(ValueError):
            self.order.capture(broken)
        order = self.Order.objects.get(pk=self.order.pk)
        self.assertEqual((order.state, order.charge_id), ("authorized", ""))
        key = order.state_key
        self.assertTrue(key)
        with self.assertRaises(ValueError):
            order.verify(broken)
        order = self.Order.objects.get(pk=self.order.pk)
        self.assertEqual((order.state, order.state_key), ("authorized", key))
        order.verify(self.bank)
        order = self.Order.objects.get(pk=self.order.pk)
        self.assertEqual((order.state, order.charge_id), ("paid", "ch_pi_1"))
        self.assertEqual(self.bank.calls(), 1)

    def test_empty_transfer_reference_keeps_the_payout_open(self):
        self.order.capture(self.bank)
        self.order.prepare_payouts()
        payout = self.order.payouts.order_by("seller").first()
        broken = self.empty_reference(self.bank.transfer)
        with self.assertRaises(ValueError):
            payout.transfer(broken)
        payout = self.order.payouts.get(pk=payout.pk)
        self.assertEqual((payout.state, payout.transfer_id), ("pending", ""))
        key = payout.state_key
        self.assertTrue(key)
        with self.assertRaises(ValueError):
            payout.verify(broken)
        payout = self.order.payouts.get(pk=payout.pk)
        self.assertEqual((payout.state, payout.state_key), ("pending", key))
        payout.verify(self.bank)
        payout = self.order.payouts.get(pk=payout.pk)
        self.assertEqual(
            (payout.state, payout.transfer_id), ("transferred", "tr_" + key)
        )
        self.assertEqual(self.bank.calls(payout.seller), 1)

    def test_reconcile_without_charge_reference_keeps_the_capture_open(self):
        from types import SimpleNamespace

        def lost(key, **params):
            self.bank.capture(key, **params)
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.order.capture(SimpleNamespace(capture=lost))
        for charge_id in ("", "   "):
            with self.subTest(charge_id=charge_id):
                order = self.Order.objects.get(pk=self.order.pk)
                key = order.state_key
                order.charge_id = charge_id
                with self.assertRaises(ValueError):
                    order.capture.reconcile(key)
                order = self.Order.objects.get(pk=self.order.pk)
                self.assertEqual((order.state, order.state_key), ("authorized", key))

    def test_reconcile_without_transfer_reference_keeps_the_payout_open(self):
        from types import SimpleNamespace

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        payout = self.order.payouts.order_by("seller").first()

        def lost(key, **params):
            self.bank.transfer(key, **params)
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            payout.transfer(SimpleNamespace(transfer=lost))
        payout = self.order.payouts.get(pk=payout.pk)
        key = payout.state_key
        with self.assertRaises(ValueError):
            payout.transfer.reconcile(key)
        payout = self.order.payouts.get(pk=payout.pk)
        self.assertEqual((payout.state, payout.state_key), ("pending", key))

    def test_order_taken_by_another_worker_does_not_stop_the_payouts(self):
        from tests.marketplace.models import process_order

        stale = self.Order.objects.get(pk=self.order.pk)
        self.order.capture(self.bank)
        self.order.prepare_payouts()
        process_order(stale, self.bank)
        self.assertEqual(stale.state, "settled")
        self.assertEqual(self.bank.calls(), 6)  # one capture, five transfers

    def test_capture_does_not_overwrite_a_foreign_charge_reference(self):
        from types import SimpleNamespace

        from django_fsm import ConcurrentTransition

        def capture(key, **params):
            self.Order.objects.filter(pk=self.order.pk).update(charge_id="ch_other")
            return self.bank.capture(key, **params)

        with self.assertRaises(ConcurrentTransition):
            self.order.capture(SimpleNamespace(capture=capture))
        order = self.Order.objects.get(pk=self.order.pk)
        self.assertEqual((order.state, order.charge_id), ("authorized", "ch_other"))
        self.assertTrue(order.state_key)

    def test_allocation_key_order_does_not_matter(self):
        order = self.Order.objects.get(pk=self.order.pk)
        order.shares = dict(reversed(list(order.shares.items())))
        order.capture(self.bank)
        order.prepare_payouts()
        self.assertEqual(self.Order.objects.get(pk=order.pk).state, "settling")

    def test_payout_taken_by_another_worker_does_not_stop_the_others(self):
        from types import SimpleNamespace

        from tests.marketplace.models import process_order

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        bank = self.bank

        def transfer(key, **params):
            if params["seller"] == "acct_1":
                # Another worker pays acct_2 while this one holds a stale copy.
                other = self.Payout.objects.get(order=self.order, seller="acct_2")
                other.transfer(bank)
            return bank.transfer(key, **params)

        process_order(self.order, SimpleNamespace(capture=None, transfer=transfer))
        self.assertEqual(self.order.state, "settled")
        self.assertEqual(self.bank.calls("acct_2"), 1)
        self.assertEqual(self.bank.calls(), 6)  # one capture, five transfers

    def test_failed_transfer_does_not_stop_the_others(self):
        from types import SimpleNamespace

        from tests.marketplace.models import process_order

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        bank = self.bank

        def transfer(key, **params):
            if params["seller"] == "acct_2":
                raise TimeoutError
            return bank.transfer(key, **params)

        with (
            self.assertRaises(TimeoutError),
            self.assertLogs("tests.marketplace.models", "ERROR"),
        ):
            process_order(self.order, SimpleNamespace(capture=None, transfer=transfer))
        states = dict(self.order.payouts.values_list("seller", "state"))
        self.assertEqual(
            states,
            {
                "acct_1": "transferred",
                "acct_2": "pending",
                "acct_3": "transferred",
                "acct_4": "transferred",
                "acct_5": "transferred",
            },
        )
        self.assertTrue(self.order.payouts.get(seller="acct_2").state_key)

    def test_order_and_payout_restore_their_own_status(self):
        self.order.capture(self.bank)
        self.order.prepare_payouts()
        self.order.refresh_from_db()
        payout = self.order.payouts.first()
        self.assertIs(self.order.state, self.Order.Status.SETTLING)
        self.assertIs(payout.state, self.Payout.Status.PENDING)
        self.assertEqual((self.order.state, payout.state), ("settling", "pending"))

    def test_reconcile_after_crash(self):
        from tests.marketplace.models import process_order

        self.crash()
        p = self.order.payouts.get(seller="acct_3")
        self.assertTrue(p.state_key)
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
        from tests.marketplace.models import process_order

        self.crash()
        self.order.refresh_from_db()
        p = self.order.payouts.get(seller="acct_3")
        p.transfer.retry(p.state_key, self.bank)
        process_order(self.order, self.bank)
        self.assertEqual(self.order.state, "settled")
        self.assertEqual(self.bank.calls("acct_3"), 2)
        self.assertEqual(self.bank.calls("acct_1"), 1)
        self.assertEqual(self.bank.effects(), 6)
        self.assertEqual(self.bank.calls(), 7)

    def test_stale_and_drift(self):
        from django_fsm import (
            ConcurrentTransition,
            TransitionConditionsUnmet,
            RecoveryRequired,
        )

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
        with self.assertRaises(TransitionConditionsUnmet):
            p.transfer.retry(p.state_key, self.bank)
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
        from django_fsm import TransitionConditionsUnmet

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        p = self.order.payouts.get(seller="acct_1")
        self.Payout.objects.filter(pk=p.pk).update(amount=999)
        p.refresh_from_db()
        with self.assertRaises(TransitionConditionsUnmet):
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
        self.assertEqual(p.transfer_id, "tr_" + self.transfer_key(p))
        self.assertEqual(self.bank.calls(p.seller), 1)

    def test_stale_order_never_sends_transfer_without_charge(self):
        """Fourth external review of #313 (dddd782).

        A worker loads the order while another worker holds the capture claim.
        The other worker captures and creates the payouts. The related manager
        hands the new payouts the stale cached order with charge_id=''.
        """
        from types import SimpleNamespace

        from tests.marketplace.models import process_order

        bank, stale, sent = self.bank, [], []

        def capture(key, **params):
            stale.append(self.Order.objects.get(pk=self.order.pk))
            return bank.capture(key, **params)

        def transfer(key, **params):
            sent.append(params["charge_id"])
            return bank.transfer(key, **params)

        self.order.capture(SimpleNamespace(capture=capture))
        self.order.prepare_payouts()
        self.assertEqual(stale[0].charge_id, "")
        try:
            process_order(stale[0], SimpleNamespace(capture=None, transfer=transfer))
        except Exception:
            pass  # refusing the stale worker is fine, sending is not
        self.assertNotIn("", sent)

    def test_prepare_rejects_replaced_charge(self):
        from django_fsm import ConcurrentTransition

        self.order.capture(self.bank)
        original = self.order.charge_id
        self.order.charge_id = "unrelated"
        with self.assertRaises(ConcurrentTransition):
            self.order.prepare_payouts()
        self.order.refresh_from_db()
        self.assertEqual(self.order.charge_id, original)
        self.assertEqual(self.order.state, "paid")
        self.assertFalse(self.order.payouts.exists())

    def test_complete_rejects_replaced_charge(self):
        from django_fsm import ConcurrentTransition

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        for payout in self.order.payouts.all():
            payout.transfer(self.bank)
        self.order.charge_id = "unrelated"
        with self.assertRaises(ConcurrentTransition):
            self.order.complete()
        self.order.refresh_from_db()
        self.assertEqual(self.order.charge_id, "ch_pi_1")
        self.assertEqual(self.order.state, "settling")

    def test_verify_requires_active_transfer_before_lookup(self):
        from unittest.mock import Mock
        from django_fsm import RecoveryConflict

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        p = self.order.payouts.first()
        stripe = Mock()
        with self.assertRaises(RecoveryConflict):
            p.verify(stripe)
        stripe.transfer.lookup.assert_not_called()
        p.state_key, p.state_transition = "wrong", "other"
        with self.assertRaises(RecoveryConflict):
            p.verify(stripe)
        stripe.transfer.lookup.assert_not_called()
        p.refresh_from_db()
        p.transfer(self.bank)
        saved = p.transfer_id
        with self.assertRaises(RecoveryConflict):
            p.verify(stripe)
        stripe.transfer.lookup.assert_not_called()
        self.assertEqual(p.transfer_id, saved)

    def test_repeated_reconciliation_leaves_local_edits_unsaved(self):
        from django_fsm import RecoveryConflict

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        p = self.order.payouts.first()
        p.transfer(self.bank)
        saved = p.transfer_id
        p.transfer_id = "local"

        key = self.transfer_key(p)
        with self.assertRaises(RecoveryConflict):
            p.transfer.reconcile(key)
        self.assertEqual(p.transfer_id, "local")
        p.refresh_from_db()
        self.assertEqual(p.transfer_id, saved)

    def test_verify_capture_after_lost_response(self):
        from django_fsm import RecoveryConflict

        self.bank.lose_response = True
        with self.assertRaises(TimeoutError):
            self.order.capture(self.bank)
        self.order.refresh_from_db()
        self.order.verify(self.bank)
        self.order.refresh_from_db()
        self.assertEqual((self.order.state, self.order.charge_id), ("paid", "ch_pi_1"))
        self.assertEqual(self.bank.calls(), 1)
        with self.assertRaises(RecoveryConflict):
            self.order.verify(self.bank)

    def test_verify_checks_allocation_before_lookup(self):
        from unittest.mock import Mock
        from django_fsm import RecoveryConflict

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        p = self.order.payouts.first()
        self.bank.lose_response = True
        with self.assertRaises(TimeoutError):
            p.transfer(self.bank)
        p.amount += 1
        stripe = Mock()
        with self.assertRaises(RecoveryConflict):
            p.verify(stripe)
        stripe.transfer.lookup.assert_not_called()

    def test_claim_checks_parent_charge_even_outside_worker(self):
        from django_fsm import ConcurrentTransition, TransitionConditionsUnmet

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        payout = self.order.payouts.first()
        self.Order.objects.filter(pk=self.order.pk).update(charge_id="replaced")
        with self.assertRaises(ConcurrentTransition):
            payout.transfer(self.bank)
        self.Order.objects.filter(pk=self.order.pk).update(charge_id="")
        payout = self.Payout.objects.get(pk=payout.pk)
        with self.assertRaises(TransitionConditionsUnmet):
            payout.transfer(self.bank)
        payout.refresh_from_db()
        self.assertIsNone(payout.state_key)
        self.assertEqual(self.bank.calls(), 1)

    def test_worker_refreshes_parent_before_payout_scan(self):
        from tests.marketplace.models import process_order

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        self.order.charge_id = "stale"
        process_order(self.order, self.bank)
        self.assertEqual(self.order.state, "settled")
        for payout in self.order.payouts.all():
            reference = self.bank.transfer.lookup(
                self.transfer_key(payout),
                dict(seller=payout.seller, amount=payout.amount, charge_id="ch_pi_1"),
            )
            self.assertEqual(reference, payout.transfer_id)

    def test_payout_claim_compares_and_sets_on_its_own_row(self):
        """Fifth external review of #313 (6385dc0).

        A filter across the order relation makes Django rewrite the update as
        WHERE id IN (SELECT ...). PostgreSQL then evaluates version and key in
        the subquery snapshot and doesn't recheck them after waiting for the
        row lock, so two workers can both claim one payout and send two
        transfers with different keys. MySQL preselects the ids instead.
        SQLite serializes writers, so check the SQL shape here.
        """
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        payout = self.order.payouts.order_by("seller").first()

        class Stop(Exception):
            pass

        def transfer(key, **params):
            raise Stop

        with CaptureQueriesContext(connection) as queries:
            with self.assertRaises(Stop):
                payout.transfer(
                    type("Stripe", (), {"transfer": staticmethod(transfer)})
                )
        claims = [
            q["sql"]
            for q in queries.captured_queries
            if q["sql"].startswith('UPDATE "marketplace_payout"')
        ]
        self.assertEqual(len(claims), 1)
        self.assertNotIn("IN (SELECT", claims[0])
        self.assertIn('"marketplace_payout"."state_version" = 0', claims[0])

    def test_guard_cannot_join_the_update_through_outer_ref(self):
        from unittest.mock import patch
        from django.db import models

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        payout = self.order.payouts.first()

        def unsafe(row):
            return models.Exists(
                self.Order.objects.filter(charge_id=models.OuterRef("order__charge_id"))
            )

        (rule,) = self.Payout.transfer.get_transitions()
        for guard in (unsafe, lambda row: ~unsafe(row)):
            with patch.object(rule, "guards", (guard,)):
                with self.assertRaisesRegex(ValueError, "join"):
                    payout.transfer(self.bank)
        self.assertEqual(self.bank.calls(), 1)
        self.assertIsNone(payout.state_key)

    def test_retry_with_empty_receipt_leaves_claim_active(self):
        self.bank.lose_response = True
        with self.assertRaises(TimeoutError):
            self.order.capture(self.bank)
        self.bank.lose_response = False
        key = self.order.state_key
        with self.assertRaises(ValueError):
            self.order.capture.retry(key, self.empty_reference(self.bank.capture))
        self.order.refresh_from_db()
        self.assertEqual((self.order.state_key, self.order.charge_id), (key, ""))
        self.assertEqual(self.bank.effects(), 1)

    def test_cached_allocation_cannot_authorize_a_changed_payout(self):
        from django_fsm import ConcurrentTransition

        self.order.capture(self.bank)
        self.order.prepare_payouts()
        payout = self.order.payouts.get(seller="acct_1")
        self.assertIs(payout.order, self.order)
        self.Order.objects.update(shares={**self.order.shares, "acct_1": 999})
        with self.assertRaises(ConcurrentTransition):
            payout.transfer(self.bank)
        self.assertEqual(self.bank.calls("acct_1"), 0)
        self.assertIsNone(payout.state_key)

    def test_admission_checks_run_before_claiming(self):
        from django_fsm import TransitionConditionsUnmet

        for shares, charge_id in (
            ({}, ""),
            ({"acct": -5}, ""),
            (self.shares, "charged"),
        ):
            with self.subTest(shares=shares, charge_id=charge_id):
                self.order.shares, self.order.charge_id = shares, charge_id
                self.assertFalse(self.order.capture.can_proceed())
                with self.assertRaises(TransitionConditionsUnmet):
                    self.order.capture(self.bank)
                self.assertIsNone(self.order.state_key)
        self.assertEqual(self.bank.calls(), 0)
        self.order.refresh_from_db()
        self.order.capture(self.bank)
        self.order.prepare_payouts()
        payout = self.order.payouts.first()
        payout.transfer_id = "sent"
        self.assertFalse(payout.transfer.can_proceed())
        with self.assertRaises(TransitionConditionsUnmet):
            payout.transfer(self.bank)
        self.assertIsNone(payout.state_key)
        self.assertEqual(self.bank.calls(), 1)

    def test_order_and_relay_crashes_preserve_message_and_order(self):
        from tests.marketplace.models import process_order
        from tests.marketplace.relay import relay

        self.crash()  # OrderPaid committed. The worker died during payouts.
        paid = self.Event.objects.get()
        snapshot = {
            "event_id": str(paid.event_id),
            "order_id": self.order.pk,
            "version": 2,
            "type": "OrderPaid",
            "charge_id": "ch_pi_1",
            "schema_version": 1,
        }
        self.assertEqual(paid.message(), snapshot)
        self.assertEqual(self.inbox.notifications(), [])
        self.order.refresh_from_db()
        self.order.payouts.get(seller="acct_3").verify(self.bank)
        process_order(self.order, self.bank)
        settled = self.Event.objects.get(kind="OrderSettled")
        self.assertEqual(settled.version, self.order.state_version)
        self.assertEqual(settled.version, 4)
        # The receiver must see the original reference even after a later edit.
        self.Order.objects.filter(pk=self.order.pk).update(charge_id="changed")

        self.crash("relay")
        paid.refresh_from_db()
        self.assertTrue(paid.state_key)
        relay(self.inbox)
        self.assertEqual(self.inbox.notifications(), [snapshot])
        self.assertFalse(self.Event.objects.get(pk=settled.pk).state_key)
        relay(self.inbox, restart=True)
        self.assertEqual(self.inbox.notifications(), [snapshot, settled.message()])
        self.assertEqual(self.Event.objects.filter(state="delivered").count(), 2)
        attempts = self.inbox.attempts()
        self.assertEqual(len(attempts), 3)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(attempts[0], (str(paid.event_id), paid.state_key, snapshot))

    def test_decline_requires_a_verified_negative_outcome(self):
        from django_fsm import RecoveryRequired

        self.bank.decline = self.bank.lose_response = True
        with self.assertRaises(TimeoutError):
            self.order.capture(self.bank)
        self.bank.unknown = True
        with self.assertRaises(RecoveryRequired):
            self.order.verify(self.bank)
        self.assertFalse(self.Event.objects.exists())
        self.bank.unknown = False
        self.order.verify(self.bank)
        failed = self.Event.objects.get()
        self.assertEqual((self.order.state, self.bank.effects()), ("failed", 0))
        self.assertEqual(
            (failed.kind, failed.version, failed.charge_id), ("OrderFailed", 2, "")
        )

    def test_permanent_rejection_releases_next_event(self):
        from tests.marketplace.models import process_order
        from tests.marketplace.relay import relay

        process_order(self.order, self.bank)
        paid, settled = self.Event.objects.order_by("version")
        self.inbox.reject.add(str(paid.event_id))
        relay(self.inbox)
        paid.refresh_from_db()
        self.assertEqual((paid.state, paid.state_key), ("rejected", None))
        self.assertEqual(self.inbox.notifications(), [])
        relay(self.inbox)
        self.assertEqual(self.inbox.notifications(), [settled.message()])

    def test_retention_does_not_require_the_previous_event(self):
        from tests.marketplace.models import process_order
        from tests.marketplace.relay import relay

        process_order(self.order, self.bank)
        paid, settled = self.Event.objects.order_by("version")
        relay(self.inbox)
        paid.refresh_from_db()
        self.assertEqual(paid.state, "delivered")
        paid.delete()
        relay(self.inbox)
        self.assertEqual(self.inbox.notifications()[-1], settled.message())

    def test_inbox_rolls_back_receipt_if_effect_fails(self):
        from django_fsm import RecoveryRequired

        self.order.capture(self.bank)
        paid = self.Event.objects.get()
        with closing(sqlite3.connect(self.inbox.path)) as db:
            db.execute("""CREATE TRIGGER fail BEFORE INSERT ON notifications
                       BEGIN SELECT RAISE(ABORT, 'failed effect'); END""")
            try:
                with self.assertRaisesRegex(sqlite3.IntegrityError, "failed effect"):
                    paid.deliver(self.inbox)
            finally:
                db.execute("DROP TRIGGER fail")
        with self.assertRaises(RecoveryRequired):
            paid.verify(self.inbox)
        self.assertEqual(self.inbox.notifications(), [])
        paid.deliver.retry(paid.state_key, self.inbox)
        self.assertEqual(self.inbox.notifications(), [paid.message()])

    def test_message_cannot_be_edited_or_sent_with_an_unsaved_change(self):
        from django_fsm import ConcurrentTransition, RecoveryConflict

        self.order.capture(self.bank)
        paid = self.Event.objects.get()
        message = paid.message()
        paid.charge_id = "different"
        with self.assertRaisesRegex(ValueError, "immutable"):
            paid.save()
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.Event.objects.filter(pk=paid.pk).update(charge_id="changed")
        with self.assertRaises(ConcurrentTransition):
            paid.deliver(self.inbox)
        self.assertIsNone(paid.state_key)
        self.assertFalse(self.inbox.notifications())
        self.inbox.send("first", message)
        self.inbox.send("different-key", message)
        with self.assertRaises(RecoveryConflict):
            self.inbox.send("another-key", paid.message())
        self.assertEqual(self.inbox.notifications(), [message])

    def test_order_and_event_use_the_same_write_database(self):
        from django.test import override_settings
        from tests.marketplace.relay import relay

        class Router:
            def db_for_read(self, model, **hints):
                return "default"

            def db_for_write(self, model, **hints):
                return "secondary" if hints.get("instance") else "default"

        with override_settings(DATABASE_ROUTERS=[Router()]):
            other = self.Order.objects.using("secondary").create(
                intent="other", shares=self.shares
            )
            other.capture(self.bank)
            self.assertFalse(self.Event.objects.exists())
            event = self.Event.objects.using("secondary").get()
            self.assertEqual(
                (event.order_id, event.version), (other.pk, other.state_version)
            )
            relay(self.inbox, using="secondary")
            self.assertEqual(self.inbox.notifications(), [event.message()])
