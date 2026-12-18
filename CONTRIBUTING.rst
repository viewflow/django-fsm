Development and Contributing
============================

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

Hypothesis compares persistent transitions with a reference model after each
step. CI runs up to 200 sequences of 30 steps per standalone Python version.
For a longer local run, increase the number of examples.

.. code-block:: console

    DJANGO_FSM_STATEFUL_EXAMPLES=5000 python -m unittest tests.durable.test_stateful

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

The package includes ``py.typed``. The core and consumer examples are checked
with mypy and pyright:

.. code-block:: console

    python -m pip install -e '.[test,typing]'
    python -m mypy
    pyright
    PYTHONPATH=.:tests python -m mypy --config-file tests/typing/mypy-plugin.ini tests/typing/usage.py
