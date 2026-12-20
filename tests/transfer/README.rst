Transfer with compensation
==========================

Read models.py for the debit, credit and refund transitions. In demo.py
the destination accepts a credit but loses the reply. The worker verifies
the amount and debit reference, then reconciles without sending money again.

A second transfer gets a definitive rejection. The worker records the
rejection through via=transfer.reject and refunds using a new key. The tests
also cover missing evidence and an amount mismatch.

The transitions import the bank operations from services.py. The same
module provides a separate lookup to verify a credit by operation key.

Run from the repository root with Django installed. Both the app and the
fake receiver use temporary SQLite databases. No network access is needed.

.. code-block:: console

    python -m tests.transfer.demo
    python -m django test tests.transfer --settings=tests.example_settings
