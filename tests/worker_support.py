"""Run actual workers in fresh processes, including the intentional crashes."""

import os
import subprocess
import sys

import django
from django.conf import settings
from django.core.management import call_command
from django.db import connection


def run(package, demo):
    os.environ["DJANGO_SETTINGS_MODULE"] = package + ".settings"
    django.setup()
    call_command("migrate", run_syncdb=True, verbosity=0)
    try:
        demo(settings.EXAMPLE_RECEIVER)
    finally:
        connection.close()


def run_worker(*args, crash_after="", crash_before=""):
    child = subprocess.run(
        [sys.executable, "-m", *args],
        env={
            **os.environ,
            "FSM_WORKER_DB": str(connection.settings_dict["NAME"]),
            "FSM_RECEIVER": str(settings.EXAMPLE_RECEIVER.path),
            "FSM_CRASH_AFTER": crash_after,
            "FSM_CRASH_BEFORE": crash_before,
        },
        timeout=30,
    )
    expected = 17 if crash_after or crash_before else 0
    if child.returncode != expected:
        raise RuntimeError(f"Expected worker exit {expected}, got {child.returncode}")
