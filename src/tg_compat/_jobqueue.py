"""
Drop-in replacement for telegram.ext.JobQueue / telegram.ext.Job.

python-telegram-bot's own JobQueue is itself a thin wrapper around
APScheduler's AsyncIOScheduler, and APScheduler is already a direct
dependency of this project (see src/service/leaderboard_service.py's use of
CronTrigger), so this wrapper talks to it directly instead of going through
an intermediate Telegram-specific abstraction.
"""

import datetime
import logging
import traceback

from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_MISSED
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.date import DateTrigger

from .error import NetworkError

logger = logging.getLogger(__name__)

# How late, in seconds, a job can start and still run. A job that starts later than this after its
# time is skipped, and it does not run again until its next time (a week later, for the
# leaderboard). APScheduler's own value is 1 second, and that is not enough here: the jobs start
# one after the other on the event loop, and the jobs of this bot work with the database without
# leaving it, so when many are due at the same moment (about 15 are at Sunday 00:00) the last ones
# start more than a second late. That is what skipped the leaderboard. A job that is a few seconds
# or minutes late still does the right thing, so the scheduler waits an hour for it
MISFIRE_GRACE_SECONDS = 3600


def _as_timedelta(value) -> datetime.timedelta:
    if isinstance(value, datetime.timedelta):
        return value
    return datetime.timedelta(seconds=value)


def _format_duration(duration: datetime.timedelta) -> str:
    """A duration for a message, as 1.1 s, 4 min 2 s or 1 h 5 min"""
    seconds = duration.total_seconds()
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    parts = [f"{hours} h" if hours else "", f"{minutes} min" if minutes else ""]
    parts.append(f"{seconds} s" if seconds else "")
    return " ".join(part for part in parts if part)


async def _handle_job_error(context, name: str, error: Exception) -> None:
    """What happens to an exception that a job's callback raised: it is logged and reported to the
    error chat, unless it is Telegram's own servers failing."""
    if isinstance(error, NetworkError):
        # Telegram answered the job's request with internal errors (see _errors.py). That goes
        # away by itself and says nothing about a bug in the job, so, as manage_message.py does
        # with the updates, it is logged but not reported: every job that sends something would
        # otherwise send a report of its own while Telegram is having issues
        logger.warning(f"Telegram failed while running job {name}: {error}", exc_info=error)
        return

    logger.error(f"Error running job {name}", exc_info=error)
    await context.bot.report_error(
        f"Error running job {name}:\n\n{''.join(traceback.format_exception(error))}"
    )


class Job:
    """Mirrors telegram.ext.Job."""

    def __init__(self, aps_job, name, data, callback, application):
        self._aps_job = aps_job
        self.name = name
        self.data = data
        self._callback = callback
        self._application = application

    @property
    def next_t(self):
        return getattr(self._aps_job, "next_run_time", None) if self._aps_job else None

    def schedule_removal(self):
        try:
            self._aps_job.remove()
        except Exception:
            pass

    async def run(self, application):
        """Manually trigger this job's callback once, immediately. Mirrors
        telegram.ext.Job.run(), used by timer_service.py's should_run_on_startup."""
        context = application.new_context(job=self)
        try:
            await self._callback(context)
        except Exception as e:
            await _handle_job_error(context, self.name, e)


class JobQueue:
    """Mirrors telegram.ext.JobQueue."""

    def __init__(self, application, timezone=None, misfire_grace_seconds=MISFIRE_GRACE_SECONDS):
        self._application = application
        self._misfire_grace_seconds = misfire_grace_seconds
        self._scheduler = AsyncIOScheduler(
            timezone=timezone,
            # A job that is due again while the loop was busy with other jobs runs once, not once
            # for every time it was due: with the long grace time, every minute that went by would
            # otherwise run an every-minute job again
            job_defaults={"misfire_grace_time": misfire_grace_seconds, "coalesce": True},
        )
        # The jobs that were added, by id. A job that runs once is not in the scheduler any more
        # when it ends or is skipped, and the report of a skipped job (_report_missed_job) needs
        # its name
        self._jobs = {}
        self._scheduler.add_listener(
            self._on_job_event, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR | EVENT_JOB_MISSED
        )

    async def start(self):
        if not self._scheduler.running:
            self._scheduler.start()

    async def stop(self):
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    def _on_job_event(self, event) -> None:
        """Called by the scheduler every time a job ends: it ran, it failed or it was skipped"""
        if event.code == EVENT_JOB_MISSED:
            self._report_missed_job(event)
        if self._scheduler.get_job(event.job_id) is None:
            # A job that runs once is taken out of the scheduler when it is started
            self._jobs.pop(event.job_id, None)

    def _report_missed_job(self, event) -> None:
        """A job was skipped because it was started later than its grace time. The scheduler only
        prints a warning for that, with no time and no word to the error chat, and the job does not
        run again until its next time: this logs it as an error and sends it to the error chat"""
        aps_job = self._jobs.get(event.job_id)
        name = aps_job.name if aps_job is not None else event.job_id
        grace = aps_job.misfire_grace_time if aps_job is not None else self._misfire_grace_seconds
        timezone = self._scheduler.timezone
        due = event.scheduled_run_time.astimezone(timezone)
        late = datetime.datetime.now(timezone) - due

        text = (
            f"Job {name} was not run: it was due at {due:%Y-%m-%d %H:%M:%S %Z} and the scheduler"
            f" got to it {_format_duration(late)} later, more than the {grace} seconds it waits"
            f" for a late job (the event loop was busy)."
        )
        scheduled = self._scheduler.get_job(event.job_id)
        next_run = getattr(scheduled, "next_run_time", None)
        if next_run is not None:
            text += f" Its next run is at {next_run:%Y-%m-%d %H:%M:%S %Z}."
        else:
            text += " It does not run again."
        logger.error(text)

        try:
            self._application.create_task(
                self._application.bot.report_error(text), name=f"report of the missed job {name}"
            )
        except Exception:
            logger.exception(f"Could not report the missed job {name} to the error chat")

    def _make_runner(self, callback, job_holder):
        async def _runner():
            context = self._application.new_context(job=job_holder[0])
            try:
                await callback(context)
            except Exception as e:
                name = job_holder[0].name if job_holder[0] else "<unknown>"
                await _handle_job_error(context, name, e)

        return _runner

    def run_repeating(self, callback, interval, first=None, name=None, data=None):
        job_holder = [None]
        if first is None:
            next_run_time = None
        else:
            next_run_time = datetime.datetime.now(self._scheduler.timezone) + _as_timedelta(first)
        aps_job = self._scheduler.add_job(
            self._make_runner(callback, job_holder),
            trigger=IntervalTrigger(seconds=_as_timedelta(interval).total_seconds()),
            next_run_time=next_run_time,
            name=name,
        )
        self._jobs[aps_job.id] = aps_job
        job = Job(aps_job, name=name, data=data, callback=callback, application=self._application)
        job_holder[0] = job
        return job

    def run_once(self, callback, when, data=None, name=None):
        job_holder = [None]
        if isinstance(when, datetime.datetime):
            run_date = when
        else:
            run_date = datetime.datetime.now(self._scheduler.timezone) + _as_timedelta(when)
        aps_job = self._scheduler.add_job(
            self._make_runner(callback, job_holder),
            trigger=DateTrigger(run_date=run_date),
            name=name,
        )
        self._jobs[aps_job.id] = aps_job
        job = Job(aps_job, name=name, data=data, callback=callback, application=self._application)
        job_holder[0] = job
        return job

    def run_custom(self, callback, job_kwargs, name=None, data=None):
        job_holder = [None]
        kwargs = dict(job_kwargs)
        trigger = kwargs.pop("trigger")
        aps_job = self._scheduler.add_job(
            self._make_runner(callback, job_holder),
            trigger=trigger,
            name=name,
            **kwargs,
        )
        self._jobs[aps_job.id] = aps_job
        job = Job(aps_job, name=name, data=data, callback=callback, application=self._application)
        job_holder[0] = job
        return job
