"""Shared test equipment. Only the example's own Django app runs in each demo."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

import django
from django.apps import apps
from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase

from django_fsm import RecoveryConflict, RecoveryRequired


class Declined(Exception):
    """Definitive negative response for the supplied operation key."""

    def __init__(self, key):
        super().__init__(key)
        self.key = key


class Receiver:
    """An independent service that deduplicates requests and can lose replies."""

    def __init__(self, path):
        self.path = path
        self.timeout = self.crash = self.decline = None
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS calls(service, key);
                CREATE TABLE IF NOT EXISTS effects(key PRIMARY KEY, service, payload);
            """)

    def send(self, service, key, **payload):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO calls VALUES (?, ?)", (service, key))
            if service != self.decline:
                db.execute(
                    "INSERT OR IGNORE INTO effects VALUES (?, ?, ?)",
                    (key, service, json.dumps(payload)),
                )
        if service == self.decline:
            raise Declined(key)
        if service == self.crash:
            os._exit(17)  # Receiver committed. Caller never got the reply.
        if service == self.timeout:
            raise TimeoutError
        return self.verify(service, key, **payload)

    def verify(self, service, key, **payload):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT service, payload FROM effects WHERE key=?", (key,)
            ).fetchone()
        if row is None:
            raise RecoveryRequired("No confirmed outcome")
        if row[0] != service or json.loads(row[1]) != payload:
            raise RecoveryConflict("Different request for the same key")
        return f"{service}-{key}"

    def calls(self, service):
        with closing(sqlite3.connect(self.path)) as db:
            return [
                key
                for key, in db.execute(
                    "SELECT key FROM calls WHERE service=? ORDER BY rowid", (service,)
                )
            ]

    def effects(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT count(*) FROM effects").fetchone()[0]


class ExampleTestCase(TransactionTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.remote = Receiver(Path(directory.name) / "receiver.sqlite3")
        override = self.settings(EXAMPLE_RECEIVER=self.remote)
        override.enable()
        self.addCleanup(override.disable)


def crash_worker(package, remote):
    """Wait for the original worker to exit before attempting recovery."""
    child = subprocess.run(
        [
            sys.executable,
            "-m",
            package + ".demo",
            "--worker",
            connection.settings_dict["NAME"],
            remote.path,
        ],
        timeout=20,
    )
    if child.returncode != 17:
        raise RuntimeError(f"Expected a crash, worker returned {child.returncode}")


def configure(package, database, receiver):
    settings.configure(
        INSTALLED_APPS=[package],
        EXAMPLE_RECEIVER=receiver,
        DEFAULT_AUTO_FIELD="django.db.models.AutoField",
        DATABASES={
            "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": database}
        },
    )
    django.setup()


def run(package, demo, worker=None):
    if worker is not None and sys.argv[1:2] == ["--worker"]:
        configure(package, sys.argv[2], Receiver(sys.argv[3]))
        worker(settings.EXAMPLE_RECEIVER)
        return

    with TemporaryDirectory() as directory:
        directory = Path(directory)
        configure(
            package, directory / "app.sqlite3", Receiver(directory / "receiver.sqlite3")
        )
        with connection.schema_editor() as editor:
            for model in apps.get_models():
                editor.create_model(model)
        try:
            demo(settings.EXAMPLE_RECEIVER)
        finally:
            connection.close()
