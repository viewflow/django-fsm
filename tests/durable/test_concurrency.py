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

    def test_state_is_readable_from_another_thread(self):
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

    def test_other_thread_reads_while_owner_loads_the_record(self):
        payment = payment_type()()
        entered, leave = threading.Event(), threading.Event()
        payment.block_next_read = (entered, leave)
        worker = threading.Thread(target=payment.charge, args=(succeeded,))
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            try:
                state = payment.state
            except RuntimeError as error:
                self.fail(f"reading the state raised: {error}")
            self.assertEqual(state, "pending")
        finally:
            leave.set()
            worker.join(5)
        self.assertEqual(payment.state, "paid")

    def test_foreign_writer_during_initial_getter(self):
        p = payment_type()()
        entered, leave = threading.Event(), threading.Event()
        p.block_next_read = entered, leave
        worker = threading.Thread(target=p.charge, args=(succeeded,))
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            self.assertFalse(p.charge.can_proceed())
            with self.assertRaisesRegex(RuntimeError, "Another thread"):
                p.charge(self.fail)
        finally:
            leave.set()
            worker.join(5)
        self.assertEqual(p.state, "paid")


class DirectSetRace(unittest.TestCase):
    def test_set_during_another_threads_transition_is_refused(self):
        entered, release = threading.Event(), threading.Event()

        class Payment:
            state = fsm.State(
                PaymentStatus, default=PaymentStatus.PENDING, persistent=True
            )

            def __init__(self):
                self.record = fsm.StateData(PaymentStatus.PENDING)

            @state.getter()
            def read(self):
                return self.record

            @state.setter()
            def save(self, previous, current, transition):
                self.record = current

            @state.transition(source=PaymentStatus.PENDING, target=PaymentStatus.PAID)
            def charge(self):
                entered.set()
                release.wait(5)

        payment = Payment()
        persistence = Payment.state._persistence
        original = persistence.current
        owner = threading.Thread(target=payment.charge)

        caller = threading.get_ident()

        def current(instance):
            result = original(instance)
            if threading.get_ident() == caller and not owner.is_alive():
                # Another thread registers its execution right after this check.
                owner.start()
                entered.wait(5)
            return result

        persistence.current = current
        try:
            with self.assertRaisesRegex(RuntimeError, "Another thread"):
                Payment.state.set(payment, PaymentStatus.PENDING)
        finally:
            persistence.current = original
            release.set()
            owner.join(5)
        self.assertEqual(payment.state, "paid")
