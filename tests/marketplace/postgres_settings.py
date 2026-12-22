"""Use libpq's PGHOST, PGPORT, PGUSER and PGPASSWORD for the test server."""

SECRET_KEY = "marketplace-tests"
INSTALLED_APPS = ["tests.marketplace", "tests.testapp"]
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"
DATABASES = {"default": {"ENGINE": "django.db.backends.postgresql", "NAME": "postgres"}}
