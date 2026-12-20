"""A local broker shared by the publisher and the Celery worker."""

from celery import Celery
from django.conf import settings

folder = settings.BROKER_FOLDER
app = Celery("orders", broker="filesystem://")
app.conf.update(
    broker_transport_options={
        "data_folder_in": str(folder),
        "data_folder_out": str(folder),
        "control_folder": str(folder / "control"),
        "polling_interval": 0.05,
    },
    worker_enable_remote_control=False,
    task_ignore_result=True,
)
