"""
Keeps the calendar's background jobs scheduled.

NetBox runs a periodic job by queuing the next run when one finishes, and
keeps a Job row for it in the database while the real queue entry lives in
Redis. If Redis loses that entry (a restart without persistence, a flush,
memory eviction), the Job row stays "Scheduled" forever: nothing runs, and
a worker restart doesn't help either, because NetBox sees the row and
thinks the job is already queued. Reminders then stop without any error.

ensure_scheduled() finds such orphaned rows, deletes them and queues the
job again. ScheduleWatchdogMiddleware runs it at most once every
CHECK_EVERY on any web request, so the jobs recover within minutes while
anyone uses NetBox.
"""
import logging
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger('netbox_calendar.watchdog')

#: How often the middleware checks, shared by every NetBox process (cache).
CHECK_EVERY = timedelta(minutes=10)
CACHE_KEY = 'netbox_calendar.watchdog'

#: A row younger than this may not have reached Redis yet: left alone.
SETTLE = timedelta(minutes=1)


def _in_redis(row):
    """
    True if Redis still holds a live queue entry for Job row `row`: waiting
    to run, or running on a worker that is still alive. An entry left behind
    by a worker that died (still "started", or failed, stopped, canceled or
    finished while the row says otherwise) will never run again.
    """
    import django_rq
    from rq.exceptions import NoSuchJobError
    from rq.job import Job as RQJob
    from rq.job import JobStatus
    from rq.worker import Worker

    connection = django_rq.get_queue(row.queue_name or 'default').connection
    try:
        job = RQJob.fetch(str(row.job_id), connection=connection)
    except NoSuchJobError:
        return False
    status = job.get_status(refresh=True)
    if status in (JobStatus.QUEUED, JobStatus.SCHEDULED, JobStatus.DEFERRED):
        return True
    if status == JobStatus.STARTED:
        # A worker's key expires soon after its heartbeats stop.
        return bool(job.worker_name) and bool(
            connection.exists(f'{Worker.redis_worker_namespace_prefix}{job.worker_name}')
        )
    return False


def ensure_scheduled():
    """
    Queue each calendar system job again if its schedule was lost.
    Returns the names of the jobs that were queued again.
    """
    from core.choices import JobStatusChoices
    from core.models import Job
    from netbox.registry import registry

    from . import jobs

    repaired = []
    for runner in jobs.SYSTEM_JOBS:
        interval = registry['system_jobs'].get(runner, {}).get('interval')
        if not interval:
            continue
        waiting = Job.objects.filter(
            name=runner.name, object_id__isnull=True, status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES,
        )
        settled = waiting.filter(created__lt=timezone.now() - SETTLE)
        orphans = [row for row in settled if not _in_redis(row)]
        if orphans:
            Job.objects.filter(pk__in=[row.pk for row in orphans]).delete()
        if orphans or not waiting.exists():
            # Same call the worker makes at startup; it skips a job already queued.
            runner.enqueue_once(interval=interval)
            repaired.append(runner.name)
            logger.warning('Calendar job "%s" had lost its schedule; queued it again.', runner.name)
    return repaired


class ScheduleWatchdogMiddleware:
    """Runs ensure_scheduled() at most once every CHECK_EVERY, after a web request."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        # cache.add() succeeds for one process only until the key expires.
        if cache.add(CACHE_KEY, True, int(CHECK_EVERY.total_seconds())):
            try:
                ensure_scheduled()
            except Exception:
                # Never break a page over this; try again next time.
                logger.exception('Checking the calendar job schedule failed')
        return response
