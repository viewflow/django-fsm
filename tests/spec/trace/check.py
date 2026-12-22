"""Project the two-worker tests onto the variables of durable.tla."""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from django_fsm import StateData
from tests.durable.test_threaded import Race, cases, exercise


class RecordedRace(Race):
    def __init__(self, *args):
        super().__init__(*args)
        self.trace = [self.snapshot()]

    def step(self, action, i):
        super().step(action, i)
        state = self.snapshot()
        # Returning a response before the write is internal to a waiting worker.
        if state != self.trace[-1]:
            self.trace.append(state)

    def snapshot(self):
        store = self.store

        def row(record):
            return {
                "value": record.value,
                "version": record.version,
                "key": self.keys.index(record.key) + 1 if record.key else 0,
                "transition": record.transition or "",
            }

        def worker(w):
            if w is None:
                return {"phase": "idle", "snapshot": row(StateData("pending"))}
            phase = w.phase
            if phase == "finish":
                phase = "loaded" if w.action == "reconcile" else "waiting"
            if phase == "claim":
                phase = "loaded"
            return {"phase": phase, "snapshot": row(w.record)}

        ops = []
        for key in self.keys:
            claims = [r for r in store.writes if r.key == key]
            ops.append(
                {
                    "method": claims[0].transition,
                    "result": store.results.get(key, ""),
                    "closedBy": store.closed_by.get(key, ""),
                    "versions": [r.version for r in claims],
                    "sends": sum(r.key == key for r in store.calls),
                    "effects": store.effects.count(key),
                }
            )
        return {
            "row": row(store.row),
            "workers": list(map(worker, self.workers)),
            "requests": list(map(row, store.pending.values())),
            "ops": ops,
        }


def generate():
    traces = []

    @settings(max_examples=100, derandomize=True, deadline=None)
    @given(data=st.data(), case=cases)
    def record(data, case):
        race = RecordedRace(*case)
        exercise(race, data)
        traces.append(race.trace)

    record()
    assert traces
    return traces


def negative_controls():
    # Remove the claim from a real run. The receiver sees a request without
    # a durable key, or the application marks the charge paid without I/O.
    race = RecordedRace()
    try:
        for action in ("start", "claim", "ready", "deliver", "waiting", "finish"):
            race.step(action, 1 if action == "deliver" else 0)
    finally:
        race.close()
    initial, loaded, _, waiting, _, paid = race.trace
    yield (
        "send without claim",
        [initial, loaded, dict(waiting, row=loaded["row"], ops=[])],
    )
    yield (
        "commit without charge",
        [initial, loaded, dict(paid, row=dict(paid["row"], version=1), ops=[])],
    )


def check(jar):
    spec = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        for source in (
            spec.parent / "durable.tla",
            spec / "TraceSpec.tla",
            spec / "TraceSpec.cfg",
        ):
            shutil.copy(source, work)

        def replay(traces):
            (work / "runs.json").write_text(json.dumps(traces))
            return subprocess.run(
                ["java", "-Xmx1g", "-jar", jar, "-workers", "1", "TraceSpec.tla"],
                cwd=work,
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=120,
            )

        traces = generate()
        result = replay(traces)
        if result.returncode:
            raise SystemExit(result.stdout)
        print(f"TLC accepted {len(traces)} schedules")
        for name, trace in negative_controls():
            result = replay([trace])
            if not result.returncode or "Deadlock reached" not in result.stdout:
                raise SystemExit(f"Expected TLC to reject {name}\n{result.stdout}")
            print(f"TLC rejected {name}")


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve())
