import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from email_state_db import CampaignConfig, EmailStateDB, ScheduleConfig


_DAYS = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"]


def validate_days(days: list[str]) -> list[str]:
    out = []
    for d in days or []:
        dd = str(d).upper().strip()
        if dd in _DAYS and dd not in out:
            out.append(dd)
    return out


def validate_time_hhmm(time_hhmm: str) -> str:
    t = (time_hhmm or "").strip()
    parts = t.split(":")
    if len(parts) != 2:
        raise ValueError("Time must be HH:MM")
    hh = int(parts[0])
    mm = int(parts[1])
    if hh < 0 or hh > 23 or mm < 0 or mm > 59:
        raise ValueError("Time must be HH:MM in 24h format")
    return f"{hh:02d}:{mm:02d}"


def _dow_to_cron(d: str) -> str:
    # APScheduler accepts mon,tue,... and 0-6 variants; use mon..sun.
    return d[:3].lower()


def latest_scheduled_run_at(now: datetime, days: list[str], time_hhmm: str) -> Optional[datetime]:
    """
    Compute the latest scheduled run datetime <= now.
    Used for catch-up logic on app startup.
    """
    days = validate_days(days)
    if not days:
        return None

    hh, mm = map(int, validate_time_hhmm(time_hhmm).split(":"))
    # Look back up to 7 days to find the most recent matching day.
    for back in range(0, 8):
        day = now - timedelta(days=back)
        dname = day.strftime("%A").upper()
        if dname in days:
            candidate = day.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if candidate <= now:
                return candidate
    return None


@dataclass
class SchedulerStatus:
    active: bool
    days: list[str]
    time_hhmm: str


class RecurringSchedulerManager:
    """
    APScheduler wrapper that:
    - loads config from DB
    - schedules 0..N Cron jobs (one per weekday)
    - supports dynamic reload without restarting app
    """

    def __init__(self, db: EmailStateDB, job_fn: Callable[[], None]):
        self.db = db
        self.job_fn = job_fn
        self._scheduler = BackgroundScheduler(daemon=True)
        self._started = False
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._scheduler.start()
            self._started = True
        self.reload_from_db()

    def shutdown(self) -> None:
        with self._lock:
            if not self._started:
                return
            try:
                self._scheduler.shutdown(wait=False)
            finally:
                self._started = False

    def reload_from_db(self) -> SchedulerStatus:
        cfg = self.db.get_schedule_config()
        days = validate_days(cfg.days)
        time_hhmm = validate_time_hhmm(cfg.time_hhmm)

        with self._lock:
            # Remove old jobs
            for job in list(self._scheduler.get_jobs()):
                try:
                    self._scheduler.remove_job(job.id)
                except Exception:
                    pass

            if cfg.is_active and days:
                hh, mm = map(int, time_hhmm.split(":"))
                for d in days:
                    trigger = CronTrigger(day_of_week=_dow_to_cron(d), hour=hh, minute=mm)
                    self._scheduler.add_job(
                        self.job_fn,
                        trigger=trigger,
                        id=f"bulk_send_{d}",
                        replace_existing=True,
                        max_instances=1,
                        coalesce=True,
                        misfire_grace_time=3600,
                    )

        return SchedulerStatus(active=bool(cfg.is_active), days=days, time_hhmm=time_hhmm)

    def catch_up_if_missed(self) -> bool:
        """
        If a scheduled run should have happened while app was closed, run immediately once.
        Returns True if catch-up run triggered.
        """
        cfg: ScheduleConfig = self.db.get_schedule_config()
        if not cfg.is_active:
            return False
        days = validate_days(cfg.days)
        if not days:
            return False

        now = datetime.now()
        latest = latest_scheduled_run_at(now, days, cfg.time_hhmm)
        if latest is None:
            return False

        last_run = None
        if cfg.last_run_at:
            try:
                last_run = datetime.fromisoformat(cfg.last_run_at)
            except Exception:
                last_run = None

        if last_run is None or last_run < latest:
            # Run once immediately in a background thread to avoid blocking startup/UI.
            threading.Thread(target=self.job_fn, daemon=True).start()
            return True
        return False


@dataclass
class CampaignSchedulerStatus:
    active_campaign_ids: list[int]


class CampaignRecurringSchedulerManager:
    """
    Campaign scheduler (additive): schedules 0..N Cron jobs per campaign.

    Important: This is intentionally separate from RecurringSchedulerManager so the
    legacy singleton schedule behavior remains unchanged.
    """

    def __init__(self, db: EmailStateDB, job_fn: Callable[[int], None]):
        self.db = db
        self.job_fn = job_fn
        self._scheduler = BackgroundScheduler(daemon=True)
        self._started = False
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._scheduler.start()
            self._started = True
        self.reload_from_db()

    def shutdown(self) -> None:
        with self._lock:
            if not self._started:
                return
            try:
                self._scheduler.shutdown(wait=False)
            finally:
                self._started = False

    def _job_id(self, campaign_id: int, day: str) -> str:
        return f"campaign_bulk_send_{int(campaign_id)}_{day}"

    def reload_from_db(self) -> CampaignSchedulerStatus:
        campaigns = self.db.list_campaigns()
        active_campaign_ids: list[int] = []

        with self._lock:
            # Remove only campaign jobs (leave legacy jobs untouched).
            for job in list(self._scheduler.get_jobs()):
                try:
                    self._scheduler.remove_job(job.id)
                except Exception:
                    pass

            for c in campaigns:
                if not c.is_active:
                    continue
                days = validate_days(c.days)
                if not days:
                    continue
                time_hhmm = validate_time_hhmm(c.time_hhmm)
                hh, mm = map(int, time_hhmm.split(":"))
                for d in days:
                    trigger = CronTrigger(day_of_week=_dow_to_cron(d), hour=hh, minute=mm)
                    self._scheduler.add_job(
                        lambda cid=int(c.id): self.job_fn(cid),
                        trigger=trigger,
                        id=self._job_id(c.id, d),
                        replace_existing=True,
                        max_instances=1,
                        coalesce=True,
                        misfire_grace_time=3600,
                    )
                active_campaign_ids.append(int(c.id))

        return CampaignSchedulerStatus(active_campaign_ids=active_campaign_ids)

    def catch_up_if_missed(self) -> bool:
        """
        If one or more campaign runs should have happened while app was closed, run each once.
        Returns True if at least one catch-up run triggered.
        """
        now = datetime.now()
        any_triggered = False
        campaigns = self.db.list_campaigns()
        for c in campaigns:
            if not c.is_active:
                continue
            days = validate_days(c.days)
            if not days:
                continue
            latest = latest_scheduled_run_at(now, days, c.time_hhmm)
            if latest is None:
                continue

            last_run = None
            if c.last_run_at:
                try:
                    last_run = datetime.fromisoformat(c.last_run_at)
                except Exception:
                    last_run = None

            if last_run is None or last_run < latest:
                threading.Thread(target=self.job_fn, args=(int(c.id),), daemon=True).start()
                any_triggered = True

        return any_triggered

