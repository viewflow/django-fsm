import os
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
OUTPUT = Path("/out")
# The crash test opens the same SQLite database from another process.
temp = TemporaryDirectory()
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ.get("RECORDING_DB", "/data/studio.sqlite3"),
        "TEST": {"NAME": str(Path(temp.name) / "test.sqlite3")},
    }
}
