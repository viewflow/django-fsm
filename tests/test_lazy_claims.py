"""Additional #310 v7 checks against the public standalone interface."""

import sqlite3
import unittest

import django_fsm as fsm
from tests import test_payment_storage
from examples.durable_payment import Conflict


class Job:
    state = fsm.State(None, default=0)

    def __init__(self, record=None):
        self.record = record
        self.saved = []
        self.effects = []

    @state.getter()
    def load(self):
        return self.record

    @state.setter()
    def store(self, value):
        self.record = value

    @state.persist()
    def persist(self, write):
        self.saved.append(self.record)

    @state.transition(source=0)
    def simple(self, fail=False):
        if fail:
            raise ValueError
        return len(self.saved)

    @state.transition(source=0, target=1)
    def keyed(self):
        count = len(self.saved)
        key = self.keyed.key
        return count, key, self.record.key, len(self.saved)

    @state.transition(source=0, target=1)
    def outer(self):
        self.inner()

    @state.transition(source=1, target=2)
    def inner(self):
        self.effects.append(self.inner.key)


class ObservedJob(Job):
    state = fsm.State(None, default=0)

    @state.getter()
    def load(self):
        return self.record

    @state.setter()
    def store(self, value):
        self.record = value

    @state.persist()
    def persist(self, write):
        self.saved.append((write.phase, write.transition, write.previous, self.record))

    @state.transition(source=0, target=1)
    def work(self):
        return self.work.key


class LazyClaimTests(unittest.TestCase):
    def test_ac1_pure_success_and_failure(self):
        p = Job()
        with self.assertRaises(ValueError):
            p.simple(fail=True)
        self.assertEqual(p.saved, [])
        self.assertEqual(p.simple(), 0)
        self.assertEqual(p.saved, [fsm.StateData(0, version=1)])

    def test_ac2_first_access_only(self):
        p = Job()
        before, first, second, after = p.keyed()
        self.assertEqual((before, after, len(p.saved)), (0, 1, 2))
        self.assertTrue(first)
        self.assertEqual(first, second)

    def test_ac13_retry_claim_before_effect(self):
        p = Job()
        p.keyed()
        claim = p.saved[0]
        fresh = Job(claim)
        self.assertEqual(fresh.keyed.retry(claim.key), (0, claim.key, claim.key, 1))
        self.assertEqual([r.version for r in fresh.saved], [2, 3])

    def test_nested_key_is_rejected_before_effect(self):
        p = Job()
        with self.assertRaises(fsm.TransitionNotAllowed):
            p.outer()
        self.assertEqual(p.effects, [])
        self.assertEqual(p.saved, [])

    def test_ac15_previous_and_phase(self):
        p = ObservedJob(fsm.StateData(0))
        p.work()
        self.assertEqual([w[0] for w in p.saved], ["claim", "complete"])
        prior = fsm.StateData(0)
        for phase, name, previous, record in p.saved:
            self.assertEqual(name, "work")
            self.assertEqual(previous, prior)
            self.assertEqual(record.version - 1, previous.version)
            prior = record
        self.assertTrue(p.saved[-1][2].key)
        self.assertIsNone(p.record.key)

    def test_key_cannot_be_read_from_a_different_method(self):
        class Flow(Job):
            @Job.state.transition(source=0, target=1)
            def wrong(self):
                return self.keyed.key

        p = Flow()
        with self.assertRaises(RuntimeError):
            p.wrong()
        self.assertFalse(p.saved)


class LazyStorageTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_payment_storage.SQLiteTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def test_ac1_entire_row_on_rejected_request(self):
        f = self.fixture
        old = f.db.execute("SELECT * FROM payments").fetchone()
        f.db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON payments
            WHEN NEW.state='pending' BEGIN SELECT RAISE(ABORT,'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            f.load().request(1250)
        self.assertEqual(f.db.execute("SELECT * FROM payments").fetchone(), old)

    def test_ac2_ac13_stale_retry(self):
        f = self.fixture
        f.load().request(1250)

        def lost(*args, **kwargs):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            f.load().charge(lost)
        a, b = f.load(), f.load()
        key = a.record.key
        with self.assertRaises(TimeoutError):
            a.charge.retry(key, lost)
        self.assertEqual(a.record.key, key)
        self.assertEqual(a.record.version, b.record.version + 1)
        with self.assertRaises(Conflict):
            b.charge.retry(key, lost)
