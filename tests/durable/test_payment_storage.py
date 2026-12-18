"""Integration tests for the example's conditional SQLite writes."""

from contextlib import closing
from dataclasses import asdict
import json
import sqlite3

from django_fsm import RecoveryConflict, RecoveryRequired, StateData
from tests.durable.payment_recovery import discover, load, recover
from tests.durable.durable_payment import (
    Conflict,
    PaymentStatus,
    ProviderError,
    worker,
)

from .database import PaymentDatabase


class SQLiteTests(PaymentDatabase):
    def test_payment_status_survives_reload(self):
        payment = self.load()
        self.assertIs(payment.state, PaymentStatus.NEW)
        payment.request(1250)
        self.assertIs(payment.state, PaymentStatus.PENDING)
        self.assertIs(self.load().state, PaymentStatus.PENDING)
        state, record = self.db.execute("SELECT state, record FROM payments").fetchone()
        self.assertEqual((state, json.loads(record)["value"]), ("pending", "pending"))

    def test_missing_receipt_keeps_the_charge_open(self):
        self.load().request(1250)
        with self.assertRaises(ProviderError):
            self.load().charge(lambda key, amount: None)
        key = self.load().record.key
        self.assertTrue(key)
        with self.assertRaises(ProviderError):
            self.load().charge.retry(key, lambda key, amount: "")
        p = self.load()
        self.assertEqual((p.state, p.record.key, p.receipt), ("pending", key, None))
        p.charge.retry(key, lambda key, amount: "r1")
        self.assertEqual((self.load().state, self.load().receipt), ("paid", "r1"))

    def test_paid_row_without_receipt_still_freezes_it(self):
        from tests.durable.payment_flow import Payment as FlowPayment

        paid = StateData("paid", 3)
        with self.db:
            self.db.execute(
                "UPDATE payments SET record=?, version=3, state='paid', amount=1250",
                (json.dumps(asdict(paid)),),
            )
        row = self.db.execute(
            "SELECT id, record, amount, receipt FROM payments"
        ).fetchone()
        payment = FlowPayment(self.db, *row)
        payment.receipt = "forged"
        delivered = []
        with self.assertRaises(Conflict):
            payment.notify(lambda key, receipt: delivered.append(receipt))
        self.assertEqual(delivered, [])

    def test_reconcile_without_receipt_keeps_the_charge_open(self):
        self.load().request(1250)

        def lost(key, amount):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.load().charge(lost)
        key = self.load().record.key
        for receipt in (None, "", "   ", 42):
            with self.subTest(receipt=receipt):
                p = self.load()
                p.receipt = receipt
                with self.assertRaises(ValueError):
                    p.charge.reconcile(key)
                p = self.load()
                self.assertEqual((p.state, p.record.key, p.receipt), ("pending", key, None))

    def test_request_requires_a_positive_amount(self):
        for amount in (None, 0, -10, "1250", 12.5):
            with self.subTest(amount=amount):
                with self.assertRaises(ValueError):
                    self.load().request(amount)
                p = self.load()
                self.assertEqual((p.state, p.amount), ("new", None))

    def test_request_rollback(self):
        self.db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON payments
            WHEN NEW.state='pending' BEGIN SELECT RAISE(ABORT,'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.load().request(1250)
        self.assertEqual(self.load().state, "new")
        self.assertIsNone(self.load().amount)
        worker(self.path, self.fail)

    def test_stale_claim_and_completed_scan(self):
        self.load().request(1250)
        stale = self.load()
        worker(self.path, lambda *a, **kw: "r1")
        with self.assertRaises(Conflict):
            stale.charge(lambda *args: self.fail())
        worker(self.path, self.fail)
        self.assertEqual(self.load().receipt, "r1")

    def test_competing_update_during_charge(self):
        self.load().request(1250)

        def provider(idempotency_key, amount):
            current = self.load()
            self.assertEqual(current.state, "pending")
            self.assertEqual(current.record.key, idempotency_key)
            winner = StateData("paid", current.record.version + 1)
            with self.db:
                self.db.execute(
                    """UPDATE payments SET state='paid', active_key=NULL,
                    receipt='winner', version=?, record=?""",
                    (winner.version, json.dumps(asdict(winner))),
                )
            return "stale"

        worker(self.path, provider)
        self.assertEqual(self.load().receipt, "winner")

    def test_failed_completion_requires_verification(self):
        self.load().request(1250)
        self.db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON payments
            WHEN NEW.state='paid' BEGIN SELECT RAISE(ABORT,'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            worker(self.path, lambda *a, **kw: "r1")
        pending = self.load()
        self.assertEqual(pending.state, "pending")
        self.assertIsNone(pending.receipt)
        self.assertTrue(pending.record.key)
        self.db.execute("DROP TRIGGER fail")
        pending.receipt = "r1"
        pending.charge.reconcile(pending.record.key)
        worker(self.path, self.fail)
        self.assertEqual(self.load().receipt, "r1")

    def test_discovery_selects_unclaimed_rows(self):
        self.load().request(1250)
        self.assertEqual([p.pk for p in discover(self.db)], [1])
        worker(self.path, lambda key, amount: "r1")
        self.assertEqual(self.load().receipt, "r1")

    def test_unknown_outcome_preserves_claim_until_verified(self):
        self.load().request(1250)

        def lost(key, amount):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.load().charge(lost)
        before = self.load().record
        writes = self.db.total_changes
        for evidence in (None, (1250, "pending", None), (1250, "paid", None)):
            with self.subTest(evidence=evidence):
                recover(
                    self.load(),
                    self.fail,
                    dedup_valid=False,
                    lookup=lambda key: evidence,
                )
                self.assertEqual(self.db.total_changes, writes)
                self.assertEqual(discover(self.db), [])
                worker(self.path, self.fail)
                self.assertEqual(self.load().record, before)
        recover(
            self.load(),
            self.fail,
            dedup_valid=False,
            lookup=lambda key: (1250, "paid", "verified"),
        )
        p = self.load()
        self.assertEqual(p.record, StateData("paid", version=before.version + 1))
        self.assertEqual(p.receipt, "verified")

    def test_amount_checked_on_claim_retry_and_completion(self):
        self.load().request(1250)
        p = self.load()
        p.amount = 1
        with self.assertRaises(Conflict):
            p.charge(self.fail)

        def lost(*args):
            raise TimeoutError

        p = self.load()
        with self.assertRaises(TimeoutError):
            p.charge(lost)
        p.amount = 1
        with self.assertRaises(Conflict):
            p.charge.retry(p.record.key, self.fail)
        p.receipt = "r1"
        with self.assertRaises(Conflict):
            p.charge.reconcile(p.record.key)
        self.assertEqual(self.load().amount, 1250)

    def test_entire_row_on_rejected_request(self):
        old = self.db.execute("SELECT * FROM payments").fetchone()
        self.db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON payments
            WHEN NEW.state='pending' BEGIN SELECT RAISE(ABORT,'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.load().request(1250)
        self.assertEqual(self.db.execute("SELECT * FROM payments").fetchone(), old)

    def test_stale_retry(self):
        self.load().request(1250)

        def lost(*args, **kwargs):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.load().charge(lost)
        a, b = self.load(), self.load()
        key = a.record.key
        with self.assertRaises(TimeoutError):
            a.charge.retry(key, lost)
        self.assertEqual(a.record.key, key)
        self.assertEqual(a.record.version, b.record.version + 1)
        with self.assertRaises(Conflict):
            b.charge.retry(key, lost)


class WorkerTests(PaymentDatabase):
    def setUp(self):
        super().setUp()
        load(self.db).request(1250)

    def test_new_reader_and_stale_reader_during_provider_call(self):
        with closing(sqlite3.connect(self.path)) as second:
            stale = load(second)

            def provider(idempotency_key, amount):
                fresh = load(second)
                self.assertEqual(fresh.record.key, idempotency_key)
                with self.assertRaises(RecoveryRequired):
                    fresh.charge(self.fail)
                with self.assertRaises(Conflict):
                    stale.charge(lambda *args: self.fail())
                return "receipt"

            load(self.db).charge(provider)
            self.assertEqual(load(second).receipt, "receipt")

    def test_two_reconcilers(self):
        def lost(*args, **kwargs):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            load(self.db).charge(lost)
        with closing(sqlite3.connect(self.path)) as second:
            a, b = load(self.db), load(second)
            key = a.record.key
            a.receipt = "verified"
            a.charge.reconcile(key)
            b.receipt = "conflicting"
            with self.assertRaises(Conflict):
                b.charge.reconcile(key)
            self.assertEqual(load(second).receipt, "verified")

    def test_worker_does_not_supersede_running_charge(self):
        def send(key, amount):
            before = self.load().record
            worker(self.path, lambda *_: "competing")
            self.assertEqual(self.load().record, before)
            return "verified"

        self.load().charge(send)
        self.assertEqual(self.load().receipt, "verified")

    def test_decline_does_not_save_unverified_receipt(self):
        p = self.load()
        with self.assertRaises(TimeoutError):
            p.charge(lambda *_: (_ for _ in ()).throw(TimeoutError))
        p.receipt = "unverified"
        p.charge.reconcile(p.record.key, via=p.fail)
        self.assertIsNone(self.load().receipt)

    def test_one_failing_payment_does_not_stop_the_others(self):
        """A provider outage must leave the failed operation recoverable."""

        self.insert_payment(2)
        self.load(2).request(990)

        def provider(key, amount):
            if amount == 1250:
                raise ConnectionError
            return "r2"

        with self.assertLogs("tests.durable.durable_payment", level="WARNING"):
            worker(self.path, provider)
        self.assertEqual(self.load(2).state, "paid")
        self.assertEqual(self.load(1).state, "pending")
        self.assertTrue(self.load(1).record.key)

    def test_recover_treats_an_unusable_receipt_as_inconclusive(self):
        def lost(key, amount):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.load().charge(lost)
        before = self.load().record
        for receipt in ("", "   ", 42):
            with self.subTest(receipt=receipt):
                result = recover(
                    self.load(),
                    self.fail,
                    dedup_valid=False,
                    lookup=lambda key: (1250, "paid", receipt),
                )
                self.assertIsNone(result)
                self.assertEqual(self.load().record, before)

    def test_recover_rejects_a_claim_outside_pending(self):
        def lookup(key):
            raise AssertionError("lookup must not be called")

        payment = self.load()
        payment.record = StateData(PaymentStatus.PAID, 9, "k1", "charge")
        with self.assertRaises(RecoveryConflict):
            recover(payment, self.fail, dedup_valid=False, lookup=lookup)

    def test_recover_rejects_a_finished_or_foreign_operation(self):
        def lookup(key):
            raise AssertionError("lookup must not be called")

        def lost(key, amount):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            self.load().charge(lost)
        claimed = self.load().record
        self.load().charge.retry(claimed.key, lambda key, amount: "r1")
        finished = self.load()
        self.assertIsNone(finished.record.key)
        foreign = self.load()
        foreign.record = StateData(
            PaymentStatus.PENDING, finished.record.version, "other-key", "refund"
        )
        for payment in (finished, foreign):
            for dedup_valid in (False, True):
                with self.subTest(record=payment.record, dedup_valid=dedup_valid):
                    with self.assertRaises(RecoveryConflict):
                        recover(
                            payment, self.fail, dedup_valid=dedup_valid, lookup=lookup
                        )
        self.assertEqual(self.load().record, finished.record)
