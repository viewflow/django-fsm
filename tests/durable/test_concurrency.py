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


class TornRead(unittest.TestCase):
    """The getter reads several attributes and the setter publishes the
    committed record field by field. A reader that starts before the owner
    registers and finishes after it leaves must not return the mix."""

    def test_read_overlapping_a_whole_execution_is_repeated(self):
        in_setter, owner_done = threading.Event(), threading.Event()

        class Payment:
            state = fsm.State(
                PaymentStatus, default=PaymentStatus.PENDING, persistent=True
            )

            def __init__(self):
                self.value, self.version = "pending", 0
                self.key = self.transition = None
                self.reader = None

            @state.getter()
            def read(self):
                value = self.value
                if threading.get_ident() == self.reader:
                    # The reader is preempted in the middle of the getter.
                    in_setter.wait(5)
                    owner_done.wait(5)
                return fsm.StateData(value, self.version, self.key, self.transition)

            @state.setter()
            def save(self, previous, current, transition):
                if current.key is None:
                    in_setter.set()
                self.value, self.version = current.value, current.version
                self.key, self.transition = current.key, current.transition

            @state.transition(source=PaymentStatus.PENDING, target=PaymentStatus.PAID)
            def charge(self, provider):
                provider(self.charge.key)

        payment = Payment()
        seen = {}

        def reader():
            payment.reader = threading.get_ident()
            seen["state"] = payment.state

        thread = threading.Thread(target=reader)
        thread.start()
        while not thread.is_alive():
            pass
        # Let the reader take its first registry snapshot before the owner runs.
        threading.Event().wait(0.1)
        payment.charge(lambda key: None)
        owner_done.set()
        thread.join(5)
        self.assertEqual(payment.read(), fsm.StateData(PaymentStatus.PAID, 2))
        self.assertEqual(seen["state"], "paid")


class TornClaim(unittest.TestCase):
    """A reader that mixes fields from before and after a claim must read
    again instead of validating the mix."""

    def payment(self, claimed):
        class Payment:
            state = fsm.State(
                PaymentStatus, default=PaymentStatus.PENDING, persistent=True
            )

            def __init__(self):
                self.value, self.version = "pending", 0
                self.key = self.transition = None
                self.reader = None

            @state.getter()
            def read(self):
                value, version, key = self.value, self.version, self.key
                if threading.get_ident() == self.reader:
                    # Preempted between the key and the transition.
                    self.reader = None
                    claimed.wait(5)
                return fsm.StateData(value, version, key, self.transition)

            @state.setter()
            def save(self, previous, current, transition):
                self.value, self.version = current.value, current.version
                self.key, self.transition = current.key, current.transition

            @state.transition(source=PaymentStatus.PENDING, target=PaymentStatus.PAID)
            def charge(self, provider):
                provider(self.charge.key)

        return Payment()

    def start_reader(self, payment, read):
        seen = {}
        started = threading.Event()

        def reader():
            payment.reader = threading.get_ident()
            started.set()
            try:
                seen["result"] = read()
            except Exception as error:
                seen["error"] = error

        thread = threading.Thread(target=reader)
        thread.start()
        started.wait(5)
        # Let the reader take its first registry snapshot before the owner runs.
        threading.Event().wait(0.1)
        return thread, seen

    def test_interrupted_claim_is_read_again(self):
        claimed = threading.Event()
        payment = self.payment(claimed)
        thread, seen = self.start_reader(payment, lambda: payment.state)

        def provider(key):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            payment.charge(provider)
        claimed.set()
        thread.join(5)
        self.assertEqual(seen, {"result": "pending"})
        self.assertEqual(payment.read().transition, "charge")

    def test_interrupted_claim_blocks_can_proceed(self):
        claimed = threading.Event()
        payment = self.payment(claimed)
        thread, seen = self.start_reader(payment, payment.charge.can_proceed)

        def provider(key):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            payment.charge(provider)
        claimed.set()
        thread.join(5)
        self.assertEqual(seen, {"result": False})

    def test_claim_of_running_owner_is_not_validated(self):
        claimed, release = threading.Event(), threading.Event()
        payment = self.payment(claimed)
        thread, seen = self.start_reader(payment, lambda: payment.state)

        def provider(key):
            claimed.set()
            release.wait(5)

        owner = threading.Thread(target=payment.charge, args=(provider,))
        owner.start()
        thread.join(5)
        release.set()
        owner.join(5)
        self.assertEqual(seen, {"result": "pending"})
        self.assertEqual(payment.state, "paid")

    def test_direct_set_sees_the_interrupted_claim(self):
        claimed = threading.Event()
        payment = self.payment(claimed)
        state = type(payment).__dict__["state"]
        thread, seen = self.start_reader(
            payment, lambda: state.set(payment, PaymentStatus.PENDING)
        )

        def provider(key):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            payment.charge(provider)
        claimed.set()
        thread.join(5)
        self.assertIsInstance(seen.get("error"), fsm.RecoveryRequired)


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


class ReadIsolation(unittest.TestCase):
    """A read is repeated only for an execution on the same instance."""

    def payment_type(self, gate):
        class Payment:
            state = fsm.State(
                PaymentStatus, default=PaymentStatus.PENDING, persistent=True
            )

            def __init__(self):
                self.record = fsm.StateData(PaymentStatus.PENDING)
                self.reads = 0
                self.reader = None

            @state.getter()
            def read(self):
                record = self.record
                if threading.get_ident() == self.reader:
                    self.reads += 1
                    gate.wait(5)
                return record

            @state.setter()
            def save(self, previous, current, transition):
                self.record = current

            @state.transition(source=PaymentStatus.PENDING, target=PaymentStatus.PAID)
            def charge(self, provider):
                provider(self.charge.key)

        return Payment

    def read_during(self, action):
        gate, started = threading.Event(), threading.Event()
        Payment = self.payment_type(gate)
        payment = Payment()
        seen = {}

        def reader():
            payment.reader = threading.get_ident()
            started.set()
            seen["state"] = payment.state

        thread = threading.Thread(target=reader)
        thread.start()
        started.wait(5)
        threading.Event().wait(0.1)
        action(Payment, payment)
        gate.set()
        thread.join(5)
        return payment, seen

    def test_transitions_on_other_instances_do_not_repeat_a_read(self):
        def others(Payment, payment):
            for _ in range(20):
                Payment().charge(lambda key: None)

        payment, seen = self.read_during(others)
        self.assertEqual(seen, {"state": "pending"})
        self.assertEqual(payment.reads, 1)

    def test_transition_on_the_same_instance_repeats_a_read(self):
        def same(Payment, payment):
            payment.charge(lambda key: None)

        payment, seen = self.read_during(same)
        self.assertEqual(seen, {"state": "paid"})
        self.assertEqual(payment.reads, 2)

    def test_no_bookkeeping_is_left_behind(self):
        payment, seen = self.read_during(lambda Payment, payment: None)
        persistence = type(payment).__dict__["state"]._persistence
        self.assertEqual(persistence.active, {})
        self.assertEqual(persistence.watched, {})
