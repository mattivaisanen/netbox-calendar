"""
REST API: /api/plugins/calendar/. Changing events, their links, people
and tasks follows the same rule as the web pages (permissions.py).
"""
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from dcim.api.views import CableViewSet
from netbox.api.viewsets import NetBoxModelViewSet, NetBoxReadOnlyModelViewSet

from .. import filtersets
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
from ..permissions import can_edit, editable
from . import serializers

SAFE_METHODS = ('GET', 'HEAD', 'OPTIONS')


class EventTypeViewSet(NetBoxModelViewSet):
    queryset = EventType.objects.select_related('notify_group').prefetch_related('tags')
    serializer_class = serializers.EventTypeSerializer
    filterset_class = filtersets.EventTypeFilterSet


class EventRoleViewSet(NetBoxModelViewSet):
    queryset = EventRole.objects.prefetch_related('tags')
    serializer_class = serializers.EventRoleSerializer
    filterset_class = filtersets.EventRoleFilterSet


class EventViewSet(NetBoxModelViewSet):
    queryset = Event.objects.select_related('event_type', 'event_owner', 'filter_object_type').prefetch_related(
        'tags', 'links__object_type', 'occurrence_changes', 'regions', 'site_groups', 'sites', 'locations',
    )
    serializer_class = serializers.EventSerializer
    filterset_class = filtersets.EventFilterSet

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.request.method not in SAFE_METHODS:
            queryset = editable(queryset, self.request.user)
        return queryset

    def perform_create(self, serializer):
        # The creator owns a new event unless the request names an owner.
        if 'event_owner' not in serializer.validated_data and self.request.user.is_authenticated:
            serializer.validated_data['event_owner'] = self.request.user
        super().perform_create(serializer)


class EventPartViewSet(NetBoxModelViewSet):
    """
    Links, people, tasks and occurrence changes: only those of events the
    caller may view are listed, and changing them needs permission to
    change their event.
    """

    def get_queryset(self):
        queryset = super().get_queryset()
        queryset = queryset.filter(event__in=Event.objects.restrict(self.request.user, 'view'))
        if self.request.method not in SAFE_METHODS:
            queryset = queryset.filter(event__in=editable(Event.objects.all(), self.request.user))
        return queryset

    def _check(self, serializer):
        event = serializer.validated_data.get('event') or serializer.instance.event
        if not can_edit(self.request.user, event):
            raise PermissionDenied('You do not have permission to change this event.')

    def perform_create(self, serializer):
        self._check(serializer)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        self._check(serializer)
        super().perform_update(serializer)


class EventObjectViewSet(EventPartViewSet):
    queryset = EventObject.objects.select_related('event', 'object_type')
    serializer_class = serializers.EventObjectSerializer
    filterset_fields = ('event', 'object_type', 'object_id')


class EventPersonViewSet(EventPartViewSet):
    queryset = EventPerson.objects.select_related('event', 'role', 'user', 'group', 'contact')
    serializer_class = serializers.EventPersonSerializer
    filterset_fields = ('event', 'role', 'user', 'contact')


class OccurrenceChangeViewSet(EventPartViewSet):
    queryset = OccurrenceChange.objects.select_related('event')
    serializer_class = serializers.OccurrenceChangeSerializer
    filterset_fields = ('event',)

    def perform_destroy(self, instance):
        # Bringing an occurrence back needs a reason too.
        if not (instance._changelog_message or '').strip():
            raise ValidationError({'changelog_message': 'Enter the reason for restoring the occurrence.'})
        super().perform_destroy(instance)


class EventTaskViewSet(EventPartViewSet):
    queryset = EventTask.objects.select_related('event', 'assignee')
    serializer_class = serializers.EventTaskSerializer
    filterset_fields = ('event', 'assignee')


class TaskCompletionViewSet(NetBoxModelViewSet):
    """
    Ticking tasks off. As on the event page: those who may edit the event
    tick any of its tasks, others only the tasks assigned to them.
    """
    queryset = TaskCompletion.objects.select_related('task__event', 'done_by')
    serializer_class = serializers.TaskCompletionSerializer
    filterset_fields = ('task', 'task__event', 'occurrence')

    def get_queryset(self):
        queryset = super().get_queryset()
        user = self.request.user
        # Only ticks of events the caller may view.
        queryset = queryset.filter(task__event__in=Event.objects.restrict(user, 'view'))
        if self.request.method not in SAFE_METHODS:
            queryset = queryset.filter(
                Q(task__event__in=editable(Event.objects.all(), user)) | Q(task__assignee=user.pk)
            )
        return queryset

    def _check(self, serializer):
        task = serializer.validated_data.get('task') or serializer.instance.task
        user = self.request.user
        if not (can_edit(user, task.event) or task.assignee_id == user.pk):
            raise PermissionDenied('You do not have permission to complete this task.')

    def _check_order(self, task, occurrence, undo=False):
        """
        With the event's order forced, the same rule as the event page: a
        task can't be done before the ones above it, and a done task can't
        be taken back once a later one was started or done.
        """
        event = task.event
        if not event.tasks_in_order:
            return
        from ..views import task_order_blocked

        progress = list(TaskCompletion.objects.filter(task__event=event, occurrence=occurrence))
        waiting, locked = task_order_blocked(
            event, list(event.tasks.all()), {c.task_id for c in progress if c.is_done}, {c.task_id for c in progress},
        )
        if (task.pk in locked) if undo else (task.pk in waiting):
            raise ValidationError({'task': 'The tasks of this event must be completed in order.'})

    def perform_create(self, serializer):
        self._check(serializer)
        self._check_order(serializer.validated_data['task'], serializer.validated_data.get('occurrence'))
        # Made through the API: done now, by the caller.
        serializer.validated_data['done_by'] = self.request.user
        serializer.validated_data['done_at'] = timezone.now()
        super().perform_create(serializer)

    def perform_update(self, serializer):
        self._check(serializer)
        instance = serializer.instance
        task = serializer.validated_data.get('task', instance.task)
        occurrence = serializer.validated_data.get('occurrence', instance.occurrence)
        if (task.pk, occurrence) != (instance.task_id, instance.occurrence):
            # Moved to another task or occurrence: taken back here, done there.
            self._check_order(instance.task, instance.occurrence, undo=True)
            self._check_order(task, occurrence)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        # Deleting a tick takes the task back.
        if instance.is_done:
            self._check_order(instance.task, instance.occurrence, undo=True)
        super().perform_destroy(instance)


class ComplianceRuleViewSet(NetBoxModelViewSet):
    queryset = ComplianceRule.objects.select_related('notify_group').prefetch_related(
        'event_types', 'notify_users', 'tags',
    )
    serializer_class = serializers.ComplianceRuleSerializer
    filterset_class = filtersets.ComplianceRuleFilterSet


class ComplianceRuleObjectViewSet(NetBoxModelViewSet):
    queryset = ComplianceRuleObject.objects.select_related('rule', 'object_type')
    serializer_class = serializers.ComplianceRuleObjectSerializer
    filterset_fields = ('rule', 'object_type', 'object_id')

    def get_queryset(self):
        # Only the objects of rules the caller may view.
        return super().get_queryset().filter(rule__in=ComplianceRule.objects.restrict(self.request.user, 'view'))


class CableSearchViewSet(NetBoxReadOnlyModelViewSet):
    """
    NetBox's cable list, read-only, for the event form's cable picker
    (/api/plugins/calendar/cables/). NetBox's own `q` matches only a cable's
    label and description, so an unlabelled cable, shown as "#121", could
    not be found. Here `q` also matches the number and the devices on the
    cable's ends. Same permissions and serializer as /api/dcim/cables/.
    """
    queryset = CableViewSet.queryset
    serializer_class = CableViewSet.serializer_class
    filterset_class = filtersets.CableSearchFilterSet
