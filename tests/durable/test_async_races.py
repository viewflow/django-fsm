"""Generate two-worker schedules at actual storage and dispatch boundaries."""

import asyncio
from importlib.util import find_spec
import os
import unittest

from django_fsm import StateData
from .test_async import Payment, Stale, Store

if find_spec("hypothesis") is None:
    raise unittest.SkipTest("Install Hypothesis for async race tests")

from hypothesis import given, settings, strategies as st


class Worker(Payment):
    """Stop at each await point until the test advances this worker."""

    async def checkpoint(self, name):
        self.events.append(name)
        self.resume.clear()
        self.paused.set()
        await self.resume.wait()

    async def run(self, key, reconcile):
        try:
            if key is None:
                await self.charge()
            elif reconcile:
                await self.charge.areconcile(key)
            else:
                await self.charge.aretry(key)
        except (Stale, asyncio.CancelledError):
            pass
        finally:
            self.paused.set()


async def race(order, cancel_at, actions):
    store = Store()
    workers = [Worker(store), Worker(store)]
    key = None
    if actions != "fresh":
        key = "original"
        store.record = StateData("pending", 1, key, "charge")
    initial = store.record
    tasks = [
        asyncio.create_task(worker.run(key, actions == "verify" and i == 1))
        for i, worker in enumerate(workers)
    ]
    # Both getters take the same snapshot. Each subsequent step runs exactly
    # one worker until its next checkpoint, including the setter task.
    async with asyncio.timeout(5):
        for worker in workers:
            await worker.paused.wait()
        while not all(task.done() for task in tasks):
            i = order & 1
            order >>= 1
            if tasks[i].done():
                i = 1 - i
            worker = workers[i]
            worker.paused.clear()
            if worker.events[-1] == cancel_at[i]:
                tasks[i].cancel()
            worker.resume.set()
            await worker.paused.wait()
    await asyncio.gather(*tasks)

    # A conditional write from either snapshot invalidates the other.
    assert not Payment.state._persistence.active
    assert len(store.calls) <= 1
    assert len(store.writes) <= 2
    if not store.writes:
        assert not store.calls and store.record == initial
        assert all(phase in ("read", "condition", "body") for phase in cancel_at)
        return
    first, closed_by = store.writes[0]
    assert closed_by == "charge"
    if not first.key:
        assert actions == "verify" and not store.calls and len(store.writes) == 1
        assert first == StateData("paid", 2)
    else:
        assert first == StateData(
            "pending", initial.version + 1, key or first.key, "charge"
        )
        assert store.calls in ([], [first.key])
        if len(store.writes) == 2:
            assert store.calls == [first.key]
            assert store.writes[1] == (StateData("paid", first.version + 1), "charge")
    assert store.record == store.writes[-1][0]
    for worker, phase in zip(workers, cancel_at):
        assert worker.events.count("claim committed") <= 1
        if phase in worker.events and phase in (
            "claim",
            "claim committed",
            "before send",
        ):
            assert "accepted" not in worker.events
        if phase == "accepted" and phase in worker.events:
            assert "completion" not in worker.events
        if phase in ("completion", "completion committed"):
            assert "notify" not in worker.events
        if "accepted" in worker.events:
            assert worker.events.index("claim committed") < worker.events.index(
                "accepted"
            )
        if "notify" in worker.events:
            assert worker.events.index("completion committed") < worker.events.index(
                "notify"
            )


cancel = st.sampled_from(
    [
        None,
        "read",
        "condition",
        "body",
        "claim",
        "claim committed",
        "before send",
        "accepted",
        "completion",
        "completion committed",
        "notify",
    ]
)


class RaceTests(unittest.TestCase):
    @settings(
        max_examples=int(os.environ.get("DJANGO_FSM_STATEFUL_EXAMPLES", "100")),
        deadline=None,
    )
    @given(
        st.integers(0, 2**20 - 1),
        st.tuples(cancel, cancel),
        st.sampled_from(["fresh", "retry", "verify"]),
    )
    def test_interleavings(self, order, cancel_at, actions):
        asyncio.run(race(order, cancel_at, actions))
