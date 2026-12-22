Development and Contributing
============================

Before opening a pull request
-----------------------------

Please open a `GitHub issue <https://github.com/viewflow/django-fsm/issues>`_
and discuss the proposed change with the maintainers before submitting a
pull request. If an issue already exists, join the discussion there.
Link the issue in your pull request.

Before merging a pull request
-----------------------------

django-fsm is available under open source and commercial terms. Each
external contributor must sign the `Contributor License Agreement
<CLA.rst>`_ (CLA) for each pull request, including tests and documentation.
You retain ownership and allow Mikhail Podgurskiy to license your work
under both sets of terms. Reporting a bug or discussing an idea requires
no signature.

1. Identify any third-party material, its source, license and notices.
   Confirm that you have any required employer or client permission.
2. Open ``CLA.rst`` on the upstream ``master`` branch and press **y** on
   GitHub to get a link pinned to that commit.
3. Follow the acceptance instructions in the agreement. Each contributor
   signs in a separate comment. A commit sign-off alone is insufficient.
   The pull request template has a comment you can copy. It must contain
   the pinned link and the sentence "I agree to the django-fsm Contributor
   License Agreement version 1.0".

The ``CLA`` check on the pull request turns green when every commit author
who is not a maintainer has posted such a comment, and the link points to
``CLA.rst`` version 1.0 in this repository. Commits whose author is not
linked to a GitHub account, and ``Co-authored-by`` trailers, are listed in
the check's summary for manual review.

Before merging, maintainers still verify each signer's name, the authority
to sign for an organization and any third-party material against the final
changes. When a pull request is merged, the check stores the signature
comments with their URLs, accounts, timestamps, the agreement commit and the
merged commit in the ``cla-signatures`` branch.

Running Tests
-------------

.. code-block:: console

    python -m pip install -e '.[test]'
    python tests/manage.py test testapp django_fsm.tests

The pure-Python API has to work without Django. That is checked in an
environment without it:

.. code-block:: console

    python -m pip install . 'hypothesis>=6.100'
    python -m unittest tests.test_standalone
    python -m unittest discover -s tests/durable -t .

Hypothesis compares durable transitions with a reference model after each
step. For each standalone Python version, CI runs up to 200 sequences of
30 steps and up to 200 two-worker schedules. For a longer local run,
increase the number of examples.

.. code-block:: console

    DJANGO_FSM_STATEFUL_EXAMPLES=5000 python -m unittest tests.durable.test_stateful
    DJANGO_FSM_STATEFUL_EXAMPLES=5000 python -m unittest tests.durable.test_threaded

The threaded test uses two workers and schedules their requests and writes
separately. See ``tests/spec/README.md`` for replaying executions against
the TLA+ specification.

The Django suite also runs up to 100 sequences of 15 steps on two copies
of one payment. It checks retries, reconciliation, commit hook rollbacks,
ordinary saves and refreshes against the stored payment and invoice.
To run more examples with Django installed, use the same environment variable.

.. code-block:: console

    DJANGO_FSM_STATEFUL_EXAMPLES=1000 python tests/manage.py test testapp.tests.test_durable_field_stateful

The ``marketplace-postgres`` job also runs up to 50 generated payout
schedules. Two workers use separate PostgreSQL connections. The test waits
until PostgreSQL reports that the second write is blocked by the first,
then lets the first transaction commit or roll back. After each race it
checks the stored payout and the receiver's log. Retries may send the
same request again, but the seller must receive exactly one transfer.

The same job tests async durable fields. It waits for two asyncio tasks
on independent connections to reach the same row lock and checks that
only one task calls the provider. It also cancels a task between the
conditional update and commit on each write.

For a longer run, point ``PGHOST``, ``PGPORT``, ``PGUSER`` and ``PGPASSWORD``
at a test server where the user can create databases.

.. code-block:: console

    python -m pip install -e '.[test]' 'psycopg[binary]>=3.2'
    python -m django test tests.testapp.tests.test_async_durable_field --settings=tests.marketplace.postgres_settings
    DJANGO_FSM_STATEFUL_EXAMPLES=1000 python -m django test tests.marketplace.test_postgres_stateful --settings=tests.marketplace.postgres_settings

To test across multiple Python and Django versions using ``tox``:

.. code-block:: console

    tox

Building and Checking Packages
------------------------------

.. code-block:: console

    python -m pip install build twine
    python -m build
    python -m twine check dist/*

Type Checking
-------------

The package includes ``py.typed``. Both mypy and Pyright check the core,
the runnable Python and Django examples, and the calls in ``tests/typing``.
The checks in ``tests/typing`` use ``assert_type`` to catch lost types and treat
unused ignores as errors so an invalid call cannot silently start passing.

The ``typing`` extra requires ``django-stubs>=6.1.3`` to preserve the
decorator type on a custom field. Pyright targets Python 3.11.
With Django 5.2, Pyright uses stubs for the Django 6.0 Tasks example and
warns that it cannot find the source for ``django.tasks``.

.. code-block:: console

    python -m pip install -e '.[test,typing]'
    python -m mypy
    pyright
    PYTHONPATH=.:tests python -m mypy --config-file tests/typing/mypy-plugin.ini tests/typing
