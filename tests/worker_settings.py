"""The demo, test runner and child workers share temporary files."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.example_support import Receiver

SECRET_KEY = "worker-examples"
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

if "FSM_WORKER_DB" in os.environ:
    DATABASE_PATH = Path(os.environ["FSM_WORKER_DB"])
else:
    directory = TemporaryDirectory()
    DATABASE_PATH = Path(directory.name) / "app.sqlite3"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": DATABASE_PATH,
        "TEST": {"NAME": str(DATABASE_PATH.with_name("test.sqlite3"))},
    }
}
EXAMPLE_RECEIVER = Receiver(
    os.environ.get("FSM_RECEIVER", DATABASE_PATH.with_name("receiver.sqlite3"))
)
EXAMPLE_RECEIVER.crash = os.environ.get("FSM_CRASH_AFTER")
