"""The people section of the event form."""
from django import forms
from django.utils.translation import gettext_lazy as _

from ..models import EventPerson, EventRole
from .common import User, UserMultipleChoiceField
from .targets import LoadedAtMixin, _as_list

#: Sent with the event form when its people section was shown, so saving
#: knows an empty section means "no users" (and not "left out").
PEOPLE_SHOWN = 'people_shown'


PERSON_PREFIX = 'people'


def person_field(role_pk):
    """The event form's user picker for role `role_pk` (5 -> "people__5")."""
    return f'{PERSON_PREFIX}__{role_pk}'


def parse_person_field(name):
    """The role pk of a field name made by person_field(), or None for any other name."""
    prefix, _sep, pk = name.partition('__')
    return int(pk) if prefix == PERSON_PREFIX and pk.isdecimal() else None


def person_picker():
    """The users picker of one people row."""
    return UserMultipleChoiceField(queryset=User.objects.all(), required=False, label=_('Users'))


class PersonRowForm(forms.Form):
    """
    One row of the event form's people section on its own: a role and the
    users in it. Drawn by the row view when a row is added or its role
    changes (inc/person_row.html).
    """
    def __init__(self, role_pk=None, values=(), *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.roles = EventRole.objects.all()
        self.role_pk = role_pk if role_pk and self.roles.filter(pk=role_pk).exists() else None
        self.picker = None
        if self.role_pk:
            name = person_field(self.role_pk)
            self.fields[name] = person_picker()
            self.initial[name] = list(values)
            self.picker = self[name]


class PeopleFieldsMixin(LoadedAtMixin):
    """
    The event form's people: rows of "role, users in it", drawn like the
    objects rows. One users picker per role in use (named by
    person_field()); rows are added and changed without redrawing the form
    (EventPersonRowView). Only users are set here: groups and contacts on
    the event are left as they are (they are added on the event page).
    """
    def setup_people_fields(self):
        self.people_names = []
        editor = getattr(self.instance, '_calendar_editor', None)
        if editor is not None and not editor.has_perm('users.view_user'):
            # Picking users needs permission to view them: no section, and saving leaves people be.
            self.fields.pop(PEOPLE_SHOWN, None)
            self.people_shown = False
            return
        self.people_shown = True

        # What each picker shows: the values sent with the form, or the
        # event's users when the form is first opened.
        source = self.data if self.is_bound else self.initial
        values = {}
        if self.instance.pk and not self.is_bound and PEOPLE_SHOWN not in source:
            for person in self.instance.people.filter(user__isnull=False):
                values.setdefault(person_field(person.role_id), []).append(person.user_id)
        for key in source:
            if parse_person_field(key):
                values[key] = source.getlist(key) if hasattr(source, 'getlist') else _as_list(source[key])

        # One row per role, in the roles' own order.
        for role in EventRole.objects.filter(pk__in=[parse_person_field(name) for name in values]):
            name = person_field(role.pk)
            self.fields[name] = person_picker()
            if not self.is_bound:
                self.initial[name] = values[name]
            self.people_names.append(name)

    @property
    def people_rows(self):
        """The rows for the template: role pk and picker (a bound field) of each."""
        roles = EventRole.objects.all()
        return [
            {'role_pk': parse_person_field(name), 'picker': self[name], 'roles': roles}
            for name in self.people_names
        ]

    def save_people(self, event):
        """
        Make the event's users match the rows: add who was picked, remove
        users taken out. Groups and contacts are not touched.
        """
        if not self.people_shown or PEOPLE_SHOWN not in self.data:
            # Sent without the people section (by a script, say): leave the people be.
            return
        wanted = {
            (parse_person_field(name), user.pk)
            for name in self.people_names
            for user in self.cleaned_data.get(name) or ()
        }
        for person in event.people.filter(user__isnull=False):
            key = (person.role_id, person.user_id)
            if key in wanted:
                wanted.discard(key)
            elif not self.added_since_loaded(person):
                person.snapshot()
                person.delete()
        for role_pk, user_pk in wanted:
            EventPerson.objects.create(event=event, role_id=role_pk, user_id=user_pk)
