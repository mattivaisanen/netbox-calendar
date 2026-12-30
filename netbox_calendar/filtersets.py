import django_filters
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from dcim.filtersets import CableFilterSet
from dcim.models import Location, Region, Site, SiteGroup
from netbox.filtersets import NetBoxModelFilterSet
from users.models import Group

from .choices import EventStatusChoices, ImpactChoices
from .lookup import events_at, events_for_object, where_q
from .models import ComplianceRule, Event, EventRole, EventType, end_q, ended_ids, involving
from .overrun import overruns

User = get_user_model()


class EventTypeFilterSet(NetBoxModelFilterSet):
    class Meta:
        model = EventType
        fields = ('id', 'name', 'slug', 'color', 'change_freeze', 'allows_ongoing', 'send_email', 'default_duration')

    def search(self, queryset, name, value):
        if not value.strip():
            return queryset
        return queryset.filter(Q(name__icontains=value) | Q(description__icontains=value))


class EventRoleFilterSet(NetBoxModelFilterSet):
    class Meta:
        model = EventRole
        fields = ('id', 'name', 'slug', 'can_edit', 'notify', 'weight')

    def search(self, queryset, name, value):
        if not value.strip():
            return queryset
        return queryset.filter(Q(name__icontains=value) | Q(description__icontains=value))


class EventFilterSet(NetBoxModelFilterSet):
    event_type_id = django_filters.ModelMultipleChoiceFilter(queryset=EventType.objects.all(), label=_('Type (ID)'))
    event_type = django_filters.ModelMultipleChoiceFilter(
        field_name='event_type__slug', queryset=EventType.objects.all(), to_field_name='slug', label=_('Type (slug)'),
    )
    status = django_filters.MultipleChoiceFilter(choices=EventStatusChoices)
    impact = django_filters.MultipleChoiceFilter(choices=ImpactChoices)
    owner_id = django_filters.ModelMultipleChoiceFilter(
        field_name='event_owner', queryset=User.objects.all(), label=_('Owner (ID)'),
    )
    person_id = django_filters.ModelMultipleChoiceFilter(
        field_name='people__user', queryset=User.objects.all(), label=_('Person (user ID)'),
    )
    group_id = django_filters.ModelMultipleChoiceFilter(
        field_name='people__group', queryset=Group.objects.all(), label=_('Person (group ID)'),
    )
    mine = django_filters.BooleanFilter(method='filter_mine', label=_('My events (owner or participant)'))
    recurring = django_filters.BooleanFilter(method='filter_recurring', label=_('Repeating'))
    past = django_filters.BooleanFilter(method='filter_past', label=_('Past (ended, with no future occurrences)'))
    overrun = django_filters.BooleanFilter(method='filter_overrun', label=_('Overdue (ended with tasks open)'))
    # A repeating event counts while its series may still run.
    after = django_filters.IsoDateTimeFilter(method='filter_after', label=_('Ends after'))
    before = django_filters.IsoDateTimeFilter(method='filter_before', label=_('Starts before'))
    # Read together in filter_object(): object_type=dcim.device&object_id=12.
    object_type = django_filters.CharFilter(method='filter_object', label=_('Linked object type (app.model)'))
    object_id = django_filters.NumberFilter(method='filter_object_id', label=_('Linked object ID'))
    # Where the event happens, counting what is around and inside (see lookup.where_q()).
    region_id = django_filters.ModelMultipleChoiceFilter(
        queryset=Region.objects.all(), method='filter_where', label=_('Region (ID)'),
    )
    site_group_id = django_filters.ModelMultipleChoiceFilter(
        queryset=SiteGroup.objects.all(), method='filter_where', label=_('Site group (ID)'),
    )
    site_id = django_filters.ModelMultipleChoiceFilter(
        queryset=Site.objects.all(), method='filter_where', label=_('Site (ID)'),
    )
    location_id = django_filters.ModelMultipleChoiceFilter(
        queryset=Location.objects.all(), method='filter_where', label=_('Location (ID)'),
    )

    class Meta:
        model = Event
        fields = ('id', 'title', 'all_day', 'ongoing', 'start', 'end', 'rrule')

    def search(self, queryset, name, value):
        if not value.strip():
            return queryset
        return queryset.filter(
            Q(title__icontains=value) | Q(description__icontains=value) | Q(comments__icontains=value)
            | Q(other_affected__contains=[value])
            | Q(links__object_repr__icontains=value)
        ).distinct()

    def filter_mine(self, queryset, name, value):
        user = getattr(self.request, 'user', None)
        if not value or user is None or not user.is_authenticated:
            return queryset
        return queryset.filter(involving(user)).distinct()

    def filter_recurring(self, queryset, name, value):
        if value is None:
            return queryset
        return queryset.exclude(rrule='') if value else queryset.filter(rrule='')

    def filter_past(self, queryset, name, value):
        if value is None:
            return queryset
        ended = ended_ids(queryset)
        return queryset.filter(pk__in=ended) if value else queryset.exclude(pk__in=ended)

    def filter_overrun(self, queryset, name, value):
        if value is None:
            return queryset
        found = overruns(queryset)
        return queryset.filter(pk__in=found) if value else queryset.exclude(pk__in=found)

    def filter_after(self, queryset, name, value):
        return queryset.filter(end_q('gt', value) | ~Q(rrule=''))

    def filter_before(self, queryset, name, value):
        return queryset.filter(start__lt=value)

    def filter_where(self, queryset, name, value):
        # Any of the picked places.
        if not value:
            return queryset
        condition = Q()
        for place in value:
            condition |= where_q(place)
        return queryset.filter(condition).distinct()

    def filter_object(self, queryset, name, value):
        object_id = self.data.get('object_id')
        if '.' not in value:
            return queryset.none()
        app_label, model = value.lower().split('.', 1)
        content_type = ContentType.objects.filter(app_label=app_label, model=model).first()
        if content_type is None:
            return queryset.none()
        if object_id:
            # One object: the events its Events card shows, so "View all" lists
            # the same ones. That is every event concerning it (criteria with the
            # roll-up, the filter, picked components; lookup.Targets.concerns())
            # and those happening there (a region, site group, site or location).
            model = content_type.model_class()
            objects = model.objects.all() if model else None
            user = getattr(getattr(self, 'request', None), 'user', None)
            if objects is not None and user is not None and hasattr(objects, 'restrict'):
                # Only an object the user may view: its events don't tell about others.
                objects = objects.restrict(user, 'view')
            obj = objects.filter(pk=object_id).first() if objects is not None and str(object_id).isdecimal() else None
            if obj is None:
                return queryset.none()
            pks = set(events_for_object(obj, queryset).values_list('pk', flat=True))
            pks.update(events_at(obj, queryset).values_list('pk', flat=True))
            return queryset.filter(pk__in=pks)
        # Only a type: events linking any object of it. Excluded links don't
        # count: the event is not about those objects.
        return queryset.filter(links__object_type=content_type, links__exclude=False).distinct()

    def filter_object_id(self, queryset, name, value):
        # With object_type, filter_object() uses it.
        if self.data.get('object_type'):
            return queryset
        return queryset.filter(links__object_id=value, links__exclude=False).distinct()


class ComplianceRuleFilterSet(NetBoxModelFilterSet):
    event_type_id = django_filters.ModelMultipleChoiceFilter(
        field_name='event_types', queryset=EventType.objects.all(), label=_('Event type (ID)'),
    )
    event_type = django_filters.ModelMultipleChoiceFilter(
        field_name='event_types__slug', queryset=EventType.objects.all(), to_field_name='slug',
        label=_('Event type (slug)'),
    )
    notify_group_id = django_filters.ModelMultipleChoiceFilter(
        field_name='notify_group', queryset=Group.objects.all(), label=_('Notified group (ID)'),
    )

    class Meta:
        model = ComplianceRule
        fields = ('id', 'name', 'enabled', 'every', 'unit', 'warn_days')

    def search(self, queryset, name, value):
        if not value.strip():
            return queryset
        return queryset.filter(Q(name__icontains=value) | Q(description__icontains=value))


class CableSearchFilterSet(CableFilterSet):
    """
    NetBox's cable filter set, with a `q` that also matches the cable's
    number ("121" or "#121") and the names of the devices on its ends.
    Used by the event form's cable picker (api.views.CableSearchViewSet).
    """
    def search(self, queryset, name, value):
        value = value.strip()
        if not value:
            return queryset
        condition = (
            Q(label__icontains=value) | Q(description__icontains=value)
            | Q(terminations___device__name__icontains=value)
        )
        number = value.removeprefix('#')
        if number.isdecimal():
            condition |= Q(pk=int(number))
        return queryset.filter(condition).distinct()
