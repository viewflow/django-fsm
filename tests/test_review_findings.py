"""Regression tests from the external review of PR #313.

https://github.com/viewflow/django-fsm/pull/313#issuecomment-7806096544

Red tests mark gaps that are still open. Two of them call a proposed API,
release(key) and reconcile(key, target). Change the helpers in
OpenQuestions if a different API lands. Green tests guard fixed findings.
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

from django_fsm import State, StateData, TransitionNotAllowed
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

        @state.getter()
        def read(self):
            return self.record

        @state.setter()
        def store(self, record):
            self.record = record

        @state.persist()
        def save(self, write):
            pass

        @state.transition(source="pending", target=target)
        def charge(self, provider):
            result = provider(self.charge.key, self.amount)
            if result != "declined":
                self.receipt = result
                return "paid"
            if target == "paid":
                raise Declined
            return "failed"

        @state.transition(source="pending", target="failed")
        def fail(self):
            pass

    return Payment


def declined(key, amount):
    return "declined"  # a final answer, no money moved


def lost(key, amount):
    raise TimeoutError


class OpenQuestions(unittest.TestCase):
    def release(self, payment, key):
        """Proposed: drop a claim when the app knows no effect happened."""
        if not hasattr(payment.charge, "release"):
            self.fail("no way to leave pending after a final failure")
        payment.charge.release(key)

    def reconcile_to(self, payment, key, target):
        """Proposed: commit a verified target of a RETURN_VALUE transition."""
        try:
            payment.charge.reconcile(key, target)
        except TypeError as error:
            self.fail(f"cannot reconcile a RETURN_VALUE transition: {error}")

    def test_final_decline_can_leave_pending(self):
        """Review item 1: a fixed target leaves no exit after a decline."""
        payment = build()()
        with self.assertRaises(Declined):
            payment.charge(declined)
        key = payment.record.key
        with self.assertRaises(TransitionNotAllowed):
            payment.fail()  # blocked while the claim is active, as intended
        self.release(payment, key)
        payment.fail()
        self.assertEqual(payment.state, "failed")
        self.assertIsNone(payment.record.key)

    def test_return_value_target_can_be_reconciled(self):
        """RETURN_VALUE avoids item 1 but loses reconciliation."""
        payment = build(State.RETURN_VALUE("paid", "failed"))()
        with self.assertRaises(TimeoutError):
            payment.charge(lost)
        payment.receipt = "r1"  # the operator verified the charge
        self.reconcile_to(payment, payment.record.key, "paid")
        self.assertEqual(payment.state, "paid")
        self.assertIsNone(payment.record.key)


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
        """Review item 8: the worker catches only Conflict."""

        def provider(key, amount):
            if amount == 1250:
                raise ConnectionError
            return "r2"

        try:
            worker(self.path, provider)
        except ConnectionError:
            pass
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(self.load(db, 2).state, "paid")
            self.assertEqual(self.load(db, 1).state, "pending")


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
        key = payment.record.completed_key
        self.assertIsNone(payment.charge.retry(key, lost))
        self.assertEqual(payment.state, "paid")


if __name__ == "__main__":
    unittest.main()
