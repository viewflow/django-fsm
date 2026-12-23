"""Django serves the UI and receives webhooks even while the worker is down."""

import sys

import django
from django.core.management import call_command

if __name__ == "__main__":
    django.setup()
    from . import views, worker

    if sys.argv[1:] == ["worker"]:
        worker.run()
    else:
        call_command("migrate", run_syncdb=True, interactive=False)
        views.restart()
        call_command(
            "runserver", "0.0.0.0:8000", use_reloader=False, insecure_serving=True
        )
