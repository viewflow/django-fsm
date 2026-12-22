"""python -S -m tests.durable.async_webhook

One immutable webhook, a lost acknowledgement and a new worker. The receiver
deduplicates by key. Without that guarantee, verify delivery before recovery.
"""

import asyncio
from contextlib import closing
from dataclasses import astuple
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from django_fsm import State, StateData


class Receiver:
    def __init__(self) -> None:
        self.requests = 0
        self.deliveries: dict[str, str] = {}

    async def post(self, payload: str, *, key: str) -> None:
        self.requests += 1
        if self.deliveries.setdefault(key, payload) != payload:
            raise ValueError("Key reused with different payload")
        if self.requests == 1:
            raise TimeoutError("Acknowledgement lost after delivery")


class Webhook:
    state = State(str, default="ready", durable=True)

    def __init__(self, path: Path) -> None:
        self.path = path

    @state.getter()
    async def load(self) -> StateData:
        def read() -> StateData:
            with closing(sqlite3.connect(self.path)) as db:
                return StateData(*db.execute("SELECT * FROM webhook").fetchone())

        return await asyncio.to_thread(read)

    @state.setter()
    async def save(
        self, previous: StateData, current: StateData, transition: str
    ) -> None:
        def commit() -> None:
            with closing(sqlite3.connect(self.path)) as db, db:
                updated = db.execute(
                    """UPDATE webhook SET state=?, version=?, key=?, method=?
                       WHERE state=? AND version=? AND key IS ? AND method IS ?""",
                    (*astuple(current), *astuple(previous)),
                )
                if updated.rowcount != 1:
                    raise RuntimeError("Stale webhook")

        await asyncio.to_thread(commit)

    @state.transition(source="ready", target="sent")
    async def send(self, receiver: Receiver) -> None:
        await receiver.post("order-42-paid", key=await self.send.akey())


async def deliver(path: Path) -> None:
    receiver = Receiver()
    try:
        await Webhook(path).send(receiver)
    except TimeoutError:
        # Only retry once the first attempt has stopped. Both workers
        # send the same payload and the receiver still remembers the key.
        worker = Webhook(path)
        record = await worker.load()
        if record.transition != "send" or record.key is None:
            raise
        await worker.send.aretry(record.key, receiver)
        state = await Webhook.state.aget(worker)
        print(
            f"requests={receiver.requests} deliveries={len(receiver.deliveries)} state={state}"
        )


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        path = Path(directory) / "app.db"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE webhook(state, version, key, method)")
            db.execute("INSERT INTO webhook VALUES ('ready', 0, NULL, NULL)")
        asyncio.run(deliver(path))
