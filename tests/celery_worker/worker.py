"""A bounded Celery worker for the demo and tests."""

from contextlib import AbstractContextManager
import os
from queue import Queue
import sys
from typing import cast

import django
from celery import Task
from celery.contrib.testing.worker import start_worker
from celery.signals import task_postrun, task_prerun


def main() -> None:
    django.setup()
    from .tasks import app

    completed: Queue[str] = Queue()

    @task_prerun.connect(weak=False)
    def interrupt(sender: Task, **kwargs: object) -> None:
        if sender.name == os.environ.get("FSM_CRASH_BEFORE"):
            os._exit(17)  # Celery accepted the message, the task body hasn't run.

    @task_postrun.connect(weak=False)
    def record(state: str, **kwargs: object) -> None:
        completed.put(state)

    # Celery annotates the generator as Iterable before applying @contextmanager.
    worker = start_worker(app, pool="solo", perform_ping_check=False, loglevel="ERROR")
    with cast(AbstractContextManager[object], worker):
        for _ in range(int(sys.argv[1])):
            state = completed.get(timeout=15)
            if state != "SUCCESS":
                raise RuntimeError(f"Task finished with {state}")


if __name__ == "__main__":
    main()
