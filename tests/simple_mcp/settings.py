import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

SECRET_KEY = "local-demo-only"
ALLOWED_HOSTS = ["localhost", "127.0.0.1"]
INSTALLED_APPS = ["tests.simple_mcp", "django.contrib.staticfiles"]
ROOT_URLCONF = "tests.simple_mcp.views"
MIDDLEWARE = [
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
]
TEMPLATES = [
    {"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True}
]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
STATIC_URL = "/static/"
UI = Path(".simple-mcp/node_modules").resolve()
STATICFILES_DIRS = (
    [
        ("material", UI / "advanced-material-web/cdn"),
        ("material", UI / "advanced-material-web/css"),
        ("icons", UI / "material-symbols"),
        ("font", UI / "@fontsource-variable/manrope/files"),
    ]
    if UI.is_dir()
    else []
)

SANDBOX = os.environ.get("SIMPLE_MCP_SANDBOX") == "1"
HOME = Path(os.environ.get("SIMPLE_MCP_DIR", ".simple-mcp")).resolve()
if "test" in sys.argv:
    TEMP_HOME = TemporaryDirectory()
    HOME = Path(TEMP_HOME.name)
    SANDBOX = False
DATA = HOME / ("sandbox" if SANDBOX else "offline")
DATA.mkdir(parents=True, exist_ok=True)
DATABASES: dict[str, dict[str, object]] = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": DATA / "desk.sqlite3",
    }
}
if "test" in sys.argv:
    DATABASES["default"]["TEST"] = {"NAME": DATA / "desk.sqlite3"}
