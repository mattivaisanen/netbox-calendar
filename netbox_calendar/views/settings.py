"""The Settings page."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.generic import View

from utilities.views import ConditionalLoginRequiredMixin

from .. import forms, plugin_settings
from ..models import PluginSetting


class SettingsView(ConditionalLoginRequiredMixin, View):
    """Calendar -> Settings, superusers only. See plugin_settings.py."""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('login')}?next={request.path}")
        if not request.user.is_superuser:
            raise PermissionDenied(_('Only superusers can change the Calendar settings.'))
        return super().dispatch(request, *args, **kwargs)

    @staticmethod
    def _tab(request):
        """The tab in ?tab=, else the first one."""
        return plugin_settings.TAB_BY_SLUG.get(request.GET.get('tab'), plugin_settings.TABS[0])

    @staticmethod
    def _tab_url(tab):
        return f"{reverse('plugins:netbox_calendar:settings')}?tab={tab.slug}"

    def _render(self, request, tab, form):
        saved = {row.key: row for row in PluginSetting.objects.select_related('updated_by')}
        rows = [
            {'field': form[setting.key], 'source': plugin_settings.source(setting.key), 'saved': saved.get(setting.key)}
            for setting in form.settings
        ]
        # Each tab shows how many of its settings are saved here, like the
        # counts on NetBox's object tabs.
        tabs = [
            {'tab': other, 'saved': sum(key in saved for key in other.keys)}
            for other in plugin_settings.TABS
        ]
        return render(request, 'netbox_calendar/settings.html', {
            'form': form, 'rows': rows, 'tab': tab, 'tabs': tabs,
        })

    def get(self, request):
        tab = self._tab(request)
        return self._render(request, tab, forms.SettingsForm(keys=tab.keys))

    def post(self, request):
        tab = self._tab(request)
        reset_key = request.POST.get('reset')
        if reset_key in plugin_settings.BY_KEY:
            plugin_settings.reset(reset_key)
            messages.success(request, _('{setting} now uses the value from configuration.py.').format(
                setting=plugin_settings.BY_KEY[reset_key].label,
            ))
            return redirect(self._tab_url(tab))
        form = forms.SettingsForm(request.POST, keys=tab.keys)
        if not form.is_valid():
            return self._render(request, tab, form)
        for key, value in form.stored_values().items():
            plugin_settings.save(key, value, user=request.user)
        messages.success(request, _('The {tab} settings were saved.').format(tab=tab.label))
        return redirect(self._tab_url(tab))
