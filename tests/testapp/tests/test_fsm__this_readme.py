"""The README quick-start example: ``this`` references on a Django model."""

from django.contrib.auth.models import User
from django.db import models
from django.test import TestCase
from django_fsm import FSMField, can_proceed, has_transition_perm, this, transition


class ThisBlogPost(models.Model):
    state = FSMField(default="draft", protected=True)
    text = models.TextField()

    class Meta:
        app_label = "testapp"
        managed = False

    @transition(
        field=state, source="draft", target="published", conditions=[this.can_publish]
    )
    def publish(self):
        pass

    @transition(
        field=state, source="published", target="hidden", permission=this.can_hide
    )
    def hide(self):
        pass

    def can_publish(self):
        return len(self.text) >= 300

    def can_hide(self, user):
        return user.is_staff


class Test(TestCase):
    def test_condition_resolved_from_method_declared_later(self):
        self.assertFalse(can_proceed(ThisBlogPost(text="short").publish))

        post = ThisBlogPost(text="x" * 300)
        self.assertTrue(can_proceed(post.publish))
        post.publish()
        self.assertEqual(post.state, "published")

    def test_permission_resolved_from_method_declared_later(self):
        post = ThisBlogPost(text="x" * 300)
        post.publish()

        staff = User(username="staff", is_staff=True)
        visitor = User(username="visitor", is_staff=False)
        self.assertTrue(has_transition_perm(post.hide, staff))
        self.assertFalse(has_transition_perm(post.hide, visitor))
