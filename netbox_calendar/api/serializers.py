from django.contrib.contenttypes.models import ContentType
from rest_framework import serializers

from core.models import ObjectType
from dcim.api.serializers import LocationSerializer, RegionSerializer, SiteGroupSerializer, SiteSerializer
from dcim.models import Location, Region, Site, SiteGroup
from netbox.api.fields import ChoiceField, ContentTypeField, SerializedPKRelatedField
from netbox.api.gfk_fields import GFKSerializerField
from netbox.api.serializers import ChangeLogMessageSerializer, NetBoxModelSerializer, ValidatedModelSerializer
from tenancy.api.serializers import ContactSerializer
from users.api.serializers import GroupSerializer, UserSerializer

from .. import recurrence
from ..choices import EventStatusChoices, ImpactChoices, IntervalUnitChoices, NoticeChoices, TaskListChoices
from ..lookup import EXCLUDABLE, hidden_links, linkable_types, visible
from ..models import (
    ComplianceRule,
    ComplianceRuleObject,
    Event,
    EventObject,
    EventPerson,
    EventRole,
    EventTask,
    EventType,
    OccurrenceChange,
    TaskCompletion,
)

# Fields that pick users or groups, and the permission picking them needs:
# the same rule as the event form, which hides these pickers without it.
PICKER_PERMS = {
    'event_owner': 'users.view_user',
    'user': 'users.view_user',
    'assignee': 'users.view_user',
    'group': 'users.view_group',
    'notify_group': 'users.view_group',
    'notify_users': 'users.view_user',
}


class PickerPermissionMixin:
    """
    Refuses a new user or group in the fields of PICKER_PERMS when the
    caller may not view users (groups). Keeping the current value, or
    picking yourself, is always allowed.
    """

    def validate(self, data):
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        # As a nested field (a task on a completion) `data` is the picked
        # object, not the fields: nothing is set there.
        if user is not None and isinstance(data, dict):
            for name, perm in PICKER_PERMS.items():
                if name not in data or user.has_perm(perm):
                    continue
                value = data[name]
                current = getattr(self.instance, name, None)
                if isinstance(value, (list, tuple)):
                    # Several (notify_users): only the newly picked ones matter.
                    kept = set(current.all()) if current is not None else set()
                    if set(value) <= kept | {user}:
                        continue
                elif value is None or value in (current, user):
                    continue
                raise serializers.ValidationError({name: 'You do not have permission to select users or groups.'})
        return super().validate(data)


class HiddenObjectMixin:
    """
    For rows that point at one NetBox object (`object_type`, `object_id`):
    leaves out the object, and the names made from it (`object_names`), when
    the caller may not view it.
    """
    object_names = ('object',)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get('request')
        if request is not None and instance.pk in hidden_links([instance], request.user):
            for name in self.object_names:
                if name in data:
                    data[name] = None
        return data

    def check_object(self, content_type, object_id):
        """Refuse an object that doesn't exist or that the caller may not view, as the forms do."""
        model = ContentType.objects.get_for_id(content_type.pk).model_class()
        found = list(model.objects.filter(pk=object_id)) if model is not None else []
        request = self.context.get('request')
        if request is not None:
            found = visible(found, request.user)
        if not found:
            raise serializers.ValidationError({'object_id': 'This object does not exist.'})


def linkable_object_types():
    """The object types an event may link to or filter by: the same as in the event form."""
    return ObjectType.objects.filter(pk__in=linkable_types().values('pk'))


class EventTypeSerializer(PickerPermissionMixin, NetBoxModelSerializer):
    notify_on = serializers.ListField(child=serializers.ChoiceField(choices=NoticeChoices), required=False)
    notify_group = GroupSerializer(nested=True, required=False, allow_null=True)

    class Meta:
        model = EventType
        fields = (
            'id', 'url', 'display_url', 'display', 'name', 'slug', 'color', 'icon', 'description',
            'default_duration', 'change_freeze', 'allows_ongoing', 'notify_on', 'reminders', 'notify_owner',
            'notify_people', 'notify_group', 'notify_subscribers', 'notify_contacts',
            'send_email', 'tags', 'custom_fields',
            'created', 'last_updated',
        )
        brief_fields = ('id', 'url', 'display', 'name', 'slug', 'color', 'description')


class EventRoleSerializer(NetBoxModelSerializer):
    class Meta:
        model = EventRole
        fields = (
            'id', 'url', 'display_url', 'display', 'name', 'slug', 'can_edit', 'notify', 'weight', 'description',
            'tags', 'custom_fields', 'created', 'last_updated',
        )
        brief_fields = ('id', 'url', 'display', 'name', 'slug', 'description')


class EventSerializer(PickerPermissionMixin, NetBoxModelSerializer):
    event_type = EventTypeSerializer(nested=True)
    status = ChoiceField(choices=EventStatusChoices, required=False)
    impact = ChoiceField(choices=ImpactChoices, required=False)
    task_list = ChoiceField(choices=TaskListChoices, required=False)
    event_owner = UserSerializer(nested=True, required=False, allow_null=True)
    filter_object_type = ContentTypeField(queryset=linkable_object_types(), required=False, allow_null=True)
    recurrence = serializers.SerializerMethodField(read_only=True)
    links = serializers.SerializerMethodField(read_only=True)
    occurrence_changes = serializers.SerializerMethodField(read_only=True)
    # Where the event happens: shown nested, written as lists of IDs.
    regions = SerializedPKRelatedField(
        queryset=Region.objects.all(), serializer=RegionSerializer, nested=True, required=False, many=True,
    )
    site_groups = SerializedPKRelatedField(
        queryset=SiteGroup.objects.all(), serializer=SiteGroupSerializer, nested=True, required=False, many=True,
    )
    sites = SerializedPKRelatedField(
        queryset=Site.objects.all(), serializer=SiteSerializer, nested=True, required=False, many=True,
    )
    locations = SerializedPKRelatedField(
        queryset=Location.objects.all(), serializer=LocationSerializer, nested=True, required=False, many=True,
    )

    class Meta:
        model = Event
        fields = (
            'id', 'url', 'display_url', 'display', 'title', 'event_type', 'status', 'impact', 'start', 'end',
            'all_day', 'ongoing', 'event_owner', 'description', 'comments', 'rrule', 'recurrence', 'occurrence_changes',
            'reminders', 'regions', 'site_groups', 'sites', 'locations', 'filter_object_type', 'filter_query', 'links',
            'other_affected', 'task_list', 'tasks_in_order', 'tags', 'custom_fields', 'created',
            'last_updated',
        )
        brief_fields = ('id', 'url', 'display', 'title', 'start', 'end', 'ongoing', 'status')

    def get_recurrence(self, obj):
        return obj.recurrence_text()

    #: The places of an event, shown only to those who may view them.
    PLACES = ('regions', 'site_groups', 'sites', 'locations')

    def _filtered(self):
        """
        Whether to hide what the caller may not view. Not when there is no
        request: NetBox serializes an event for webhooks and Event Rules with
        `request` set to None (on delete, too), and shows the whole record.
        """
        return self.context.get('request') is not None

    def _checked(self, obj):
        """
        (pks of hidden links, keys of viewable places) of the events being
        shown, worked out once for the whole page of a list.
        """
        checked = getattr(self, '_checked_events', None)
        if checked is None or obj.pk not in checked[0]:
            page = getattr(self.parent, 'instance', None)
            events = page if isinstance(page, list) and obj in page else [obj]
            user = self.context['request'].user
            links = [link for event in events for link in event.links.all()]
            places = [place for event in events for place in event.where()]
            checked = (
                {event.pk for event in events}, hidden_links(links, user),
                {(type(place), place.pk) for place in visible(places, user)},
            )
            self._checked_events = checked
        return checked[1], checked[2]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self._filtered() and any(name in data for name in self.PLACES):
            shown = self._checked(instance)[1]
            for name in self.PLACES:
                if name in data:
                    model = self.fields[name].child_relation.queryset.model
                    data[name] = [place for place in data[name] if (model, place['id']) in shown]
        return data

    def get_links(self, obj):
        # The name of an object the caller may not view is left out (null).
        links = list(obj.links.all())
        hidden = self._checked(obj)[0] if self._filtered() else set()
        return [
            {'id': link.pk, 'object_type': f'{link.object_type.app_label}.{link.object_type.model}',
             'object_id': link.object_id, 'object': None if link.pk in hidden else link.object_repr,
             'exclude': link.exclude}
            for link in links
        ]

    def get_occurrence_changes(self, obj):
        # Skipped and moved occurrences; changed through /occurrence-changes/.
        return [
            {'id': change.pk, 'original_start': change.original_start, 'start': change.start, 'end': change.end,
             'skipped': change.is_skipped, 'reason': change.reason}
            for change in obj.occurrence_changes.all()
        ]


class EventObjectSerializer(HiddenObjectMixin, ChangeLogMessageSerializer, ValidatedModelSerializer):
    """An event's link to one NetBox object."""
    event = EventSerializer(nested=True)
    object_type = ContentTypeField(queryset=linkable_object_types())
    object = GFKSerializerField(read_only=True)
    object_names = ('object', 'object_repr', 'display')

    class Meta:
        model = EventObject
        fields = ('id', 'url', 'display', 'event', 'object_type', 'object_id', 'object', 'object_repr', 'exclude',
                  'created', 'last_updated')
        read_only_fields = ('object_repr',)
        brief_fields = ('id', 'url', 'display', 'event', 'object_type', 'object_id', 'exclude')

    def validate(self, data):
        content_type = data.get('object_type') or getattr(self.instance, 'object_type', None)
        object_id = data.get('object_id') or getattr(self.instance, 'object_id', None)
        if content_type is not None:
            self.check_object(content_type, object_id)
            exclude = data.get('exclude', getattr(self.instance, 'exclude', False))
            if exclude and f'{content_type.app_label}.{content_type.model}' not in EXCLUDABLE:
                raise serializers.ValidationError({'exclude': 'Objects of this type cannot be excluded.'})
        return super().validate(data)


class EventPersonSerializer(PickerPermissionMixin, ChangeLogMessageSerializer, ValidatedModelSerializer):
    """A user, user group or contact on an event, with a role."""
    event = EventSerializer(nested=True)
    role = EventRoleSerializer(nested=True)
    user = UserSerializer(nested=True, required=False, allow_null=True)
    group = GroupSerializer(nested=True, required=False, allow_null=True)
    contact = ContactSerializer(nested=True, required=False, allow_null=True)

    class Meta:
        model = EventPerson
        fields = ('id', 'url', 'display', 'event', 'role', 'user', 'group', 'contact', 'created', 'last_updated')
        brief_fields = ('id', 'url', 'display', 'event', 'role', 'user', 'group', 'contact')


class OccurrenceChangeSerializer(ChangeLogMessageSerializer, ValidatedModelSerializer):
    """
    One occurrence of a repeating event skipped (no start and end) or moved,
    with a reason. Deleting brings the occurrence back and needs a
    `changelog_message` as the reason.
    """
    event = EventSerializer(nested=True)

    class Meta:
        model = OccurrenceChange
        fields = ('id', 'url', 'display', 'event', 'original_start', 'start', 'end', 'reason', 'created',
                  'last_updated')
        brief_fields = ('id', 'url', 'display', 'event', 'original_start', 'start', 'end', 'reason')


class EventTaskSerializer(
    HiddenObjectMixin, PickerPermissionMixin, ChangeLogMessageSerializer, ValidatedModelSerializer,
):
    """
    One task of an event's checklist: its place in the list (`position`),
    and an optional time as minutes from the start of each occurrence
    (`offset`, negative for before it). `object_type` and `object_id`
    optionally link the task to the object it is about.
    """
    event = EventSerializer(nested=True)
    assignee = UserSerializer(nested=True, required=False, allow_null=True)
    object_type = ContentTypeField(queryset=linkable_object_types(), required=False, allow_null=True)
    object = GFKSerializerField(read_only=True)

    class Meta:
        model = EventTask
        fields = ('id', 'url', 'display', 'event', 'position', 'title', 'offset', 'assignee', 'object_type',
                  'object_id', 'object', 'created', 'last_updated')
        brief_fields = ('id', 'url', 'display', 'event', 'position', 'title', 'offset')

    def validate(self, data):
        # As a nested field (a task on a completion) `data` is the task itself: nothing is set there.
        if isinstance(data, dict):
            current = (getattr(self.instance, 'object_type', None), getattr(self.instance, 'object_id', None))
            picked = (data.get('object_type', current[0]), data.get('object_id', current[1]))
            # An object the task has already stays, also when the caller may not view it.
            if None not in picked and (picked[0].pk, picked[1]) != (getattr(current[0], 'pk', None), current[1]):
                self.check_object(*picked)
        return super().validate(data)


class TaskCompletionSerializer(ChangeLogMessageSerializer, ValidatedModelSerializer):
    """
    A task ticked off. For a repeating event `occurrence` is the original
    start of the occurrence it was done for; for a one-off event it is
    empty. `done_by` is whoever creates it. A task started on the event
    page but not done yet has `started_by`/`started_at` and no `done_at`.
    """
    task = EventTaskSerializer(nested=True)
    started_by = UserSerializer(nested=True, read_only=True)
    done_by = UserSerializer(nested=True, read_only=True)

    class Meta:
        model = TaskCompletion
        fields = ('id', 'url', 'display', 'task', 'occurrence', 'started_by', 'started_at', 'done_by', 'done_at',
                  'created', 'last_updated')
        read_only_fields = ('started_at', 'done_at')
        brief_fields = ('id', 'url', 'display', 'task', 'occurrence')

    def validate(self, data):
        task = data.get('task') or getattr(self.instance, 'task', None)
        occurrence = data.get('occurrence', getattr(self.instance, 'occurrence', None))
        if task is not None:
            if not task.event.rrule and occurrence is not None:
                raise serializers.ValidationError({'occurrence': 'Leave blank, because this event does not repeat.'})
            if task.event.rrule and not recurrence.is_occurrence(task.event, occurrence):
                raise serializers.ValidationError({'occurrence': 'The event has no occurrence at this time.'})
            if task.event.rrule and recurrence.is_skipped(task.event, occurrence):
                raise serializers.ValidationError({'occurrence': 'This occurrence was skipped.'})
        return super().validate(data)


class ComplianceRuleSerializer(PickerPermissionMixin, NetBoxModelSerializer):
    """A compliance rule. Which objects it covers: compliance-rule-objects."""
    event_types = SerializedPKRelatedField(
        queryset=EventType.objects.all(), serializer=EventTypeSerializer, nested=True, many=True,
    )
    unit = ChoiceField(choices=IntervalUnitChoices, required=False)
    notify_group = GroupSerializer(nested=True, required=False, allow_null=True)
    notify_users = SerializedPKRelatedField(
        queryset=UserSerializer.Meta.model.objects.all(), serializer=UserSerializer, nested=True, many=True,
        required=False,
    )

    class Meta:
        model = ComplianceRule
        fields = (
            'id', 'url', 'display_url', 'display', 'name', 'description', 'enabled', 'event_types', 'every', 'unit',
            'warn_days', 'notify_group', 'notify_users', 'states', 'checked', 'comments', 'tags', 'custom_fields',
            'created', 'last_updated',
        )
        read_only_fields = ('states', 'checked')
        brief_fields = ('id', 'url', 'display', 'name', 'description')


class ComplianceRuleObjectSerializer(HiddenObjectMixin, ChangeLogMessageSerializer, ValidatedModelSerializer):
    """A compliance rule's link to one NetBox object, checked like an event's."""
    rule = ComplianceRuleSerializer(nested=True)
    object_type = ContentTypeField(queryset=linkable_object_types())
    object = GFKSerializerField(read_only=True)
    object_names = ('object', 'object_repr', 'display')

    class Meta:
        model = ComplianceRuleObject
        fields = ('id', 'url', 'display', 'rule', 'object_type', 'object_id', 'object', 'object_repr', 'exclude',
                  'created', 'last_updated')
        read_only_fields = ('object_repr',)
        brief_fields = ('id', 'url', 'display', 'rule', 'object_type', 'object_id', 'exclude')

    def validate_rule(self, rule):
        request = self.context.get('request')
        if request is not None and not visible([rule], request.user):
            raise serializers.ValidationError('This rule does not exist.')
        return rule

    # The same checks as an event's link: the object exists, the caller may see it, it may be excluded.
    validate = EventObjectSerializer.validate
