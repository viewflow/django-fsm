"""Standalone examples run from both a checkout and a source distribution."""

from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]


class ExampleTests(unittest.TestCase):
    def run_example(self, name):
        example = Path(__file__).with_name(name)
        self.assertTrue(example.is_file(), str(example))
        result = subprocess.run(
            [sys.executable, "-S", "-m", f"tests.durable.{example.stem}"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_durable_payment_restart(self):
        output = self.run_example("durable_payment.py")
        self.assertEqual(output.strip(), "calls=2 charges=1 receipts=1")

    def test_payment_recovery(self):
        output = self.run_example("payment_recovery.py")
        for label in ("retry", "reconciled", "unresolved"):
            self.assertIn(label, output)

    def test_payment_flow_restart(self):
        output = self.run_example("payment_flow.py")
        for label in ("before", "after"):
            self.assertIn(label, output)

    def test_async_webhook(self):
        output = self.run_example("async_webhook.py")
        self.assertEqual(output.strip(), "requests=2 deliveries=1 state=sent")

    def test_sdist_ships_examples(self):
        manifest = (ROOT / "MANIFEST.in").read_text()
        self.assertRegex(manifest, r"(?m)^(graft|recursive-include)\s+tests\b")
