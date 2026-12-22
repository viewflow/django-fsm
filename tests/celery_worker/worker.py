"""A bounded Celery worker for the demo and tests."""

import os
from queue import Queue
import sys

import django
from celery.contrib.testing.worker import start_worker
from celery.signals import task_postrun, task_prerun


def main():
    django.setup()
    from .tasks import app

    completed = Queue()

    @task_prerun.connect(weak=False)
    def interrupt(sender, **kwargs):
        if sender.name == os.environ.get("FSM_CRASH_BEFORE"):
            os._exit(17)  # Celery accepted the message, the task body hasn't run.

    @task_postrun.connect(weak=False)
    def record(state, **kwargs):
        completed.put(state)

    with start_worker(app, pool="solo", perform_ping_check=False, loglevel="ERROR"):
        for _ in range(int(sys.argv[1])):
            state = completed.get(timeout=15)
            if state != "SUCCESS":
                raise RuntimeError(f"Task finished with {state}")


if __name__ == "__main__":
    main()
