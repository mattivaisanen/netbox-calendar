"""
The plugin's NetBox event types, one per notice, for Event Rule triggers
and bell notifications.

NetBox builds the Event Rule form's trigger list once, while the core
"extras" app starts, which is before any plugin's ready(). So these are
registered when the plugin package is imported (from __init__.py), and
this module must not import Django models.
"""
from django.utils.translation import gettext_lazy as _

from netbox.events import EventType
from netbox.registry import registry

from .choices import NoticeChoices

#: NetBox event type names, one per notice: (name, text, kind).
EVENT_TYPES = {
    NoticeChoices.SCHEDULED: ('netbox_calendar.scheduled', _('Event scheduled'), 'info'),
    NoticeChoices.CHANGED: ('netbox_calendar.changed', _('Event changed'), 'warning'),
    NoticeChoices.CANCELLED: ('netbox_calendar.cancelled', _('Event cancelled'), 'danger'),
    NoticeChoices.REMINDER: ('netbox_calendar.reminder', _('Event reminder'), 'info'),
    NoticeChoices.STARTED: ('netbox_calendar.started', _('Event started'), 'warning'),
    NoticeChoices.ENDED: ('netbox_calendar.ended', _('Event ended'), 'success'),
}

#: Told to a user whose calendar sync stopped working (sync/engine.py).
SYNC_FAILED = 'netbox_calendar.sync_failed'
SYNC_FAILED_TEXT = _('Calendar sync needs attention')

#: Told when objects fall out of a compliance rule (compliance.py).
COMPLIANCE = 'netbox_calendar.compliance'
COMPLIANCE_TEXT = _('Compliance rule not met')


class TranslatedEventType(EventType):
    """
    An event type whose text is translated when read. NetBox uses `text`
    as plain text (joined into the Event Rules list, printed in the
    notification menu), so a lazy translation is made a string on read.
    """

    @property
    def text(self):
        return str(self._text)

    @text.setter
    def text(self, value):
        self._text = value

    def __str__(self):
        return self.text


def register():
    """Add the event types to NetBox's registry (once)."""
    for name, text, kind in EVENT_TYPES.values():
        if name not in registry['event_types']:
            TranslatedEventType(name, text, kind=kind).register()
    if SYNC_FAILED not in registry['event_types']:
        TranslatedEventType(SYNC_FAILED, SYNC_FAILED_TEXT, kind='danger').register()
    if COMPLIANCE not in registry['event_types']:
        TranslatedEventType(COMPLIANCE, COMPLIANCE_TEXT, kind='warning').register()
