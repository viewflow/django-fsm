Marketplace payouts
===================

Read models.py for orders and one payout per seller. The order creates
payouts in a commit hook. Each payout checks its authorized amount and
matches the parent charge and allocation in the database.

In demo.py the worker dies after the third seller receives a transfer.
A second worker pays the remaining sellers and verifies the interrupted
transfer. The order settles after one capture and five transfers.

Run from the repository root with Django installed. Both the app and the
fake receiver use temporary SQLite databases. No network access is needed.

.. code-block:: console

    python -m tests.marketplace.demo
    python -m unittest -v tests.marketplace.test_sqlite
