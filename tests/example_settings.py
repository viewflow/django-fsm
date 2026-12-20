"""SQLite test settings for the four standalone Django examples."""

from pathlib import Path
from tempfile import TemporaryDirectory

SECRET_KEY = "examples"
INSTALLED_APPS = [
    "tests.checkout",
    "tests.transfer",
    "tests.webhooks",
    "tests.order_validation",
]
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

# A child process must be able to reopen the same committed database.
directory = TemporaryDirectory()
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
        "TEST": {"NAME": str(Path(directory.name) / "examples.sqlite3")},
    }
}
