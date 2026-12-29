"""Actions on the event page: links, people, tasks, occurrences, end, resolve and journal."""
from datetime import datetime

from django.contrib import messages
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.generic import View

from extras.models import JournalEntry
from utilities.forms.utils import restrict_form_fields
from utilities.htmx import htmx_partial
from utilities.views import ConditionalLoginRequiredMixin

from .. import forms, jobs, notifications, recurrence
from ..models import (
    Event,
    EventObject,
    EventPerson,
    EventTask,
    TaskCompletion,
    display_name,
    moment_text,
    occurrence_key,
    span_text,
)
from ..overrun import overrun
from ..permissions import can_edit
from .event_context import occurrence_from, short_moment, task_context, task_order_blocked


class EventChangeMixin(ConditionalLoginRequiredMixin):
    """For the event page's own actions: the event, if the user may change it."""

    def get_event(self, request, pk):
        event = get_object_or_404(Event.objects.restrict(request.user, 'view'), pk=pk)
        if not can_edit(request.user, event):
            raise PermissionDenied(_('You do not have permission to change this event.'))
        return event

    def lock_event(self, event):
        """
        `event` read again and locked until the transaction ends, so two
        users acting on it at once go one after the other, each on what the
        other saved, rather than both on the page they loaded.
        """
        return Event.objects.select_for_update().get(pk=event.pk)


class EventLinkView(EventChangeMixin, View):
    """Link objects of one type to an event."""
    template_name = 'netbox_calendar/event_link.html'

    def get(self, request, pk):
        event = self.get_event(request, pk)
        form = forms.LinkObjectsForm(initial=request.GET.dict())
        # Only objects the user may view can be picked (NetBox's edit views do the same).
        restrict_form_fields(form, request.user)
        if htmx_partial(request):
            return render(request, 'htmx/form.html', {'form': form})
        return render(request, self.template_name, {'object': event, 'form': form})

    def post(self, request, pk):
        event = self.get_event(request, pk)
        form = forms.LinkObjectsForm(data=request.POST)
        # Only objects the user may view can be picked (NetBox's edit views do the same).
        restrict_form_fields(form, request.user)
        if not form.is_valid():
            return render(request, self.template_name, {'object': event, 'form': form})
        form.save_links(event)
        messages.success(request, _('Linked objects: {count}.').format(count=len(form.cleaned_data['link_objects'])))
        return redirect(event.get_absolute_url())


class EventUnlinkView(EventChangeMixin, View):
    """Remove one link: GET asks to confirm, POST removes it."""
    template_name = 'netbox_calendar/event_unlink.html'

    def get(self, request, pk, link_pk):
        event = self.get_event(request, pk)
        link = get_object_or_404(EventObject, pk=link_pk, event=event)
        return render(request, self.template_name, {'object': event, 'link': link})

    def post(self, request, pk, link_pk):
        event = self.get_event(request, pk)
        link = EventObject.objects.filter(pk=link_pk, event=event).first()
        if link is None:
            # Removed by someone else since this page was loaded.
            messages.info(request, _('This was already removed.'))
            return redirect(event.get_absolute_url())
        link.snapshot()
        link.delete()
        messages.success(request, _('Removed {object}.').format(object=link.object_repr))
        return redirect(event.get_absolute_url())


class EventOtherAffectedView(EventChangeMixin, View):
    """
    Add names to, or remove one from, the event's "Other affected" list.
    GET ?remove=<name> asks first, in NetBox's pop-up (the Remove button on
    the event page loads it); POST adds or removes.
    """

    def get(self, request, pk):
        event = self.get_event(request, pk)
        name = request.GET.get('remove', '')
        if not htmx_partial(request) or not name:
            return redirect(event.get_absolute_url())
        return render(request, 'netbox_calendar/inc/confirm_remove.html', {
            'title': _('Remove affected item'),
            'question': _('Remove {name} from {event}?').format(name=name, event=event),
            'form_url': request.path,
            'fields': {'remove': name},
        })

    def post(self, request, pk):
        event = self.get_event(request, pk)
        form = None
        if 'remove' not in request.POST:
            form = forms.OtherAffectedForm(request.POST)
            if not form.is_valid():
                for errors in form.errors.values():
                    messages.error(request, ' '.join(errors))
                return redirect(event.get_absolute_url())
        with transaction.atomic():
            # The list as saved now, not as the page showed it: two users adding
            # at once both keep their names.
            event = self.lock_event(event)
            event.snapshot()
            if form is None:
                name = request.POST['remove']
                if name not in event.other_affected:
                    messages.info(request, _('This was already removed.'))
                    return redirect(event.get_absolute_url())
                event.other_affected = [other for other in event.other_affected if other != name]
                message = _('Removed {name}.').format(name=name)
            else:
                new = [name for name in form.cleaned_data['names'] if name not in event.other_affected]
                event.other_affected = [*event.other_affected, *new]
                message = _('These items are already in the list.')
                if new:
                    message = _('Added {names}.').format(names=', '.join(new))
            event.save()
        messages.success(request, message)
        return redirect(event.get_absolute_url())


class EventPeopleAddView(EventChangeMixin, View):
    """
    Add people to an event, several at a time in one role. "Add and pick
    another role" saves and opens the form again for the next role.
    """
    template_name = 'netbox_calendar/event_people_add.html'

    def get(self, request, pk):
        event = self.get_event(request, pk)
        form = forms.AddPeopleForm(initial=request.GET.dict(), editor=request.user)
        # Only objects the user may view can be picked (NetBox's edit views do the same).
        restrict_form_fields(form, request.user)
        return render(request, self.template_name, {'object': event, 'form': form})

    def post(self, request, pk):
        event = self.get_event(request, pk)
        form = forms.AddPeopleForm(data=request.POST, editor=request.user)
        # Only objects the user may view can be picked (NetBox's edit views do the same).
        restrict_form_fields(form, request.user)
        if not form.is_valid():
            return render(request, self.template_name, {'object': event, 'form': form})
        # One transaction, so adding several people sends one notice.
        with transaction.atomic():
            added = form.save(event)
        role = form.cleaned_data['role']
        if added:
            messages.success(request, _('Added {count} as {role}.').format(count=added, role=role))
        else:
            messages.info(request, _('All selected people already have the role {role}.').format(role=role))
        if '_addanother' in request.POST:
            return redirect(request.path)
        return redirect(event.get_absolute_url())


class EventPersonView(EventChangeMixin, View):
    """Change the role of one person on an event, or who it is."""
    template_name = 'netbox_calendar/event_person.html'

    def get(self, request, pk, person_pk):
        event = self.get_event(request, pk)
        person = get_object_or_404(EventPerson, pk=person_pk, event=event)
        form = forms.EventPersonForm(instance=person)
        # Only users, groups and contacts the user may view can be picked.
        restrict_form_fields(form, request.user)
        return render(request, self.template_name, {'object': event, 'form': form})

    def post(self, request, pk, person_pk):
        event = self.get_event(request, pk)
        person = EventPerson.objects.filter(pk=person_pk, event=event).first()
        if person is None:
            # Removed by someone else while this form was open.
            messages.info(request, _('Another user already removed this person from the event.'))
            return redirect(event.get_absolute_url())
        person.snapshot()
        form = forms.EventPersonForm(data=request.POST, instance=person)
        restrict_form_fields(form, request.user)
        if not form.is_valid():
            return render(request, self.template_name, {'object': event, 'form': form})
        form.save()
        return redirect(event.get_absolute_url())


class EventPersonDeleteView(EventChangeMixin, View):
    """
    Remove a person from an event. GET asks first, in NetBox's pop-up
    (the Remove button on the event page loads it); POST removes.
    """

    def get(self, request, pk, person_pk):
        event = self.get_event(request, pk)
        person = get_object_or_404(EventPerson.objects.select_related('user', 'group', 'contact'), pk=person_pk,
                                   event=event)
        if not htmx_partial(request):
            return redirect(event.get_absolute_url())
        return render(request, 'netbox_calendar/inc/confirm_remove.html', {
            'title': _('Remove person'),
            'question': _('Remove {person} ({role}) from {event}?').format(
                person=person.person_name, role=person.role, event=event,
            ),
            'form_url': request.path,
        })

    def post(self, request, pk, person_pk):
        event = self.get_event(request, pk)
        person = EventPerson.objects.filter(pk=person_pk, event=event).first()
        if person is None:
            messages.info(request, _('This was already removed.'))
            return redirect(event.get_absolute_url())
        person.snapshot()
        person.delete()
        return redirect(event.get_absolute_url())


class EventTaskDoneView(ConditionalLoginRequiredMixin, View):
    """
    Tick a task off, or untick it, for one occurrence (the event page's
    Tasks card posts here). Those who may edit the event can tick any
    task; others only the tasks assigned to them. Answers HTMX with the
    card redrawn, anything else by going back to the event.
    """

    def post(self, request, pk, task_pk):
        event = get_object_or_404(Event.objects.restrict(request.user, 'view'), pk=pk)
        task = get_object_or_404(EventTask, pk=task_pk, event=event)
        editor = can_edit(request.user, event)
        if not (editor or (task.assignee_id and task.assignee_id == request.user.pk)):
            raise PermissionDenied(_('You do not have permission to complete this task.'))

        # The occurrence, by its original start; for a one-off event the event itself.
        occurrence = occurrence_from(event, request.POST.get('occurrence'))

        # What to do: start, done or undo (take back the last step). Older
        # forms send only `done` (ticked) or nothing (unticked).
        action = request.POST.get('action') or ('done' if request.POST.get('done') else 'undo')
        if action not in ('start', 'done', 'undo'):
            raise Http404
        if action != 'undo' and event.rrule and recurrence.is_skipped(event, occurrence.original_start):
            # Skipped after the page was opened: nothing happens then, so nothing to tick.
            raise PermissionDenied(_('This occurrence was skipped.'))
        key = occurrence_key(event, occurrence)
        notice = ''
        now = timezone.now()
        # Only an event whose end has passed can be overrun; others skip the queries.
        was_overrun = action == 'done' and event.end <= now and overrun(event, now) is not None
        with transaction.atomic():
            # Lock the event's tasks: two presses on this event run one after the
            # other, so each sees what the other saved (and the order check holds).
            list(EventTask.objects.select_for_update().filter(event=event).order_by('pk'))
            completion = TaskCompletion.objects.filter(task=task, occurrence=key).first()
            if event.tasks_in_order:
                progress = TaskCompletion.objects.filter(task__event=event, occurrence=key)
                done_pks = {c.task_id for c in progress if c.is_done}
                waiting, locked = task_order_blocked(
                    event, list(event.tasks.all()), done_pks, {c.task_id for c in progress},
                )
                if (action != 'undo' and task.pk in waiting) or (action == 'undo' and task.pk in locked):
                    raise PermissionDenied(_('The tasks of this event must be completed in order.'))
            # The page sends the state it showed. If someone changed the task
            # since (the page is up to one live refresh behind), the press would
            # act on a state the user never saw: change nothing and say why.
            shown = request.POST.get('shown')
            if shown and shown != task_state(completion):
                notice = task_changed_text(task, completion)
            elif action == 'start' and completion is None:
                TaskCompletion.objects.create(task=task, occurrence=key, started_by=request.user, started_at=now)
            elif action == 'done' and completion is None:
                TaskCompletion.objects.create(task=task, occurrence=key, done_by=request.user, done_at=now)
            elif action == 'done' and not completion.is_done:
                completion.snapshot()
                completion.done_by, completion.done_at = request.user, now
                completion.save()
            elif action == 'undo' and completion is not None:
                completion.snapshot()
                if completion.is_done and completion.started_at:
                    # Back to in progress.
                    completion.done_by = completion.done_at = None
                    completion.save()
                else:
                    completion.delete()

        # The last open task of an overrun event done: the event is done now,
        # not at the next run of the status job, and the page shows it.
        cleared = was_overrun and not overrun(event, now)
        if cleared:
            jobs.apply_statuses([event.pk], now)

        if htmx_partial(request):
            response = render(request, 'netbox_calendar/inc/tasks_card.html', {
                'object': event, 'can_edit': editor, 'task_notice': notice,
                **task_context(request, event, occurrence, editor),
            })
            if cleared:
                # The Status row and the Overrun badge are outside the card: reload the page.
                response['HX-Refresh'] = 'true'
            return response
        if notice:
            messages.warning(request, notice)
        return redirect(event.get_absolute_url())


def task_state(completion):
    """A task's progress as the Tasks card sends it back: none, started or done."""
    if completion is None:
        return 'none'
    return 'done' if completion.is_done else 'started'


def task_changed_text(task, completion):
    """Why a press on a task changed nothing: its state now, by whom and when."""
    if completion is None:
        return _('{task}: another user changed this task. It is now not started. Your change was not '
                 'saved.').format(task=task.title)
    if completion.is_done:
        who, when = completion.done_by, completion.done_at
        text = _('{task}: already completed by {who}, {when}. Your change was not saved.')
    else:
        who, when = completion.started_by, completion.started_at
        text = _('{task}: already started by {who}, {when}. Your change was not saved.')
    return text.format(task=task.title, who=display_name(who) or _('another user'), when=short_moment(when))


class EventOccurrenceView(EventChangeMixin, View):
    """
    Skip, move or bring back one occurrence of a repeating event, always
    with a reason. The occurrence is named by its original start
    (?occurrence=<ISO time>).
    """
    template_name = 'netbox_calendar/event_occurrence.html'

    def get_original_start(self, event, data):
        try:
            moment = datetime.fromisoformat(data.get('occurrence', ''))
        except ValueError:
            raise Http404
        if timezone.is_naive(moment):
            moment = timezone.make_aware(moment)
        # A change left behind by an edited rule can still be brought back.
        if not recurrence.is_occurrence(event, moment) and \
                not event.occurrence_changes.filter(original_start=moment).exists():
            raise Http404
        return moment

    def get(self, request, pk):
        event = self.get_event(request, pk)
        original_start = self.get_original_start(event, request.GET)
        form = forms.OccurrenceForm(event, original_start, initial=request.GET.dict())
        if htmx_partial(request):
            # The action picker re-renders the form with the fields that action needs.
            return render(request, 'htmx/form.html', {'form': form})
        return render(request, self.template_name, {'object': event, 'form': form, 'original_start': original_start})

    def post(self, request, pk):
        event = self.get_event(request, pk)
        original_start = self.get_original_start(event, request.POST)
        form = forms.OccurrenceForm(event, original_start, data=request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {
                'object': event, 'form': form, 'original_start': original_start,
            })
        action = form.save()
        message = {
            form.SKIP: _('The occurrence of {when} was skipped.'),
            form.MOVE: _('The occurrence of {when} was moved.'),
            form.RESTORE: _('The original time of the occurrence of {when} was restored.'),
        }[action]
        messages.success(request, message.format(when=moment_text(original_start, event.all_day)))
        return redirect(event.get_absolute_url())


class EventResolveView(EventChangeMixin, View):
    """
    Resolve an ongoing event: give it its end (now, or when it was really
    fixed), with an optional note for its journal. People hear about it
    as a change of the calendar invite (signals.py).
    """
    template_name = 'netbox_calendar/event_resolve.html'

    def get(self, request, pk):
        event = self.get_event(request, pk)
        if not event.ongoing:
            messages.info(request, _('This event is not ongoing.'))
            return redirect(event.get_absolute_url())
        return render(request, self.template_name, {'object': event, 'form': forms.ResolveForm(event)})

    def post(self, request, pk):
        event = self.get_event(request, pk)
        if not event.ongoing:
            messages.info(request, _('This event is not ongoing.'))
            return redirect(event.get_absolute_url())
        form = forms.ResolveForm(event, data=request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {'object': event, 'form': form})
        with transaction.atomic():
            # Someone else may have resolved or ended it since the form was opened.
            if not self.lock_event(event).ongoing:
                messages.info(request, _('This event is already resolved.'))
                return redirect(event.get_absolute_url())
            form.save(request.user)
        messages.success(request, _('Resolved {event}.').format(event=event))
        return redirect(event.get_absolute_url())


class EventEndNowView(EventChangeMixin, View):
    """
    End a running event now, before its planned end ("End now"), or
    resolve an ongoing one, whose end was not known ("Resolve now"). The
    button sits by the end time. GET asks first, in NetBox's pop-up, with
    room for a note; POST ends it. An all-day event gets today as its last day.
    """

    def get(self, request, pk):
        event = self.get_event(request, pk)
        if not htmx_partial(request):
            return redirect(event.get_absolute_url())
        now = timezone.now()
        users, contacts = notifications.recipients(event, actor=request.user)
        context = {
            'object': event, 'form_url': request.path, 'now': now,
            # Who hears of the new end (as a change notice), as names.
            'notified': [display_name(user) for user in users] + [name for name, _email in contacts],
        }
        if event.ongoing:
            context['running_text'] = span_text(now - event.start)
        elif event.all_day:
            # Today becomes the last day: the days dropped from the plan.
            context['early_days'] = (event.last_day - timezone.localdate()).days
        else:
            context['early_text'] = span_text(event.end - now)
        return render(request, 'netbox_calendar/inc/confirm_end.html', context)

    def post(self, request, pk):
        event = self.get_event(request, pk)
        now = timezone.now()
        if not event.can_end_now(now):
            messages.info(request, _('This event is not in progress.'))
            return redirect(event.get_absolute_url())
        # Any time within today; an all-day event is rounded to the midnight after it.
        end = timezone.localtime(now).replace(hour=12, minute=0, second=0, microsecond=0) if event.all_day else now
        done = _('Resolved {event}.') if event.ongoing else _('Ended {event}.')
        with transaction.atomic():
            # Checked again under the lock: two users pressing at once end it once.
            event = self.lock_event(event)
            if not event.can_end_now(now):
                messages.info(request, _('This event has already ended.'))
                return redirect(event.get_absolute_url())
            forms.end_event(event, end, request.user, request.POST.get('note', ''))
        messages.success(request, done.format(event=event))
        return redirect(event.get_absolute_url())


class EventJournalView(ConditionalLoginRequiredMixin, View):
    """
    Add a journal entry from the event page and come back to it.

    NetBox's own add view always returns to the Journal tab, so the event page
    posts here instead. The rule is NetBox's: anyone who may view the event and
    add journal entries, not only those who may edit the event.
    """

    def post(self, request, pk):
        event = get_object_or_404(Event.objects.restrict(request.user, 'view'), pk=pk)
        if not request.user.has_perm('extras.add_journalentry'):
            raise PermissionDenied(_('You do not have permission to add journal entries.'))

        # The entry always belongs to this event, whatever the browser sends.
        data = request.POST.copy()
        data['assigned_object_type'] = ContentType.objects.get_for_model(Event).pk
        data['assigned_object_id'] = event.pk
        form = forms.EventJournalForm(data)
        if not form.is_valid():
            for field, errors in form.errors.items():
                label = form.fields[field].label if field in form.fields else ''
                messages.error(request, f"{label}: {' '.join(errors)}" if label else ' '.join(errors))
            return redirect(event.get_absolute_url())

        with transaction.atomic():
            entry = form.save(commit=False)
            entry.created_by = request.user
            # "Don't send notification": signals.journal_saved() leaves it alone.
            entry._calendar_quiet = form.cleaned_data['quiet']
            entry.save()
            form.save_m2m()
            # As in NetBox's edit views: undo the save if a permission constraint does not allow it.
            if not JournalEntry.objects.restrict(request.user, 'add').filter(pk=entry.pk).exists():
                raise PermissionDenied(_('You do not have permission to add this journal entry.'))

        if form.cleaned_data['quiet']:
            messages.success(request, _('The journal entry was added. No notifications were sent.'))
        else:
            messages.success(request, _('The journal entry was added.'))
        return redirect(event.get_absolute_url())
