# Copyright (c) 2017-2020, Mikhail Podgurskiy
# All Rights Reserved.

# This work is licensed under AGPL defined in file 'LICENSE' with the
# additional permissions of 'LICENSE_EXCEPTION', both part of this package.

from django.core.exceptions import SuspiciousOperation
from django.db import transaction
from django.forms import modelform_factory
from django.http import HttpResponseRedirect
from django.urls import path
from django.utils.translation import gettext_lazy as _
from viewflow.urls import ViewsetMeta
from viewflow.views import Action, UpdateModelView
from viewflow.utils import viewprop, get_object_data

from viewflow.forms import ModelForm


from .base import TransitionBoundMethod
from .fields import ConcurrentTransition, _ModelFlowMixin
from .views import FSMChartView, FSMDetailModelView, FSMListModelView


class ModelTransitionView(UpdateModelView):
    template_name_suffix = "_transition"

    def get_queryset(self):
        return self.viewset._transition_queryset(self.request, super().get_queryset())

    def get_transition_fields(self, request, obj, slug):
        return self.viewset.get_transition_fields(request, obj, slug)

    def get_object_data(self):
        """List of object fields to display.
        Choice fields values are expanded to readable choice label.
        """
        return get_object_data(self.object)

    def get_template_names(self):
        """
        List of templates for the view.
        If no `self.template_name` defined, uses::
             [<app_label>/<model_label>_<suffix>.html,
              <app_label>/<model_label>_transition.html,
              'viewflow/views/transition.html']
        """
        if self.template_name is None:
            opts = self.model._meta
            return [
                "{}/{}{}.html".format(
                    opts.app_label, opts.model_name, self.template_name_suffix
                ),
                "{}/{}_transition.html".format(opts.app_label, opts.model_name),
                "viewflow/views/transition.html",
            ]
        return [self.template_name]

    def get_form_class(self):
        if self.form_class is None:
            return modelform_factory(
                self.model,
                form=ModelForm,
                fields=self.get_transition_fields(
                    self.request, self.object, self.kwargs["slug"]
                ),
            )
        else:
            return super().get_form_class()

    def post(self, request, *args, **kwargs):
        if not self.viewset._state_descriptor(request)._state._persistence:
            return super().post(request, *args, **kwargs)

        self.object = self.get_object()
        form = self.get_form()
        # UpdateView normally validates before form_valid() opens a transaction.
        try:
            with self.viewset._submit_durable(
                request, form, self.transition, form.save, self.expected
            ) as self._submit:
                if form.is_valid():
                    return self.form_valid(form)
                return self.form_invalid(form)
        except ConcurrentTransition:
            return self.viewset._transition_conflict()

    def form_valid(self, form):
        if self.transition.is_durable:
            self._submit()
            return HttpResponseRedirect(self.get_success_url())
        with transaction.atomic():
            self.object = form.save()
            self.transition()
            return HttpResponseRedirect(self.get_success_url())

    def get_object(self, *args, **kwargs):
        obj = super().get_object(*args, **kwargs)

        flow = self.viewset.get_object_flow(self.request, obj)
        slug = self.kwargs["slug"]
        self.transition = (
            getattr(flow, slug, None) if not slug.startswith("_") else None
        )
        if not self.transition or not isinstance(
            self.transition, TransitionBoundMethod
        ):
            raise SuspiciousOperation

        self.expected = self.viewset._check_transition(self.request, self.transition)
        return obj


class FlowViewsMixin(_ModelFlowMixin, metaclass=ViewsetMeta):
    transition_view_class = ModelTransitionView
    detail_view_class = FSMDetailModelView
    list_view_class = FSMListModelView

    def get_transition_fields(self, request, obj, slug):
        return []

    def get_list_page_actions(self, request, *actions):
        chart_action = Action(
            name=_("State chart"),
            url=self.reverse("chart"),
        )
        return super().get_list_page_actions(request, chart_action, *actions)

    def get_detail_page_object_actions(self, request, obj, *actions):
        state = self._state_descriptor(request)
        flow = self.get_object_flow(request, obj)
        transitions = self._transition_actions(state, flow, request.user)

        additional_actions = [
            Action(
                name=transition.label,
                url=self.reverse("transition", args=[obj.pk, transition.slug]),
            )
            for transition, conditions_met, has_perm in transitions
            if conditions_met and has_perm
        ]

        if actions:
            additional_actions = (*additional_actions, *actions)

        return super().get_detail_page_object_actions(request, obj, *additional_actions)

    """
    Default transition view
    """

    def get_transition_view_kwargs(self, **kwargs):
        view_kwargs = {**self.transition_view_kwargs, **kwargs}
        return self.filter_kwargs(self.transition_view_class, **view_kwargs)

    @viewprop
    def transition_view_kwargs(self):
        return {}

    @viewprop
    def transition_view(self):
        return self.transition_view_class.as_view(**self.get_transition_view_kwargs())

    """
    State chart view
    """

    chart_view_class = FSMChartView

    def get_chart_view_kwargs(self, **kwargs):
        view_kwargs = {**self.chart_view_kwargs, **kwargs}
        return self.filter_kwargs(self.chart_view_class, **view_kwargs)

    @viewprop
    def chart_view_kwargs(self):
        return {}

    @viewprop
    def chart_view(self):
        return self.chart_view_class.as_view(**self.get_chart_view_kwargs())

    def _get_urls(self):
        urlpatterns = super()._get_urls()
        urlpatterns.append(path("chart/", self.chart_view, name="chart"))
        urlpatterns.append(
            path(
                "<path:pk>/transition/<slug:slug>/",
                self.transition_view,
                name="transition",
            )
        )
        return urlpatterns
