import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

SECRET_KEY = "local-demo-only"
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "web"]
INSTALLED_APPS = ["tests.simple_livekit", "django.contrib.staticfiles"]
ROOT_URLCONF = "tests.simple_livekit.views"
MIDDLEWARE = ["django.middleware.csrf.CsrfViewMiddleware"]
TEMPLATES = [
    {"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True}
]
STATIC_URL = "static/"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
OUTPUT = Path(os.environ.get("RECORDING_OUTPUT", "/out"))

DATABASES: dict[str, dict[str, object]] = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ.get("RECORDING_DB", "/data/studio.sqlite3"),
    }
}

# Only the test runner creates the directory shared with the crash process.
if "test" in sys.argv:
    temp = TemporaryDirectory()
    DATABASES["default"]["TEST"] = {"NAME": str(Path(temp.name) / "test.sqlite3")}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "loggers": {
        "django.request": {
            "handlers": ["console"],
            "level": "ERROR",
            "propagate": False,
        }
    },
}
