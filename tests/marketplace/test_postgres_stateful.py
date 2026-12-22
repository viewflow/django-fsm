"""Race generated payout and recovery writes under PostgreSQL READ COMMITTED."""

import os
from itertools import product
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from unittest import SkipTest

from django import conf
from django.db import connection
from django.test import TransactionTestCase
from hypothesis import example, given, settings, strategies as st

from django_fsm import ConcurrentTransition, StateData

if not conf.settings.configured or connection.vendor != "postgresql":
    raise SkipTest("Run with tests.marketplace.postgres_settings")

from .demo import Receiver
from .models import Order, Payout

# A reply resumes the previous sender. An empty provider reply or a
# reconciliation without a reference fails in Payout.check_transfer.
REPLIES = ("reply", "empty")
ROLLBACKS = ("empty", "reject")
COMPLETIONS = ("reply", "verify")


class Worker(Thread):
    """One instance and connection, kept alive across a delayed provider reply."""

    def __init__(self, pk, bank, action):
        super().__init__()
        self.pk, self.bank, self.action = pk, bank, action
        self.events, self.commands = Queue(), Queue()

    def pause(self, event):
        self.events.put(event)
        command = self.commands.get(timeout=10)
        if command == "stop":
            raise InterruptedError
        return command

    def after_update(self, execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if sql.startswith("UPDATE") and context["cursor"].rowcount == 1:
            # Keep the row locked until the other UPDATE has taken its snapshot.
            self.pause("locked")
        return result

    def transfer(self, key, **params):
        assert params == dict(seller="seller", amount=100, charge_id="ch_pi_1")
        reference = self.bank.transfer(key, **params)
        self.key = key
        reply = self.pause("sent")
        if reply == "timeout":
            raise TimeoutError
        return "" if reply == "empty" else reference

    def run(self):
        try:
            payout = Payout.objects.get(pk=self.pk)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                self.pid = cursor.fetchone()[0]
            self.pause("loaded")
            with connection.execute_wrapper(self.after_update):
                if self.action == "start":
                    payout.transfer(self)
                elif self.action == "retry":
                    payout.transfer.retry(payout.state_key, self)
                elif self.action == "verify":
                    payout.verify(self.bank)
                elif self.action == "reject":
                    # No transfer_id. The commit hook must roll back the UPDATE.
                    payout.transfer.reconcile(payout.state_key)
                else:
                    raise AssertionError(self.action)
        except (ConcurrentTransition, TimeoutError) as exc:
            self.events.put(type(exc))
        except BaseException as exc:
            self.events.put(exc)
        else:
            self.events.put("done")
        finally:
            connection.close()

    def expect(self, expected):
        event = self.events.get(timeout=10)
        if isinstance(event, BaseException):
            raise event
        assert event == expected, (self.action, event, expected)


def wait_for_blocker(holder, waiter):
    assert holder.pid != waiter.pid
    deadline = monotonic() + 10
    with connection.cursor() as cursor:
        while True:
            cursor.execute("SELECT pg_blocking_pids(%s)", [waiter.pid])
            if holder.pid in cursor.fetchone()[0]:
                return
            if not waiter.events.empty():
                waiter.expect("blocked")
            if monotonic() > deadline:
                raise AssertionError("The second payout UPDATE never blocked")
            sleep(0.001)


@st.composite
def schedules(draw):
    """Generate races that keep the claim open, then one that finishes it."""
    pairs = []
    in_flight = True
    last = draw(st.integers(0, 5))
    for step in range(last + 1):
        choices = {}
        actions = ("retry", "verify", "reject") + (REPLIES if in_flight else ())
        for first, second in product(actions, repeat=2):
            if first in REPLIES and second in REPLIES:
                continue  # Only one request is outstanding.
            outcome = second if first in ROLLBACKS else first
            if (outcome in COMPLETIONS) == (step == last):
                choices[first, second] = outcome
        pair = draw(st.sampled_from(list(choices)))
        pairs.append(pair)
        in_flight = choices[pair] == "retry"
    return pairs


class GeneratedPayoutTests(TransactionTestCase):
    def race(self, first, second, sender):
        """The first action holds the lock. The second must wait for it."""

        def worker(action):
            if action in REPLIES:
                return sender
            instance = Worker(self.payout.pk, self.bank, action)
            instance.start()
            self.workers.append(instance)
            instance.expect("loaded")
            return instance

        if sender and first not in REPLIES and second not in REPLIES:
            sender.commands.put("timeout")
            sender.expect(TimeoutError)

        holder, waiter = worker(first), worker(second)
        holder.commands.put(first)
        holder.expect("locked")
        waiter.commands.put(second)
        wait_for_blocker(holder, waiter)

        # On rollback the waiting write must still match the original row.
        for current, action in ((holder, first), (waiter, second)):
            current.commands.put("resume")
            if action in ROLLBACKS:
                with self.assertRaisesRegex(
                    ValueError, "The provider returned no reference"
                ):
                    current.expect("done")
                if current is holder:
                    waiter.expect("locked")
            else:
                if current is holder:
                    waiter.expect(ConcurrentTransition)
                return current, action
        return None, None

    def exercise(self, schedule):
        version = calls = 0
        sender = key = None
        for first, second in [("start", "start"), *schedule]:
            winner, action = self.race(first, second, sender)
            sender = None
            if winner:
                version += 1
            if action in ("start", "retry"):
                # Check the committed claim from an independent connection
                # before allowing the transfer call to return.
                sender = winner
                sender.expect("sent")
                calls += 1
                if key is None:
                    key = sender.key
                    self.assertTrue(key)
                self.assertEqual(sender.key, key)
            paid = action in COMPLETIONS
            if paid:
                winner.expect("done")

            self.payout.refresh_from_db()
            row = self.payout
            actual = StateData(
                row.state, row.state_version, row.state_key, row.state_transition
            )
            expected = (
                StateData("transferred", version)
                if paid
                else StateData("pending", version, key, "transfer")
            )
            self.assertEqual(actual, expected)
            self.assertEqual(row.transfer_id, "tr_" + key if paid else "")
            self.assertEqual(self.bank.calls("seller"), calls)
            self.assertEqual(self.bank.effects(), 2)  # One capture and one transfer.
        self.assertTrue(paid)

    def test_payout(self):
        @settings(
            max_examples=int(os.environ.get("DJANGO_FSM_STATEFUL_EXAMPLES", "50")),
            deadline=None,
        )
        @example(schedule=[("retry", "retry"), ("retry", "reply"), ("verify", "retry")])
        @example(
            schedule=[("empty", "retry"), ("retry", "verify"), ("empty", "verify")]
        )
        @example(
            schedule=[("reject", "empty"), ("retry", "retry"), ("reply", "verify")]
        )
        @given(schedule=schedules())
        def check(schedule):
            self.bank.reset()
            self.workers = []
            order = Order.objects.create(intent="pi_1", shares={"seller": 100})
            try:
                order.capture(self.bank)
                order.prepare_payouts()
                self.payout = order.payouts.get()
                self.exercise(schedule)
            finally:
                # Release all gates before joining a worker blocked on a peer.
                for worker in self.workers:
                    worker.commands.put("stop")
                for worker in self.workers:
                    worker.join(timeout=10)
                    self.assertFalse(worker.is_alive())
                # Each example commits its own rows in this TransactionTestCase.
                order.payouts.all().delete()
                order.events.all().delete()
                order.delete()

        with TemporaryDirectory() as directory:
            self.bank = Receiver(Path(directory))
            check()
