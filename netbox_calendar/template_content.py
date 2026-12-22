"""
What the plugin adds to other NetBox pages:

- an "Events" card in the left column of an object page (running and upcoming
  events), with a button to schedule a new one for it; on a region, site
  group, site or location page it also lists the events happening there
  (see lookup.where_q()). Only on the object types in the card_models
  setting;
- a banner on that page while an event on it is running (same types);
- a "Change freeze" badge in the top bar on every page while a change
  freeze event runs;
- "Schedule event" on object lists, for the selected objects.
"""
from datetime import timedelta

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from netbox.plugins import PluginTemplateExtension

from . import agenda, integrations
from .forms import linkable_types, target_field, type_label
from .lookup import events_at, events_for_object
from .models import Event, end_q
from .plugin_settings import get_setting, model_labels, on

# How far ahead the Events card looks, and how many it lists.
CARD_DAYS = 90
CARD_LIMIT = 8


def _memo(request, key, compute):
    """compute() once per request."""
    store = request.__dict__.setdefault('_netbox_calendar', {})
    if key not in store:
        store[key] = compute()
    return store[key]


def _linkable(model):
    return linkable_types().filter(pk=ContentType.objects.get_for_model(model).pk).exists()


def pick_param(content_type):
    """The add-event form's picker for included objects of this type."""
    return target_field(type_label(content_type))


def schedule_url(content_type, pks):
    """The add-event form with these objects ready to link."""
    query = '&'.join(f'{pick_param(content_type)}={pk}' for pk in pks)
    return f"{reverse('plugins:netbox_calendar:event_add')}?{query}"


class ObjectEvents(PluginTemplateExtension):
    """The Events card and the running-event banner, on the pages of the
    object types in the card_models setting."""
    # Registered for every model so the setting can change without a
    # restart; _entries() checks the object's type on each page.
    models = None

    def _entries(self):
        obj = self.context.get('object')
        request = self.context['request']
        if obj is None or not getattr(obj, 'pk', None) or obj._meta.app_label == 'netbox_calendar':
            return None
        if obj._meta.label_lower not in model_labels(get_setting('card_models', ())):
            return None
        if not request.user.has_perm('netbox_calendar.view_event') or not _linkable(type(obj)):
            return None

        def compute():
            now = timezone.now()
            before = now + timedelta(days=CARD_DAYS)
            # Only events the card can show, so past ones cost nothing.
            visible = Event.objects.restrict(request.user, 'view').exclude(status='cancelled').filter(
                agenda.overlapping(now, before),
            )
            # Events about the object, and events happening at it when it is a place.
            pks = set(events_for_object(obj, visible).values_list('pk', flat=True))
            pks.update(events_at(obj, visible).values_list('pk', flat=True))
            events = visible.filter(pk__in=pks)
            return agenda.event_entries(events, now, before)

        return _memo(request, ('entries', obj._meta.label_lower, obj.pk), compute)

    def left_page(self):
        entries = self._entries()
        if entries is None:
            return ''
        request = self.context['request']
        obj = self.context['object']
        content_type = ContentType.objects.get_for_model(obj)
        can_add = request.user.has_perm('netbox_calendar.add_event')
        if not entries and not can_add:
            return ''
        entries = sorted(entries, key=lambda entry: entry.start)
        return self.render('netbox_calendar/inc/object_card.html', extra_context={
            'entries': entries[:CARD_LIMIT],
            'more': max(len(entries) - CARD_LIMIT, 0),
            'can_add': can_add,
            'add_url': schedule_url(content_type, [obj.pk]),
            'list_url': (
                f"{reverse('plugins:netbox_calendar:event_list')}"
                f"?object_type={content_type.app_label}.{content_type.model}&object_id={obj.pk}"
            ),
            'days': CARD_DAYS,
        })

    def alerts(self):
        entries = self._entries()
        running = [entry for entry in entries or () if entry.is_running]
        if not running:
            return ''
        return self.render('netbox_calendar/inc/object_alerts.html', extra_context={'running': running})


class FreezeBadge(PluginTemplateExtension):
    """The change freeze badge in the top bar, on every page."""
    models = None

    def navbar(self):
        request = self.context.get('request')
        if request is None or not request.user.is_authenticated or not on('freeze_banner'):
            return ''

        def compute():
            now = timezone.now()
            # Only what can be running now: single events around this moment,
            # series that have started. Runs on every page, so kept small.
            # A freeze still waiting for approval is not on yet.
            events = Event.objects.filter(event_type__change_freeze=True, start__lte=now).exclude(
                status='cancelled',
            ).exclude(pk__in=integrations.all_awaiting_approval()).filter(Q(rrule='') & end_q('gt', now) | ~Q(rrule=''))
            return agenda.event_entries(events, now, now + timedelta(seconds=1))

        running = _memo(request, 'freeze', compute)
        if not running:
            return ''
        # Everyone should know a freeze is on, but only those who may view
        # the event see its title and get the link.
        viewable = set(Event.objects.restrict(request.user, 'view').filter(
            pk__in=[entry.event.pk for entry in running],
        ).values_list('pk', flat=True))
        shown = [entry for entry in running if entry.event.pk in viewable]
        entry = shown[0] if shown else running[0]
        visible = bool(shown)
        return self.render('netbox_calendar/inc/freeze_badge.html', extra_context={
            'entry': entry, 'visible': visible,
        })


class ScheduleSelected(PluginTemplateExtension):
    """ "Schedule event" above object lists, for the rows ticked in the table."""
    models = None

    def list_buttons(self):
        # On list pages NetBox passes the listed model as 'object'.
        model = self.context.get('object')
        request = self.context.get('request')
        if model is None or request is None or model._meta.app_label == 'netbox_calendar':
            return ''
        if not request.user.has_perm('netbox_calendar.add_event') or not _linkable(model):
            return ''
        content_type = ContentType.objects.get_for_model(model)
        return self.render('netbox_calendar/inc/schedule_button.html', extra_context={
            'add_url': schedule_url(content_type, []),
            'pick_param': pick_param(content_type),
        })


template_extensions = (ObjectEvents, FreezeBadge, ScheduleSelected)
