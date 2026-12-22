from tests.worker_settings import *

INSTALLED_APPS = ["tests.django_tasks", "django_tasks_db"]
TASKS = {"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}}
