from django.utils.translation import gettext_lazy as _

from utilities.choices import ChoiceSet


def page_choices(choices):
    """
    The choices as pages show them: "Canceled", as NetBox spells it. The
    choice sets keep "Cancelled", because message templates, exports and the
    API pass that label on and others may compare it.
    """
    return [(value, _('Canceled') if value == 'cancelled' else label) for value, label in choices]


class EventStatusChoices(ChoiceSet):
    PLANNED = 'planned'
    CONFIRMED = 'confirmed'
    IN_PROGRESS = 'in_progress'
    DONE = 'done'
    CANCELLED = 'cancelled'

    CHOICES = (
        (PLANNED, _('Planned'), 'cyan'),
        (CONFIRMED, _('Confirmed'), 'blue'),
        (IN_PROGRESS, _('In progress'), 'blue'),
        (DONE, _('Done'), 'green'),
        (CANCELLED, _('Cancelled'), 'gray'),
    )

    #: Statuses of an event that is still going to happen (or is happening).
    ACTIVE = (PLANNED, CONFIRMED, IN_PROGRESS)


class ImpactChoices(ChoiceSet):
    NONE = 'none'
    DEGRADED = 'degraded'
    OUTAGE = 'outage'

    CHOICES = (
        (NONE, _('No impact'), 'green'),
        (DEGRADED, _('Degraded'), 'orange'),
        (OUTAGE, _('Outage'), 'red'),
    )


class NoticeChoices(ChoiceSet):
    """What an event type sends notifications about (EventType.notify_on)."""
    SCHEDULED = 'scheduled'
    CHANGED = 'changed'
    CANCELLED = 'cancelled'
    REMINDER = 'reminder'
    STARTED = 'started'
    ENDED = 'ended'

    CHOICES = (
        (SCHEDULED, _('Scheduled')),
        (CHANGED, _('Changed')),
        (CANCELLED, _('Cancelled')),
        (REMINDER, _('Reminder')),
        (STARTED, _('Started')),
        (ENDED, _('Ended')),
    )


class IntervalUnitChoices(ChoiceSet):
    """The unit of a compliance rule's interval (ComplianceRule.unit)."""
    DAYS = 'days'
    WEEKS = 'weeks'
    MONTHS = 'months'
    YEARS = 'years'

    CHOICES = (
        (DAYS, _('Days')),
        (WEEKS, _('Weeks')),
        (MONTHS, _('Months')),
        (YEARS, _('Years')),
    )


class ComplianceStatusChoices(ChoiceSet):
    """Where one object stands against a compliance rule (compliance.py)."""
    MISSING = 'missing'
    DUE = 'due'
    PLANNED = 'planned'
    OK = 'ok'

    CHOICES = (
        (MISSING, _('Not compliant'), 'red'),
        (DUE, _('Due soon'), 'yellow'),
        (PLANNED, _('Planned'), 'cyan'),
        (OK, _('Compliant'), 'green'),
    )

    #: Statuses that are told about (once per object, when it gets there).
    NOTIFY = (MISSING, DUE)


class TaskListChoices(ChoiceSet):
    """How an event's tasks are listed (Event.task_list): steps in an order, or any order."""
    UNORDERED = 'unordered'
    ORDERED = 'ordered'

    CHOICES = (
        (UNORDERED, _('Any order')),
        (ORDERED, _('In order')),
    )
