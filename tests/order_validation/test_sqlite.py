from unittest.mock import patch

from django_fsm import ConcurrentTransition, RecoveryConflict, TransitionConditionsUnmet
from tests.example_support import ExampleTestCase
from .demo import confirm, run_checks, start_review


class ValidationTests(ExampleTestCase):
    def test_delayed_and_duplicate_reply(self):
        review = start_review()
        self.remote.timeout = "fraud"
        run_checks(review)
        self.assertFalse(review.approve.can_proceed())
        self.assertEqual(review.checks.filter(state="passed").count(), 2)
        run_checks(review)
        check = review.checks.get(service="fraud")
        key = check.state_key
        confirm(check, key)
        review.approve()
        check.refresh_from_db()
        with self.assertRaises(RecoveryConflict):
            confirm(check, key)
        review.refresh_from_db()
        self.assertEqual((review.state, review.state_version), ("approved", 1))
        self.assertFalse(review.approve.can_proceed())
        for service in review.required:
            self.assertEqual(len(self.remote.calls(service)), 1)

    def test_failed_inventory_blocks_approval(self):
        review = start_review()
        self.remote.decline = "inventory"
        run_checks(review)
        self.assertEqual(review.checks.get(service="inventory").state, "failed")
        with self.assertRaises(TransitionConditionsUnmet):
            review.approve()

    def test_missing_check_blocks_approval(self):
        review = start_review()
        review.checks.get(service="details").delete()
        run_checks(review)
        self.assertFalse(review.approve.can_proceed())

    def test_check_disappears_after_condition(self):
        review = start_review()
        run_checks(review)
        passed = review.passing_review()

        def queries():
            yield passed  # Condition
            review.checks.get(service="details").delete()
            yield passed  # Guard

        with patch.object(review, "passing_review", side_effect=queries()):
            with self.assertRaises(ConcurrentTransition):
                review.approve()
        review.refresh_from_db()
        self.assertEqual(review.state, "pending")
