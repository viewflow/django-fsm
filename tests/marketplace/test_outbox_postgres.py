"""Outbox transactions and independent relay sessions at READ COMMITTED."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import SkipTest

from django import conf
from django.db import IntegrityError, connection
from django.test import TransactionTestCase
from hypothesis import example, given, settings, strategies as st

from django_fsm import ConcurrentTransition, RecoveryRequired

if not conf.settings.configured or connection.vendor != "postgresql":
    raise SkipTest("Run with tests.marketplace.postgres_settings")

from .demo import Receiver
from .inbox import Inbox
from .models import Order, OutboxEvent, process_order
from .relay import relay, send


class OutboxTests(TransactionTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.bank = Receiver(self.path)
        self.bank.reset()
        self.inbox = Inbox(self.path)
        self.inbox.reset()
        self.order = Order.objects.create(intent="one", shares={"seller": 100})

    def test_failed_insert_rolls_back_completion_but_not_claim(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "ALTER TABLE marketplace_outboxevent ADD CONSTRAINT fail_insert "
                "CHECK (kind <> 'OrderPaid')"
            )
            try:
                with self.assertRaises(IntegrityError):
                    self.order.capture(self.bank)
            finally:
                cursor.execute(
                    "ALTER TABLE marketplace_outboxevent DROP CONSTRAINT fail_insert"
                )
        self.order.refresh_from_db()
        self.assertEqual((self.order.state, self.order.charge_id), ("authorized", ""))
        self.assertEqual(self.order.state_version, 1)
        self.assertTrue(self.order.state_key)
        self.assertFalse(OutboxEvent.objects.exists())
        self.order.verify(self.bank)
        self.assert_paid(self.order, 2)
        self.assertEqual(self.bank.calls(), 1)

    def assert_paid(self, order, version):
        event = OutboxEvent.objects.get(order=order)
        self.assertEqual(
            (order.state, order.state_version, order.state_key), ("paid", version, None)
        )
        self.assertEqual(
            (event.kind, event.version, event.charge_id),
            ("OrderPaid", version, "ch_" + order.intent),
        )

    def test_capture_and_unique_outcome(self):
        self.order.capture(self.bank)
        self.assert_paid(self.order, 2)
        with self.assertRaises(IntegrityError):
            OutboxEvent.objects.create(
                order=self.order, version=2, kind="OrderPaid", charge_id="different"
            )

    def test_retry_emits_only_on_completion(self):
        self.bank.lose_response = True
        with self.assertRaises(TimeoutError):
            self.order.capture(self.bank)
        self.assertFalse(OutboxEvent.objects.exists())
        self.bank.lose_response = False
        self.order.capture.retry(self.order.state_key, self.bank)
        self.assert_paid(self.order, 3)

    def test_renewal_fences_stale_reconciliation(self):
        self.bank.lose_response = True
        with self.assertRaises(TimeoutError):
            self.order.capture(self.bank)
        fresh = Order.objects.get()
        with self.assertRaises(TimeoutError):
            fresh.capture.retry(fresh.state_key, self.bank)
        self.assertEqual(fresh.state_key, self.order.state_key)
        self.assertEqual(fresh.state_version, 2)
        with self.assertRaises(ConcurrentTransition):
            self.order.verify(self.bank)
        self.assertFalse(OutboxEvent.objects.exists())
        fresh.verify(self.bank)
        self.assert_paid(fresh, 3)

    def test_verified_capture_beats_delayed_reply(self):
        sent, resume = Event(), Event()
        bank = self.bank

        class SlowBank:
            def capture(self, key, **params):
                reference = bank.capture(key, **params)
                sent.set()
                assert resume.wait(10)
                return reference

        def capture():
            try:
                Order.objects.get().capture(SlowBank())
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(capture)
            try:
                self.assertTrue(sent.wait(10))
                self.assertFalse(OutboxEvent.objects.exists())
                self.order.refresh_from_db()
                self.order.verify(bank)
            finally:
                resume.set()
            with self.assertRaises(ConcurrentTransition):
                job.result()
        self.assert_paid(self.order, 2)

    def test_reverse_commit_order_does_not_skip_lower_id(self):
        inserted, resume = Event(), Event()

        def hold_insert(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if sql.startswith('INSERT INTO "marketplace_outboxevent"'):
                inserted.set()
                assert resume.wait(10)
            return result

        def capture():
            try:
                with connection.execute_wrapper(hold_insert):
                    Order.objects.get(pk=self.order.pk).capture(self.bank)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(capture)
            try:
                self.assertTrue(inserted.wait(10))
                other = Order.objects.create(intent="two", shares={"seller": 200})
                other.capture(self.bank)
                later = OutboxEvent.objects.get()
                relay(self.inbox)
                self.assertEqual(self.inbox.notifications(), [later.message()])
            finally:
                resume.set()
            job.result()
        earlier = OutboxEvent.objects.get(order=self.order)
        self.assertLess(earlier.pk, later.pk)
        relay(self.inbox)
        self.assertEqual(
            self.inbox.notifications(), [later.message(), earlier.message()]
        )

    def test_busy_order_cannot_fill_the_batch(self):
        process_order(self.order, self.bank)
        paid, settled = OutboxEvent.objects.order_by("version")
        other = Order.objects.create(intent="two", shares={"seller": 100})
        # Version 5 sorts after the blocked settlement (version 4).
        self.bank.lose_response = True
        with self.assertRaises(TimeoutError):
            other.capture(self.bank)
        for _ in range(2):
            with self.assertRaises(TimeoutError):
                other.capture.retry(other.state_key, self.bank)
        self.bank.lose_response = False
        other.capture.retry(other.state_key, self.bank)
        eligible = OutboxEvent.objects.get(order=other)
        self.assertGreater(eligible.version, settled.version)
        accepted, resume = Event(), Event()

        class SlowInbox(Inbox):
            def send(self, key, message):
                super().send(key, message)
                accepted.set()
                assert resume.wait(10)
                raise TimeoutError

        def deliver():
            try:
                relay(SlowInbox(self.path), limit=1)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(deliver)
            try:
                self.assertTrue(accepted.wait(10))
                with self.assertRaises(ConcurrentTransition):
                    settled.deliver(self.inbox)
                relay(self.inbox, limit=1)
                self.assertEqual(
                    self.inbox.notifications(), [paid.message(), eligible.message()]
                )
            finally:
                resume.set()
            job.result()
        paid.refresh_from_db()
        paid.verify(self.inbox)
        relay(self.inbox)
        self.assertEqual(self.inbox.notifications()[-1], settled.message())

    def test_relay_schedules(self):
        # Hold a sender before the request or after acceptance. A competing
        # worker gets its own connection and can renew or reconcile that key.
        step = st.tuples(
            st.sampled_from(["crash", "lost", "reply"]),
            st.sampled_from(["stale", "verify", "retry", "lost"]),
        )

        @settings(
            max_examples=int(os.environ.get("DJANGO_FSM_STATEFUL_EXAMPLES", "50")),
            deadline=None,
        )
        @example(schedule=[("reply", "lost"), ("crash", "verify")])
        @example(schedule=[("crash", "verify"), ("lost", "stale"), ("reply", "retry")])
        @given(schedule=st.lists(step, min_size=1, max_size=6))
        def check(schedule):
            self.inbox.reset()
            order = Order.objects.create(intent="generated", shares={"seller": 100})
            try:
                process_order(order, self.bank)
                paid, settled = order.events.order_by("version")
                version, key, attempts = 0, None, 0
                for first, second in schedule:
                    claimed = self.race(paid, first, second, attempts > 0)
                    key = key or claimed
                    self.assertEqual(claimed, key)
                    renewed = second in ("retry", "lost")
                    attempts += (first != "crash") + renewed
                    self.assertEqual(
                        self.inbox.attempts(),
                        [(str(paid.event_id), key, paid.message())] * attempts,
                    )
                    done = (
                        second == "retry"
                        or (second == "verify" and attempts > 0)
                        or (first == "reply" and not renewed)
                    )
                    version += 1 + renewed + done
                    paid.refresh_from_db()
                    self.assertEqual(paid.state_version, version)
                    self.assertEqual(paid.state, "delivered" if done else "pending")
                    self.assertEqual(
                        self.inbox.notifications(), [paid.message()] if attempts else []
                    )
                    if done:
                        self.assertIsNone(paid.state_key)
                        break
                    self.assertTrue(paid.state_key)
                    self.assertEqual(paid.state_key, key)
                    relay(self.inbox)
                    settled.refresh_from_db()
                    self.assertEqual(settled.state_version, 0)
                relay(self.inbox, restart=True)
                self.assertEqual(order.events.filter(state="delivered").count(), 2)
                self.assertEqual(
                    self.inbox.notifications(), [paid.message(), settled.message()]
                )
            finally:
                order.events.all().delete()
                order.payouts.all().delete()
                order.delete()

        check()

    def race(self, stale, first, second, accepted):
        paused, resume = Event(), Event()

        class PausingInbox(Inbox):
            def send(self, key, message):
                if first != "crash":
                    super().send(key, message)
                paused.set()
                assert resume.wait(10)
                if first != "reply":
                    raise TimeoutError

        class LostReply(Inbox):
            def send(self, key, message):
                super().send(key, message)
                raise TimeoutError

        def worker():
            try:
                event = OutboxEvent.objects.get(pk=stale.pk)
                send(event, PausingInbox(self.path))
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(worker)
            try:
                self.assertTrue(paused.wait(10))
                current = OutboxEvent.objects.get(pk=stale.pk)
                key = current.state_key
                self.assertTrue(key)
                self.assertEqual(current.state_version, stale.state_version + 1)
                if stale.state_key:
                    self.assertEqual(current.state_key, stale.state_key)
                if second == "stale":
                    with self.assertRaises(ConcurrentTransition):
                        send(stale, self.inbox)
                elif second == "verify":
                    if accepted or first != "crash":
                        current.verify(self.inbox)
                    else:
                        with self.assertRaises(RecoveryRequired):
                            current.verify(self.inbox)
                elif second == "retry":
                    send(current, self.inbox)
                else:
                    with self.assertRaises(TimeoutError):
                        send(current, LostReply(self.path))
            finally:
                resume.set()
            if first != "reply":
                with self.assertRaises(TimeoutError):
                    job.result()
            elif second == "stale":
                job.result()
            else:
                with self.assertRaises(ConcurrentTransition):
                    job.result()
            return key
