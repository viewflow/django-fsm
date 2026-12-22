# -*- coding: utf-8 -*-
import os
import sys
from django.core.management import execute_from_command_line

PROJECT_ROOT = os.path.dirname(os.path.abspath(os.path.dirname(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(PROJECT_ROOT))

if __name__ == "__main__":
    # The example apps run separately with their own settings.
    if sys.argv[1:] in ([], ["test"]):
        sys.argv[1:] = ["test", "testapp", "django_fsm.tests"]

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")
    execute_from_command_line(sys.argv)
