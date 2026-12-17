"""Regression tests from the external review of PR #313.

https://github.com/viewflow/django-fsm/pull/313#issuecomment-7806096544

"""

from contextlib import closing
from dataclasses import asdict
from enum import Enum
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from django_fsm import (
    State,
    StateData,
    TransitionNotAllowed,
    InvalidTargetState,
    RecoveryConflict,
    TransitionConditionsUnmet,
)
from examples.durable_payment import Payment as StoredPayment, worker

ROOT = Path(__file__).resolve().parents[1]


class Declined(Exception):
    pass


class Status(str, Enum):
    PENDING = "pending"
    PAID = "paid"


def build(target="paid"):
    class Payment:
        state = State(None, default="pending")
        amount = 1250

        def __init__(self, value="pending"):
            self.record = StateData(value)
            self.receipt = None
            self.events = []
            self.allow_failure = True
            self.reject = False

        @state.getter()
        def read(self):
            return self.record

        @state.setter()
        def store(self, record):
            self.record = record

        @state.persist()
        def save(self, write):
            if self.reject:
                raise LookupError("stale")
            self.events.append(
                (write.phase, write.transition, self.record.value, self.record.key)
            )

        @state.on_success()
        def notify(self, method, source, target):
            self.events.append(("success", source, target))

        @state.transition(source="pending", target=target)
        def charge(self, provider):
            result = provider(self.charge.key, self.amount)
            if result != "declined":
                self.receipt = result
                return "paid"
            if target == "paid":
                raise Declined
            return "failed"

        @state.transition(
            source="pending", target="failed", conditions=[lambda p: p.allow_failure]
        )
        def fail(self):
            self.events.append("fail")

        @state.transition(source="pending", target="cancelled")
        def other_effect(self):
            _ = self.other_effect.key

    return Payment


def declined(key, amount):
    return "declined"  # a final answer, no money moved


def lost(key, amount):
    raise TimeoutError


class VerifiedOutcomes(unittest.TestCase):
    def test_final_decline_can_leave_pending(self):
        """Review item 1: a fixed target leaves no exit after a decline."""
        payment = build()()
        with self.assertRaises(Declined):
            payment.charge(declined)
        key = payment.record.key
        with self.assertRaises(TransitionNotAllowed):
            payment.fail()  # blocked while the claim is active, as intended
        payment.events.clear()
        payment.charge.reconcile(key, via=payment.fail)
        with self.assertRaises(RecoveryConflict):
            payment.charge.reconcile(key, via=payment.fail)
        with self.assertRaises(RecoveryConflict):  # fourth review of #313
            payment.charge.retry(key, self.fail)
        self.assertEqual(
            payment.events,
            [
                "fail",
                ("complete", "fail", "failed", None),
                ("success", "pending", "failed"),
            ],
        )
        self.assertEqual(payment.state, "failed")
        self.assertIsNone(payment.record.key)

    def test_return_value_target_can_be_reconciled(self):
        """RETURN_VALUE avoids item 1 but loses reconciliation."""
        payment = build(State.RETURN_VALUE("paid", "failed"))()
        with self.assertRaises(TimeoutError):
            payment.charge(lost)
        payment.receipt = "r1"  # the operator verified the charge
        payment.charge.reconcile(payment.record.key, "paid")
        self.assertEqual(payment.state, "paid")
        self.assertIsNone(payment.record.key)

    def test_failed_resolution_never_unlocks_pending(self):
        p = build()()
        with self.assertRaises(Declined):
            p.charge(declined)
        key = p.record.key
        p.charge.defer(key)
        before = p.record
        p.allow_failure = False
        with self.assertRaises(TransitionConditionsUnmet):
            p.charge.reconcile(key, via=p.fail)
        p.allow_failure = True
        p.reject = True
        with self.assertRaises(LookupError):
            p.charge.reconcile(key, via=p.fail)
        self.assertEqual(p.record, before)
        self.assertEqual(p.state, "pending")
        self.assertFalse(p.charge.can_proceed())
        p.reject = False
        p.charge.reconcile(key, via=p.fail)
        self.assertFalse(p.record.requires_review)
        self.assertEqual(p.state, "failed")

    def test_fixed_target_cannot_be_overridden(self):
        p = build()()
        with self.assertRaises(TimeoutError):
            p.charge(lost)
        key = p.record.key
        for params in (
            dict(target="failed"),
            dict(via=p.charge),
            dict(via=build()().fail),
            dict(via=p.fail, target="failed"),
            dict(via=p.other_effect),
        ):
            with self.subTest(params=params), self.assertRaises(TransitionNotAllowed):
                p.charge.reconcile(key, **params)
            self.assertEqual(p.record.key, key)
        with self.assertRaises(RecoveryConflict):
            p.charge.reconcile("wrong", via=p.fail)
        self.assertEqual(p.events, [("claim", "charge", "pending", key)])

    def test_return_value_checks_the_declared_targets(self):
        p = build(State.RETURN_VALUE("paid", "failed"))()
        with self.assertRaises(TimeoutError):
            p.charge(lost)
        key = p.record.key
        with self.assertRaises(RecoveryConflict):
            p.charge.reconcile(key)
        with self.assertRaises(InvalidTargetState):
            p.charge.reconcile(key, "cancelled")
        self.assertEqual(p.record.key, key)
        p.charge.reconcile(key, "failed")
        self.assertEqual(p.state, "failed")
        with self.assertRaises(RecoveryConflict):
            p.charge.reconcile(key, "paid")


class Threads(unittest.TestCase):
    def test_state_is_readable_from_another_thread(self):
        """Review item 9: a property read must not raise."""
        payment = build()()
        inside, done = threading.Event(), threading.Event()

        def slow(key, amount):
            inside.set()
            done.wait(5)
            return "r1"

        thread = threading.Thread(target=payment.charge, args=(slow,))
        thread.start()
        try:
            self.assertTrue(inside.wait(5))
            try:
                state = payment.state
            except RuntimeError as error:
                self.fail(f"reading the state raised: {error}")
            self.assertEqual(state, "pending")
            self.assertFalse(payment.charge.can_proceed())
            with self.assertRaises(RuntimeError):
                payment.charge(self.fail)
            with self.assertRaises(RuntimeError):
                _ = payment.charge.key
        finally:
            done.set()
            thread.join(5)
        self.assertEqual(payment.state, "paid")


class Worker(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "app.db"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(
                "CREATE TABLE payments(id INTEGER PRIMARY KEY, record, version,"
                " state, active_key, amount, receipt)"
            )
            with db:
                for pk in (1, 2):
                    db.execute(
                        "INSERT INTO payments VALUES (?,?,0,'new',NULL,NULL,NULL)",
                        (pk, json.dumps(asdict(StateData("new")))),
                    )
            self.load(db, 1).request(1250)
            self.load(db, 2).request(990)

    def load(self, db, pk):
        row = db.execute(
            "SELECT id, record, amount, receipt FROM payments WHERE id=?", (pk,)
        ).fetchone()
        return StoredPayment(db, *row)

    def test_one_failing_payment_does_not_stop_the_others(self):
        """A provider outage must leave the failed operation recoverable."""

        def provider(key, amount):
            if amount == 1250:
                raise ConnectionError
            return "r2"

        with self.assertLogs("examples.durable_payment", level="WARNING"):
            worker(self.path, provider)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(self.load(db, 2).state, "paid")
            self.assertEqual(self.load(db, 1).state, "pending")
            self.assertTrue(self.load(db, 1).record.key)


class Packaging(unittest.TestCase):
    def test_sdist_ships_examples(self):
        """Review item 11: tests import examples, the sdist must ship them."""
        manifest = (ROOT / "MANIFEST.in").read_text()
        self.assertRegex(manifest, r"(?m)^(graft|recursive-include)\s+examples\b")


class FixedFindings(unittest.TestCase):
    def test_review_flag_survives_a_failed_retry(self):
        """Review item 5: clear the marker only at successful completion."""
        payment = build()()
        with self.assertRaises(TimeoutError):
            payment.charge(lost)
        key = payment.record.key
        payment.charge.defer(key)
        with self.assertRaises(TimeoutError):
            payment.charge.retry(key, lost)
        self.assertTrue(payment.record.requires_review)
        self.assertEqual(payment.record.key, key)

    def test_completed_retry_with_str_enum_value(self):
        """Review item 10: completed replay must not depend on the value type."""
        payment = build()(Status.PENDING)
        payment.charge(lambda key, amount: "r1")
        key = payment.events[0][-1]
        self.assertTrue(key)
        with self.assertRaises(RecoveryConflict):
            payment.charge.retry(key, lost)
        self.assertEqual(payment.state, "paid")


if __name__ == "__main__":
    unittest.main()
