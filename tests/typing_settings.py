"""Load all the example models together for the django-stubs plugin."""

from pathlib import Path
from typing import TYPE_CHECKING

from tests.settings import *

if TYPE_CHECKING:
    from tests.example_support import Receiver

    EXAMPLE_RECEIVER: Receiver
    BROKER_FOLDER: Path

INSTALLED_APPS += (
    "tests.celery_worker",
    "tests.checkout",
    "tests.django_tasks",
    "tests.marketplace",
    "tests.order_validation",
    "tests.transfer",
    "tests.webhooks",
)
