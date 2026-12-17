"""#311. Crash before and after committing charge in a separate process."""

import os
from pathlib import Path
import subprocess
import sys
import unittest


class ExampleTests(unittest.TestCase):
    def test_ac8_restart(self):
        root = Path(__file__).resolve().parents[1]
        example = root / "examples/payment_flow.py"
        self.assertTrue(example.exists())
        result = subprocess.run(
            [sys.executable, "-S", str(example)],
            cwd=root,
            env=dict(os.environ, PYTHONPATH=str(root)),
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for label in ("before", "after"):
            self.assertIn(label, result.stdout)
