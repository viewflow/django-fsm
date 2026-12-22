"""SQLite test settings for the four standalone Django examples."""

from pathlib import Path
from tempfile import TemporaryDirectory

SECRET_KEY = "examples"
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.messages",
    "django.contrib.sessions",
    "tests.checkout",
    "tests.transfer",
    "tests.webhooks",
    "tests.order_validation",
]
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

ROOT_URLCONF = "tests.checkout.urls"
MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
]
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    }
]

# A child process must be able to reopen the same committed database.
directory = TemporaryDirectory()
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
        "TEST": {"NAME": str(Path(directory.name) / "examples.sqlite3")},
    },
    "replica": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
}
