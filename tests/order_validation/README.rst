Order approval with delayed replies
===================================

Read models.py for independent checks and the order approval condition.
In demo.py the fraud response is delayed. Inventory and order details can
finish independently. Approval stays unavailable until the worker verifies
the missing response. The condition checks availability for the caller.
The guard repeats the same check inside the approval update in case a
required row disappeared in the meantime.

The tests exercise a duplicate reply, a failed inventory check and a missing
check. The demo uses a sequential worker to make the order of events visible.
The checks live on separate rows and can run in different workers.

The validate transition imports run_check from services.py. Each check
selects the service using the name stored on its row.

Run from the repository root with Django installed. Both the app and the
fake receiver use temporary SQLite databases. No network access is needed.

.. code-block:: console

    python -m tests.order_validation.demo
    python -m django test tests.order_validation --settings=tests.example_settings
