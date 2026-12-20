from django_fsm import RecoveryConflict, TransitionConditionsUnmet
from tests.example_support import ExampleTestCase
from .demo import confirm, run_checks, start_review


class ValidationTests(ExampleTestCase):
    def test_delayed_and_duplicate_reply(self):
        review = start_review()
        self.remote.timeout = "fraud"
        run_checks(review, self.remote)
        self.assertFalse(review.approve.can_proceed())
        self.assertEqual(review.checks.filter(state="passed").count(), 2)
        run_checks(review, self.remote)
        check = review.checks.get(service="fraud")
        key = check.state_key
        confirm(check, key, self.remote)
        review.approve()
        check.refresh_from_db()
        with self.assertRaises(RecoveryConflict):
            confirm(check, key, self.remote)
        review.refresh_from_db()
        self.assertEqual((review.state, review.state_version), ("approved", 1))
        self.assertFalse(review.approve.can_proceed())
        for service in review.required:
            self.assertEqual(len(self.remote.calls(service)), 1)

    def test_failed_inventory_blocks_approval(self):
        review = start_review()
        self.remote.decline = "inventory"
        run_checks(review, self.remote)
        self.assertEqual(review.checks.get(service="inventory").state, "failed")
        with self.assertRaises(TransitionConditionsUnmet):
            review.approve()

    def test_missing_check_blocks_approval(self):
        review = start_review()
        review.checks.get(service="details").delete()
        run_checks(review, self.remote)
        self.assertFalse(review.approve.can_proceed())
