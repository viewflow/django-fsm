"""Reading and executing the same persistent state from multiple threads."""

from concurrent.futures import ThreadPoolExecutor
import threading
import unittest

import django_fsm as fsm

from .jobs import Stage
from .payment import Status as PaymentStatus
from .payment import payment_type, succeeded


class ThreadOwnershipTests(unittest.TestCase):
    def test_thread_ownership(self):
        entered, release = threading.Event(), threading.Event()

        class Worker:
            state = fsm.State(Stage, default=Stage.IDLE, persistent=True)

            @state.setter()
            def save(self, previous, current, transition):
                pass

            @state.transition(source=Stage.IDLE)
            def work(self, pause=False):
                if pause:
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError
                return self.work.key

        one, two = Worker(), Worker()
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(one.work, True)
            try:
                self.assertTrue(entered.wait(3))
                with self.assertRaises(RuntimeError):
                    one.work()
                other = pool.submit(two.work).result(timeout=3)
            finally:
                release.set()
            self.assertNotEqual(first.result(), other)
        self.assertTrue(one.work.can_proceed())

    def test_busy_instance_refuses_other_threads(self):
        """AC26: reads from another thread raise like writes do."""
        payment = payment_type()()
        inside, done = threading.Event(), threading.Event()

        def slow(key):
            inside.set()
            done.wait(5)
            return "r1"

        thread = threading.Thread(target=payment.charge, args=(slow,))
        thread.start()
        try:
            self.assertTrue(inside.wait(5))
            self.assert_refused(payment)
        finally:
            done.set()
            thread.join(5)
        self.assertEqual(payment.state, "paid")

    def test_instance_loading_its_record_refuses_other_threads(self):
        payment = payment_type()()
        entered, leave = threading.Event(), threading.Event()
        payment.block_next_read = (entered, leave)
        worker = threading.Thread(target=payment.charge, args=(succeeded,))
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            self.assert_refused(payment)
        finally:
            leave.set()
            worker.join(5)
        self.assertEqual(payment.state, "paid")

    def assert_refused(self, payment):
        actions = {
            "state": lambda: payment.state,
            "can_proceed": payment.charge.can_proceed,
            "set": lambda: type(payment).state.set(payment, "pending"),
            "call": lambda: payment.charge(self.fail),
            "key": lambda: payment.charge.key,
        }
        for name, action in actions.items():
            with self.subTest(action=name):
                with self.assertRaisesRegex(RuntimeError, "Another thread"):
                    action()
