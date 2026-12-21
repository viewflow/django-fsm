"""AC7. Exercise optional sync integrations with valid, writable submissions."""

from enum import Enum
from importlib.util import find_spec
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.admin import AdminSite, ModelAdmin
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db.models import TextChoices
from django.forms.models import BaseModelForm
from django.http import Http404
from django.test import RequestFactory, TestCase

from django_fsm import ConcurrentTransition, State, StateData
from . import passthrough
from .test_fsm__model import Report


class ReportStatus(TextChoices):
    NEW = "new"
    DONE = "done"


class ReportFlow:
    state = State(ReportStatus, default=ReportStatus.NEW)

    def __init__(self, report):
        self.report = report

    @state.transition(
        source=ReportStatus.NEW, target=ReportStatus.DONE, permission=None
    )
    def publish(self):
        pass

    @state.transition(
        source=ReportStatus.NEW, target=ReportStatus.DONE, permission=None
    )
    @passthrough
    async def submit(self):
        pass


class RevisedReportFlow(ReportFlow):
    # Inherited methods still operate on the same plain state attribute.
    state = State(ReportStatus, default=ReportStatus.NEW)


class ReportActions:
    flow_state = RevisedReportFlow.state

    def get_transition_fields(self, request, obj, slug):
        return ["text"]


class WriteAttempt(Exception):
    pass


class SyncIntegrationTests(TestCase):
    def test_admin_finds_flow_state_on_a_later_base(self):
        from django_fsm.admin import FlowAdminMixin

        class Admin(FlowAdminMixin, ReportActions, ModelAdmin):
            pass

        flow = Admin(Report, AdminSite()).get_object_flow(self.request, self.report)
        self.assertIsInstance(flow, RevisedReportFlow)

    def setUp(self):
        self.report = Report.objects.create(text="original", stage="new")
        self.request = RequestFactory().post("/", {"text": "edited"})
        self.request.user = User(is_staff=True, is_superuser=True)
        self.request._dont_enforce_csrf_checks = True

    def check_rejection(self, invoke, writer, extra_errors=()):
        with patch.object(writer, "save", side_effect=WriteAttempt) as save:
            # Positive control. A bad URL, invalid form or denial would fail here.
            with self.assertRaises(WriteAttempt):
                invoke("publish")
            save.reset_mock()
            try:
                response = invoke("submit")
            except (PermissionDenied, Http404, *extra_errors):
                pass
            except (TypeError, RuntimeError, ValueError) as exc:
                self.assertRegex(str(exc), "(?i)async|coroutine|await")
            except WriteAttempt:
                self.fail("Async transition reached save() in a synchronous view")
            else:
                self.assertTrue(400 <= response.status_code < 500)
            save.assert_not_called()

    @skipUnless(
        find_spec("viewflow") and find_spec("viewflow.urls"), "requires django-viewflow"
    )
    def test_ac7_admin(self):
        from django_fsm.admin import FlowAdminMixin

        class Admin(ReportActions, FlowAdminMixin, ModelAdmin):
            pass

        admin = Admin(Report, AdminSite())
        self.check_rejection(
            lambda slug: admin.transition_view(self.request, str(self.report.pk), slug),
            Report,
        )

    @skipUnless(
        find_spec("viewflow") and find_spec("viewflow.urls"), "requires django-viewflow"
    )
    def test_ac7_viewflow(self):
        from viewflow.urls import ModelViewset
        from django_fsm.viewset import FlowViewsMixin

        class Views(ReportActions, FlowViewsMixin, ModelViewset):
            model = Report

        view = Views.transition_view_class.as_view(model=Report, viewset=Views())
        self.check_rejection(
            lambda slug: view(self.request, pk=str(self.report.pk), slug=slug),
            BaseModelForm,
        )

    @skipUnless(
        find_spec("drf_spectacular") and find_spec("rest_framework"),
        "requires rest extra",
    )
    def test_ac7_rest(self):
        from rest_framework.exceptions import APIException
        from rest_framework.serializers import ModelSerializer
        from rest_framework.viewsets import ModelViewSet
        from django_fsm.rest import FlowRESTMixin

        class Serializer(ModelSerializer):
            class Meta:
                model = Report
                fields = ["text"]

        class Views(ReportActions, FlowRESTMixin, ModelViewSet):
            queryset = Report.objects.all()
            serializer_class = Serializer

        def invoke(slug):
            view = Views()
            view.request = self.request
            view.request.data = self.request.POST
            view.format_kwarg = None
            view.kwargs = {"pk": self.report.pk, "slug": slug}
            return view.transition(self.request, **view.kwargs)

        self.check_rejection(invoke, Serializer, (APIException,))

        view = Views()
        view.request = self.request
        view.kwargs = {"pk": self.report.pk}
        view.basename = "report"
        self.request._request = SimpleNamespace(
            resolver_match=SimpleNamespace(namespace="")
        )
        with patch("django_fsm.rest.reverse", return_value="/"):
            actions = view.transitions(self.request).data["transitions"]
        self.assertEqual([action["label"] for action in actions], ["Publish"])


class DurableReport:
    state = State(ReportStatus, default=ReportStatus.NEW, durable=True)

    def __init__(self, report):
        self.report = report

    @state.getter()
    def read(self):
        if self.report.stage == "claimed":
            return StateData(ReportStatus.NEW, 1, "worker-key", "publish")
        return StateData(ReportStatus(self.report.stage))

    @state.setter()
    def save(self, previous, current, transition):
        self.report.stage = current.value
        self.report.save(update_fields=["stage"])

    @state.transition(
        source=ReportStatus.NEW,
        target=ReportStatus.DONE,
        conditions=[lambda flow: flow.report.text != "blocked"],
        permission=lambda flow, user: user.is_superuser,
    )
    def publish(self):
        assert Report.objects.get(pk=self.report.pk).text == "edited"


class DurableActions(ReportActions):
    flow_state = DurableReport.state


class PlainStatus(Enum):
    NEW = "new"
    DONE = "done"


class PlainFlow:
    state = State(PlainStatus, default=PlainStatus.NEW)

    def __init__(self, report):
        self.report = report

    @state.transition(source=PlainStatus.DONE, target=PlainStatus.NEW)
    def reopen(self):
        pass


class PlainEnumRESTTests(TestCase):
    setUp = SyncIntegrationTests.setUp

    @skipUnless(
        find_spec("drf_spectacular") and find_spec("rest_framework"),
        "requires rest extra",
    )
    def test_current_state_of_a_plain_enum_renders_as_json(self):
        from rest_framework.renderers import JSONRenderer
        from rest_framework.viewsets import ModelViewSet
        from django_fsm.rest import FlowRESTMixin

        class Views(FlowRESTMixin, ModelViewSet):
            queryset = Report.objects.all()
            flow_state = PlainFlow.state

        view = Views()
        view.request = self.request
        view.kwargs = {"pk": self.report.pk}
        data = view.transitions(self.request).data
        self.assertEqual(
            JSONRenderer().render(data), b'{"current_state":"new","transitions":[]}'
        )


class DurableIntegrationTests(TestCase):
    setUp = SyncIntegrationTests.setUp

    def test_admin_preserves_an_active_claim_in_custom_storage(self):
        from django_fsm.admin import FlowAdminMixin

        class Admin(DurableActions, FlowAdminMixin, ModelAdmin):
            def _submit_durable(self, *args):
                Report.objects.update(stage="claimed")
                return super()._submit_durable(*args)

        admin = Admin(Report, AdminSite())
        with self.assertRaises(ConcurrentTransition):
            admin.transition_view(self.request, str(self.report.pk), "publish")
        self.report.refresh_from_db()
        self.assertEqual((self.report.text, self.report.stage), ("original", "claimed"))

    @skipUnless(
        find_spec("viewflow") and find_spec("viewflow.urls"), "requires django-viewflow"
    )
    def test_admin(self):
        from django_fsm.admin import FlowAdminMixin

        class Admin(DurableActions, FlowAdminMixin, ModelAdmin):
            def has_change_permission(self, request, obj=None):
                # Exercise the additional transition permission independently.
                return True

        admin = Admin(Report, AdminSite())
        self.request.user.is_superuser = False
        with self.assertRaises(PermissionDenied):
            admin.transition_view(self.request, str(self.report.pk), "publish")
        self.report.refresh_from_db()
        self.assertEqual(self.report.text, "original")
        context = {}
        with patch.object(ModelAdmin, "render_change_form"):
            admin.render_change_form(
                self.request, context, change=True, obj=self.report
            )
        [(rule, available, allowed)] = context["transitions"]
        self.assertEqual((rule.slug, available, allowed), ("publish", True, False))
        self.request.user.is_superuser = True
        with (
            patch("django_fsm.admin.reverse", return_value="/"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = admin.transition_view(
                self.request, str(self.report.pk), "publish"
            )
        self.assertEqual(response.status_code, 302)
        self.report.refresh_from_db()
        self.assertEqual((self.report.text, self.report.stage), ("edited", "done"))

    @skipUnless(
        find_spec("viewflow") and find_spec("viewflow.urls"), "requires django-viewflow"
    )
    def test_admin_create_writes_current_state_back(self):
        from django_fsm.admin import FlowAdminMixin

        class Admin(DurableActions, FlowAdminMixin, ModelAdmin):
            pass

        admin = Admin(Report, AdminSite())
        with patch.object(ModelAdmin, "save_model") as save:
            admin.save_model(self.request, self.report, None, change=False)
        save.assert_called_once()

    @skipUnless(
        find_spec("viewflow") and find_spec("viewflow.urls"), "requires django-viewflow"
    )
    def test_viewflow(self):
        from viewflow.urls import DetailViewMixin, ModelViewset
        from django_fsm.viewset import FlowViewsMixin

        class Views(DurableActions, FlowViewsMixin, DetailViewMixin, ModelViewset):
            model = Report

        views = Views()
        view = Views.transition_view_class.as_view(model=Report, viewset=views)
        self.report.text = "blocked"
        self.report.save()
        with self.assertRaises(PermissionDenied):
            view(self.request, pk=str(self.report.pk), slug="publish")
        self.assertEqual(
            views.get_detail_page_object_actions(self.request, self.report), ()
        )
        self.report.text = "original"
        self.report.save()
        with (
            patch.object(views, "reverse", return_value="/"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = view(self.request, pk=str(self.report.pk), slug="publish")
        self.assertEqual(response.status_code, 302)
        self.report.refresh_from_db()
        self.assertEqual((self.report.text, self.report.stage), ("edited", "done"))

    @skipUnless(
        find_spec("drf_spectacular") and find_spec("rest_framework"),
        "requires rest extra",
    )
    def test_rest(self):
        from rest_framework.exceptions import PermissionDenied as Denied
        from rest_framework.viewsets import ModelViewSet
        from django_fsm.rest import FlowRESTMixin

        class Views(DurableActions, FlowRESTMixin, ModelViewSet):
            queryset = Report.objects.all()

        view = Views()
        view.request = self.request
        view.kwargs = {"pk": self.report.pk, "slug": "publish"}
        with self.assertRaises(Denied):
            view.transition(self.request, **view.kwargs)
        self.assertEqual(view.transitions(self.request).data["transitions"], [])
