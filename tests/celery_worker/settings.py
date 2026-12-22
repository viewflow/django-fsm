import os

from tests.worker_settings import *

# Keep the demo on its local transport even in a configured Celery shell.
for key in (
    "CELERY_BROKER_URL",
    "CELERY_BROKER_READ_URL",
    "CELERY_BROKER_WRITE_URL",
    "CELERY_RESULT_BACKEND",
):
    os.environ.pop(key, None)

INSTALLED_APPS = ["tests.celery_worker"]
BROKER_FOLDER = DATABASE_PATH.parent / "queue"
BROKER_FOLDER.mkdir(exist_ok=True)
