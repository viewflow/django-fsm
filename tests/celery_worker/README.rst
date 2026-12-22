Celery loses a shipping task
============================

Read ``models.py`` for the two transitions and ``tasks.py`` for scheduling.
Each task gets an order ID. After ``order.charge()`` saves the receipt,
the task queues shipping. The worker accepts that message and exits before
calling ``order.ship()``. The order stays paid.

Run ``rescan()`` periodically from your scheduler. The demo runs it twice
before starting a new worker. Both messages arrive, but only the first
finds a paid order ready to ship. The test also covers a crash after the
bank accepts a charge. Only retry with the original key after the old
worker has stopped and while the provider still deduplicates that key.

The demo runs a Celery solo worker in a child process. A temporary filesystem
broker and the simulated services in ``services.py`` keep it local.
Run from the repository root.

.. code-block:: console

    python -m pip install 'Django==6.0.*' 'celery>=5.5,<6'
    python -m tests.celery_worker.demo
    python -m django test tests.celery_worker --settings=tests.celery_worker.settings
