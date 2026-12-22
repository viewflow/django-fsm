# Copyright (c) 2017-2020, Mikhail Podgurskiy
# All Rights Reserved.

# This work is licensed under AGPL defined in file 'LICENSE' with the
# additional permissions of 'LICENSE_EXCEPTION', both part of this package.

from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING

from django.contrib.admin import helpers
from django.contrib.admin.utils import flatten_fieldsets, quote
from django.contrib.admin.exceptions import DisallowedModelAdminLookup
from django.core.exceptions import PermissionDenied
from django.forms import Media
from django.forms.models import modelform_factory
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import path, reverse
from django.utils.translation import gettext_lazy as _

from .chart import chart
from .base import TransitionBoundMethod
from .fields import ConcurrentTransition, _ModelFlowMixin

if TYPE_CHECKING:
    from django.contrib.admin import ModelAdmin


class FlowAdminMixin(_ModelFlowMixin):
    """
    A Mixin for providing Finite State Machine (FSM) management support in
    Django admin.

    """

    # Keep the full ModelAdmin template types when combining the two bases.
    if TYPE_CHECKING:
        change_list_template = ModelAdmin.change_list_template
        change_form_template = ModelAdmin.change_form_template
    else:
        change_list_template = "admin/fsm_change_list.html"
        change_form_template = "admin/fsm_change_form.html"

    transition_form_template = None

    def get_transition_fields(self, request, obj, slug):
        """
        Override this method to return a list of editable fields for the form
        associated with the specified transition slug.

        If no fields are editable for the transition, this function should return
        None.
        """
        return None

    def save_model(self, request, obj, form, change):
        if not change:
            state = self._state_descriptor(request)
            flow = self.get_object_flow(request, obj)
            state.set(flow, state.get(flow))
        super().save_model(request, obj, form, change)

    @contextmanager
    def create_revision(self, request):
        """
        Save wrapper to use in state transition views, in case of subclass of
        django-reversion VersionAdmin.
        """
        if hasattr(super(), "create_revision"):
            with super().create_revision(request):
                yield
        else:
            yield

    def get_urls(self):
        info = self.model._meta.app_label, self.model._meta.model_name
        return [
            path(
                "<path:object_id>/transition/<slug:slug>/",
                self.admin_site.admin_view(self.transition_view),
                name="%s_%s_transition" % info,
            ),
        ] + super().get_urls()

    @property
    def media(self):
        extra = ".min"  # '' if settings.DEBUG else '.min'

        return super().media + Media(
            css={
                "screen": (
                    "viewflow/css/vis-network%s.css" % extra,
                    "viewflow/css/viewflow%s.css" % extra,
                )
            },
            js=[
                "viewflow/js/vis-network%s.js" % extra,
                "viewflow/js/viewflow%s.js" % extra,
            ],
        )

    def changelist_view(self, request, extra_context=None):
        state = self._state_descriptor(request)
        flow_chart = chart(state)

        return super().changelist_view(
            request, extra_context={"state": state, "flow_chart": flow_chart}
        )

    def render_change_form(
        self, request, context, add=False, change=False, form_url="", obj=None
    ):
        if change:
            state = self._state_descriptor(request)
            flow = self.get_object_flow(request, obj)

            context.update(
                {
                    "state": state,
                    "flow": flow,
                    "transitions": (
                        self._transition_actions(state, flow, request.user)
                        if self.has_change_permission(request, obj)
                        else []
                    ),
                }
            )

        return super().render_change_form(
            request, context, add=add, change=change, form_url=form_url, obj=obj
        )

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if getattr(request, "_fsm_transition_admin", None) is self:
            return self._transition_queryset(request, queryset)
        return queryset

    def transition_view(self, request, object_id, slug):
        opts = self.model._meta
        # ModelAdmin.get_object() takes no queryset. Keep its lookup and any
        # application filters, and scope routing to this request's lookup.
        request._fsm_transition_admin = self
        try:
            obj = self.get_object(request, object_id)
        finally:
            del request._fsm_transition_admin
        if obj is None:
            return self._get_obj_does_not_exist_redirect(request, opts, object_id)
        if not self.has_change_permission(request, obj):
            raise PermissionDenied

        flow = self.get_object_flow(request, obj)
        transition = getattr(flow, slug, None) if not slug.startswith("_") else None
        if not transition or not isinstance(transition, TransitionBoundMethod):
            raise DisallowedModelAdminLookup

        expected = self._check_transition(request, transition)

        # build form
        fields = self.get_transition_fields(request, obj, slug) or []
        ModelForm = modelform_factory(
            self.model,
            **{
                "form": self.form,
                "fields": fields,
                "formfield_callback": partial(
                    self.formfield_for_dbfield, request=request
                ),
            },
        )
        form = ModelForm(
            request.POST if request.method == "POST" else None,
            request.FILES or None,
            instance=obj,
        )
        fieldsets = list(self.get_fieldsets(request, obj))
        # A custom form can carry a hidden version across GET and POST.
        hidden = {field.name for field in form.hidden_fields()}
        readonly_fields = [
            field
            for field in flatten_fieldsets(fieldsets)
            if field not in fields and field not in hidden
        ]
        adminForm = helpers.AdminForm(
            form,
            fieldsets,
            {},
            readonly_fields,
            model_admin=self,
        )
        media = self.media + adminForm.media

        if transition.is_durable and form.is_bound:

            def save():
                form.save(commit=False)
                self.save_model(request, obj, form, change=True)
                form.save_m2m()

            try:
                with self._submit_durable(
                    request, form, transition, save, expected
                ) as submit:
                    valid = form.is_valid()
                    if valid:
                        submit()
            except ConcurrentTransition:
                return self._transition_conflict()
        else:
            valid = form.is_valid()
            if valid:
                self.save_model(request, obj, form, change=True)
                transition()

        if valid:
            obj_url = reverse(
                "admin:%s_%s_change" % (opts.app_label, opts.model_name),
                args=(quote(obj.pk),),
                current_app=self.admin_site.name,
            )

            return HttpResponseRedirect(obj_url)

        context = {
            **self.admin_site.each_context(request),
            "title": _("%(label)s %(name)s")
            % ({"label": transition.label, "name": opts.verbose_name}),
            "adminform": adminForm,
            "errors": helpers.AdminErrorList(form, ()),
            "has_file_field": form.is_multipart(),
            "object_id": object_id,
            "original": obj,
            "media": media,
            "preserved_filters": self.get_preserved_filters(request),
            "transition": transition,
            "opts": opts,
            "has_view_permission": self.has_view_permission(request, obj),
        }

        return render(
            request,
            self.transition_form_template
            or [
                "admin/%s/%s/fsm_transition_form.html"
                % (opts.app_label, opts.model_name),
                "admin/%s/fsm_transition_form.html" % opts.app_label,
                "admin/fsm_transition_form.html",
            ],
            context,
        )
